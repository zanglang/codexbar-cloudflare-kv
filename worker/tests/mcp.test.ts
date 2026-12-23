import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import worker from "../src/index.ts";

const endpoint = new URL("https://example.test/mcp");
const token = "a".repeat(64);
const raw = readFileSync(new URL("../../fixtures/usage-v1.example.json", import.meta.url), "utf8");
const expected = JSON.parse(raw);

function fixture(value: string | null = raw) {
  const reads: [string, string][] = [];
  const env = {
    CONNECTOR_TOKEN: token,
    CODEXBAR_KV: Object.freeze({
      async get(key: "usage:v1:latest", type: "text") {
        reads.push([key, type]);
        assert.equal(key, "usage:v1:latest");
        assert.equal(type, "text");
        return value;
      },
    }),
  };
  return { env, reads };
}

async function connect(env: Parameters<typeof worker.fetch>[1]) {
  const client = new Client({ name: "protocol-test", version: "1.0.0" });
  const transport = new StreamableHTTPClientTransport(endpoint, {
    requestInit: { headers: { Authorization: `Bearer ${token}` } },
    fetch: (url, init) => worker.fetch(new Request(url, init), env),
  });
  await client.connect(transport);
  return client;
}

function initializeRequest(method: string, authorization?: string, origin?: string) {
  const headers = new Headers({ Accept: "application/json, text/event-stream", "Content-Type": "application/json" });
  if (authorization) headers.set("Authorization", authorization);
  if (origin) headers.set("Origin", origin);
  return new Request(endpoint, {
    method,
    headers,
    body: method === "POST" ? JSON.stringify({
      jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1" } },
    }) : undefined,
  });
}

test("SDK initializes, discovers exactly one annotated tool, and returns the snapshot", async (t) => {
  const { env, reads } = fixture();
  const client = await connect(env);
  t.after(() => client.close());
  assert.deepEqual(client.getServerVersion(), { name: "codexbar-usage", version: "1.0.0" });
  const { tools } = await client.listTools();
  assert.equal(tools.length, 1);
  assert.equal(tools[0].name, "get_usage");
  assert.deepEqual(tools[0].inputSchema, { type: "object", properties: {}, additionalProperties: false });
  assert.deepEqual(tools[0].annotations, {
    readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false,
  });
  assert.equal(tools[0].outputSchema?.properties?.schema_version?.const, 1);
  assert.deepEqual(reads, []);
  const result = await client.callTool({ name: "get_usage" });
  assert.deepEqual(result.structuredContent, expected);
  assert.deepEqual(result.content, [{ type: "text", text: raw }]);
  assert.equal(result.isError, undefined);
  assert.deepEqual(reads, [["usage:v1:latest", "text"]]);
  assert.equal(JSON.stringify(result).includes(token), false);
});

test("authentication fails closed on every method and does not echo credentials", async () => {
  const { env, reads } = fixture();
  for (const method of ["POST", "GET", "DELETE", "OPTIONS"]) {
    for (const credential of [undefined, `Bearer ${"b".repeat(64)}`, `Basic ${token}`]) {
      const response = await worker.fetch(initializeRequest(method, credential), env);
      assert.equal(response.status, 401);
      assert.match(response.headers.get("WWW-Authenticate") ?? "", /^Bearer/);
      assert.equal(response.headers.get("Cache-Control"), "no-store");
      assert.equal(await response.text(), "Unauthorized");
    }
  }
  for (const secret of [undefined, "", "mistyped", token + "\n"]) {
    const response = await worker.fetch(initializeRequest("POST", `Bearer ${token}`), { ...env, CONNECTOR_TOKEN: secret });
    assert.equal(response.status, 401);
  }
  assert.deepEqual(reads, []);
});

test("rejects other routes, unsupported authenticated methods, and foreign origins", async () => {
  const { env, reads } = fixture();
  const credential = `Bearer ${token}`;
  const elsewhere = await worker.fetch(new Request(new URL("/other", endpoint)), env);
  assert.equal(elsewhere.status, 404);
  for (const method of ["GET", "DELETE"]) {
    const response = await worker.fetch(initializeRequest(method, credential), env);
    assert.equal(response.status, 405);
    assert.equal(response.headers.get("Allow"), "POST");
  }
  const foreign = await worker.fetch(initializeRequest("POST", credential, "https://foreign.test"), env);
  assert.equal(foreign.status, 403);
  const accepted = await worker.fetch(initializeRequest("POST", credential, endpoint.origin), env);
  assert.equal(accepted.status, 200);
  assert.equal(accepted.headers.get("Cache-Control"), "no-store");
  assert.equal((await accepted.json()).result.serverInfo.name, "codexbar-usage");
  assert.deepEqual(reads, []);
});

test("unknown tools and arbitrary-key arguments cannot access KV", async (t) => {
  const { env, reads } = fixture();
  const client = await connect(env);
  t.after(() => client.close());
  const result = await client.callTool({ name: "get_usage", arguments: { key: "unrelated" } });
  assert.equal(result.isError, true);
  // Send an unknown tool over the transport since SDK clients may reject it before making a request.
  const response = await worker.fetch(new Request(endpoint, {
    method: "POST", headers: {
      Accept: "application/json, text/event-stream", "Content-Type": "application/json", Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "list_keys" } }),
  }), env);
  assert.equal((await response.json()).result.isError, true);
  assert.deepEqual(reads, []);
});

test("missing, malformed, and schema-invalid values have explicit sanitized tool errors", async (t) => {
  const duplicated = structuredClone(expected);
  duplicated.providers.codex.windows.push({ ...duplicated.providers.codex.windows[0], used_percent: 57 });
  const future = structuredClone(expected);
  future.providers.codex.observed_at = "2099-01-01T00:00:00Z";
  const dateInvalid = { ...expected, generated_at: "2025-02-30T12:00:00Z" };
  for (const [value, fragment] of [
    [null, "has been published"],
    [`invalid ${token}`, "malformed JSON"],
    [JSON.stringify({ unexpected: token }), "v1 contract"],
    ...[duplicated, future, dateInvalid].map((v) => [JSON.stringify(v), "v1 contract"]),
  ] as [string | null, string][]) {
    await t.test(fragment, async (subtest) => {
      const { env, reads } = fixture(value);
      const client = await connect(env);
      subtest.after(() => client.close());
      const result = await client.callTool({ name: "get_usage" });
      assert.equal(result.isError, true);
      assert.equal(result.structuredContent, undefined);
      assert.equal(JSON.stringify(result).includes(token), false);
      assert.ok(JSON.stringify(result.content).includes(fragment));
      assert.deepEqual(reads, [["usage:v1:latest", "text"]]);
    });
  }
});

test("KV errors do not disclose underlying exceptions", async (t) => {
  const { env } = fixture();
  const client = await connect({
    ...env,
    CODEXBAR_KV: { async get() { throw new Error(token); } },
  });
  t.after(() => client.close());
  const result = await client.callTool({ name: "get_usage" });
  assert.deepEqual(result, { isError: true, content: [{ type: "text", text: "The CodexBar usage snapshot could not be read." }] });
});

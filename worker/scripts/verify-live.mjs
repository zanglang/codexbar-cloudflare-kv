import { readFileSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

let step = "validate_endpoint";
let client;
try {
  const endpoint = new URL(process.argv[2]);
  if (endpoint.protocol !== "https:" || endpoint.pathname !== "/mcp" ||
      endpoint.username || endpoint.password || endpoint.search || endpoint.hash) throw new Error();
  step = "read_connector_token";
  if (process.stdin.isTTY) throw new Error();
  const token = readFileSync(0, "utf8").trim();
  if (!/^[a-f0-9]{64}$/.test(token)) throw new Error();

  step = "verify_unauthorized_requests";
  const invalid = (token[0] === "a" ? "b" : "a") + token.slice(1);
  for (const headers of [{}, { Authorization: `Bearer ${invalid}` }]) {
    const response = await fetch(endpoint, {
      method: "POST", redirect: "error", signal: AbortSignal.timeout(10_000), headers,
    });
    await response.body?.cancel();
    if (response.status !== 401) throw new Error();
  }

  step = "initialize_authenticated_mcp";
  client = new Client({ name: "codexbar-mcp-verify", version: "1.0.0" });
  const transport = new StreamableHTTPClientTransport(endpoint, {
    requestInit: { headers: { Authorization: `Bearer ${token}` } },
    fetch: (url, init) => fetch(url, { ...init, redirect: "error" }),
  });
  await client.connect(transport, { timeout: 10_000 });
  step = "verify_tool_discovery";
  const { tools } = await client.listTools(undefined, { timeout: 10_000 });
  const annotations = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false };
  if (tools.length !== 1 || tools[0].name !== "get_usage" ||
      !isDeepStrictEqual(tools[0].annotations, annotations)) throw new Error();

  step = "verify_get_usage";
  const result = await client.callTool({ name: "get_usage" }, undefined, { timeout: 10_000 });
  if (result.isError) {
    step = "get_usage_reported_a_snapshot_error";
    throw new Error();
  }
  const text = result.content[0];
  if (result.structuredContent?.schema_version !== 1 || text?.type !== "text" ||
      !isDeepStrictEqual(JSON.parse(text.text), result.structuredContent)) throw new Error();
  if (process.env.MCP_KV_READBACK) {
    step = "compare_independent_kv_readback";
    const expected = JSON.parse(readFileSync(process.env.MCP_KV_READBACK, "utf8"));
    if (!isDeepStrictEqual(expected, result.structuredContent)) throw new Error();
  }
  console.log("Verified authenticated MCP, read-only tool discovery, and v1 snapshot.");
} catch {
  // Do not print remote error bodies, request headers, or quota details.
  console.error(`MCP verification failed at ${step}.`);
  process.exitCode = 1;
} finally {
  await client?.close();
}

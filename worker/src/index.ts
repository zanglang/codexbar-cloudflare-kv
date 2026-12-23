import { timingSafeEqual } from "node:crypto";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import { CallToolRequestSchema, ListToolsRequestSchema, type CallToolResult, type Tool } from "@modelcontextprotocol/sdk/types.js";
import snapshotSchema from "../../usage-v1.schema.json" with { type: "json" };
import validateSnapshot from "./generated/validate-snapshot.cjs";

const KEY = "usage:v1:latest";
const TOKEN = /^[a-f0-9]{64}$/;
const tool: Tool = {
  name: "get_usage",
  description: "Read the latest CodexBar subscription quota snapshot. Use observed_at for measurement age.",
  inputSchema: { type: "object", properties: {}, additionalProperties: false },
  outputSchema: { ...snapshotSchema, type: "object" },
  annotations: {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  },
};

interface Env {
  CODEXBAR_KV: { get(key: typeof KEY, type: "text"): Promise<string | null> };
  CONNECTOR_TOKEN?: string;
}

function authenticated(request: Request, secret: string | undefined): boolean {
  const candidate = /^Bearer ([a-f0-9]{64})$/i.exec(request.headers.get("Authorization") ?? "")?.[1];
  if (secret?.length !== 64 || !TOKEN.test(secret) || !candidate) return false;
  const encoder = new TextEncoder();
  return timingSafeEqual(encoder.encode(candidate), encoder.encode(secret));
}

function toolError(message: string): CallToolResult {
  return { isError: true, content: [{ type: "text", text: message }] };
}

type ValidatedSnapshot = {
  generated_at: string;
  providers: Record<string, { observed_at: string | null; windows: { id: string }[] }>;
};

function utcOrder(timestamp: string): string {
  const [seconds, fraction = ""] = timestamp.slice(0, -1).split(".");
  return seconds + fraction.padEnd(6, "0");
}

function hasConsistentObservations(snapshot: object): boolean {
  // The shared schema checks the fields. Match the collector's two cross-field checks.
  const { generated_at, providers } = snapshot as ValidatedSnapshot;
  return Object.values(providers).every(({ observed_at, windows }) =>
    (!observed_at || utcOrder(observed_at) <= utcOrder(generated_at)) &&
    new Set(windows.map(({ id }) => id)).size === windows.length);
}

async function getUsage(env: Env): Promise<CallToolResult> {
  let raw: string | null;
  try {
    raw = await env.CODEXBAR_KV.get(KEY, "text");
  } catch {
    return toolError("The CodexBar usage snapshot could not be read.");
  }
  if (raw === null) return toolError("No CodexBar usage snapshot has been published yet.");

  let snapshot: unknown;
  try {
    snapshot = JSON.parse(raw);
  } catch {
    return toolError("The CodexBar usage snapshot contains malformed JSON.");
  }
  if (
    typeof snapshot !== "object" || snapshot === null ||
    !validateSnapshot(snapshot) || !hasConsistentObservations(snapshot)
  ) {
    return toolError("The CodexBar usage snapshot does not satisfy the v1 contract.");
  }
  return {
    structuredContent: snapshot as Record<string, unknown>,
    content: [{ type: "text", text: raw }],
  };
}

function serverFor(env: Env): Server {
  const server = new Server({ name: "codexbar-usage", version: "1.0.0" }, { capabilities: { tools: {} } });
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: [tool] }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    if (params.name !== tool.name) return toolError("Unknown tool.");
    if (Object.keys(params.arguments ?? {}).length) return toolError("get_usage accepts no arguments.");
    return getUsage(env);
  });
  return server;
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const headers = new Headers({ "Cache-Control": "no-store" });
    if (url.pathname !== "/mcp") return new Response("Not found", { status: 404, headers });
    if (!authenticated(request, env.CONNECTOR_TOKEN)) {
      headers.set("WWW-Authenticate", 'Bearer realm="codexbar-usage"');
      return new Response("Unauthorized", { status: 401, headers });
    }
    const origin = request.headers.get("Origin");
    if (origin !== null && origin !== url.origin) return new Response("Forbidden", { status: 403, headers });
    if (request.method !== "POST") {
      headers.set("Allow", "POST");
      return new Response("Method not allowed", { status: 405, headers });
    }

    const transport = new WebStandardStreamableHTTPServerTransport({ enableJsonResponse: true });
    const server = serverFor(env);
    await server.connect(transport);
    try {
      const response = await transport.handleRequest(request);
      const responseHeaders = new Headers(response.headers);
      responseHeaders.set("Cache-Control", "no-store");
      return new Response(response.body, { status: response.status, headers: responseHeaders });
    } finally {
      await server.close();
    }
  },
};

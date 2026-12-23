import { bindings, type CloudflareConfig } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

const id = process.env.CODEXBAR_KV_NAMESPACE_ID;
if (id !== undefined && !/^[a-f0-9]{32}$/.test(id)) {
  throw new Error("CODEXBAR_KV_NAMESPACE_ID must be a Workers KV namespace ID");
}

export default {
  worker: {
    name: "codexbar-usage-mcp",
    entrypoint,
    compatibilityDate: "2026-12-22",
    compatibilityFlags: ["nodejs_compat"],
    workersDev: true,
    previewUrls: false,
    observability: { enabled: false },
    env: {
      CODEXBAR_KV: bindings.kv<"usage:v1:latest">(id ? { id } : {}),
      CONNECTOR_TOKEN: bindings.secret(),
    },
  },
} satisfies CloudflareConfig;

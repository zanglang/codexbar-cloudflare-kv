# Design and discovery

```text
CodexBar adaptive refresh → same-user quota sources → launchd collector
                                                       ↓
                                       validate → private state → KV REST PUT
```

On the Mac, CodexBar 0.87.0 resides in `/Applications/CodexBar.app`, with `/opt/homebrew/bin/codexbar` linked to its bundled CLI. `usage` exposes JSON, text, and TOON, with provider and account selectors. The normal CLI fetches its provider; its opt-in SSH fallback reads an app cache only after a qualifying locked-Keychain failure. The running app was configured for adaptive agent-aware refresh. The versioned source describes 2, 5, 15 and 30 minute tiers. No live provider CLI refresh was needed for this implementation.

The existing Pushgateway bridge receives only two positional quota windows on a GUI success hook and independently queries Antigravity details. It exports metrics and writes no general local usage JSON. The new collector reads the app’s own source and uses zero Prometheus or Grafana services. The macOS app-group widget file was the evidence for all observed mappings. The supported outbound private CLI cache includes named windows for default/system provider accounts. The collector can also consume an independently configured, quota-only Copilot success hook to handle the token-account exclusion. The widget app-group path is useful for discovery and optionally for explicitly approved readers. [CodexBar 0.87.0 source](https://github.com/steipete/CodexBar/tree/v0.87.0)

## Observed quota mapping

| Provider | Verified windows in local CodexBar data | Additional supported figures |
| --- | --- | --- |
| `codex` | `session` (300 min), `weekly` (10,080 min) | Code review percentage when exposed |
| `claude` | `session` (300 min), `weekly` (10,080 min) | Opus pool and recognized model-scoped weekly IDs when exposed |
| `antigravity` | Named Gemini 5-hour and weekly pools with fractional precision | Recognized separate Gemini variants and Claude/GPT groups when exposed |
| `copilot` | `premium_requests`, reset reported without duration on this Mac | One app-selected account |
| `museai` | `subscription` (10,080 min) | Distinct from `muse` |
| `typesafe` | Unavailable for this contract | Installed provider reports billing/balance figures |
| `vercel` | CodexBar 0.88.3 private CLI cache: `token-pass-5h` and `token-pass-monthly` | Only the primary window explicitly labeled `Token Pass 5-hour` with 300 minutes and the exact monthly extra-window ID are mapped |

Widget `usedPercent` is already percentage points. Raw windows take precedence over derived `100 - percentLeft`. Copilot’s hook reports a fraction and is multiplied by 100. The Antigravity named rows take precedence over synthetic or ambiguous positional placeholders. Unrecognized row IDs and provider formats require a reviewed mapping. The adapters omit cost/balance data, raw plan names, titles, reset descriptions, and identity fields. Named buckets not exposed by the selected CodexBar surface cannot be reconstructed. The fixtures preserve the verified CodexBar 0.87.0 field structure and use synthetic readings, observation times, and reset times. Test-only mutations exercise shapes absent from that capture. The Vercel CLI-cache fixture separately represents the verified 0.88.3 layout, with synthetic measurements, times and metadata. The collector preserves monthly reset time without assuming a fixed month length; ordinary gateway credits and unrelated extra windows are ignored.

## V1 client contract

- A document has `schema_version`, UTC `generated_at` and a `providers` object keyed by stable provider ID. There is one selected account per provider. A new selection replaces a provider entry as a whole.
- Each provider has `status`, UTC `observed_at` or null, and a list of windows. `ok` means there was a sufficiently recent measurement. `stale` means the last measurement is aged or its source temporarily failed. `unavailable` has no observation and an empty array. A client should also age `observed_at` locally because a fully failed or stopped collector intentionally leaves the previously published snapshot intact.
- Each window has an ID stable within the provider, an optional model family represented by a nullable `model`, nullable `duration_minutes`, nullable `used_percent` in the range 0–100 inclusive, and nullable UTC `resets_at`. Render nulls as unknown. Use `100 - used_percent` for remaining percentage if desired. Unknown valid provider and window IDs may be shown generically. Display the supplied data without inferring cadence from IDs or treating expiry as a reset observation.
- Treat `generated_at` as the snapshot assembly time. A retained window belongs to its original `observed_at`. Revalidate a versioned client against the schema and use an authenticated read endpoint when one exists.

The collector atomically records last-known-good provider observations and the last confirmed write in private state. Missing providers can retain their original timestamp and that provider’s complete quota set. Explicit account pins, source paths and available ownership markers scope retention. Some active-account surfaces omit ownership metadata, so an operator changing app accounts should use fresh local state. The current widget setup exposes no explicit account pins.

The collector publishes only if at least one provider has a fresh observation. Changes in window data, provider membership or status are meaningful. A timestamp-only refresh can publish once the preceding positive observation would age out, so a reader can distinguish unchanged quota from an offline collector. Retries use the same validated bytes, are bounded to three attempts, and persist server cooldowns. Private files contain quota fields only, except for nonreversible hashes used internally to scope observations and publications.

## Verification

The test suite covers normalization, freshness and retention, credential-file ownership and permissions, REST process boundaries, retry behavior, and overlap prevention. MCP protocol tests cover bearer authentication, read-only tool discovery, and validation of stored snapshots.

The deployed pipeline was verified across three five-minute calendar-triggered LaunchAgent runs. Independent KV readback matched each published snapshot, and authenticated MCP returned the latest matching v1 data. Those runs covered Codex, Claude, Antigravity, and Copilot. The app-group widget path may be denied to a background job by macOS App Data controls. The verified background setup reads the private CLI cache and a separate Copilot hook.

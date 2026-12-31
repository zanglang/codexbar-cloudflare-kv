# CodexBar to Workers KV

Save your Mac’s CodexBar quota readings in Cloudflare Workers KV so you can check them from another device. A macOS user LaunchAgent reads CodexBar’s local cache every five minutes and publishes changes to `usage:v1:latest` in the `codexbar-usage` namespace. It uses readings CodexBar has already collected.

To check quotas from Claude, [set up the optional MCP connector](#claude-connector-via-mcp). For the data format, see the [schema](usage-v1.schema.json), [synthetic example](fixtures/usage-v1.example.json), and [design notes](DESIGN.md).

## 1. Set up the Mac collector

Use Python 3.11 or later. The commands below assume Homebrew. This setup was verified with CodexBar 0.87.0 and Python 3.15.2.

Set `shareUsageWithCLI: true` at the top level of `~/.config/codexbar/config.json`, then wait for CodexBar’s next normal refresh. The app writes a private cache for your macOS user. The same setting lets CodexBar’s CLI fall back to cached data on SSH when certain Keychain reads fail.

```sh
/opt/homebrew/bin/python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp config.example.json config.local.json
.venv/bin/python collector.py --config config.local.json validate-config
.venv/bin/python collector.py --config config.local.json dry-run
.venv/bin/python -m unittest discover -s tests -v
```

The CLI cache requires a `providers` map. Set each provider’s value to `null` to follow the account selected in CodexBar.

### Include Copilot

CodexBar’s private CLI cache omits token-account quotas. Add a separate enabled hook for event `usage_updated` and provider `copilot`. Set its executable to the absolute path to `.venv/bin/python`. Add these arguments in order:

1. The absolute path to `collector.py`
2. `--config`
3. The absolute path to `config.local.json`
4. `capture-copilot`

Keep your existing monitoring hooks. The new hook saves measured quotas and the successful refresh time for the single Copilot account selected in the app. Check with `dry-run` after CodexBar refreshes. If you switch Copilot accounts, use a fresh hook cache and state directory so the collector drops the old account’s readings.

### Include Vercel Token Pass

In CodexBar 0.88.3 or later, enable Vercel AI Gateway and configure its AI Gateway API key locally (a dedicated Token Pass-only key avoids falling back to regular gateway credits). Wait for a normal refresh. Existing collector installations must add `"vercel": null` to the `providers` map in their private `config.local.json`; retain all other settings.

Run `validate-config` and `dry-run` before publishing. Check that `vercel` reports `token-pass-5h` (300 minutes) and `token-pass-monthly` with the actual used percentage and reset time supplied by CodexBar. Monthly duration is unknown unless supplied by the source. No API key, dollar balances, billing details, or account identity leave CodexBar through this exporter. Ordinary gateway-credit windows are not mapped to Token Pass.

### Read the widget snapshot interactively

Set `source_format` to `widget` and `source` to `~/Library/Group Containers/Y5PE65HELJ.com.steipete.codexbar/widget-snapshot.json`. Remove `copilot_hook`. In widget mode, `providers: null` discovers enabled providers. You can also use a provider map to pin an account the widget has published. Keep those pins in your local config.

macOS may allow an interactive read of the app-group file while denying it to a background job. Use the private CLI cache for the LaunchAgent. Run validation again after changing CodexBar versions, accounts, or the cache layout.

## 2. Connect the publisher to Cloudflare

The setup was verified with `cf` 1.3.0. Check your account and namespace first. Run the last command only if the namespace is absent, using a CLI login with write access. You can keep that admin login in a separate profile. [Cloudflare CLI docs](https://developers.cloudflare.com/cf/agents/)

```sh
cf auth whoami
cf auth scopes --all
cf kv namespaces list --per-page 100
cf kv namespaces create --title codexbar-usage
```

Set the account and namespace IDs in `config.local.json`. Give the publisher a dedicated **Workers KV Storage Edit** token for the selected account. Cloudflare documents this permission at account scope, so it covers other KV namespaces there too. Get approval for that access before creating the token. Account-owned tokens support Workers KV. [Token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/) · [Account-owned tokens](https://developers.cloudflare.com/fundamentals/api/get-started/account-owned-tokens/)

### Store the publisher token

**Login Keychain.** Run this from an interactive terminal and enter the token at the prompt. If macOS asks, authorize the accessor for unattended reads. The item must be readable in the logged-in session when the job runs.

```sh
/usr/bin/security add-generic-password -U -s codexbar-cloudflare-kv -a publisher -w
```

**Private file.** If Keychain keeps prompting, use this option with explicit approval. In the `cloudflare` section, replace `keychain_service` and `keychain_account` with `"credential_file": "~/.config/codexbar-cloudflare-kv/publisher.env"`. Use an unsynced directory with mode `0700` and a regular file with mode `0600`, both owned by the publishing user. The file takes one `CLOUDFLARE_API_TOKEN=...` line. Keep it outside the checkout. Git also ignores `publisher.env` inside a checkout.

The collector passes the authorization header to curl over stdin in either mode. Claude uses a separate connector token.

### Verify the first upload

1. In the dedicated namespace, write the synthetic example to a disposable key with `cf kv keys put "$test_key" --namespace-id "$namespace_id" --file fixtures/usage-v1.example.json --expiration-ttl 900`.
2. Read it back with `cf kv keys get "$test_key" --namespace-id "$namespace_id" > "$readback"` and compare with `cmp fixtures/usage-v1.example.json "$readback"`. Allow at least 60 seconds for KV propagation if the first read misses.
3. Test the collector with a second unique `usage:v1:test:...` key and a separate state directory. The collector sets a 900-second TTL for test keys. Compare its `last-published.json` with a fresh `cf` readback.
4. Switch to the production key and state directory. Run `.venv/bin/python collector.py --config config.local.json publish` and verify the stored bytes before loading the schedule. [KV API](https://developers.cloudflare.com/api/resources/kv/subresources/namespaces/subresources/values/methods/update/) · [KV consistency](https://developers.cloudflare.com/kv/concepts/how-kv-works/)

## 3. Schedule uploads

Run these commands as the macOS user who runs CodexBar.

```sh
agent="$HOME/Library/LaunchAgents/com.codexbar-usage.kv.plist"
.venv/bin/python collector.py --config config.local.json render-launch-agent "$agent"
/usr/bin/plutil -lint "$agent"
/bin/launchctl bootstrap "gui/$(id -u)" "$agent"
/bin/launchctl print "gui/$(id -u)/com.codexbar-usage.kv"
.venv/bin/python collector.py --config config.local.json status
```

The default `interval_seconds` is 300. To change it, choose a whole-minute interval that divides evenly into an hour, then render and reload the job. Launchd groups missed triggers into one run on wake, and the collector locks its state to prevent overlapping publishes.

Confirm three calendar-triggered runs with `status` and `collector.log` in the private state directory. The log rotates at 128 KiB and keeps two backups. To test the schedule without uploading, render with `--probe` and use a separate config and state directory.

A five-minute schedule allows 288 runs per normal day. At three attempts per run, budget up to 864 write requests plus login runs, tests, manual publishes, and other account usage. Deduplication usually saves writes. The free tier currently allows 1,000 KV writes per day across the account, and the same-key limit is one write per second. [KV limits](https://developers.cloudflare.com/kv/platform/limits/) · [KV pricing](https://developers.cloudflare.com/kv/platform/pricing/)

## Troubleshooting and maintenance

| If you see | Check |
| --- | --- |
| `source_access_denied` or `source_missing_or_invalid` | Check that CodexBar wrote to the configured path. Use the private CLI cache for background runs and try `dry-run`. |
| `no_fresh_providers` | Look at observation times in `latest-local.json`. The collector exits with code 2 and preserves the last KV snapshot. The freshness window allows for up to 30 minutes between adaptive CodexBar refreshes, plus scheduling lag. |
| `keychain_unavailable` | Check access to the item and the login Keychain’s lock policy. |
| `credential_file_unavailable`, `credential_file_unsafe`, or `credential_file_invalid` | Check the file path, ownership, permissions, and single-line format. |
| `cloudflare_auth_failed` | Cloudflare returned HTTP 401 or 403. Check the token permission, account, and namespace. |

`status` reads local state. The collector persists long `Retry-After` delays across runs and keeps raw API responses out of its logs.

**Rotate the publisher token.** Test a replacement with the same permission on an isolated key and separate config. Update the Keychain item through a masked prompt or replace the file atomically with the same ownership and modes. Verify production readback before revoking the old token.

**Stop publishing.** Run `/bin/launchctl bootout "gui/$(id -u)/com.codexbar-usage.kv"`. If you enabled the Copilot hook or CLI cache for this project, disable them in CodexBar. Keep the last KV snapshot until the namespace owner decides when to retire it. Use fresh state when you change publishers or account selections.

## Claude connector via MCP

The [Worker](worker/src/index.ts) serves `/mcp` over Streamable HTTP. Its single read-only tool, `get_usage`, reads `usage:v1:latest` and returns the same snapshot as structured content and JSON text. Missing, malformed, and invalid snapshots return a tool error. Each successful tool call reads one KV key. [Cloudflare remote MCP guide](https://developers.cloudflare.com/agents/model-context-protocol/guides/remote-mcp-server/)

### Build and test

Use Node.js 24 or later and the Cloudflare CLI. The tests cover the MCP handshake, tool discovery, bearer authentication, invalid snapshots, and attempts to read another key. The build generates a validator from the shared v1 schema.

```sh
cd worker
npm ci
npm test
npm run build
cf deploy --prebuilt --dry-run --no-provision
```

### Deploy

Confirm the account and namespace using a read-authorized profile with `cf auth whoami` and `cf kv namespaces list --per-page 100`. The account needs an active `workers.dev` subdomain.

For the first deployment, put a short-lived account-owned token with **Workers product Admin** in Doppler as `CODEXBAR_WORKER_DEPLOY_TOKEN`. Later code and secret updates can use **Editor** on this Worker. The legacy **Workers Scripts Edit** permission maps to product-level Editor. [Workers roles](https://developers.cloudflare.com/workers/authorization/workers/) · [Account API tokens](https://developers.cloudflare.com/fundamentals/api/get-started/account-owned-tokens/)

Generate a connector token from 32 random bytes encoded as 64 lowercase hex characters. Store it in your password manager or Keychain. Use the same token at the deploy prompt and when adding Claude.

Run this from the repository root with the verified IDs. Remove `--dry-run` when you’re ready to upload.

```sh
python3 worker/scripts/deploy.py \
  --account-id "$CLOUDFLARE_ACCOUNT_ID" \
  --namespace-id "$CODEXBAR_KV_NAMESPACE_ID" \
  --dry-run
```

The dry run fetches no secrets. A live run passes the account ID directly, reads the deployment token from Doppler, and sends the connector secret to `cf` over stdin. `--no-provision` prevents implicit namespace creation. Preview URLs are disabled. [Cloudflare deploy options](https://developers.cloudflare.com/cf/projects/#deploy)

### Verify the endpoint and connect Claude

Publish a valid snapshot from the Mac first. From `worker/`, set `MCP_URL` to your deployed HTTPS endpoint ending in `/mcp`. The verifier prints the result and compares the snapshot to `MCP_KV_READBACK` when supplied.

```sh
export MCP_URL='https://codexbar-usage-mcp.YOUR_SUBDOMAIN.workers.dev/mcp'
python3 - <<'PY'
import getpass
import os
import subprocess
import warnings

warnings.simplefilter("error", getpass.GetPassWarning)
token = getpass.getpass("MCP connector token: ")
raise SystemExit(subprocess.run(
    ["node", "scripts/verify-live.mjs", os.environ["MCP_URL"]], input=token, text=True,
).returncode)
PY
```

For an independent comparison, read KV to a private temporary file and set `MCP_KV_READBACK` before running the verifier above. If another upload changes the snapshot during the check, take a fresh readback and retry.

```sh
export MCP_KV_READBACK="$(mktemp)"
cf kv keys get 'usage:v1:latest' --profile "$CLOUDFLARE_READ_PROFILE" \
  --namespace-id "$CODEXBAR_KV_NAMESPACE_ID" > "$MCP_KV_READBACK"
# Run the verifier above, then remove the private readback.
```

In Claude, go to **Customize → Connectors → + Add → Add custom connector**. Enter the HTTPS URL, choose **API key** for sign-in and **Authorization: Bearer** under **Send as**, then paste the connector token. Enable the connector in a chat and ask Claude to call `get_usage` before using it in a home-screen widget. The `readOnlyHint: true` annotation makes the tool eligible for background refresh. [Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Claude widget behavior](https://upstash.com/blog/claude-home-screen-widgets-upstash-mcp)

To rotate the connector token, redeploy with a new token and update Claude. Claude may require removing and re-adding the connector. Expect a short interruption between those steps. Verify the new token works and the old one receives HTTP 401.

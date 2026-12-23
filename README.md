# CodexBar to Workers KV

A macOS user LaunchAgent validates one consolidated subscription quota snapshot and publishes it to a dedicated Workers KV namespace. The collector reads local CodexBar observations. It does not call CodexBar’s live usage command or connect to AI providers. The production destination is `codexbar-usage`, key `usage:v1:latest`.

## Run locally

Use Python 3.11 or later. The original Mac was verified with Homebrew Python 3.15.2 and CodexBar 0.87.0.

```sh
/opt/homebrew/bin/python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp config.example.json config.local.json
.venv/bin/python collector.py --config config.local.json validate-config
.venv/bin/python collector.py --config config.local.json dry-run
.venv/bin/python -m unittest discover -s tests -v
```

The example config uses CodexBar’s optional private CLI cache and a Copilot-only hook. For an interactive check of CodexBar’s existing local widget data, set `source_format` to `widget`, set `source` to `~/Library/Group Containers/Y5PE65HELJ.com.steipete.codexbar/widget-snapshot.json`, and remove `copilot_hook`. This app-group path is subject to macOS App Data authorization. On this Mac an interactive run could read it and an unattended user LaunchAgent was denied.

For the unattended cache route, `shareUsageWithCLI: true` is a top-level option in CodexBar’s resolved `~/.config/codexbar/config.json`. It tells the app to write a same-user private quota file during its ordinary refreshes, and also enables CodexBar’s own narrowly scoped locked-Keychain CLI fallback. The cache excludes token-account quotas. To collect Copilot on this Mac, add a separate enabled CodexBar hook for event `usage_updated`, provider `copilot`. Set its executable to this project’s absolute `.venv/bin/python` path and its arguments to the absolute `collector.py` path, `--config`, the absolute local config path, and `capture-copilot`. The Copilot event timestamp reflects the app’s successful refresh publication. The capture keeps only measured quota fields and only supports the app-selected single Copilot account. After an account change, use a different private hook and state directory to discard its predecessor’s observations. Existing monitoring hooks can remain in place. Wait for the normal refresh and use `dry-run` to check the result.

Provider selection is an explicit map from provider ID to `null` for the app-selected account or a source-issued account pin for widget mode. Pins stay local and require that the app has actually published an account entry. `providers: null` auto-discovers enabled widget providers. The CLI cache requires explicit selection. Revalidate after changing CodexBar version, account settings, or the cache layout.

## Cloudflare setup

The installed Cloudflare CLI was `cf` 1.3.0. Verify the intended account and troubleshoot OAuth using:

```sh
cf auth whoami
cf auth scopes --all
cf kv namespaces list --per-page 100
cf kv namespaces create --title codexbar-usage
```

Create only when the namespace is absent. Namespace creation requires a write-authorized CLI login. Keep that administrative login separate from the production credential. An isolated CLI profile can be used without replacing the default profile. Check its approved scopes and account before use. [Cloudflare CLI documentation](https://developers.cloudflare.com/cf/agents/)

For production, the documented minimum is the selected account’s **Workers KV Storage Edit** permission. An account-owned token is supported for Workers KV. That permission covers the account’s other KV namespaces. Cloudflare’s documented token policy does not offer individual KV namespace scoping. Get approval for this account-wide KV permission before creating a token. [Token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/) · [Account-owned tokens](https://developers.cloudflare.com/fundamentals/api/get-started/account-owned-tokens/)

Set the two Cloudflare IDs in the private local config. Store the token as a generic password in the publishing user’s login Keychain. Use a password prompt, keeping the token out of shell history and command arguments. For the example service and account:

```sh
/usr/bin/security add-generic-password -U -s codexbar-cloudflare-kv -a publisher -w
```

Authorize unattended access for the Keychain item’s accessor if macOS prompts during initial setup. Check access through the collector, which suppresses credential output. The collector uses a bounded Keychain lookup and passes the header to curl over stdin. The Keychain must remain available in the logged-in user session under the Mac’s configured lock policy.

For unattended setups where Keychain access requires a prompt, the local configuration can use an explicitly approved private credential file. Replace `keychain_service` and `keychain_account` in the `cloudflare` section with `"credential_file": "~/.config/codexbar-cloudflare-kv/publisher.env"`. Use an unsynced directory owned by the publishing user with mode `0700` and a single regular file owned by the same user with mode `0600`. The file accepts one `CLOUDFLARE_API_TOKEN=...` line. Keep it outside the project and version control. Git also ignores `publisher.env` if placed inside a checkout. The collector reads the line directly and passes the header to curl over stdin.

### Live verification sequence

1. Administer only the dedicated namespace. Use the fixture and a unique short-lived test key to verify the CLI write and independent readback. The signature confirmed on the installed CLI is `cf kv keys put "$test_key" --namespace-id "$namespace_id" --file fixtures/usage-v1.example.json --expiration-ttl 900`.
2. Verify bytes with `cf kv keys get "$test_key" --namespace-id "$namespace_id" > "$readback"` and `cmp fixtures/usage-v1.example.json "$readback"`. Retry readback with a delay for at least 60 seconds if needed. The REST collector test should use a second unique `usage:v1:test:...` key and separate state directory. Compare its `last-published.json` with an independent `cf` read. The collector sets a 900-second TTL on test keys.
3. Switch to the production key and state directory. Run `.venv/bin/python collector.py --config config.local.json publish` and compare the private `last-published.json` with an independent readback. Then bootstrap the production LaunchAgent.

The [MCP connector](#claude-connector-via-mcp) uses its own read-only bearer credential. Keep Cloudflare management credentials on the collector and administration hosts. [KV API](https://developers.cloudflare.com/api/resources/kv/subresources/namespaces/subresources/values/methods/update/) · [KV consistency](https://developers.cloudflare.com/kv/concepts/how-kv-works/)

## Scheduling and status

```sh
agent="$HOME/Library/LaunchAgents/com.codexbar-usage.kv.plist"
.venv/bin/python collector.py --config config.local.json render-launch-agent "$agent"
/usr/bin/plutil -lint "$agent"
/bin/launchctl bootstrap "gui/$(id -u)" "$agent"
/bin/launchctl print "gui/$(id -u)/com.codexbar-usage.kv"
.venv/bin/python collector.py --config config.local.json status
```

The job uses resolved absolute paths and runs as the logged-in CodexBar user. The default is 300 seconds. Set `interval_seconds` to a whole-minute divisor of an hour, then render and reload. The job uses launchd calendar events, which coalesce missed triggers into one on wake. The collector takes a nonblocking lock for all mutation and network work. Inspect `collector.log` in the private state directory. It rotates at 128 KiB and retains two backups. Confirm three calendar-triggered exits and check `status` for the results. A rendered `--probe` LaunchAgent with a separate config/state directory can validate scheduling without writing to KV.

At five minutes there are 288 scheduled opportunities per normal day. Three attempts per opportunity conservatively budget 864 write requests, plus the initial login run, testing, manual runs, and any other account usage. The documented free allowance is 1,000 KV writes per day across the account, and the same-key write rate limit is one per second. Deduplication normally reduces writes and production makes no reads. Check your account plan and other KV consumption when budgeting writes. [KV limits](https://developers.cloudflare.com/kv/platform/limits/) · [KV pricing](https://developers.cloudflare.com/kv/platform/pricing/)

## Troubleshooting, rotation and rollback

- `source_access_denied` identifies a blocked file read. Use the app-supported private CLI cache route for background execution. `source_missing_or_invalid` means the configured file could not be read or decoded. Verify that CodexBar has published to that path and use `dry-run`.
- `no_fresh_providers` preserves KV and returns exit 2. Check the per-provider observation times in `latest-local.json`. The default freshness threshold allows for CodexBar’s adaptive interval of up to 30 minutes and collector scheduling lag. `status` reads local state and avoids remote requests.
- `keychain_unavailable` calls for checking the item/access and login Keychain lock policy. `cloudflare_auth_failed` indicates HTTP 401 or 403. Check token permission, account, and namespace. A long `Retry-After` is persisted and honored on later runs. Raw response bodies and stderr are kept out of operational logs.
- `credential_file_unavailable`, `credential_file_unsafe`, and `credential_file_invalid` identify file access, permission, and format problems. Check the configured path, ownership, and modes before retrying.
- To rotate, create a replacement with the same approved permission and test it on an isolated key with a separate local config. Update the configured Keychain item through a masked prompt or replace the credential file atomically with the same ownership and modes. Verify production readback before revoking the prior token.
- To roll back, run `/bin/launchctl bootout "gui/$(id -u)/com.codexbar-usage.kv"`. Disable the added Copilot hook and optional CLI sharing if enabled for this project. Retain the last KV snapshot for readback until the namespace owner decides its retention. Use a fresh state directory when changing publisher or account selection. The namespace, key, and token can be retired separately after approval.

See [architecture and client contract](DESIGN.md), [schema](usage-v1.schema.json), and [sanitized v1 example](fixtures/usage-v1.example.json).

## Claude connector via MCP

The optional [Worker](worker/src/index.ts) exposes a stateless Streamable HTTP endpoint at `/mcp` with one read-only tool, `get_usage`. It reads `usage:v1:latest` through the existing namespace binding and returns the v1 snapshot as structured content and JSON text. An absent, malformed or schema-invalid snapshot produces an explicit MCP tool error. The Worker makes one KV read per successful tool attempt and has no connection to the Mac or the AI providers.

### Build and check

Use Node.js 24 or later and the installed Cloudflare CLI.

```sh
cd worker
npm ci
npm test
npm run build
cf deploy --prebuilt --dry-run --no-provision
```

The tests use the official MCP client to initialize, list tools and invoke the tool. They also exercise the authorization boundary, invalid snapshots and attempts to request another key. The build generates validation code from the existing [v1 schema](usage-v1.schema.json). [Cloudflare remote MCP guide](https://developers.cloudflare.com/agents/model-context-protocol/guides/remote-mcp-server/)

### Provision and deploy

1. Use a read-authorized CLI profile to confirm the target account and existing namespace with `cf auth whoami` and `cf kv namespaces list --per-page 100`. Deployment uses the verified namespace ID and an active `workers.dev` subdomain.
2. For creation, the documented minimum is **Workers product Admin** within the target account. Use a separate short-lived account-owned token in Doppler as `CODEXBAR_WORKER_DEPLOY_TOKEN`. Cloudflare maps the legacy **Workers Scripts Edit** permission to product-level Editor. For later updates, **Editor** scoped to this specific Worker covers code and secrets. The script passes the account ID explicitly to avoid membership enumeration. [Workers roles](https://developers.cloudflare.com/workers/authorization/workers/) · [Account API tokens](https://developers.cloudflare.com/fundamentals/api/get-started/account-owned-tokens/)
3. Store the dedicated MCP connector token in your password manager or Keychain. Generate it from 32 cryptographically random bytes encoded as 64 lowercase hex characters. This is the credential pasted into Claude. Use the existing connector token for redeploys unless rotating it.
4. From the repository root, build and deploy with the verified account and namespace IDs. Remove `--dry-run` when ready to upload and enter the connector token at the masked prompt.

   ```sh
   python3 worker/scripts/deploy.py \
     --account-id "$CLOUDFLARE_ACCOUNT_ID" \
     --namespace-id "$CODEXBAR_KV_NAMESPACE_ID" \
     --dry-run
   ```

   Dry runs fetch no secrets. Live runs pass the dedicated API token in the deployment process environment and stream the connector secret to `cf` over stdin. `--no-provision` prevents implicit namespace creation. Preview URLs are disabled. [Cloudflare deploy options](https://developers.cloudflare.com/cf/projects/#deploy)

### Verify and connect Claude

From `worker/`, verify the deployed HTTPS URL via the official MCP SDK before adding it to Claude. Set `MCP_URL` to the deployed Worker URL with `/mcp` appended. The verifier prints only its verification result. It expects the Mac collector to have already published a valid snapshot.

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

For independent readback, use the existing read-authorized CLI profile and write the snapshot to a private temporary file. Set `MCP_KV_READBACK` to its path before running the verifier above to compare it with the structured MCP result. KV propagation or a concurrent collector refresh can require a fresh readback and retry.

```sh
export MCP_KV_READBACK="$(mktemp)"
cf kv keys get 'usage:v1:latest' --profile "$CLOUDFLARE_READ_PROFILE" \
  --namespace-id "$CODEXBAR_KV_NAMESPACE_ID" > "$MCP_KV_READBACK"
# Run the verifier above, then remove the private readback.
```

In Claude, open **Customize → Connectors → + Add → Add custom connector**. Enter the HTTPS MCP URL, choose **API key** for sign-in and **Authorization: Bearer** under **Send as**, then paste the raw token from the password manager. Enable the connector in a chat and ask Claude to call `get_usage` before using it in a home-screen widget. The tool advertises `readOnlyHint: true` for background refresh eligibility. [Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Claude widget behavior](https://upstash.com/blog/claude-home-screen-widgets-upstash-mcp)

To rotate, generate a new independent token, repeat the authenticated deployment with the existing verified namespace binding, then replace the key in Claude. Claude may require removing and re-adding the connector to change its key. Verify the new credential and confirm the previous credential receives HTTP 401. Expect interruption between the Worker rotation and the connector update.

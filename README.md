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

### Live verification sequence

1. Administer only the dedicated namespace. Use the fixture and a unique short-lived test key to verify the CLI write and independent readback. The signature confirmed on the installed CLI is `cf kv keys put "$test_key" --namespace-id "$namespace_id" --file fixtures/usage-v1.example.json --expiration-ttl 900`.
2. Verify bytes with `cf kv keys get "$test_key" --namespace-id "$namespace_id" > "$readback"` and `cmp fixtures/usage-v1.example.json "$readback"`. Retry readback with a delay for at least 60 seconds if needed. The REST collector test should use a second unique `usage:v1:test:...` key and separate state directory. Compare its `last-published.json` with an independent `cf` read. The collector sets a 900-second TTL on test keys.
3. Switch to the production key and state directory. Run `.venv/bin/python collector.py --config config.local.json publish` and compare the private `last-published.json` with an independent readback. Then bootstrap the production LaunchAgent.

The read path for future clients is a separate project. Keep Cloudflare management credentials on the collector and administration hosts. [KV API](https://developers.cloudflare.com/api/resources/kv/subresources/namespaces/subresources/values/methods/update/) · [KV consistency](https://developers.cloudflare.com/kv/concepts/how-kv-works/)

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
- To rotate, create a replacement with the same approved permission, test it on an isolated key with a separate Keychain item/config, switch the production item using the masked prompt, then revoke the prior token. Confirm production readback independently.
- To roll back, run `/bin/launchctl bootout "gui/$(id -u)/com.codexbar-usage.kv"`. Disable the added Copilot hook and optional CLI sharing if enabled for this project. Retain the last KV snapshot for readback until the namespace owner decides its retention. Use a fresh state directory when changing publisher or account selection. The namespace, key, and token can be retired separately after approval.

See [architecture and client contract](DESIGN.md), [schema](usage-v1.schema.json), and [sanitized v1 example](fixtures/usage-v1.example.json).

"""Publish the macOS CodexBar widget's measured subscription quotas to Workers KV."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent
LABEL = "com.codexbar-usage.kv"
UTC = timezone.utc
ID = re.compile(r"[a-z][a-z0-9_-]{0,95}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)")
LIMIT = 2 * 1024 * 1024
UNAVAILABLE = {"status": "unavailable", "observed_at": None, "windows": []}
VALIDATOR = Draft202012Validator(
    json.loads((ROOT / "usage-v1.schema.json").read_text()),
    format_checker=Draft202012Validator.FORMAT_CHECKER,
)
STANDARD = {
    "codex": {"primary": "session", "secondary": "weekly"},
    "claude": {"primary": "session", "secondary": "weekly", "tertiary": "opus_weekly"},
    "copilot": {"primary": "premium_requests"},
    "museai": {"primary": "subscription"},
    "antigravity": {},
    "vercel": {"primary": "token-pass-5h"},
}
MODEL_ROW = {
    "claude": re.compile(r"claude-weekly-scoped-(fable|opus|sonnet|haiku)"),
    "antigravity": re.compile(
        r"antigravity-(?:quota-summary|compact-fallback)-"
        r"(gemini(?:-(?:argon|flash|pro|[0-9]))*|claude(?:-gpt)?|gpt)(?:-(5h|weekly))?"
    ),
}


class CollectorError(Exception):
    """A message safe for stdout and logs."""

    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.retry_after = retry_after


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def decode(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result

    return json.loads(data, object_pairs_hook=unique)


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("not a user-owned regular file")
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("file too large")
    return decode(data)


def utc(value):
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise ValueError("invalid timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def timestamp(value):
    return value.isoformat().replace("+00:00", "Z")


def now():
    return datetime.now(UTC)


def validate(snapshot):
    if not VALIDATOR.is_valid(snapshot):
        raise CollectorError("snapshot_schema_invalid")
    generated = utc(snapshot["generated_at"])
    for provider in snapshot["providers"].values():
        ids = [window["id"] for window in provider["windows"]]
        if len(ids) != len(set(ids)):
            raise CollectorError("duplicate_window_id")
        if provider["observed_at"] and utc(provider["observed_at"]) > generated:
            raise CollectorError("future_observation")


def config_at(path):
    config = read_json(path)
    required = {"source", "state_dir", "interval_seconds", "stale_after_seconds", "providers"}
    optional = {"cloudflare", "source_format", "copilot_hook"}
    if not isinstance(config, dict) or not required <= config.keys() <= required | optional:
        raise CollectorError("invalid_config_fields")
    for name in {"source", "state_dir"} | (config.keys() & {"copilot_hook"}):
        value = config[name]
        if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
            raise CollectorError("config_paths_must_be_absolute")
        config[name] = Path(value).expanduser()
    interval, age = config["interval_seconds"], config["stale_after_seconds"]
    # Calendar scheduling uses whole minutes and an evenly spaced wall-clock grid.
    if type(interval) is not int or interval < 60 or interval > 3600 or interval % 60 or 3600 % interval:
        raise CollectorError("interval_must_divide_one_hour_in_whole_minutes")
    if type(age) is not int or age < interval or age > 86400:
        raise CollectorError("invalid_stale_after_seconds")
    providers = config["providers"]
    if providers is not None and (
        not isinstance(providers, dict) or not providers
        or any(not ID.fullmatch(k) for k in providers)
        or any(v is not None and (not isinstance(v, str) or not re.fullmatch(r"[!-~]{1,256}", v))
               for v in providers.values())
    ):
        raise CollectorError("invalid_provider_selection")
    config.setdefault("source_format", "widget")
    if config["source_format"] not in ("widget", "cli-cache"):
        raise CollectorError("invalid_source_format")
    if config["source_format"] == "cli-cache" and providers is None:
        raise CollectorError("cli_cache_requires_explicit_providers")
    if "copilot_hook" in config and config["source_format"] != "cli-cache":
        raise CollectorError("copilot_hook_requires_cli_cache")
    if "cloudflare" in config:
        target = config["cloudflare"]
        keys = {"account_id", "namespace_id", "key"}
        keychain = {"keychain_service", "keychain_account"}
        if (not isinstance(target, dict)
                or target.keys() not in (keys | keychain, keys | {"credential_file"})
                or any(not isinstance(v, str) for v in target.values())
                or any(not re.fullmatch(r"[0-9a-f]{32}", target[k]) for k in ("account_id", "namespace_id"))
                or not re.fullmatch(r"usage:v1:(?:latest|test:[a-z0-9-]{1,80})", target["key"])
                or any(not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", target[k])
                       for k in keychain & target.keys())):
            raise CollectorError("invalid_cloudflare_target")
        if "credential_file" in target:
            credential_file = Path(target["credential_file"]).expanduser()
            if not credential_file.is_absolute():
                raise CollectorError("config_paths_must_be_absolute")
            target["credential_file"] = credential_file
    return config


def percent(value):
    if type(value) in (int, float) and 0 <= value <= 100:
        return value
    return None


def quota(window_id, raw, model=None, remaining=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict) or raw.get("isSyntheticPlaceholder") is True:
        return None
    used = percent(raw.get("usedPercent"))
    if "usedPercent" in raw and raw["usedPercent"] is not None and used is None:
        raise ValueError("invalid usage measurement")
    if used is None and percent(remaining) is not None:
        used = 100 - remaining
    minutes = raw.get("windowMinutes")
    reset = raw.get("resetsAt")
    return {
        "id": window_id, "model": model, "used_percent": used,
        "duration_minutes": minutes if type(minutes) is int and minutes > 0 else None,
        "resets_at": timestamp(utc(reset)) if reset is not None else None,
    }


def windows_for(provider, entry):
    if provider not in STANDARD:
        return []
    windows = {}
    rows = entry.get("usageRows") or []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid quota rows")
    for source, window_id in STANDARD[provider].items():
        raw = entry.get(source)
        if raw is not None:
            # Vercel can also expose ordinary gateway credit as its primary
            # figure. Only the explicitly labeled five-hour quota belongs here.
            if provider == "vercel" and (
                not isinstance(raw, dict) or raw.get("title") != "Token Pass 5-hour"
                or raw.get("windowMinutes") != 300
            ):
                continue
            window = quota(window_id, raw, "opus" if window_id == "opus_weekly" else None)
            if window:
                windows[window_id] = window

    seen = set()
    for row in rows:
        row_id = row.get("id")
        if not isinstance(row_id, str):
            raise ValueError("invalid quota row ID")
        model_pattern = MODEL_ROW.get(provider)
        match = model_pattern.fullmatch(row_id) if model_pattern else None
        if match:
            window_id, model = row_id, match[1]
        elif provider == "codex" and row_id in {"session", "weekly", "codeReview", "code-review"}:
            window_id, model = ("code_review" if row_id in {"codeReview", "code-review"} else row_id), None
        elif provider == "vercel" and row_id == "token-pass-monthly":
            window_id, model = row_id, None
        else:
            continue
        if window_id in seen:
            raise ValueError("duplicate quota row")
        seen.add(window_id)
        window = quota(window_id, row.get("window"), model, row.get("percentLeft"))
        if window and (window["used_percent"] is not None or window_id not in windows):
            windows[window_id] = window

    if provider == "codex" and "code_review" not in windows and entry.get("codeReviewRemainingPercent") is not None:
        candidate = percent(entry["codeReviewRemainingPercent"])
        if candidate is not None:
            windows["code_review"] = quota("code_review", None, remaining=candidate)
    return [windows[key] for key in sorted(windows)]


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def source_view(path):
    try:
        data = read_json(path)
        if not isinstance(data, dict):
            raise ValueError
        enabled, entries = data.get("enabledProviders"), data.get("entries")
        accounts = data.get("accounts", [])
        if (not isinstance(enabled, list) or any(not isinstance(k, str) or not ID.fullmatch(k) for k in enabled)
                or not isinstance(entries, list) or not isinstance(accounts, list)):
            raise ValueError
        # CodexBar's app document has this timestamp, but its age cannot replace provider observation age.
        utc(data["generatedAt"])
        return set(enabled), entries, accounts, "widget"
    except PermissionError:
        return None, [], [], "source_access_denied"
    except (OSError, ValueError, KeyError, RecursionError):
        return None, [], [], "source_missing_or_invalid"


def cache_view(config):
    try:
        data = read_json(config["source"])
        rows = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError
        diagnostic = "cli_cache"
    except PermissionError:
        rows, diagnostic = [], "source_access_denied"
    except (OSError, ValueError, RecursionError):
        rows, diagnostic = [], "source_missing_or_invalid"
    entries = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("usage"), dict):
            continue
        usage = row["usage"]
        extra = usage.get("extraRateWindows") or []
        if not isinstance(extra, list) or any(not isinstance(item, dict) for item in extra):
            continue
        entries.append({
            **{k: usage[k] for k in ("updatedAt", "primary", "secondary", "tertiary") if k in usage},
            "provider": row.get("provider"),
            "usageRows": [
                {"id": item.get("id"), "window": item.get("window") if item.get("usageKnown") is not False else None}
                for item in extra
            ],
        })
    if "copilot_hook" in config and not any(e["provider"] == "copilot" for e in entries):
        with contextlib.suppress(OSError, ValueError, RecursionError):
            row = read_json(config["copilot_hook"])
            if isinstance(row, dict) and row.get("provider") == "copilot":
                entries.append(row)
    return None, entries, [], diagnostic


def capture_copilot(path, event):
    # Other providers share the same CodexBar event rule. Only persist Copilot quota fields.
    if not isinstance(event, dict) or event.get("provider") != "copilot":
        return
    if event.get("event") != "usage_updated":
        return
    observed = utc(event["timestamp"])
    if observed > now():
        raise CollectorError("hook_future_timestamp")
    private_dir(path.parent)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = load_state(path)
        if previous and observed <= utc(previous["updatedAt"]):
            return
        entry = {"provider": "copilot", "updatedAt": timestamp(observed)}
        ratio = event.get("usagePercent")
        if type(ratio) not in (int, float) or not 0 <= ratio <= 1:
            return
        minutes = event.get("windowMinutes")
        entry["primary"] = {
            "usedPercent": ratio * 100,
            "windowMinutes": minutes if type(minutes) is int and minutes > 0 else None,
            "resetsAt": timestamp(utc(event["resetAt"])) if event.get("resetAt") is not None else None,
        }
        atomic_write(path, entry)


def observation(provider, pin, entries, accounts, at):
    if pin is not None:
        matches = [a for a in accounts if isinstance(a, dict) and a.get("id") == pin]
        if len(matches) != 1 or matches[0].get("provider") != provider:
            return None, None, False
        entry = matches[0].get("usage")
        owner = digest(pin)
    else:
        matches = [e for e in entries if isinstance(e, dict) and e.get("provider") == provider]
        if len(matches) != 1:
            return None, None, False
        entry = matches[0]
        key = entry.get("quotaOwnerKey")
        owner = digest(key) if isinstance(key, str) and key else None

    if not isinstance(entry, dict) or entry.get("provider") != provider:
        return None, owner, False
    try:
        observed_at = utc(entry.get("updatedAt"))
        windows = windows_for(provider, entry)
        if observed_at > at or not any(w["used_percent"] is not None for w in windows):
            return None, owner, True
    except (ValueError, TypeError, OverflowError):
        return None, owner, True
    return {"observed_at": timestamp(observed_at), "windows": windows}, owner, True


def collect(config, previous, at, *, diagnostics=None):
    source_format = config.get("source_format", "widget")
    enabled, entries, accounts, diagnostic = (
        cache_view(config) if source_format == "cli-cache" else source_view(config["source"])
    )
    if diagnostics is not None:
        diagnostics["source"] = diagnostic
    selected = config["providers"]
    if selected is None:
        selected = {p: None for p in (enabled if enabled is not None else previous)}
    if not selected:
        raise CollectorError("no_providers")
    result, good = {}, {}
    for provider, pin in sorted(selected.items()):
        if enabled is not None and provider not in enabled:
            result[provider] = UNAVAILABLE.copy()
            continue
        current, owner, present = observation(provider, pin, entries, accounts, at)
        prior = previous.get(provider, {})
        # Scope retention to the same selection and, where provided, the same local quota owner.
        scope = digest([str(config["source"]), source_format, str(config.get("copilot_hook")), provider, pin])
        if prior.get("scope") != scope or (present and prior.get("owner") != owner):
            prior = {}
        kept = prior.get("observation")
        if current and kept and utc(current["observed_at"]) < utc(kept["observed_at"]):
            current = None
        if current:
            kept = current
        if kept is None:
            result[provider] = UNAVAILABLE.copy()
            continue
        age = (at - utc(kept["observed_at"])).total_seconds()
        result[provider] = {
            "status": "ok" if current and 0 <= age <= config["stale_after_seconds"] else "stale",
            **kept,
        }
        good[provider] = {"scope": scope, "owner": owner if current else prior.get("owner"), "observation": kept}
    snapshot = {"schema_version": 1, "generated_at": timestamp(at), "providers": result}
    validate(snapshot)
    return snapshot, good


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CollectorError("state_directory_must_be_private")


def atomic_write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(encode(value))
            stream.flush()
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def load_state(path):
    try:
        state = read_json(path)
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise CollectorError("invalid_local_state")
    return state


def publication_needed(snapshot, previous, stale_after):
    if not previous:
        return True
    providers, old = snapshot["providers"], previous["providers"]
    if providers.keys() != old.keys():
        return True
    for name, current in providers.items():
        prior = old[name]
        if (current["status"], current["windows"]) != (prior["status"], prior["windows"]):
            return True
        # Refresh positive evidence when the published observation would otherwise look stale.
        if (current["status"] == "ok" and current["observed_at"] != prior["observed_at"]
                and (utc(snapshot["generated_at"]) - utc(prior["observed_at"])).total_seconds() >= stale_after):
            return True
    return False


def keychain_token(target):
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", target["keychain_service"],
             "-a", target["keychain_account"], "-w"],
            capture_output=True, check=False, timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CollectorError("keychain_unavailable") from None
    token = result.stdout.strip()
    if result.returncode or not re.fullmatch(rb"[A-Za-z0-9._-]{20,512}", token):
        raise CollectorError("keychain_unavailable")
    return token


def file_token(path):
    try:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(parent)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise CollectorError("credential_file_unsafe")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                    raise CollectorError("credential_file_unsafe")
                data = stream.read(1024)
        finally:
            os.close(parent)
    except OSError:
        raise CollectorError("credential_file_unavailable") from None
    match = re.fullmatch(rb"CLOUDFLARE_API_TOKEN=([A-Za-z0-9._-]{20,512})\n?", data)
    if match is None:
        raise CollectorError("credential_file_invalid")
    return match[1]


def retry_seconds(value, at):
    try:
        if value.isascii() and value.isdigit():
            remaining_calendar = math.floor((datetime.max.replace(tzinfo=UTC) - at).total_seconds()) - 1
            return min(int(value), remaining_calendar)
        return max(0, math.ceil((parsedate_to_datetime(value) - at).total_seconds()))
    except (ValueError, OverflowError, TypeError):
        return None


def put_once(target, body_file, token):
    key = quote(target["key"], safe="")
    url = ("https://api.cloudflare.com/client/v4/accounts/"
           f"{target['account_id']}/storage/kv/namespaces/{target['namespace_id']}/values/{key}")
    if target["key"].startswith("usage:v1:test:"):
        url += "?expiration_ttl=900"
    # The authorization header travels on stdin. Curl arguments contain only the URL and local file path.
    try:
        response = subprocess.run(
            ["/usr/bin/curl", "--disable", "--silent", "--show-error", "--noproxy", "*",
             "--connect-timeout", "5", "--max-time", "12", "--max-filesize", "65536",
             "--request", "PUT", "--header", "Content-Type: application/octet-stream",
             "--data-binary", f"@{body_file}", "--config", "-", "--write-out",
             "\n%{http_code}\n%header{retry-after}", url],
            input=b'header = "Authorization: Bearer ' + token + b'"\n',
            capture_output=True, check=False, timeout=14,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "network_failure", None
    if response.returncode:
        return "network_failure", None
    try:
        body, status_text, retry = response.stdout.rsplit(b"\n", 2)
        status = int(status_text)
    except ValueError:
        return "cloudflare_invalid_response", None
    if status in (401, 403):
        return "cloudflare_auth_failed", None
    if status in (408, 429) or 500 <= status <= 599:
        code = "cloudflare_rate_limited" if status == 429 else "cloudflare_transient"
        return code, retry_seconds(retry.decode("ascii", "ignore"), now())
    if not 200 <= status <= 299:
        return "cloudflare_http_rejected", None
    try:
        outcome = decode(body)
    except (ValueError, RecursionError):
        return "cloudflare_invalid_response", None
    if not isinstance(outcome, dict) or outcome.get("success") is not True or outcome.get("errors"):
        return "cloudflare_operation_rejected", None
    return "published", None


def publish(target, path, before_attempt, *, sleep=time.sleep):
    token = file_token(target["credential_file"]) if "credential_file" in target else keychain_token(target)
    for attempt in range(3):
        before_attempt(2)
        result, retry = put_once(target, path, token)
        if result == "published":
            return
        if result not in {"network_failure", "cloudflare_rate_limited", "cloudflare_transient"}:
            raise CollectorError(result)
        default_delay = max(2 ** (attempt + 1), 60 if result == "cloudflare_rate_limited" and retry is None else 0)
        delay = max(default_delay, retry or 0)
        before_attempt(delay)
        if attempt == 2 or delay > 10:
            raise CollectorError(result, delay)
        sleep(delay)


def record(state, logger, state_path, outcome, snapshot=None):
    state["last_run"] = {"at": timestamp(now()), "outcome": outcome}
    if snapshot:
        statuses = [provider["status"] for provider in snapshot["providers"].values()]
        state["last_run"]["providers"] = {k: statuses.count(k) for k in ("ok", "stale", "unavailable")}
    atomic_write(state_path, state)
    logger.info("%s %s", outcome, state["last_run"].get("providers", {}))


def run(config, mode):
    directory = config["state_dir"]
    if mode == "dry-run":
        state = load_state(directory / "state.json")
        snapshot, _ = collect(config, state.get("observations", {}), now())
        sys.stdout.buffer.write(encode(snapshot))
        return 0 if any(p["status"] == "ok" for p in snapshot["providers"].values()) else 2
    if mode == "status":
        state = load_state(directory / "state.json")
        summary = {k: state[k] for k in ("source", "last_run", "published_at", "retry_at", "runs") if k in state}
        print(json.dumps(summary, indent=2))
        return 0

    private_dir(directory)
    with (directory / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("overlap_skipped", file=sys.stderr)
            return 0
        logger = logging.getLogger(LABEL)
        handler = RotatingFileHandler(directory / "collector.log", maxBytes=131072, backupCount=2)
        handler.setFormatter(logging.Formatter("%(asctime)sZ %(message)s"))
        handler.formatter.converter = time.gmtime
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            return locked_run(config, mode, directory, logger)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            logger.error("collector_file_or_data_error")
            raise
        finally:
            logger.removeHandler(handler)
            handler.close()


def locked_run(config, mode, directory, logger):
    state_path = directory / "state.json"
    state = load_state(state_path)
    state["runs"] = state.get("runs", 0) + 1
    snapshot = None
    try:
        diagnostics = {}
        snapshot, state["observations"] = collect(config, state.get("observations", {}), now(), diagnostics=diagnostics)
        state["source"] = diagnostics["source"]
        atomic_write(directory / "latest-local.json", snapshot)
        if not any(p["status"] == "ok" for p in snapshot["providers"].values()):
            record(state, logger, state_path, "no_fresh_providers", snapshot)
            return 2
        if mode == "probe":
            record(state, logger, state_path, "probe_validated", snapshot)
            return 0
        target = config.get("cloudflare")
        if not target or any(target[k] == "0" * 32 for k in ("account_id", "namespace_id")):
            raise CollectorError("cloudflare_target_unconfigured")
        identity = digest([target[k] for k in ("account_id", "namespace_id", "key")])
        if identity != state.get("target"):
            for key in ("published", "published_at", "retry_at"):
                state.pop(key, None)
            state["target"] = identity
        if not publication_needed(snapshot, state.get("published"), config["stale_after_seconds"]):
            record(state, logger, state_path, "unchanged", snapshot)
            return 0
        if state.get("retry_at") and utc(state["retry_at"]) > now():
            record(state, logger, state_path, "retry_deferred", snapshot)
            return 2

        def before_attempt(delay):
            state["retry_at"] = timestamp(now() + timedelta(seconds=delay))
            atomic_write(state_path, state)

        publish(target, directory / "latest-local.json", before_attempt)
        state.update(published=snapshot, published_at=timestamp(now()))
        atomic_write(directory / "last-published.json", snapshot)
        record(state, logger, state_path, "published", snapshot)
        return 0
    except CollectorError as error:
        record(state, logger, state_path, str(error), snapshot)
        print(str(error), file=sys.stderr)
        return 2


def launch_agent(config_path, config, output, probe):
    template = ROOT / "launchd" / f"{LABEL}.plist"
    with template.open("rb") as stream:
        job = plistlib.load(stream)
    if probe:
        job["Label"] += ".probe"
    minutes = config["interval_seconds"] // 60
    # Calendar triggers skip sleep backlogs by coalescing missed events into one wake-up.
    job["StartCalendarInterval"] = [{"Minute": minute} for minute in range(0, 60, minutes)]
    job["ProgramArguments"] = [sys.executable, str(ROOT / "collector.py"), "--config",
                               str(config_path.absolute()), "probe" if probe else "publish"]
    with Path(output).open("wb") as stream:
        plistlib.dump(job, stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="mode", required=True)
    for name in ("dry-run", "publish", "status", "validate-config", "probe", "capture-copilot"):
        commands.add_parser(name)
    render = commands.add_parser("render-launch-agent")
    render.add_argument("output")
    render.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        config = config_at(args.config)
        if args.mode == "validate-config":
            Draft202012Validator.check_schema(VALIDATOR.schema)
            print("configuration_valid")
            return 0
        if args.mode == "render-launch-agent":
            launch_agent(args.config, config, args.output, args.probe)
            return 0
        if args.mode == "capture-copilot":
            if "copilot_hook" not in config:
                raise CollectorError("copilot_hook_unconfigured")
            payload = sys.stdin.buffer.read(65537)
            if len(payload) > 65536:
                raise CollectorError("hook_payload_too_large")
            capture_copilot(config["copilot_hook"], decode(payload))
            return 0
        return run(config, args.mode)
    except CollectorError as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("collector_file_or_data_error", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

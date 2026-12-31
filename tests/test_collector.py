import copy
import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import collector as c

FIXTURE = c.ROOT / "fixtures" / "codexbar-0.87.0-widget.json"


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.root / "source.json"
        self.raw = json.loads(FIXTURE.read_text())
        self.at = c.utc(self.raw["generatedAt"]) + timedelta(seconds=5)
        self.config = {"source": self.source, "providers": None, "stale_after_seconds": 2100}
        self.write_source()

    def write_source(self):
        self.source.write_bytes(c.encode(self.raw))

    def collect(self, previous=None, at=None):
        return c.collect(self.config, previous or {}, at or self.at)

    def test_installed_sample_preserves_actual_precision_and_missing_values(self):
        snapshot, good = self.collect()
        self.assertEqual(len(good), 5)
        providers = snapshot["providers"]
        self.assertEqual(set(providers), set(self.raw["enabledProviders"]))
        antigravity = next(e for e in self.raw["entries"] if e["provider"] == "antigravity")
        windows = providers["antigravity"]["windows"]
        self.assertEqual(len(windows), 2)
        self.assertTrue(all(w["model"] == "gemini" for w in windows))
        for row, window in zip(antigravity["usageRows"], windows):
            self.assertEqual(window["id"], row["id"])
            self.assertEqual(window["used_percent"], row["window"]["usedPercent"])
            self.assertEqual(window["resets_at"], row["window"]["resetsAt"])
            self.assertEqual(window["duration_minutes"], row["window"]["windowMinutes"])
        self.assertIsNone(providers["copilot"]["windows"][0]["duration_minutes"])
        self.assertEqual(providers["typesafe"], c.UNAVAILABLE)
        self.assertEqual(providers["codex"]["status"], "ok")

    def test_model_windows_and_unknown_buckets(self):
        entry = next(e for e in self.raw["entries"] if e["provider"] == "antigravity")
        entry["usageRows"] += [
            {"id": "antigravity-quota-summary-gemini-argon-weekly", "window": {"usedPercent": 32.125}},
            {"id": "antigravity-quota-summary-claude-gpt-weekly"},
        ]
        self.write_source()
        snapshot, _ = self.collect()
        windows = {w["id"]: w for w in snapshot["providers"]["antigravity"]["windows"]}
        self.assertEqual(len(windows), 4)
        self.assertEqual(windows["antigravity-quota-summary-gemini-argon-weekly"]["model"], "gemini-argon")
        self.assertIsNone(windows["antigravity-quota-summary-claude-gpt-weekly"]["used_percent"])

    def test_malformed_provider_preserves_original_observation(self):
        first, good = self.collect()
        row = next(e for e in self.raw["entries"] if e["provider"] == "copilot")
        row["primary"]["usedPercent"] = "not a number"
        self.write_source()
        second, kept = self.collect(good, self.at + timedelta(minutes=1))
        self.assertEqual(second["providers"]["copilot"], {**first["providers"]["copilot"], "status": "stale"})
        self.assertEqual(kept["copilot"], good["copilot"])
        self.assertEqual(second["providers"]["codex"]["status"], "ok")

    def test_source_missing_accepts_no_new_observations(self):
        _, good = self.collect()
        self.source.write_text("<html>bad response</html>")
        stale, kept = self.collect(good)
        self.assertEqual(kept, good)
        self.assertTrue(all(obs["status"] == "stale" for obs in stale["providers"].values()))

    def test_aged_source_and_newer_record_preserved(self):
        _, good = self.collect()
        later, _ = self.collect(good, self.at + timedelta(hours=1))
        self.assertEqual(later["providers"]["codex"]["status"], "stale")
        entry = next(e for e in self.raw["entries"] if e["provider"] == "codex")
        entry["updatedAt"] = c.timestamp(c.utc(entry["updatedAt"]) - timedelta(seconds=1))
        self.write_source()
        snapshot, kept = self.collect(good)
        self.assertEqual(snapshot["providers"]["codex"]["status"], "stale")
        self.assertEqual(kept["codex"], good["codex"])

    def test_pinned_accounts_never_borrow_from_default_or_another_account(self):
        entry = next(e for e in self.raw["entries"] if e["provider"] == "codex")
        pinned = copy.deepcopy(entry)
        pinned["usageRows"][0]["window"]["usedPercent"] = 42.678
        self.raw["accounts"] = [{"id": "sample-pin", "label": "person@example.test", "provider": "codex", "usage": pinned}]
        self.config["providers"] = {"codex": "sample-pin"}
        self.write_source()
        s1, previous = self.collect()
        self.assertEqual(s1["providers"]["codex"]["windows"][0]["used_percent"], 42.678)
        self.raw["accounts"].append({**self.raw["accounts"][0], "provider": "claude"})
        self.write_source()
        s2, _ = self.collect(previous)
        self.assertEqual(s2["providers"]["codex"]["status"], "stale")
        self.config["providers"]["codex"] = "different-pin"
        s3, _ = self.collect(previous)
        self.assertEqual(s3["providers"]["codex"], c.UNAVAILABLE)
        self.assertNotIn(b"sample-pin", c.encode(s1))
        self.assertNotIn(b"example.test", c.encode(s1))

    def test_active_owner_change_isolated_from_previous_observation(self):
        entry = next(e for e in self.raw["entries"] if e["provider"] == "claude")
        entry["quotaOwnerKey"] = "one"
        self.write_source()
        _, good = self.collect()
        entry["quotaOwnerKey"] = "two"
        entry["primary"]["usedPercent"] = "error"
        self.write_source()
        new, _ = self.collect(good)
        self.assertEqual(new["providers"]["claude"], c.UNAVAILABLE)

    def test_secrets_and_unrecognized_source_labels_are_filtered(self):
        entry = next(e for e in self.raw["entries"] if e["provider"] == "codex")
        entry["accountEmail"] = "example@private.test"
        entry["usageRows"][0]["title"] = "secret cookie"
        entry["primary"]["resetDescription"] = "secret token"
        entry["usageRows"].append({"id": "email-like-id", "window": {"usedPercent": 12}})
        self.write_source()
        clean, _ = self.collect()
        for forbidden in ("secret", "private.test", "email-like-id"):
            self.assertNotIn(forbidden, json.dumps(clean))

    def test_cli_cache_preserves_named_limits_and_copilot_hook_fields(self):
        self.config.update(source_format="cli-cache", providers={"antigravity": None, "copilot": None})
        antigravity = next(e for e in self.raw["entries"] if e["provider"] == "antigravity")
        self.source.write_bytes(c.encode({"entries": [{"provider": "antigravity", "usage": {
            "updatedAt": antigravity["updatedAt"],
            "extraRateWindows": antigravity["usageRows"] + [{
                "id": "antigravity-quota-summary-gemini-argon-weekly",
                "window": {"usedPercent": 100}, "usageKnown": False,
            }],
        }}]}))
        self.config["copilot_hook"] = self.root / "hook" / "usage.json"
        event = {"event": "usage_updated", "provider": "copilot", "account": "person@example.test",
                 "usagePercent": 0.325625, "timestamp": c.timestamp(self.at - timedelta(seconds=1)),
                 "resetAt": "2027-01-01T08:00:00+08:00"}
        c.capture_copilot(self.config["copilot_hook"], event)
        c.capture_copilot(self.config["copilot_hook"], {**event, "usagePercent": 0.01})
        snapshot, _ = self.collect()
        copied = snapshot["providers"]["copilot"]["windows"][0]
        self.assertAlmostEqual(copied["used_percent"], 32.5625)
        self.assertIsNone(copied["duration_minutes"])
        self.assertEqual(copied["resets_at"], "2027-01-01T00:00:00Z")
        self.assertNotIn(b"example.test", self.config["copilot_hook"].read_bytes())
        windows = snapshot["providers"]["antigravity"]["windows"]
        self.assertIsNone(next(w for w in windows if w["model"] == "gemini-argon")["used_percent"])


class VercelTokenPassTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "usage.json"
        self.raw = json.loads((c.ROOT / "fixtures" / "codexbar-0.88.3-vercel-cli-cache.json").read_text())
        self.at = c.utc("2025-02-03T12:00:05Z")
        self.config = {"source": self.source, "source_format": "cli-cache",
                       "providers": {"vercel": None}, "stale_after_seconds": 2100}
        self.usage = self.raw["entries"][0]["usage"]

    def collect(self, previous=None, at=None):
        self.source.write_bytes(c.encode(self.raw))
        return c.collect(self.config, previous or {}, at or self.at)

    def test_cli_cache_token_pass_matches_shared_mcp_example(self):
        snapshot, good = self.collect()
        expected = json.loads((c.ROOT / "fixtures" / "usage-v1.example.json").read_text())["providers"]["vercel"]
        self.assertEqual(snapshot["providers"]["vercel"], expected)
        self.assertEqual(good["vercel"]["observation"]["windows"], expected["windows"])
        for forbidden in ("synthetic", "example.test", "Team credits", "Token Pass monthly",
                          "unrecognized-gateway-budget", "identity", "details", "resetDescription"):
            self.assertNotIn(forbidden, json.dumps(snapshot))

    def test_regular_gateway_credit_and_unrelated_windows_are_not_token_pass(self):
        self.usage["primary"]["title"] = "Gateway credits"
        self.usage["extraRateWindows"] = [self.usage["extraRateWindows"][1]]
        snapshot, good = self.collect()
        self.assertEqual(snapshot["providers"]["vercel"], c.UNAVAILABLE)
        self.assertEqual(good, {})

    def test_partial_quota_is_not_inferred_from_other_fields(self):
        self.usage["primary"]["windowMinutes"] = None
        self.usage["secondary"] = {"usedPercent": 100, "windowMinutes": 300}
        snapshot, _ = self.collect()
        windows = snapshot["providers"]["vercel"]["windows"]
        self.assertEqual([window["id"] for window in windows], ["token-pass-monthly"])
        self.assertIsNone(windows[0]["duration_minutes"])

    def test_explicit_unknown_monthly_usage_remains_unknown(self):
        self.usage["extraRateWindows"][0]["usageKnown"] = False
        snapshot, _ = self.collect()
        windows = snapshot["providers"]["vercel"]["windows"]
        self.assertEqual(windows[1]["id"], "token-pass-monthly")
        self.assertIsNone(windows[1]["used_percent"])
        self.assertIsNone(windows[1]["resets_at"])
        self.assertEqual(windows[0]["used_percent"], 12.125)

    def test_missing_malformed_and_duplicate_monthly_keep_existing_stale_record(self):
        first, previous = self.collect()
        baseline = copy.deepcopy(self.raw)
        for defect in ("missing_provider", "bad_percentage", "duplicate_monthly"):
            with self.subTest(defect=defect):
                self.raw = copy.deepcopy(baseline)
                usage = self.raw["entries"][0]["usage"]
                if defect == "missing_provider":
                    self.raw["entries"] = []
                elif defect == "bad_percentage":
                    usage["extraRateWindows"][0]["window"]["usedPercent"] = 101
                else:
                    usage["extraRateWindows"].append(copy.deepcopy(usage["extraRateWindows"][0]))
                snapshot, retained = self.collect(previous, self.at + timedelta(minutes=1))
                self.assertEqual(snapshot["providers"]["vercel"],
                                 {**first["providers"]["vercel"], "status": "stale"})
                self.assertEqual(retained, previous)

    def test_v1_snapshot_does_not_require_schema_migration(self):
        snapshot, _ = self.collect()
        c.validate(snapshot)
        self.assertEqual(snapshot["schema_version"], 1)
        previous = json.loads((c.ROOT / "fixtures" / "usage-v1.example.json").read_text())
        expanded = copy.deepcopy(previous)
        del previous["providers"]["vercel"]
        self.assertTrue(c.publication_needed(expanded, previous, self.config["stale_after_seconds"]))
        self.assertFalse(c.publication_needed(expanded, expanded, self.config["stale_after_seconds"]))


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.target = {"account_id": "a" * 32, "namespace_id": "b" * 32, "key": "usage:v1:test:unit",
                       "keychain_service": "unit", "keychain_account": "publisher"}
        self.token = b"test_only_fake_token_012345"
        self.file = self.root / "snapshot.json"
        self.config = {
            "source": FIXTURE, "providers": None, "stale_after_seconds": 2100,
            "state_dir": self.root, "cloudflare": self.target,
        }

    def test_schema_rejects_unexpected_metadata_and_duplicate_ids(self):
        at = c.utc(json.loads(FIXTURE.read_text())["generatedAt"]) + timedelta(seconds=5)
        snapshot, _ = c.collect(self.config, {}, at)
        snapshot["extra"] = "private data"
        with self.assertRaisesRegex(c.CollectorError, "snapshot_schema_invalid"):
            c.validate(snapshot)
        del snapshot["extra"]
        window = copy.deepcopy(snapshot["providers"]["codex"]["windows"][0])
        window["used_percent"] = 12.1234
        snapshot["providers"]["codex"]["windows"].append(window)
        with self.assertRaisesRegex(c.CollectorError, "duplicate_window_id"):
            c.validate(snapshot)

    def test_credential_file_requires_exact_format_and_private_regular_file(self):
        directory = self.root / "credentials"
        directory.mkdir(mode=0o700)
        file = directory / "publisher.env"
        file.write_bytes(b"CLOUDFLARE_API_TOKEN=" + self.token + b"\n")
        file.chmod(0o600)
        self.assertEqual(c.file_token(file), self.token)
        file.chmod(0o644)
        with self.assertRaisesRegex(c.CollectorError, "credential_file_unsafe"):
            c.file_token(file)
        file.chmod(0o600)
        with self.assertRaisesRegex(c.CollectorError, "credential_file_unavailable"):
            (directory / "alias").symlink_to(file)
            c.file_token(directory / "alias")
        directory.chmod(0o755)
        with self.assertRaisesRegex(c.CollectorError, "credential_file_unsafe"):
            c.file_token(file)
        directory.chmod(0o700)
        file.write_bytes(b"CLOUDFLARE_API_TOKEN=" + self.token + b"\nOTHER=value\n")
        with self.assertRaisesRegex(c.CollectorError, "credential_file_invalid"):
            c.file_token(file)

    def test_credential_file_and_keychain_config_are_mutually_exclusive(self):
        config = json.loads((c.ROOT / "config.example.json").read_text())
        config["cloudflare"]["credential_file"] = str(self.root / "publisher.env")
        path = self.root / "config.json"
        path.write_bytes(c.encode(config))
        with self.assertRaisesRegex(c.CollectorError, "invalid_cloudflare_target"):
            c.config_at(path)
        del config["cloudflare"]["keychain_account"]
        del config["cloudflare"]["keychain_service"]
        path.write_bytes(c.encode(config))
        self.assertEqual(c.config_at(path)["cloudflare"]["credential_file"], self.root / "publisher.env")

    def test_http_envelope_and_secret_safe_transport(self):
        response = subprocess.CompletedProcess([], 0, b'{"success":true,"errors":[]}\n200\n', b"")
        with patch.object(c.subprocess, "run", return_value=response) as command:
            self.assertEqual(c.put_once(self.target, self.file, self.token), ("published", None))
            args, kwargs = command.call_args
            self.assertIn("usage%3Av1%3Atest%3Aunit", args[0][-1])
            self.assertTrue(args[0][-1].endswith("?expiration_ttl=900"))
            self.assertTrue(args[0][1] == "--disable")
            self.assertIn(self.token, kwargs["input"])
            self.assertNotIn(self.token.decode(), " ".join(args[0]))
            self.assertEqual(kwargs["timeout"], 14)
            response.stdout = b'{"success":false,"errors":[{"message":"private"}]}\n200\n'
            self.assertEqual(c.put_once(self.target, self.file, self.token)[0], "cloudflare_operation_rejected")
            response.stdout = b'{"success":true}\n401\n'
            self.assertEqual(c.put_once(self.target, self.file, self.token)[0], "cloudflare_auth_failed")
            response.stdout = b'{"success":true}\n403\n'
            self.assertEqual(c.put_once(self.target, self.file, self.token)[0], "cloudflare_auth_failed")
            response.stdout = b'{"success":true}\n429\n35'
            self.assertEqual(c.put_once(self.target, self.file, self.token), ("cloudflare_rate_limited", 35))

    def test_network_retries_and_long_cloudflare_cooldown(self):
        wait, checkpoint = Mock(), Mock()
        with patch.object(c, "keychain_token", return_value=self.token), patch.object(c, "put_once") as put:
            put.side_effect = [("network_failure", None), ("cloudflare_transient", 6), ("published", None)]
            c.publish(self.target, self.file, checkpoint, sleep=wait)
            self.assertEqual([call.args[0] for call in wait.call_args_list], [2, 6])
            self.assertEqual(put.call_count, 3)
            put.reset_mock(side_effect=True)
            put.return_value = ("cloudflare_rate_limited", 120)
            with self.assertRaisesRegex(c.CollectorError, "cloudflare_rate_limited"):
                c.publish(self.target, self.file, checkpoint, sleep=wait)
            self.assertEqual(checkpoint.call_args.args, (120,))
            self.assertEqual(put.call_count, 1)
            put.reset_mock()
            put.return_value = ("cloudflare_auth_failed", None)
            with self.assertRaisesRegex(c.CollectorError, "cloudflare_auth_failed"):
                c.publish(self.target, self.file, checkpoint, sleep=wait)
            self.assertEqual(put.call_count, 1)

    def test_pipeline_deduplicates_and_never_overwrites_on_complete_failure(self):
        source = self.root / "source.json"
        source.write_bytes(FIXTURE.read_bytes())
        self.config["source"] = source
        at = c.utc(json.loads(FIXTURE.read_text())["generatedAt"]) + timedelta(seconds=5)
        logger = Mock()
        with patch.object(c, "now", return_value=at), patch.object(c, "publish") as publish:
            self.assertEqual(c.locked_run(self.config, "publish", self.root, logger), 0)
            expected = (self.root / "last-published.json").read_bytes()
            self.assertEqual(c.locked_run(self.config, "publish", self.root, logger), 0)
            self.assertEqual(publish.call_count, 1)
            source.write_text("{}")
            self.assertEqual(c.locked_run(self.config, "publish", self.root, logger), 2)
            self.assertEqual(publish.call_count, 1)
            self.assertEqual((self.root / "last-published.json").read_bytes(), expected)
            self.assertEqual(c.load_state(self.root / "state.json")["last_run"]["outcome"], "no_fresh_providers")

    def test_new_observation_republishes_only_when_previous_freshness_expires(self):
        at = c.utc(json.loads(FIXTURE.read_text())["generatedAt"]) + timedelta(seconds=5)
        first, _ = c.collect(self.config, {}, at)
        next_snapshot = copy.deepcopy(first)
        next_snapshot["generated_at"] = c.timestamp(at + timedelta(seconds=300))
        next_snapshot["providers"]["codex"]["observed_at"] = next_snapshot["generated_at"]
        self.assertFalse(c.publication_needed(next_snapshot, first, 2100))
        next_snapshot["generated_at"] = c.timestamp(at + timedelta(seconds=2100))
        next_snapshot["providers"]["codex"]["observed_at"] = next_snapshot["generated_at"]
        self.assertTrue(c.publication_needed(next_snapshot, first, 2100))

    def test_overlap_skips_work(self):
        config = json.loads((c.ROOT / "config.example.json").read_text())
        config.update(source=str(FIXTURE), state_dir=str(self.root))
        local_config = self.root / "config.json"
        local_config.write_bytes(c.encode(config))
        with (self.root / "run.lock").open("a") as lock:
            c.fcntl.flock(lock, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
            result = subprocess.run(
                [c.sys.executable, str(c.ROOT / "collector.py"), "--config", str(local_config), "probe"],
                capture_output=True, timeout=5, check=True,
            )
            self.assertEqual(result.stderr, b"overlap_skipped\n")
            self.assertFalse((self.root / "state.json").exists())


if __name__ == "__main__":
    unittest.main()

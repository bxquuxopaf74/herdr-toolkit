"""Regression coverage for quota routing and the Watch recovery boundary."""

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "core"))

import herdr_quota as quota
import herdr_watch as watch


class TestQuota(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.store = quota.QuotaStore(Path(workspace.name) / "quota.sqlite3")
        self.config, _ = quota.load_config(ROOT / "core/quota_config.template.json")
        self.hydrogen_low = quota.find_profile(self.config, "agy:gemini-4-hydrogen-low")
        self.hydrogen_med = quota.find_profile(self.config, "agy:gemini-4-hydrogen-medium")
        self.flash = quota.find_profile(self.config, "cby:deepseek-v4.1-flash")
        self.pro = quota.find_profile(self.config, "cby:deepseek-v4-pro")
        self.codex = quota.find_profile(self.config, "cxd:gpt-6.2-sol")
        self.carbon = quota.find_profile(self.config, "agy:gemini-4-carbon-high")
        self.neon = quota.find_profile(self.config, "agy:gemini-4-neon-high")
        self.now = 1_000_000

    def route(self, difficulty, task="implement", **kwargs):
        with patch.object(quota, "find_cli_executable", side_effect=lambda cli: cli):
            return quota.route(self.config, self.store.observations(), task, difficulty,
                               now=self.now, **kwargs)

    def state(self, profile):
        return quota.quota_state(profile, self.config, self.store.observations(), self.now)["state"]

    def test_default_hydrogen_policy_and_complex_priority(self):
        # Unknown balance: Hydrogen low for light, Hydrogen medium for standard, complex models for complex.
        light = self.route("light", task="read")
        self.assertEqual(light["selected"]["model"], "gemini-4-hydrogen-low")
        self.assertIn("priority=10", light["selected"]["reason"])
        self.assertIn("selected agy:gemini-4-hydrogen-low", light["rationale"])

        standard = self.route("standard", task="implement")
        self.assertEqual(standard["selected"]["model"], "gemini-4-hydrogen-medium")
        # deepseek-v4.1-flash@low must not steal standard tasks from Hydrogen medium.
        rejected_refs = {item["reference"]: item["reasons"] for item in standard["rejected"]}
        self.assertIn("insufficient-capability", rejected_refs["cby:deepseek-v4.1-flash@low"])

        complex_res = self.route("complex", task="implement")
        self.assertEqual(
            [c["model"] for c in complex_res["candidates"]],
            ["gpt-6.2-sol", "gemini-4-carbon-high", "gemini-4-neon-high", "deepseek-v4-pro"],
        )
        self.assertEqual(complex_res["selected"]["model"], "gpt-6.2-sol")

    def test_light_fast_recovery_candidate_lower_weight_than_hydrogen(self):
        with patch.object(quota, "find_cli_executable", side_effect=lambda cli: cli):
            assignments = [
                quota.route(self.config, {}, "read", "light", task_id=f"chat-{i}", now=self.now)["selected"]["model"]
                for i in range(2000)
            ]
        h_ratio = assignments.count("gemini-4-hydrogen-low") / len(assignments)
        f_ratio = assignments.count("deepseek-v4.1-flash") / len(assignments)
        self.assertGreater(h_ratio, f_ratio)
        self.assertAlmostEqual(h_ratio, 0.8, delta=0.04)
        self.assertAlmostEqual(f_ratio, 0.2, delta=0.04)

        # When Hydrogen low cools down, cby deepseek-v4.1-flash takes over light tasks immediately.
        self.store.record(self.hydrogen_low, "unknown", "cooldown", source="watch", until=self.now + 300, now=self.now)
        self.assertEqual(self.route("light")["selected"]["model"], "deepseek-v4.1-flash")

    def test_difficulty_and_cby_model_specific_cooldown(self):
        self.store.record(self.hydrogen_low, "unknown", "cooldown", source="watch", until=self.now + 300, now=self.now)
        self.store.record(self.hydrogen_med, "unknown", "cooldown", source="watch", until=self.now + 300, now=self.now)
        self.assertEqual(self.route("standard")["selected"]["model"], "gpt-6.2-sol")
        self.store.record(self.pro, "unknown", "cooldown", source="watch",
                          until=self.now + 300, now=self.now)
        self.store.record(self.flash, "profile", "health-ok", source="probe", now=self.now)
        self.assertEqual(self.route("light")["selected"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(self.route("complex")["selected"]["model"], "gpt-6.2-sol")
        self.assertEqual(self.state(self.pro), "cooling")
        rejected = {item["reference"]: item["reasons"] for item in self.route("complex")["rejected"]}
        self.assertIn("insufficient-capability", rejected["cby:deepseek-v4.1-flash@low"])
        self.assertIn("cooling", rejected["cby:deepseek-v4-pro@high"])

    def test_account_and_shared_pool_scope(self):
        self.config["pools"]["cby-shared"] = 20
        self.flash["pool"] = self.pro["pool"] = "cby-shared"
        self.store.record(self.pro, "pool", "week", remaining=19, source="manual", now=self.now)
        self.store.record(self.hydrogen_low, "unknown", "cooldown", source="watch", until=self.now + 300, now=self.now)
        result = self.route("light")
        self.assertEqual(result["selected"]["model"], "gemini-4-hydrogen-medium")
        rejected = {item["reference"]: item["reasons"] for item in result["rejected"]}
        self.assertIn("reserved-for-complex", rejected["cby:deepseek-v4.1-flash@low"])
        self.store.record(self.pro, "account", "cooldown", source="manual",
                          until=self.now + 300, now=self.now)
        self.assertEqual(self.state(self.flash), "cooling")
        self.assertEqual(self.state(self.codex), "unknown")

    def test_refreshing_balance_never_overrides_task_requirements(self):
        self.codex["priority"] = self.hydrogen_med["priority"]
        self.store.record(self.codex, "pool", "day", remaining=85, source="manual",
                          until=self.now + 600, now=self.now)
        self.store.record(self.hydrogen_med, "model", "week", remaining=60, source="manual", now=self.now)
        self.assertEqual(self.route("standard")["selected"]["model"], "gpt-6.2-sol")
        self.codex["permissions"] = []
        self.assertEqual(
            self.route("standard", permissions=["workspace-write"])["selected"]["model"],
            "gemini-4-hydrogen-medium",
        )
        self.assertIsNone(self.route("light", tools=["browser"])["selected"])

    def test_unknown_balance_keeps_priority_and_recent_failure_falls_back(self):
        self.store.record(self.codex, "pool", "day", remaining=90, source="manual",
                          until=self.now + 600, now=self.now)
        self.assertEqual(self.route("standard")["selected"]["model"], "gemini-4-hydrogen-medium")
        self.store.record(self.hydrogen_med, "profile", "health-failed", source="probe", now=self.now)
        self.assertEqual(self.route("standard")["selected"]["model"], self.codex["model"])

    def test_task_weights_apply_within_eligible_priority_and_are_stable(self):
        self.codex.update(priority=self.pro["priority"], weight=3)
        self.pro["weight"] = 7
        self.carbon["enabled"] = False
        self.neon["enabled"] = False
        self.hydrogen_med["enabled"] = False
        self.flash.update(priority=0, weight=100)
        with patch.object(quota, "find_cli_executable", side_effect=lambda cli: cli):
            def select(task_id, exclude=()):
                return quota.route(self.config, {}, "implement", "standard", task_id=task_id,
                                   exclude=exclude, now=self.now)["selected"]["reference"]

            assignments = [select(f"issue-{index}") for index in range(3000)]
            pro = quota.model_reference(self.pro, exact=True)
            codex = quota.model_reference(self.codex, exact=True)
            self.assertEqual(set(assignments), {pro, codex})
            self.assertAlmostEqual(assignments.count(pro) / len(assignments), 0.7, delta=0.04)
            self.assertEqual(assignments[0], select("issue-0"))
            self.assertEqual(select("issue-0", exclude=[assignments[0]]),
                             codex if assignments[0] == pro else pro)
            self.codex["priority"] += 1
            self.assertEqual(select("issue-0"), pro)
        self.assertFalse(self.store.path.exists())

    def test_agy_tiered_model_omits_effort_and_rejects_conflict(self):
        for profile in (self.hydrogen_low, self.hydrogen_med, self.carbon, self.neon):
            cmds = quota.model_commands(profile, resolve=False)
            self.assertIsNotNone(cmds)
            self.assertNotIn("--effort", cmds["probe_args"])
            self.assertNotIn("--effort", cmds["start_args"])
            self.assertIn(profile["model"], cmds["start_args"])

        with self.assertRaisesRegex(ValueError, "无法映射"):
            self.load_profiles([
                {"cli": "agy", "model": "gemini-4-hydrogen-low", "reasoning": "high", "account": "agy-local"}
            ])

        legacy_cfg = self.load_profiles([
            {"cli": "agy", "model": "gemini-3.8-flash", "reasoning": "high", "account": "agy-local"}
        ])
        legacy_cmds = quota.model_commands(legacy_cfg["profiles"][0], resolve=False)
        self.assertIn("--effort", legacy_cmds["start_args"])
        self.assertIn("high", legacy_cmds["start_args"])

    def test_reset_and_old_observations(self):
        self.store.record(self.pro, "model", "daily", remaining=0, source="manual",
                          until=self.now + 100, now=self.now - 7200)
        self.assertEqual(self.state(self.pro), "exhausted")
        self.now += 100
        self.assertEqual(self.state(self.pro), "unknown")
        self.store.record(self.pro, "model", "weekly", remaining=25, source="manual", now=self.now)
        self.store.record(self.pro, "model", "weekly", remaining=99, source="manual", now=self.now - 20)
        self.assertEqual(self.store.observations()[("model", quota.scope_key(self.pro, "model"))][-1]["remaining"], 25)

    def test_probe_uses_explicit_cby_model_and_effort(self):
        with patch.object(quota, "find_cli_executable", return_value="cby"), patch(
            "herdr_failover.probe_cli_with_nonce", return_value=True,
        ) as probe, patch.object(quota.time, "time", return_value=self.now):
            self.assertTrue(quota.probe_profile(self.store, self.flash))
        self.assertEqual(probe.call_args.args[0], "cby")
        self.assertIn("deepseek-v4.1-flash", probe.call_args.args[1])
        self.assertIn("low", probe.call_args.args[1])
        self.assertEqual(self.state(self.flash), "recently-available")
        self.assertEqual(self.state(self.pro), "unknown")

    def test_codex_refresh_records_both_windows_atomically(self):
        result = {"rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 25, "resetsAt": self.now + 100},
            "secondary": {"usedPercent": 75, "resetsAt": self.now + 1000},
        }}}
        with patch.object(quota, "find_cli_executable", return_value="codex"), patch.object(
            quota, "read_codex_limits", return_value=result,
        ), patch.object(quota.time, "time", return_value=self.now):
            self.assertEqual(quota.refresh_codex(self.store, self.codex), 2)
            result["rateLimitsByLimitId"]["codex"]["primary"]["usedPercent"] = 0
            result["rateLimitsByLimitId"]["codex"]["secondary"]["usedPercent"] = None
            with self.assertRaises(ValueError):
                quota.refresh_codex(self.store, self.codex)
        rows = self.store.observations()[("pool", quota.scope_key(self.codex, "pool"))]
        self.assertEqual([row["remaining"] for row in rows], [75, 25])
        self.assertTrue(all(row["source"] == "provider" for row in rows))

    def load_profiles(self, profiles):
        path = self.store.path.with_suffix(".json")
        path.write_text(json.dumps({"schema_version": 1, "profiles": profiles}), encoding="utf-8")
        return quota.load_config(path)[0]

    def test_pi_model_identity_and_quota_separate_by_provider(self):
        models = [
            {"cli": "pi", "provider": "bailian", "model": "glm-5.2", "account": "personal", "reasoning": "medium"},
            {"cli": "pi", "model": "local/glm-5.2", "account": "work", "reasoning": "medium"},
            {"cli": "pi", "provider": "local", "model": "glm-5.3", "account": "work", "reasoning": "medium"},
        ]
        self.config = self.load_profiles(models)
        first = quota.find_profile(self.config, "pi:bailian/glm-5.2")
        second = quota.find_profile(self.config, "pi:local/glm-5.2")
        third = quota.find_profile(self.config, "pi:local/glm-5.3")
        self.store.record(first, "account", "cooldown", source="manual", until=self.now + 60, now=self.now)
        self.store.record(third, "model", "daily", remaining=0, source="manual", now=self.now)
        self.assertEqual(self.state(first), "cooling")
        self.assertEqual(self.state(second), "unknown")
        self.assertEqual(self.state(third), "exhausted")
        result = self.route("standard")["selected"]
        self.assertEqual(result["argv"][1:3], ["--model", "local/glm-5.2"])
        self.assertEqual(result["watch_args"], ["--quota-model", "pi:local/glm-5.2@medium"])
        parsed = watch.build_parser().parse_args(["start", "-c", "w0:p1", "-w", "pi", *result["watch_args"]])
        self.assertIs(quota.find_profile(self.config, parsed.quota_model), second)

    def test_legacy_alias_and_qualified_pi_observation(self):
        original = {"id": "qiniu-model", "aliases": ["legacy-qiniu"], "cli": "pi",
                    "model": "cc-switch-qiniu/qiniu/conatus-free",
                    "account": "personal", "capabilities": {"implement": 1}}
        self.store.record(original, "model", "daily", remaining=0, source="manual", now=self.now)
        self.config = self.load_profiles([original])
        model = quota.find_profile(self.config, "qiniu-model")
        self.assertIs(quota.find_profile(self.config, "legacy-qiniu"), model)
        self.assertIs(quota.find_profile(self.config, "pi:cc-switch-qiniu/qiniu/conatus-free"), model)
        self.assertEqual(self.state(model), "exhausted")
        commands = quota.model_commands(model, resolve=False)
        self.assertIn("cc-switch-qiniu/qiniu/conatus-free", commands["probe_args"])

    def test_deprecated_and_invalid_model_diagnostics(self):
        raw = {
            "schema_version": 1,
            "profiles": [
                {"id": "old-sol", "cli": "codex", "model": "gpt-6.1-sol", "reasoning": "high",
                 "account": "codex-local", "deprecated": True, "replaced_by": "codex-sol-high"},
                {"id": "bad-agy", "cli": "agy", "model": "gemini-4-hydrogen-low", "reasoning": "high",
                 "account": "agy-local"},
                {"id": "good-h", "cli": "agy", "model": "gemini-4-hydrogen-low", "reasoning": "low",
                 "account": "agy-local"},
            ],
        }
        with patch.object(quota, "find_cli_executable", side_effect=lambda cli: cli if cli != "codex" else None):
            report = quota.diagnose_config_raw(raw, {}, self.now)
        self.assertEqual(report["summary"]["deprecated"], 1)
        self.assertEqual(report["summary"]["invalid"], 1)
        self.assertEqual(report["summary"]["healthy"], 1)

        cfg = self.load_profiles([
            {"id": "old-sol", "cli": "codex", "model": "gpt-6.1-sol", "reasoning": "high",
             "account": "codex-local", "deprecated": True, "replaced_by": "codex-sol-high"},
            {"id": "new-sol", "cli": "codex", "model": "gpt-6.2-sol", "reasoning": "high",
             "account": "codex-local"},
        ])
        with patch.object(quota, "find_cli_executable", side_effect=lambda cli: cli):
            res = quota.route(cfg, {}, "implement", "complex", now=self.now)
        self.assertEqual(res["selected"]["profile"], "new-sol")
        self.assertEqual(res["rejected"][0]["reasons"], ["deprecated-model"])
        self.assertEqual(res["rejected"][0]["replaced_by"], "codex-sol-high")

    def test_ranking_uses_builtin_and_task_overrides(self):
        self.config = self.load_profiles([
            {"cli": "cby", "model": "glm-5.3", "account": "personal"},
            {"cli": "cby", "model": "glm-5.3-flash", "account": "personal", "capabilities": {"review": 3}},
            {"cli": "pi", "provider": "local", "model": "experimental", "account": "work"},
        ])
        implemented = quota.rank_models(self.config, "implement")
        self.assertEqual([(model["capability"], model["source"]) for model in implemented],
                         [(2, "builtin"), (0, "unranked"), (0, "unranked")])
        self.assertEqual(quota.rank_models(self.config, "review")[0]["source"], "config")
        self.assertEqual(self.route("standard")["selected"]["model"], "glm-5.3")
        self.assertIsNone(self.route("complex")["selected"])

    def test_multiple_reasoning_levels_require_exact_selection(self):
        model = {"cli": "cby", "model": "glm-5.3", "account": "personal"}
        self.config = self.load_profiles([dict(model, reasoning="low"), dict(model, reasoning="high")])
        with self.assertRaisesRegex(ValueError, "多个匹配项"):
            quota.find_profile(self.config, "cby:glm-5.3")
        self.assertEqual(quota.find_profile(self.config, "cby:glm-5.3@high")["reasoning"], "high")
        self.assertIsNone(self.route("standard", exclude=["cby:glm-5.3"])["selected"])

    def test_cli_dry_run_does_not_create_state(self):
        with patch.object(quota, "model_commands", return_value={"binary": "agy", "start_args": []}):
            result = self.route("light")
        self.assertEqual(result["selected"]["watch_args"], ["--quota-model", "agy:gemini-4-hydrogen-low@low"])
        self.assertFalse(self.store.path.exists())


class TestWatchRecovery(unittest.TestCase):
    def test_short_429_honors_retry_after(self):
        limit = watch.detect_rate_limit_or_quota("Error code 429; Retry-After: 30")
        self.assertEqual(limit["limit_type"], "rate_limit")
        self.assertEqual(limit["duration_seconds"], 30)

    def test_resume_waits_for_confirmation_and_does_not_repeat_unknown_delivery(self):
        state = {"status": "probing"}
        args = SimpleNamespace(worker="w1")
        logger = logging.getLogger(__name__)
        receipt = SimpleNamespace(confirmed=False, delivered=False, delivery_state="unknown")
        with patch.object(watch, "deliver_and_confirm", return_value=receipt) as deliver:
            self.assertFalse(watch.resume_after_quota(["herdr"], args, state, "idle", logger))
            self.assertEqual(state["status"], "probing")
            self.assertFalse(watch.resume_after_quota(["herdr"], args, state, "idle", logger))
            self.assertTrue(watch.resume_after_quota(["herdr"], args, state, "working", logger))
            deliver.assert_called_once()
        self.assertEqual(state["status"], "running")
        self.assertNotIn("resume_delivery_pending", state)


if __name__ == "__main__":
    unittest.main()

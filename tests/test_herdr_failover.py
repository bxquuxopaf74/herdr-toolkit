#!/usr/bin/env python3
"""
Herdr Failover 安全加固 + 候选配置测试套件。

覆盖：
- 候选默认四级顺序（codex/cby/pi/agy）+ 显式 model/reasoning 档位
- 候选配置 schema 校验（版本升级、凭据禁止、未知 cli/reasoning blocked、异常 fail closed）
- 配置重载（安全点应用 + 版本记录）；用户配置与默认模板分离
- 模型/档位参数在探活与启动一致；argv 适配器（非任意 shell）
- 候选选择排除原主控自身 + 顺序降级
- 仅登记任务/新事件（首次基线防历史错误）/区分 429/503/额度耗尽
- nonce 探活 fail closed（反序回显防 prompt 回显伪阳性）
- 原主控恢复探活显式注册（无绑定 fail closed）
- 交还 ACK 唯一 epoch + 严格校验 + pane 真实 idle + 超时不唤醒 + 送达校验 + watch 转回
- 可重定位运行时 / Windows 路径 / Skill 迁移 / 无凭据泄漏 / 原 watch 回归

全部使用 unittest.mock，不触碰真实 CLI / 额度 / 云同步。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOOLKIT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLKIT_ROOT))
sys.path.insert(0, str(TOOLKIT_ROOT / "core"))

import herdr_failover as f  # noqa: E402


# ==============================================================================
# 测试辅助
# ==============================================================================

class StopLoop(Exception):
    pass


class FakeClock:
    def __init__(self, start: float = 1000000.0, limit: float = 1000000.0):
        self.t = start
        self.limit = start + limit

    def time(self):
        return self.t

    def sleep(self, sec):
        self.t += sec
        if self.t > self.limit:
            raise StopLoop()


def _cand(cid, cli="codebuddy", model="deepseek-v4-pro", provider=None, reasoning="high", enabled=True, order=1):
    return {"id": cid, "cli": cli, "model": model, "provider": provider, "reasoning": reasoning, "enabled": enabled, "order": order}


DEFAULT_CFG = {
    "schema_version": 1,
    "selection_policy": "order",
    "candidates": [
        _cand("codex", "codex", "gpt-6.2-sol", "custom", "high", True, 1),
        _cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 2),
        _cand("agy-neon", "agy", "gemini-4-neon-high", None, "high", True, 3),
        _cand("cby", "codebuddy", "deepseek-v4-pro", None, "high", True, 4),
        _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", "high", True, 5),
    ],
}


DEFAULT_LOOP_MOCKS = {
    "save_failover_state": None,  # 特殊处理
    "load_failover_state": lambda g: None,
    "load_candidate_config": lambda: (DEFAULT_CFG, "default"),
    "read_agent_output": lambda cmd, target, lines=40: "",
    "get_agent_info": lambda cmd, target: {"status": "idle", "data": {}},
    "infer_worker_cli_type": lambda *a, **k: "cby",
    "has_unfinished_work": lambda g, cmd: False,
    "load_unfinished_work": lambda g, cmd: {"tasks": [], "pending_messages": []},
    "select_backup_cli": lambda candidates, self_type, logger: (None, None),
    "create_failover_tab": lambda *a, **k: "w0:p9",
    "build_start_command_string": lambda b, args: " ".join([b] + args),
    "run_cli_in_pane": lambda *a, **k: True,
    "wait_for_pane_ready": lambda *a, **k: True,
    "send_prompt_to_pane": lambda *a, **k: True,
    "transfer_watch_listeners": lambda *a, **k: 0,
    "probe_coordinator_recovery": lambda *a, **k: False,
    "collect_worker_list": lambda *a, **k: [],
    "get_handoff_file": lambda g, epoch: "/nonexistent/handoff.json",
    "get_coordinator_binding": lambda *a, **k: {"workspace": None, "cwd": None, "session": None},
    "record_message": lambda *a, **k: True,
    "message_id_for": lambda *a, **k: "m1",
    "build_handover_prompt": lambda **k: "HANDOVER",
    "build_handback_prompt": lambda *a, **k: "HANDBACK",
    "build_recovery_notification": lambda *a, **k: "RECOVERY",
    "notify_original": lambda *a, **k: True,
}


def run_loop(overrides=None, *, dry_run=True, probe_interval=300, check_interval=45, handback_timeout=300,
             service_fault_window=600, service_fault_probes=3, limit=1000000.0):
    overrides = dict(overrides or {})
    args = argparse.Namespace(
        check_interval=check_interval, probe_interval=probe_interval,
        handback_timeout=handback_timeout, dry_run=dry_run,
        coordinator_cli_type=None, coordinator_model=None,
        coordinator_provider=None, coordinator_reasoning=None,
        service_fault_window=service_fault_window, service_fault_probes=service_fault_probes,
    )
    states: list[dict] = []
    rc = {"v": None}

    def fake_save(state):
        states.append(json.loads(json.dumps(state)))

    mocks = dict(DEFAULT_LOOP_MOCKS)
    mocks["save_failover_state"] = fake_save
    mocks.update(overrides)

    clock = FakeClock(limit=limit)
    with mock.patch.object(f.time, "time", side_effect=clock.time), \
         mock.patch.object(f.time, "sleep", side_effect=clock.sleep):
        stack = contextlib.ExitStack()
        with stack:
            for name, repl in mocks.items():
                stack.enter_context(mock.patch.object(f, name, repl))
            try:
                rc["v"] = f._run_failover_loop(args, ["herdr"], "w0:p1", "w0:p1", "grp", "/tmp/x.log", logging.getLogger("t"))
            except StopLoop:
                pass
    return states, rc["v"]


def quota_output():
    return "Error: individual quota reached, resets in 5h"


def clean_then_quota():
    """首次读取返回空（干净基线），之后返回额度耗尽（新事件）。"""
    n = {"c": 0}
    def inner(*a, **k):
        n["c"] += 1
        return quota_output() if n["c"] > 1 else ""
    return inner


# ==============================================================================
# 1. 候选默认四级顺序 + 显式模型/档位
# ==============================================================================

class TestCandidates(unittest.TestCase):
    def test_default_order_codex_agy_cby_pi(self):
        ids = [c["id"] for c in sorted(f.DEFAULT_CANDIDATES, key=lambda c: c["order"])]
        self.assertEqual(ids, ["codex", "agy", "agy-neon", "cby", "pi"])

    def test_default_models_verified(self):
        by_id = {c["id"]: c for c in f.DEFAULT_CANDIDATES}
        self.assertEqual(by_id["codex"]["model"], "gpt-6.2-sol")
        self.assertEqual(by_id["agy"]["model"], "gemini-4-carbon-high")
        self.assertEqual(by_id["agy-neon"]["model"], "gemini-4-neon-high")
        self.assertEqual(by_id["cby"]["model"], "deepseek-v4-pro")
        self.assertEqual(by_id["pi"]["model"], "claude-opus-4-6-thinking")
        # reasoning 档位均为 high
        for c in f.DEFAULT_CANDIDATES:
            self.assertEqual(c.get("reasoning"), "high")

    def test_build_commands_probe_start_consistent(self):
        """探活与启动使用同一 model/reasoning 档位参数；Agy 带档位模型名不传 --effort。"""
        for cand in f.DEFAULT_CANDIDATES:
            cmds = f.build_candidate_commands(cand)
            self.assertIsNotNone(cmds, f"候选 {cand['id']} 应可映射")
            probe = " ".join(cmds["probe_args"])
            start = " ".join(cmds["start_args"])
            self.assertIn(cand["model"].split("/")[-1], probe)
            self.assertIn(cand["model"].split("/")[-1], start)
            if cand.get("reasoning"):
                self.assertIn(cand["reasoning"], probe)
                self.assertIn(cand["reasoning"], start)
            if cand["cli"] == "agy" and f.agy_embedded_reasoning(cand["model"]):
                self.assertNotIn("--effort", cmds["probe_args"])
                self.assertNotIn("--effort", cmds["start_args"])
            if cand["cli"] == "codex":
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmds["probe_args"])
                self.assertIn("read-only", cmds["probe_args"])
                self.assertIn("--ephemeral", cmds["probe_args"])

    def test_legacy_schema_and_agy_tier_rules(self):
        legacy_cfg = {
            "schema_version": 1,
            "candidates": [
                _cand("codex", "codex", "gpt-6.1-sol", "custom", "high", True, 1),
                _cand("agy", "agy", "gemini-3.8-flash", "gemini", "high", True, 2),
            ],
        }
        ok, errs = f.validate_candidate_config(legacy_cfg)
        self.assertTrue(ok, errs)
        legacy_agy = f.build_candidate_commands(legacy_cfg["candidates"][1])
        self.assertIn("--effort", legacy_agy["start_args"])
        self.assertIn("high", legacy_agy["start_args"])

        tiered_agy_probe = f.build_coordinator_probe_spec("agy", "gemini-4-hydrogen-low", reasoning="low")
        self.assertIsNotNone(tiered_agy_probe)
        self.assertNotIn("--effort", tiered_agy_probe["args"])
        self.assertIn("--sandbox", tiered_agy_probe["args"])
        self.assertNotIn("--dangerously-skip-permissions", tiered_agy_probe["args"])

        # 带档位模型与矛盾 reasoning 一律 blocked
        self.assertIsNone(f.build_candidate_commands(_cand("bad-agy", "agy", "gemini-4-hydrogen-low", reasoning="high")))
        self.assertIsNone(f.build_coordinator_probe_spec("agy", "gemini-4-hydrogen-low", reasoning="high"))

    def test_unknown_cli_blocked(self):
        self.assertIsNone(f.build_candidate_commands(_cand("x", "nonexistent", "m")))

    def test_unknown_reasoning_blocked(self):
        """未知档位不静默降级，直接 blocked。"""
        self.assertIsNone(f.build_candidate_commands(_cand("x", "codebuddy", "deepseek-v4-pro", reasoning="ultra")))

    def test_missing_model_blocked(self):
        self.assertIsNone(f.build_candidate_commands({"id": "x", "cli": "codex"}))


# ==============================================================================
# 2. 配置 schema 校验 / 加载 / 重载
# ==============================================================================

class TestConfigSchema(unittest.TestCase):
    def test_validate_ok(self):
        ok, errs = f.validate_candidate_config(DEFAULT_CFG)
        self.assertTrue(ok, errs)

    def test_validate_rejects_credentials(self):
        cfg = {"schema_version": 1, "candidates": [{"id": "x", "cli": "codex", "model": "m", "api_key": "sk-abcdef1234567890"}]}
        ok, errs = f.validate_candidate_config(cfg)
        self.assertFalse(ok)
        self.assertTrue(any("凭据" in e for e in errs))

    def test_validate_rejects_unknown_cli(self):
        cfg = {"schema_version": 1, "candidates": [{"id": "x", "cli": "bogus", "model": "m"}]}
        ok, errs = f.validate_candidate_config(cfg)
        self.assertFalse(ok)

    def test_validate_rejects_future_schema(self):
        cfg = {"schema_version": 99, "candidates": [{"id": "x", "cli": "codex", "model": "m"}]}
        ok, errs = f.validate_candidate_config(cfg)
        self.assertFalse(ok)
        self.assertTrue(any("schema_version" in e for e in errs))

    def test_validate_rejects_unsupported_reasoning(self):
        cfg = {"schema_version": 1, "candidates": [{"id": "x", "cli": "codebuddy", "model": "m", "reasoning": "ultra"}]}
        ok, errs = f.validate_candidate_config(cfg)
        self.assertFalse(ok)

    def test_user_config_overrides_default(self):
        """本机用户配置优先于默认模板；无效用户配置回退默认。"""
        user_cfg = {"schema_version": 1, "candidates": [_cand("cby", "codebuddy", "deepseek-v4-pro", order=1)]}
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(user_cfg, tmp)
        tmp.close()
        try:
            with mock.patch.object(f, "get_user_config_path", return_value=Path(tmp.name)):
                cfg, source = f.load_candidate_config()
            self.assertEqual(source, "user")
            self.assertEqual(len(cfg["candidates"]), 1)
        finally:
            os.unlink(tmp.name)

    def test_invalid_user_config_falls_back_default(self):
        bad = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        bad.write('{"schema_version": 99, "candidates": []}')
        bad.close()
        try:
            with mock.patch.object(f, "get_user_config_path", return_value=Path(bad.name)):
                cfg, source = f.load_candidate_config()
            self.assertIn(source, ("default", "builtin"))
        finally:
            os.unlink(bad.name)

    def test_config_fingerprint_changes(self):
        a = {"schema_version": 1, "candidates": [{"id": "a", "cli": "codex", "model": "m"}]}
        b = {"schema_version": 1, "candidates": [{"id": "b", "cli": "codex", "model": "m"}]}
        self.assertNotEqual(f.config_fingerprint(a), f.config_fingerprint(b))

    def test_config_reload_at_safe_point_records_version(self):
        """monitoring 安全点重载配置并记录版本（仅 monitoring 应用）。"""
        cfg_a = {"schema_version": 1, "candidates": [{"id": "codex", "cli": "codex", "model": "m"}]}
        cfg_b = {"schema_version": 1, "candidates": [{"id": "cby", "cli": "codebuddy", "model": "m"}]}
        n = {"c": 0}
        def cfg_seq():
            n["c"] += 1
            return (cfg_b, "user") if n["c"] > 1 else (cfg_a, "default")
        states, rc = run_loop({
            "load_candidate_config": cfg_seq,
            "read_agent_output": lambda *a, **k: "",  # 无事件，保持监控
        }, dry_run=False, limit=200)
        reloaded = [s for s in states if s.get("config_reloaded_at")]
        self.assertTrue(reloaded, "应记录配置重载")
        self.assertEqual(reloaded[-1].get("config_version"), 1)
        self.assertEqual(reloaded[-1].get("config_source"), "user")


# ==============================================================================
# 3. 候选选择：排除原主控自身 + 顺序降级
# ==============================================================================

class TestCandidateSelection(unittest.TestCase):
    def test_self_exclusion(self):
        """排除原主控自身（防自己接替自己）。"""
        candidates = [
            _cand("codex", "codex", "gpt-6.1-sol", order=1),
            _cand("cby", "codebuddy", "deepseek-v4-pro", order=2),
        ]
        # 原主控是 codex，候选 codex 应被跳过
        with mock.patch.object(f, "probe_cli_with_nonce", return_value=True) as probe:
            selected, commands = f.select_backup_cli(candidates, "codex", logging.getLogger("t"))
        self.assertEqual(selected["id"], "cby")
        # 只应探活 cby（codex 被排除）
        self.assertEqual(probe.call_count, 1)

    def test_order_degradation_after_failure(self):
        """首个候选失败后顺序降级到下一个。"""
        candidates = [
            _cand("codex", "codex", "gpt-6.1-sol", order=1),
            _cand("cby", "codebuddy", "deepseek-v4-pro", order=2),
            _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", order=3),
        ]
        results = {"codex": False, "cby": False, "pi": True}
        def probe(binary, args, name, logger=None):
            return results.get(name, False)
        with mock.patch.object(f, "probe_cli_with_nonce", side_effect=probe):
            selected, commands = f.select_backup_cli(candidates, "agy", logging.getLogger("t"))
        self.assertEqual(selected["id"], "pi")

    def test_blocked_candidate_skipped(self):
        """未知档位候选被 blocked 跳过，不静默降级。"""
        candidates = [
            _cand("bad", "codebuddy", "deepseek-v4-pro", reasoning="ultra", order=1),
            _cand("cby", "codebuddy", "deepseek-v4-pro", reasoning="high", order=2),
        ]
        with mock.patch.object(f, "probe_cli_with_nonce", return_value=True):
            selected, commands = f.select_backup_cli(candidates, "codex", logging.getLogger("t"))
        self.assertEqual(selected["id"], "cby")


# ==============================================================================
# 4. 事件分类 / 指纹 / 脱敏
# ==============================================================================

class TestEventClassification(unittest.TestCase):
    def test_quota_exhausted(self):
        self.assertEqual(f.classify_event("individual quota reached, resets in 5h")["class"], "quota_exhausted")

    def test_rate_limit_short(self):
        self.assertEqual(f.classify_event("Error 429 Too Many Requests please wait 30s")["class"], "rate_limit_short")

    def test_service_unavailable(self):
        self.assertEqual(f.classify_event("503 Service Unavailable")["class"], "service_unavailable")

    def test_no_event(self):
        self.assertIsNone(f.classify_event("hello world"))

    def test_event_fingerprint_dedup(self):
        fp = f.event_fingerprint("id|codex|g", "quota_exhausted", "weekly")
        state = {"seen_events": []}
        self.assertTrue(f.is_new_event(state, fp))
        f.mark_event_seen(state, fp)
        self.assertFalse(f.is_new_event(state, fp))


class TestRedaction(unittest.TestCase):
    def test_redact_sk_key(self):
        self.assertNotIn("sk-7602cf409de74216b7998e0b402a8199", f.redact_secrets("key sk-7602cf409de74216b7998e0b402a8199 end"))

    def test_redact_bearer(self):
        self.assertNotIn("abcdefghijklmnop", f.redact_secrets("Authorization: Bearer abcdefghijklmnop"))

    def test_redact_env_key(self):
        self.assertNotIn("sk-abcdef1234567890", f.redact_secrets("GEMINI_API_KEY=sk-abcdef1234567890"))


# ==============================================================================
# 5. nonce 探活 fail closed（反序回显防 prompt 回显伪阳性）
# ==============================================================================

class TestNonceProbe(unittest.TestCase):
    def _mock_run(self, returncode, stdout, stderr=""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def test_prompt_does_not_contain_plain_nonce(self):
        nonce = "herdr-failover-probe-" + "a" * 32
        prompt = f.build_nonce_prompt(nonce)
        self.assertNotIn(nonce, prompt, "提示词不应含 nonce 原文（仅含其反序）")

    def test_probe_success_real_reverse(self):
        def fake_run(cmd, **kwargs):
            prompt = cmd[-1]
            # 模型真实回显 nonce 原文（= 反序后的结果）
            nonce = prompt.rsplit(": ", 1)[-1][::-1]
            return self._mock_run(0, nonce)
        with mock.patch.object(f, "find_cli_executable", return_value="/usr/bin/codebuddy"), \
             mock.patch.object(f.subprocess, "run", side_effect=fake_run):
            self.assertTrue(f.probe_cli_with_nonce("codebuddy", ["--model", "m", "-p"], "cby"))

    def test_probe_fail_prompt_echo_only(self):
        """stdout 仅回显 prompt（含 nonce 反序，不含 nonce 原文）→ 不判成功。"""
        def fake_run(cmd, **kwargs):
            return self._mock_run(0, cmd[-1])  # 回显整条 prompt
        with mock.patch.object(f, "find_cli_executable", return_value="/usr/bin/codebuddy"), \
             mock.patch.object(f.subprocess, "run", side_effect=fake_run):
            self.assertFalse(f.probe_cli_with_nonce("codebuddy", ["--model", "m", "-p"], "cby"))

    def test_probe_fail_nonzero_exit(self):
        def fake_run(cmd, **kwargs):
            return self._mock_run(1, "whatever")
        with mock.patch.object(f, "find_cli_executable", return_value="/usr/bin/codebuddy"), \
             mock.patch.object(f.subprocess, "run", side_effect=fake_run):
            self.assertFalse(f.probe_cli_with_nonce("codebuddy", ["--model", "m", "-p"], "cby"))

    def test_probe_fail_timeout(self):
        with mock.patch.object(f, "find_cli_executable", return_value="/usr/bin/codebuddy"), \
             mock.patch.object(f.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 30)):
            self.assertFalse(f.probe_cli_with_nonce("codebuddy", ["--model", "m", "-p"], "cby"))

    def test_probe_fail_quota_output(self):
        def fake_run(cmd, **kwargs):
            nonce = cmd[-1].rsplit(": ", 1)[-1][::-1]
            return self._mock_run(0, f"{nonce} individual quota reached")
        with mock.patch.object(f, "find_cli_executable", return_value="/usr/bin/codebuddy"), \
             mock.patch.object(f.subprocess, "run", side_effect=fake_run):
            self.assertFalse(f.probe_cli_with_nonce("codebuddy", ["--model", "m", "-p"], "cby"))


class TestCoordinatorRecoveryProbe(unittest.TestCase):
    def test_no_binding_fail_closed(self):
        """未显式注册原主控 provider/model → fail closed，不自动唤醒。"""
        self.assertFalse(f.probe_coordinator_recovery(None))

    def test_unknown_cli_type_fail_closed(self):
        self.assertIsNone(f.build_coordinator_probe_spec("generic", "m"))
        self.assertIsNone(f.build_coordinator_probe_spec("codex", None))
        self.assertIsNone(f.build_coordinator_probe_spec(None, "gpt-6.1-sol"))

    def test_registered_spec_uses_model(self):
        spec = f.build_coordinator_probe_spec("codex", "gpt-6.1-sol")
        self.assertIsNotNone(spec)
        self.assertIn("gpt-6.1-sol", spec["args"])


# ==============================================================================
# 6. 状态机触发
# ==============================================================================

class TestStateMachineTrigger(unittest.TestCase):
    def test_no_task_no_trigger(self):
        states, rc = run_loop({
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: False,
        }, dry_run=False, limit=200)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})

    def test_with_task_quota_triggers_confirm(self):
        states, rc = run_loop({
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, limit=200)
        self.assertIn("coordinator_down", {s["status"] for s in states})

    def test_first_baseline_historical_not_trigger(self):
        """首次读取（基线）即含额度耗尽 → 视为历史错误，不触发。"""
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: quota_output(),
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, limit=200)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})
        baselined = [s for s in states if s.get("baselined")]
        self.assertTrue(baselined)
        self.assertTrue(baselined[0].get("seen_events"), "基线应标记现存额度耗尽为历史错误")

    def test_rate_limit_does_not_trigger(self):
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "Error 429 Too Many Requests please wait",
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, limit=200)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})

    def test_service_unavailable_does_not_trigger(self):
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "503 Service Unavailable",
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, limit=200)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})

    def test_dedup_guard_respected(self):
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: quota_output(),
            "has_unfinished_work": lambda g, cmd: True,
            "is_new_event": lambda state, fp: False,
        }, dry_run=False, limit=200)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})


class TestStateMachineDryRun(unittest.TestCase):
    def test_dry_run_no_actual_takeover(self):
        states, rc = run_loop({
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": mock.Mock(side_effect=AssertionError("不应在 dry-run 调用")),
        }, dry_run=True, limit=2000)
        statuses = {s["status"] for s in states}
        self.assertIn("failover_active", statuses)
        self.assertIn("dry-run", states[-1].get("result_message", ""))


class TestStateMachineExecute(unittest.TestCase):
    def _execute_mocks(self, **extra):
        sel = lambda candidates, self_type, logger: (
            {"id": "cby", "model": "deepseek-v4-pro", "cli": "codebuddy"},
            {"binary": "codebuddy", "probe_args": [], "start_args": ["--model", "deepseek-v4-pro"]},
        )
        base = {
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": sel,
        }
        base.update(extra)
        return base

    def test_injection_failure_not_takeover(self):
        states, rc = run_loop(self._execute_mocks(send_prompt_to_pane=lambda *a, **k: False), dry_run=False, limit=5000)
        self.assertNotIn("recovery_detected", {s["status"] for s in states})
        self.assertTrue(any("注入失败" in s.get("detail", "") for s in states))

    def test_not_ready_not_takeover(self):
        states, rc = run_loop(self._execute_mocks(wait_for_pane_ready=lambda *a, **k: False), dry_run=False, limit=5000)
        self.assertNotIn("recovery_detected", {s["status"] for s in states})
        self.assertTrue(any("未就绪" in s.get("detail", "") for s in states))

    def test_backup_all_fail_no_takeover(self):
        states, rc = run_loop(self._execute_mocks(select_backup_cli=lambda c, s, l: (None, None)), dry_run=False, limit=5000)
        self.assertNotIn("recovery_detected", {s["status"] for s in states})


# ==============================================================================
# 7. 恢复交还双主控
# ==============================================================================

def _seq(values):
    it = iter(values)
    def inner(*a, **k):
        try:
            return next(it)
        except StopIteration:
            return False
    return inner


class TestHandback(unittest.TestCase):
    def _full_path_mocks(self, handoff_ok, recovery_values):
        sel = lambda candidates, self_type, logger: (
            {"id": "cby", "model": "deepseek-v4-pro", "cli": "codebuddy"},
            {"binary": "codebuddy", "probe_args": [], "start_args": ["--model", "deepseek-v4-pro"]},
        )
        return {
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": sel,
            "probe_coordinator_recovery": _seq(recovery_values),
            "validate_handoff_ack": lambda *a, **k: (True, "summary-ok") if handoff_ok else (False, ""),
            "confirm_backup_idle": lambda *a, **k: True,
        }

    def test_ack_success_wakes_original(self):
        notified = []
        mocks = self._full_path_mocks(True, [True, True])
        mocks["notify_original"] = lambda *a, **k: (notified.append(a) or True)
        mocks["transfer_watch_listeners"] = lambda *a, **k: 1
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        self.assertIn("exited", {s["status"] for s in states})
        self.assertEqual(rc, 0)
        self.assertTrue(notified, "应调用恢复通知")

    def test_ack_timeout_no_wake(self):
        notified = []
        mocks = self._full_path_mocks(False, [True, True])
        mocks["notify_original"] = lambda *a, **k: (notified.append(a) or True)
        mocks["transfer_watch_listeners"] = lambda *a, **k: 1
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=0, limit=500000)
        self.assertIn("handback_failed", {s["status"] for s in states})
        self.assertEqual(rc, 1)
        self.assertFalse(notified, "超时绝不唤醒原主控")

    def test_notify_failed_keeps_retryable(self):
        """恢复通知送达失败 → 不结束，保持可重试（不标 exited）。"""
        mocks = self._full_path_mocks(True, [True, True])
        mocks["notify_original"] = lambda *a, **k: False
        mocks["transfer_watch_listeners"] = lambda *a, **k: 1
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        self.assertIn("handback_pending", {s["status"] for s in states})
        self.assertNotIn("exited", {s["status"] for s in states})

    def test_watch_transfer_back_failed_keeps_retryable(self):
        mocks = self._full_path_mocks(True, [True, True])
        mocks["notify_original"] = lambda *a, **k: True
        mocks["transfer_watch_listeners"] = lambda *a, **k: -1
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        self.assertIn("handback_pending", {s["status"] for s in states})
        self.assertNotIn("exited", {s["status"] for s in states})

    def test_recovery_requires_two_consecutive(self):
        states, rc = run_loop(self._full_path_mocks(False, [True, False, False]),
                              dry_run=False, probe_interval=0, handback_timeout=0, limit=500000)
        self.assertNotIn("handback", {s["status"] for s in states})
        self.assertNotIn("exited", {s["status"] for s in states})


class TestHandoffAckValidation(unittest.TestCase):
    def _write(self, data, mtime=1000001.0):
        p = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(data, p)
        p.close()
        os.utime(p.name, (mtime, mtime))
        return p.name

    def test_valid_ack(self):
        path = self._write({"epoch": "e1", "backup_pane": "w0:p9", "original_session": "w0:p1", "stopped_dispatch": True, "summary": "done"})
        try:
            ok, summary = f.validate_handoff_ack(path, "e1", "w0:p9", "w0:p1", min_mtime=1000000.0)
        finally:
            os.unlink(path)
        self.assertTrue(ok)
        self.assertEqual(summary, "done")

    def test_wrong_epoch_rejected(self):
        path = self._write({"epoch": "OLD", "backup_pane": "w0:p9", "original_session": "w0:p1", "stopped_dispatch": True, "summary": "done"})
        try:
            ok, _ = f.validate_handoff_ack(path, "e1", "w0:p9", "w0:p1", min_mtime=1000000.0)
        finally:
            os.unlink(path)
        self.assertFalse(ok, "旧 epoch 的 ACK 不得通过")

    def test_missing_stopped_dispatch_rejected(self):
        path = self._write({"epoch": "e1", "backup_pane": "w0:p9", "original_session": "w0:p1", "summary": "done"})
        try:
            ok, _ = f.validate_handoff_ack(path, "e1", "w0:p9", "w0:p1", min_mtime=1000000.0)
        finally:
            os.unlink(path)
        self.assertFalse(ok)

    def test_empty_summary_rejected(self):
        path = self._write({"epoch": "e1", "backup_pane": "w0:p9", "original_session": "w0:p1", "stopped_dispatch": True, "summary": ""})
        try:
            ok, _ = f.validate_handoff_ack(path, "e1", "w0:p9", "w0:p1", min_mtime=1000000.0)
        finally:
            os.unlink(path)
        self.assertFalse(ok)

    def test_stale_mtime_rejected(self):
        path = self._write({"epoch": "e1", "backup_pane": "w0:p9", "original_session": "w0:p1", "stopped_dispatch": True, "summary": "done"}, mtime=1.0)
        try:
            ok, _ = f.validate_handoff_ack(path, "e1", "w0:p9", "w0:p1", min_mtime=1000000.0)
        finally:
            os.unlink(path)
        self.assertFalse(ok, "旧 ACK 文件（不新鲜）不得通过")


class TestBackupIdleConfirm(unittest.TestCase):
    def test_unknown_status_requires_pane_idle(self):
        """unknown 状态必须走 pane 真实 idle 确认，不能直接放行。"""
        with mock.patch.object(f, "get_agent_info", return_value={"status": "unknown", "data": {}}), \
             mock.patch.object(f, "get_pane_info", return_value={"agent_status": "working"}):
            self.assertFalse(f.confirm_backup_idle(["herdr"], "w0:p9"))

    def test_unknown_status_pane_idle_ok(self):
        with mock.patch.object(f, "get_agent_info", return_value={"status": "unknown", "data": {}}), \
             mock.patch.object(f, "get_pane_info", return_value={"agent_status": "idle"}):
            self.assertTrue(f.confirm_backup_idle(["herdr"], "w0:p9"))

    def test_working_status_not_idle(self):
        with mock.patch.object(f, "get_agent_info", return_value={"status": "working", "data": {}}):
            self.assertFalse(f.confirm_backup_idle(["herdr"], "w0:p9"))


# ==============================================================================
# 8. 转接 herdr-watch 监听
# ==============================================================================

class TestTransferWatchListeners(unittest.TestCase):
    def test_transfers_matching_coordinator(self):
        tasks = [
            {"task_id": "g__w1", "worker": "w1", "coordinator": "w0:p1", "coordinator_pane_id": "w0:p1", "group": "grp"},
            {"task_id": "g__w2", "worker": "w2", "coordinator": "other", "coordinator_pane_id": "other", "group": "grp"},
        ]
        saved = []
        with mock.patch.object(f, "list_all_tasks", return_value=tasks), \
             mock.patch.object(f, "save_task_state", side_effect=lambda t: saved.append(t.copy())):
            n = f.transfer_watch_listeners("grp", "w0:p1", "w0:p9", logging.getLogger("t"))
        self.assertEqual(n, 1)
        self.assertEqual(saved[0]["coordinator"], "w0:p9")


# ==============================================================================
# 9. 可重定位运行时与跨平台
# ==============================================================================

class TestRelocatableRuntime(unittest.TestCase):
    def test_runtime_mirror_consistency(self):
        core = (TOOLKIT_ROOT / "core" / "herdr_failover.py").read_bytes()
        skill = (TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts" / "herdr_failover.py").read_bytes()
        self.assertEqual(core, skill, "core/herdr_failover.py 与 skills 副本不一致")

    def test_template_mirror_consistency(self):
        core = (TOOLKIT_ROOT / "core" / "failover_config.template.json").read_bytes()
        skill = (TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts" / "failover_config.template.json").read_bytes()
        self.assertEqual(core, skill, "配置模板与 skills 副本不一致")

    def test_watch_dependency_mirror(self):
        core_watch = (TOOLKIT_ROOT / "core" / "herdr_watch.py").read_bytes()
        skill_watch = (TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts" / "herdr_watch.py").read_bytes()
        self.assertEqual(core_watch, skill_watch)

    def test_watch_original_mirror(self):
        core_watch = (TOOLKIT_ROOT / "core" / "herdr_watch.py").read_bytes()
        skill_watch = (TOOLKIT_ROOT / "skills" / "herdr-watch" / "scripts" / "herdr_watch.py").read_bytes()
        self.assertEqual(core_watch, skill_watch)

    def test_launcher_self_relative_no_fixed_path(self):
        for name in ("herdr-failover", "herdr-quota"):
            bash_launcher = (TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts" / name).read_text()
            self.assertIn("BASH_SOURCE", bash_launcher)
            self.assertIn(" -B ", bash_launcher)
            bash_code = "\n".join(l for l in bash_launcher.splitlines() if not l.strip().startswith("#"))
            self.assertNotIn("/home/", bash_code)
            self.assertNotIn("C:\\Users", bash_code)
            cmd_launcher = (TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts" / f"{name}.cmd").read_text()
            self.assertIn("%~dp0", cmd_launcher)
            self.assertIn("py -3", cmd_launcher)
            self.assertIn(" -B ", cmd_launcher)
            cmd_code = "\n".join(l for l in cmd_launcher.splitlines() if not l.strip().lower().startswith("rem"))
            self.assertNotIn("C:\\Users\\20636", cmd_code)
            self.assertNotIn("Y:\\", cmd_code)
        bin_quota_cmd = (TOOLKIT_ROOT / "bin" / "herdr-quota.cmd").read_text()
        self.assertIn("%~dp0", bin_quota_cmd)
        self.assertIn("py -3", bin_quota_cmd)
        self.assertIn("herdr_quota.py", bin_quota_cmd)

    def test_cmd_launcher_documents_prerequisites(self):
        scripts = TOOLKIT_ROOT / "skills" / "herdr-failover" / "scripts"
        for name in ("herdr-failover.cmd", "herdr-quota.cmd"):
            with self.subTest(launcher=name):
                cmd_launcher = (scripts / name).read_text(encoding="ascii")
                self.assertIn("Python 3.9", cmd_launcher)
                self.assertIn("cc-switch distributes the skill files only", cmd_launcher)

    def test_windows_build_start_command_quoting(self):
        with mock.patch("herdr_failover.sys.platform", "win32"):
            cmd = f.build_start_command_string("C:\\Program Files\\My CLI\\codex.exe", ["-m", "gpt-6.1-sol"])
        self.assertIn('"C:\\Program Files\\My CLI\\codex.exe"', cmd)

    def test_group_path_sanitization(self):
        path = f.get_failover_state_file("order service / 中文:test*")
        self.assertNotIn("/", path.name)
        self.assertNotIn(":", path.name)
        self.assertNotIn("*", path.name)

    def test_lock_file_under_base_state(self):
        self.assertEqual(f.get_failover_lock_file().name, "herdr_failover.lock")

    def test_skill_migration_independent_run(self):
        tmp = tempfile.mkdtemp(prefix="failover-migrate-")
        try:
            dest = Path(tmp) / "herdr-failover"
            shutil.copytree(
                TOOLKIT_ROOT / "skills" / "herdr-failover", dest,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            launcher = dest / "scripts" / "herdr-failover"
            r = subprocess.run([str(launcher), "--help"], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("herdr-failover", r.stdout)
            r2 = subprocess.run([str(launcher), "ps"], capture_output=True, text=True, timeout=30)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            # 迁移后 config show 也应可用（模板随包分发，且触发 herdr_watch/herdr_quota 模块 import）
            r3 = subprocess.run([str(launcher), "config", "show"], capture_output=True, text=True, timeout=30)
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("gpt-6.2-sol", r3.stdout)
            quota_launcher = dest / "scripts" / "herdr-quota"
            rq = subprocess.run([str(quota_launcher), "--help"], capture_output=True, text=True, timeout=30)
            self.assertEqual(rq.returncode, 0, rq.stderr)
            rq2 = subprocess.run(
                [str(quota_launcher), "--config", str(dest / "scripts" / "quota_config.template.json"),
                 "--state", str(Path(tmp) / "nonexistent.sqlite3"),
                 "route", "--dry-run", "--task", "implement", "--difficulty", "standard"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertIn(rq2.returncode, (0, 1), rq2.stderr)
            self.assertIn("candidates", rq2.stdout)
            rq3 = subprocess.run([str(quota_launcher), "diagnose"], capture_output=True, text=True, timeout=30)
            self.assertIn(rq3.returncode, (0, 1))
            self.assertIn("gemini-4-hydrogen-low", rq3.stdout)
            # 随包启动器运行后不得产生 __pycache__ 或 .pyc
            self.assertEqual(list(dest.rglob("__pycache__")), [])
            self.assertEqual(list(dest.rglob("*.pyc")), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_clean_bundle_smoke_launchers_then_package_check(self):
        """干净包副本先执行随包 quota/failover（含 import 的子命令），再执行 package_failover.py --check 仍须通过。"""
        tmp = tempfile.mkdtemp(prefix="toolkit-smoke-")
        try:
            tk = Path(tmp) / "toolkit"
            shutil.copytree(TOOLKIT_ROOT / "core", tk / "core", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copytree(TOOLKIT_ROOT / "scripts", tk / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copytree(TOOLKIT_ROOT / "skills", tk / "skills", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

            failover_bin = tk / "skills" / "herdr-failover" / "scripts" / "herdr-failover"
            quota_bin = tk / "skills" / "herdr-failover" / "scripts" / "herdr-quota"

            r1 = subprocess.run([str(failover_bin), "config", "show"], capture_output=True, text=True, timeout=30)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = subprocess.run(
                [str(quota_bin), "--config", str(tk / "skills" / "herdr-failover" / "scripts" / "quota_config.template.json"),
                 "--state", str(Path(tmp) / "smoke.sqlite3"),
                 "route", "--dry-run", "--task", "read", "--difficulty", "light"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertIn(r2.returncode, (0, 1), r2.stderr)
            r3 = subprocess.run([sys.executable, str(tk / "scripts" / "package_failover.py"), "--check"],
                                capture_output=True, text=True, timeout=30)
            self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
            self.assertEqual(list((tk / "skills").rglob("__pycache__")), [])

            # 校验 --check 严格拒绝 __pycache__ 并给出安全清理提示，--clean-cache 仅清缓存不删非缓存文件
            cache_dir = tk / "skills" / "herdr-failover" / "scripts" / "__pycache__"
            cache_dir.mkdir()
            (cache_dir / "dummy.cpython-312.pyc").write_bytes(b"pyc")
            r4 = subprocess.run([sys.executable, str(tk / "scripts" / "package_failover.py"), "--check"],
                                capture_output=True, text=True, timeout=30)
            self.assertEqual(r4.returncode, 1)
            self.assertIn("--clean-cache", r4.stdout)
            r5 = subprocess.run([sys.executable, str(tk / "scripts" / "package_failover.py"), "--clean-cache"],
                                capture_output=True, text=True, timeout=30)
            self.assertEqual(r5.returncode, 0, r5.stderr)
            r6 = subprocess.run([sys.executable, str(tk / "scripts" / "package_failover.py"), "--check"],
                                capture_output=True, text=True, timeout=30)
            self.assertEqual(r6.returncode, 0, r6.stdout + r6.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_no_credential_leak_in_sync_package(self):
        skill_dir = TOOLKIT_ROOT / "skills" / "herdr-failover"
        for p in skill_dir.rglob("*"):
            if not p.is_file():
                continue
            self.assertNotIn(p.suffix, (".log", ".jsonl"), f"发现日志/会话文件: {p}")
            content = p.read_text(encoding="utf-8", errors="replace")
            self.assertIsNone(re.search(r"sk-[A-Za-z0-9\-_]{20,}", content), f"发现疑似 API Key 泄漏: {p}")

    def test_package_check_script_passes(self):
        r = subprocess.run([sys.executable, str(TOOLKIT_ROOT / "scripts" / "package_failover.py"), "--check"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_bin_wrapper_no_hardcoded_path(self):
        content = (TOOLKIT_ROOT / "bin" / "herdr-failover").read_text()
        self.assertNotIn("/mnt/c/Users/20636", content)
        self.assertNotIn("C:\\Users\\20636", content)
        self.assertIn("$HOME", content)

    def test_install_sh_no_hardcoded_failover_path(self):
        content = (TOOLKIT_ROOT / "scripts" / "install.sh").read_text()
        self.assertNotIn("C:/Users/20636", content)
        self.assertNotIn("/mnt/c/Users/20636", content)
        self.assertIn("bin/herdr-failover", content)
        # 既有 herdr-watch 入口仍使用变量路径（未被覆盖为硬编码）
        self.assertIn('cp -f "$TOOLKIT_ROOT/bin/herdr-watch" "$HOME/.local/bin/herdr-watch"', content)


# ==============================================================================
# 10. 原 herdr-watch 回归
# ==============================================================================

class TestWatchRegression(unittest.TestCase):
    def test_original_watch_suite_still_passes(self):
        r = subprocess.run([sys.executable, str(TOOLKIT_ROOT / "tests" / "test_herdr_suite.py")], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


# ==============================================================================
# 11. 持续 429/503 故障确证（通道阻断）
# ==============================================================================

class TestServiceFaultSustained(unittest.TestCase):
    def test_sustained_503_triggers_channel_blocked(self):
        """持续 503（达到窗口+次数）→ 通道阻断接管。"""
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "503 Service Unavailable",
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, service_fault_window=0, service_fault_probes=2, limit=300)
        self.assertIn("coordinator_down", {s["status"] for s in states})

    def test_short_503_fluctuation_no_trigger(self):
        """单次/短 503 波动 → 不触发（未达阈值）。"""
        outputs = iter(["503 Service Unavailable", "503 Service Unavailable", "", "", "", ""])
        def out(*a, **k):
            try:
                return next(outputs)
            except StopIteration:
                return ""
        states, rc = run_loop({
            "read_agent_output": out,
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, service_fault_window=0, service_fault_probes=3, limit=300)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})

    def test_sustained_503_no_task_no_trigger(self):
        """持续 503 但无已登记任务 → 不切换。"""
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "503 Service Unavailable",
            "has_unfinished_work": lambda g, cmd: False,
        }, dry_run=False, service_fault_window=0, service_fault_probes=2, limit=300)
        self.assertNotIn("coordinator_down", {s["status"] for s in states})

    def test_sustained_429_triggers(self):
        """持续 429 → 通道阻断接管。"""
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "Error 429 Too Many Requests please wait",
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, service_fault_window=0, service_fault_probes=2, limit=300)
        self.assertIn("coordinator_down", {s["status"] for s in states})

    def test_channel_blocked_confirm_passes(self):
        """通道阻断二次确认（503）后进入 failover_active。"""
        states, rc = run_loop({
            "read_agent_output": lambda *a, **k: "503 Service Unavailable",
            "has_unfinished_work": lambda g, cmd: True,
        }, dry_run=False, service_fault_window=0, service_fault_probes=1, limit=400)
        self.assertIn("failover_active", {s["status"] for s in states})


# ==============================================================================
# 12. 恢复探针 provider/reasoning 绑定 + Codex 安全探活
# ==============================================================================

class TestCoordinatorProbeBinding(unittest.TestCase):
    def test_codex_probe_binds_provider_reasoning(self):
        spec = f.build_coordinator_probe_spec("codex", "gpt-6.1-sol", "custom", "high")
        self.assertIsNotNone(spec)
        joined = " ".join(spec["args"])
        self.assertIn("gpt-6.1-sol", joined)
        self.assertIn("model_provider", joined)  # 绑定 provider，不默认全局
        self.assertIn("high", joined)  # 绑定 reasoning

    def test_codex_probe_no_dangerously_bypass(self):
        spec = f.build_coordinator_probe_spec("codex", "gpt-6.1-sol", "custom", "high")
        self.assertIsNotNone(spec)
        joined = " ".join(spec["args"])
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", joined)
        self.assertIn("-s", spec["args"])
        self.assertIn("read-only", spec["args"])
        self.assertIn("--json", spec["args"])

    def test_pi_provider_combined_model(self):
        spec = f.build_coordinator_probe_spec("pi", "claude-opus-4-6-thinking", "gemini", "high")
        joined = " ".join(spec["args"])
        self.assertIn("gemini/claude-opus-4-6-thinking", joined)

    def test_unknown_reasoning_blocked(self):
        self.assertIsNone(f.build_coordinator_probe_spec("codex", "gpt-6.1-sol", "custom", "ultra"))

    def test_diagnose_returns_reason(self):
        self.assertIsNotNone(f.diagnose_coordinator_probe(None, None, None, None))
        self.assertIsNotNone(f.diagnose_coordinator_probe("codex", "gpt-6.1-sol", None, "ultra"))
        self.assertIsNone(f.diagnose_coordinator_probe("codex", "gpt-6.1-sol", "custom", "high"))


# ==============================================================================
# 13. 交还顺序（先转 watch 再通知一次）
# ==============================================================================

class TestHandbackOrder(unittest.TestCase):
    def _sel(self):
        return lambda candidates, self_type, logger: (
            {"id": "cby", "model": "deepseek-v4-pro", "cli": "codebuddy"},
            {"binary": "codebuddy", "probe_args": [], "start_args": ["--model", "deepseek-v4-pro"]},
        )

    def _mocks(self, recovery_values=(True, True)):
        return {
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": self._sel(),
            "probe_coordinator_recovery": _seq(recovery_values),
            "validate_handoff_ack": lambda *a, **k: (True, "summary-ok"),
            "confirm_backup_idle": lambda *a, **k: True,
        }

    def test_transfer_before_notify_once(self):
        order = []
        mocks = self._mocks()
        mocks["transfer_watch_listeners"] = lambda *a, **k: (order.append("transfer") or 1)
        mocks["notify_original"] = lambda *a, **k: (order.append("notify") or True)
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        self.assertIn("exited", {s["status"] for s in states})
        self.assertLess(order.index("transfer"), order.index("notify"), "应先转 watch 再通知")
        self.assertEqual(order.count("notify"), 1, "恢复通知只发一次")

    def test_two_phase_persisted_markers(self):
        mocks = self._mocks()
        mocks["transfer_watch_listeners"] = lambda *a, **k: 1
        mocks["notify_original"] = lambda *a, **k: True
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        exited = [s for s in states if s.get("status") == "exited"][-1]
        self.assertTrue(exited.get("handback_watch_transferred"))
        self.assertTrue(exited.get("handback_notified"))

    def test_transfer_fail_skips_notify(self):
        notified = []
        mocks = self._mocks()
        mocks["transfer_watch_listeners"] = lambda *a, **k: -1  # 转回失败
        mocks["notify_original"] = lambda *a, **k: (notified.append(a) or True)
        states, rc = run_loop(mocks, dry_run=False, probe_interval=0, handback_timeout=300, limit=500000)
        self.assertIn("handback_pending", {s["status"] for s in states})
        self.assertFalse(notified, "watch 未转回时不得通知原主控")


# ==============================================================================
# 14. 任务注销
# ==============================================================================

class TestDeregisterTask(unittest.TestCase):
    def test_register_then_deregister(self):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        tmp.close()
        try:
            with mock.patch.object(f, "get_task_manifest_path", return_value=Path(tmp.name)):
                f.register_task("grp", "t1", "w1", "desc")
                self.assertTrue(f.deregister_task("grp", "t1"))
                self.assertFalse(f.deregister_task("grp", "t1"))  # 已不存在
        finally:
            os.unlink(tmp.name)


# ==============================================================================
# 15. Quota 集成路由、候选耗尽接续与在途热重载保护
# ==============================================================================

class TestFailoverQuotaIntegration(unittest.TestCase):
    def setUp(self):
        import herdr_quota as quota
        self.quota = quota
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.qcfg_path = TOOLKIT_ROOT / "core" / "quota_config.template.json"
        self.qdb_path = self.root / "quota.sqlite3"
        self.store = quota.QuotaStore(self.qdb_path)
        self.qcfg, _ = quota.load_config(self.qcfg_path)

    def test_order_policy_skips_cooling_and_deprecated_keeps_unknown_usable(self):
        agy_carbon = self.quota.find_profile(self.qcfg, "agy:gemini-4-carbon-high")
        self.store.record(agy_carbon, "unknown", "cooldown", source="watch", until=time.time() + 600)
        candidates = [
            {"id": "old-codex", "cli": "codex", "model": "gpt-6.1-sol", "reasoning": "high",
             "deprecated": True, "replaced_by": "codex", "enabled": True, "order": 1},
            _cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 2),
            _cand("agy-neon", "agy", "gemini-4-neon-high", None, "high", True, 3),
        ]
        probed = []
        def fake_probe(binary, args, name, logger=None):
            probed.append(name)
            return True
        with mock.patch.object(f, "probe_cli_with_nonce", side_effect=fake_probe):
            sel, _ = f.select_backup_cli(
                candidates, "codex", logging.getLogger("t"),
                selection_policy="order",
                quota_config_path=self.qcfg_path,
                quota_state_path=self.qdb_path,
            )
        self.assertEqual(sel["id"], "agy-neon")

    def test_quota_policy_never_falls_back_to_rejected_or_unrouted_candidates(self):
        """显式 quota 模式：eligible 不可用/失败时绝不回退或探活被拒绝（能力不足/停用/保留额度）或未入选候选。"""
        custom_qcfg = json.loads(self.qcfg_path.read_text(encoding="utf-8"))
        for p in custom_qcfg["profiles"]:
            if p["id"] == "agy-carbon-high":
                p["enabled"] = False
        custom_path = self.root / "quota_strict.json"
        custom_path.write_text(json.dumps(custom_qcfg), encoding="utf-8")

        # codex-local 低于 20% 保留线 -> non-complex 被保留，而我们测试 difficulty="complex" 下唯一 eligible(codex) 探活失败：
        # 其余候选分别是：能力不足(hydrogen-low)、停用(agy-carbon)、未在 quota_config 中(pi)。
        candidates = [
            _cand("agy-light", "agy", "gemini-4-hydrogen-low", None, "low", True, 1),
            _cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 2),
            _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", "high", True, 3),
            _cand("codex", "codex", "gpt-6.2-sol", "custom", "high", True, 4),
        ]
        probed = []
        def fail_probe(binary, args, name, logger=None):
            probed.append(name)
            return False

        with mock.patch.object(self.quota, "find_cli_executable", side_effect=lambda c: c), \
             mock.patch.object(f, "probe_cli_with_nonce", side_effect=fail_probe):
            sel, cmds = f.select_backup_cli(
                candidates, "cby", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=custom_path,
                quota_state_path=self.qdb_path,
                task="implement",
                difficulty="complex",
            )
        self.assertIsNone(sel)
        self.assertIsNone(cmds)
        # 只探活了 eligible 的 codex；绝不探活能力不足/停用/未入选候选！
        self.assertEqual(probed, ["codex"])

        # 再测 standard 难度下 codex 因 pool<=20 被 reserved-for-complex 拒绝，且所有其他候选不匹配或不可用 -> 绝不探活 codex！
        self.store.record(self.quota.find_profile(self.qcfg, "cxd:gpt-6.2-sol"), "pool", "day", remaining=15, source="manual")
        probed.clear()
        standard_cands = [
            _cand("codex", "codex", "gpt-6.2-sol", "custom", "high", True, 1),
            _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", "high", True, 2),
        ]
        with mock.patch.object(self.quota, "find_cli_executable", side_effect=lambda c: c), \
             mock.patch.object(f, "probe_cli_with_nonce", side_effect=fail_probe):
            sel2, cmds2 = f.select_backup_cli(
                standard_cands, "cby", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=custom_path,
                quota_state_path=self.qdb_path,
                task="implement",
                difficulty="standard",
            )
        self.assertIsNone(sel2)
        self.assertIsNone(cmds2)
        self.assertEqual(probed, [])

    def test_quota_policy_fails_closed_when_config_unavailable(self):
        """显式 quota 模式下若 quota_config 不可用，直接 fail closed，不回退手动顺序。"""
        missing_cfg = self.root / "missing_quota.json"
        probed = []
        with mock.patch.object(f, "probe_cli_with_nonce", side_effect=lambda *a, **k: probed.append(a[2]) or True):
            sel, cmds = f.select_backup_cli(
                [_cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 1)],
                "codex", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=missing_cfg,
                quota_state_path=self.qdb_path,
            )
        self.assertIsNone(sel)
        self.assertIsNone(cmds)
        self.assertEqual(probed, [])
        self.assertEqual(probed, ["agy-neon"])

    def test_quota_policy_routes_complex_with_confirmed_balance_priority(self):
        # Set equal priority in custom quota config so known expiring balance on neon wins over unknown carbon.
        custom_qcfg = json.loads(self.qcfg_path.read_text(encoding="utf-8"))
        for p in custom_qcfg["profiles"]:
            if p["id"] in ("agy-carbon-high", "agy-neon-high"):
                p["priority"] = 30
                p["weight"] = 1
        custom_path = self.root / "quota_custom.json"
        custom_path.write_text(json.dumps(custom_qcfg), encoding="utf-8")
        neon = self.quota.find_profile(self.qcfg, "agy:gemini-4-neon-high")
        self.store.record(neon, "model", "daily", remaining=55, source="manual", until=time.time() + 600)

        candidates = [
            _cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 1),
            _cand("agy-neon", "agy", "gemini-4-neon-high", None, "high", True, 2),
        ]
        with mock.patch.object(self.quota, "find_cli_executable", side_effect=lambda c: c), \
             mock.patch.object(f, "probe_cli_with_nonce", return_value=True):
            sel, _ = f.select_backup_cli(
                candidates, "codex", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=custom_path,
                quota_state_path=self.qdb_path,
            )
        self.assertEqual(sel["id"], "agy-neon")

    def test_quota_policy_never_falls_back_to_rejected_or_unrouted_candidates(self):
        """显式 quota 模式：eligible 不可用/失败时绝不回退或探活被拒绝（能力不足/停用/保留额度）或未入选候选。"""
        custom_qcfg = json.loads(self.qcfg_path.read_text(encoding="utf-8"))
        for p in custom_qcfg["profiles"]:
            if p["id"] == "agy-carbon-high":
                p["enabled"] = False
        custom_path = self.root / "quota_strict.json"
        custom_path.write_text(json.dumps(custom_qcfg), encoding="utf-8")

        # codex-local 低于 20% 保留线 -> non-complex 被保留，而我们测试 difficulty="complex" 下唯一 eligible(codex) 探活失败：
        # 其余候选分别是：能力不足(hydrogen-low)、停用(agy-carbon)、未在 quota_config 中(pi)。
        candidates = [
            _cand("agy-light", "agy", "gemini-4-hydrogen-low", None, "low", True, 1),
            _cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 2),
            _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", "high", True, 3),
            _cand("codex", "codex", "gpt-6.2-sol", "custom", "high", True, 4),
        ]
        probed = []
        def fail_probe(binary, args, name, logger=None):
            probed.append(name)
            return False

        with mock.patch.object(self.quota, "find_cli_executable", side_effect=lambda c: c), \
             mock.patch.object(f, "probe_cli_with_nonce", side_effect=fail_probe):
            sel, cmds = f.select_backup_cli(
                candidates, "cby", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=custom_path,
                quota_state_path=self.qdb_path,
                task="implement",
                difficulty="complex",
            )
        self.assertIsNone(sel)
        self.assertIsNone(cmds)
        # 只探活了 eligible 的 codex；绝不探活能力不足/停用/未入选候选！
        self.assertEqual(probed, ["codex"])

        # 再测 standard 难度下 codex 因 pool<=20 被 reserved-for-complex 拒绝，且所有其他候选不匹配或不可用 -> 绝不探活 codex！
        self.store.record(self.quota.find_profile(self.qcfg, "cxd:gpt-6.2-sol"), "pool", "day", remaining=15, source="manual")
        probed.clear()
        standard_cands = [
            _cand("codex", "codex", "gpt-6.2-sol", "custom", "high", True, 1),
            _cand("pi", "pi", "claude-opus-4-6-thinking", "gemini", "high", True, 2),
        ]
        with mock.patch.object(self.quota, "find_cli_executable", side_effect=lambda c: c), \
             mock.patch.object(f, "probe_cli_with_nonce", side_effect=fail_probe):
            sel2, cmds2 = f.select_backup_cli(
                standard_cands, "cby", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=custom_path,
                quota_state_path=self.qdb_path,
                task="implement",
                difficulty="standard",
            )
        self.assertIsNone(sel2)
        self.assertIsNone(cmds2)
        self.assertEqual(probed, [])

    def test_quota_policy_fails_closed_when_config_unavailable(self):
        """显式 quota 模式下若 quota_config 不可用，直接 fail closed，不回退手动顺序。"""
        missing_cfg = self.root / "missing_quota.json"
        probed = []
        with mock.patch.object(f, "probe_cli_with_nonce", side_effect=lambda *a, **k: probed.append(a[2]) or True):
            sel, cmds = f.select_backup_cli(
                [_cand("agy", "agy", "gemini-4-carbon-high", None, "high", True, 1)],
                "codex", logging.getLogger("t"),
                selection_policy="quota",
                quota_config_path=missing_cfg,
                quota_state_path=self.qdb_path,
            )
        self.assertIsNone(sel)
        self.assertIsNone(cmds)
        self.assertEqual(probed, [])

    def test_backup_exhausted_switches_only_with_registered_tasks(self):
        # 1) With registered tasks: backup pane goes clean -> quota exhausted -> switches to next candidate.
        reads = {"w0:p1": ["", quota_output(), quota_output()], "w0:p9": ["", quota_output(), quota_output()]}
        def read_by_target(cmd, target, lines=40):
            seq = reads.get(target, [""])
            return seq.pop(0) if len(seq) > 1 else seq[0]

        selected_seq = []
        def fake_select(candidates, self_type, logger, **kwargs):
            ex = set(kwargs.get("exclude_ids", ()))
            if "agy" not in ex:
                selected_seq.append("agy")
                return _cand("agy", "agy", "gemini-4-carbon-high"), {"binary": "agy", "probe_args": [], "start_args": ["--model", "gemini-4-carbon-high"]}
            selected_seq.append("cby")
            return _cand("cby", "codebuddy", "deepseek-v4-pro"), {"binary": "codebuddy", "probe_args": [], "start_args": ["--model", "deepseek-v4-pro"]}

        tab_seq = iter(["w0:p9", "w0:p10"])
        states, _ = run_loop({
            "read_agent_output": read_by_target,
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": fake_select,
            "create_failover_tab": lambda *a, **k: next(tab_seq, "w0:p11"),
        }, dry_run=False, probe_interval=300, check_interval=10, limit=500)
        self.assertEqual(selected_seq, ["agy", "cby"])
        self.assertTrue(any((s.get("backup_cli") or {}).get("name") == "cby" for s in states))

        # 2) Without registered tasks once backup is running: backup exhaustion must NOT switch.
        reads2 = {"w0:p1": ["", quota_output(), quota_output()], "w0:p9": ["", quota_output(), quota_output()]}
        def read_by_target2(cmd, target, lines=40):
            seq = reads2.get(target, [""])
            return seq.pop(0) if len(seq) > 1 else seq[0]

        has_work_calls = {"n": 0}
        def work_then_empty(g, cmd):
            has_work_calls["n"] += 1
            return has_work_calls["n"] == 1

        selected_seq2 = []
        def fake_select2(candidates, self_type, logger, **kwargs):
            selected_seq2.append("agy")
            return _cand("agy", "agy", "gemini-4-carbon-high"), {"binary": "agy", "probe_args": [], "start_args": ["--model", "gemini-4-carbon-high"]}

        states2, _ = run_loop({
            "read_agent_output": read_by_target2,
            "has_unfinished_work": work_then_empty,
            "select_backup_cli": fake_select2,
        }, dry_run=False, probe_interval=300, check_interval=10, limit=500)
        self.assertEqual(selected_seq2, ["agy"])

    def test_hot_reload_does_not_affect_inflight_backup(self):
        cfg_a = {"schema_version": 1, "candidates": [_cand("agy", "agy", "gemini-4-carbon-high", order=1)]}
        cfg_b = {"schema_version": 1, "candidates": [_cand("cby", "codebuddy", "deepseek-v4-pro", order=1)]}
        n = {"c": 0}
        def cfg_seq():
            n["c"] += 1
            return (cfg_a, "default") if n["c"] <= 3 else (cfg_b, "user")

        def sel(candidates, self_type, logger):
            return candidates[0], {"binary": "agy", "probe_args": [], "start_args": ["--model", "gemini-4-carbon-high"]}

        states, _ = run_loop({
            "load_candidate_config": cfg_seq,
            "read_agent_output": clean_then_quota(),
            "has_unfinished_work": lambda g, cmd: True,
            "select_backup_cli": sel,
        }, dry_run=False, probe_interval=300, check_interval=10, limit=500)
        recovery_states = [s for s in states if s.get("status") == "recovery_detected"]
        self.assertTrue(recovery_states)
        for s in recovery_states:
            self.assertEqual((s.get("backup_cli") or {}).get("name"), "agy")


if __name__ == "__main__":
    unittest.main()

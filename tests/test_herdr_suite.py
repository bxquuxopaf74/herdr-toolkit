#!/usr/bin/env python3
"""Automated validation tests for Herdr Toolkit."""

import os
import re
import sys
import unittest
from pathlib import Path

TOOLKIT_ROOT = Path(__file__).resolve().parent.parent


class TestHerdrToolkit(unittest.TestCase):
    def test_directory_structure(self):
        """Ensure all required directories exist."""
        required_dirs = [
            "core",
            "hooks",
            "wrappers",
            "bin",
            "skills/herdr-agent-runner",
            "skills/herdr-watch",
            "scripts",
            "docs",
            "tests",
        ]
        for rel_path in required_dirs:
            p = TOOLKIT_ROOT / rel_path
            self.assertTrue(p.is_dir(), f"Missing required directory: {rel_path}")

    def test_core_scripts_syntax(self):
        """Ensure core python files can be compiled without syntax errors."""
        core_files = [
            TOOLKIT_ROOT / "core" / "herdr_watch.py",
            TOOLKIT_ROOT / "core" / "herdr_sync_names.py",
        ]
        for f in core_files:
            self.assertTrue(f.is_file(), f"Missing core file: {f.name}")
            source = f.read_text(encoding="utf-8")
            compile(source, str(f), "exec")

    def test_wrappers_present(self):
        """Ensure all expected wrappers exist and contain bypass logic."""
        expected_wrappers = {
            "codex": "--dangerously-bypass-approvals-and-sandbox",
            "claude": "--dangerously-skip-permissions",
            "agy": "--dangerously-skip-permissions",
            "hermes": "--yolo",
        }
        for name, expected_flag in expected_wrappers.items():
            wrapper_path = TOOLKIT_ROOT / "wrappers" / name
            self.assertTrue(wrapper_path.is_file(), f"Missing wrapper: {name}")
            content = wrapper_path.read_text(encoding="utf-8")
            self.assertIn(
                expected_flag,
                content,
                f"Wrapper {name} missing expected flag: {expected_flag}",
            )

    def test_skills_frontmatter(self):
        """Ensure skills have valid YAML frontmatter."""
        runner_skill = TOOLKIT_ROOT / "skills" / "herdr-agent-runner" / "SKILL.md"
        self.assertTrue(runner_skill.is_file(), "Missing herdr-agent-runner SKILL.md")
        content = runner_skill.read_text(encoding="utf-8")
        self.assertTrue(content.startswith("---"), "SKILL.md missing frontmatter start")
        self.assertIn("name: herdr-agent-runner", content)
        self.assertIn("description:", content)
        self.assertIn("cxd", content)
        self.assertIn("cby", content)
        self.assertIn("cmy", content)
        # 验证双端环境视口感知与显式 Tab 开窗规范
        self.assertIn("workspace list", content)
        self.assertIn("tab create", content)
        self.assertIn("--label", content)

    def test_install_scripts(self):
        """Ensure install and uninstall scripts exist."""
        for script in [
            "install.ps1",
            "install.sh",
            "uninstall.ps1",
            "uninstall.sh",
        ]:
            p = TOOLKIT_ROOT / "scripts" / script
            self.assertTrue(p.is_file(), f"Missing script: {script}")

    def test_mirror_consistency(self):
        """Ensure core/herdr_watch.py and skills/herdr-watch/scripts/herdr_watch.py are identical."""
        core_watch = (TOOLKIT_ROOT / "core" / "herdr_watch.py").read_text(encoding="utf-8")
        skill_watch = (
            TOOLKIT_ROOT / "skills" / "herdr-watch" / "scripts" / "herdr_watch.py"
        ).read_text(encoding="utf-8")
        self.assertEqual(
            core_watch,
            skill_watch,
            "core/herdr_watch.py and skills/herdr-watch/scripts/herdr_watch.py are not identical!",
        )

    def test_skills_documentation_coverage(self):
        """Ensure skills document unique pane_id, restart/takeover, and notification failure handling."""
        runner_skill = (TOOLKIT_ROOT / "skills" / "herdr-agent-runner" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        watch_skill = (TOOLKIT_ROOT / "skills" / "herdr-watch" / "SKILL.md").read_text(
            encoding="utf-8"
        )

        # Runner skill assertions
        self.assertIn("HERDR_PANE_ID", runner_skill)
        self.assertIn("$env:HERDR_PANE_ID", runner_skill)
        self.assertIn("takeover", runner_skill)
        self.assertIn("agent_not_found", runner_skill)
        self.assertIn("pane_id", runner_skill)

        # Watch skill assertions
        self.assertIn("HERDR_PANE_ID", watch_skill)
        self.assertIn("$env:HERDR_PANE_ID", watch_skill)
        self.assertIn("takeover", watch_skill)
        self.assertIn("agent_not_found", watch_skill)
        self.assertIn("通知未送达", watch_skill)

    def test_is_pane_id_format(self):
        """Test is_pane_id_format detection."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from core.herdr_watch import is_pane_id_format

        self.assertTrue(is_pane_id_format("w0:p8"))
        self.assertTrue(is_pane_id_format("w16:p1"))
        self.assertTrue(is_pane_id_format("p1"))
        self.assertTrue(is_pane_id_format("pB"))
        self.assertFalse(is_pane_id_format("codex"))
        self.assertFalse(is_pane_id_format("claude"))
        self.assertFalse(is_pane_id_format("focus-worker"))
        self.assertFalse(is_pane_id_format(""))
        self.assertFalse(is_pane_id_format(None))

    def test_resolve_coordinator_target(self):
        """Test resolve_coordinator_target under unique pane_id, ambiguous CLI name, and single match."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from unittest.mock import patch
        from core.herdr_watch import resolve_coordinator_target

        # 1. 显式 pane_id
        with patch("core.herdr_watch.get_pane_info", return_value={"pane_id": "w0:p8"}):
            tgt, pid, err = resolve_coordinator_target(["herdr"], "w0:p8")
            self.assertEqual(tgt, "w0:p8")
            self.assertEqual(pid, "w0:p8")
            self.assertIsNone(err)

        # 2. 通用 CLI 名称且存在多个匹配实例（多 codex 冲突复现）
        multi_agents = [
            {"agent": "codex", "pane_id": "w0:p1"},
            {"agent": "codex", "pane_id": "w0:p8"},
        ]
        with patch("core.herdr_watch.get_agent_info", return_value={"status": "unknown", "data": {}}):
            with patch("core.herdr_watch.get_all_herdr_agents", return_value=multi_agents):
                with patch("core.herdr_watch.get_all_herdr_panes", return_value=[]):
                    tgt, pid, err = resolve_coordinator_target(["herdr"], "codex")
                    self.assertIsNone(tgt)
                    self.assertIsNone(pid)
                    self.assertIsNotNone(err)
                    self.assertIn("通用 CLI 名称", err)
                    self.assertIn("歧义无法唯一定位", err)

        # 3. 通用 CLI 名称且仅存在单个匹配实例（自动安全绑定）
        single_agent = [{"agent": "codex", "pane_id": "w0:p8"}]
        with patch("core.herdr_watch.get_agent_info", return_value={"status": "unknown", "data": {}}):
            with patch("core.herdr_watch.get_all_herdr_agents", return_value=single_agent):
                with patch("core.herdr_watch.get_all_herdr_panes", return_value=[]):
                    tgt, pid, err = resolve_coordinator_target(["herdr"], "codex")
                    self.assertEqual(tgt, "w0:p8")
                    self.assertEqual(pid, "w0:p8")
                    self.assertIsNone(err)

    def test_notify_coordinator_return_value_and_fallbacks(self):
        """Regression test for false positive in notify_coordinator when injection fails."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import logging
        import subprocess
        from unittest.mock import patch, MagicMock
        from core.herdr_watch import notify_coordinator

        logger = logging.getLogger("test_logger")

        # 场景 A: Prompt 成功 -> 返回 True
        def mock_run_prompt_success(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="working", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_prompt_success):
                    res = notify_coordinator(["herdr"], "w0:p8", "hello", logger, max_wait_seconds=5)
                    self.assertTrue(res, "notify_coordinator should return True when prompt succeeds")

        # 场景 B: Prompt 失败且无法获取 pane_id / agent_not_found -> 必须返回 False (原代码错误返回 True)
        def mock_run_prompt_fail(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_not_found")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_not_found")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=(None, None, "not found")):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "unknown", "data": {}}):
                with patch("subprocess.run", side_effect=mock_run_prompt_fail):
                    res = notify_coordinator(["herdr"], "codex", "hello", logger, max_wait_seconds=1)
                    self.assertFalse(res, "notify_coordinator must return False when resolution & prompt fail")

        # 场景 C: Prompt 失败，但通过 Pane 级回退成功 -> 返回 True
        def mock_run_pane_fallback_success(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_not_found")
            if "pane" in cmd and ("send-text" in cmd or "send-keys" in cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_pane_fallback_success):
                    res = notify_coordinator(["herdr"], "w0:p8", "hello", logger, max_wait_seconds=5)
                    self.assertTrue(res, "notify_coordinator should return True when pane fallback succeeds")

        # 场景 D: Prompt 失败且 Pane 级回退也失败 -> 必须返回 False (原代码错误返回 True)
        def mock_run_all_fail(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="error")
            if "pane" in cmd and ("send-text" in cmd or "send-keys" in cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pane_not_found")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_all_fail):
                    res = notify_coordinator(["herdr"], "w0:p8", "hello", logger, max_wait_seconds=5)
                    self.assertFalse(res, "notify_coordinator must return False when both prompt and pane fallback fail")

        # 场景 E (核心回归测试): returncode != 0 但 stdout 包含 "working" 关键字，且 Pane 回退失败 -> 坚决不能假成功，必须返回 False
        def mock_run_nonzero_with_working_stdout(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                # 模拟 CLI 退出非 0，但输出中包含 working 状态词（如超时报错）
                return subprocess.CompletedProcess(cmd, 1, stdout="error: timed out waiting for working state", stderr="")
            if "pane" in cmd and ("send-text" in cmd or "send-keys" in cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pane not found")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_nonzero_with_working_stdout):
                    res = notify_coordinator(["herdr"], "w0:p8", "hello", logger, max_wait_seconds=5)
                    self.assertFalse(res, "notify_coordinator must NOT report success when returncode != 0 even if stdout contains 'working'")

        # 场景 F (结构化 JSON 错误回归): returncode == 0 但 stdout 为 {"error": "..."}，且 Pane 回退失败 -> 必须返回 False
        def mock_run_json_error(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"error": "Agent is locked"}', stderr="")
            if "pane" in cmd and ("send-text" in cmd or "send-keys" in cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pane not found")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_json_error):
                    res = notify_coordinator(["herdr"], "w0:p8", "hello", logger, max_wait_seconds=5)
                    self.assertFalse(res, "notify_coordinator must return False when prompt output contains json error")


if __name__ == "__main__":
    unittest.main()

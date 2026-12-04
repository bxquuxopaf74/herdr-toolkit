#!/usr/bin/env python3
"""Automated validation tests for Herdr Toolkit."""

import os
import re
import sys
import tempfile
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
            "copilot": "--allow-all",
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
        self.assertIn("本机 shell 直接", runner_skill)
        self.assertIn("严禁误调用 wsl -e", runner_skill)
        self.assertIn("Windows PowerShell", runner_skill)
        self.assertIn("wsl.exe", runner_skill)
        self.assertIn("优雅降级", runner_skill)
        self.assertIn("不把单端探针失败当任务失败", runner_skill)

        # Watch skill assertions
        self.assertIn("HERDR_PANE_ID", watch_skill)
        self.assertIn("$env:HERDR_PANE_ID", watch_skill)
        self.assertIn("takeover", watch_skill)
        self.assertIn("agent_not_found", watch_skill)
        self.assertIn("通知未送达", watch_skill)
        self.assertIn("idle-alert-grace", watch_skill)
        self.assertIn("异常闲置", watch_skill)
        self.assertIn("IDLE_WARN", watch_skill)

    def test_native_platform_sop_and_watch_core_discipline(self):
        """Ensure native platform discipline: Linux/WSL directly uses herdr without wsl -e, and watch core has no wsl -e calls."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from unittest.mock import patch
        from core.herdr_watch import resolve_herdr_cmd

        # 1. 验证 core/herdr_watch.py 和 bin/herdr-watch 绝无 wsl -e 调用
        core_watch_content = (TOOLKIT_ROOT / "core" / "herdr_watch.py").read_text(encoding="utf-8")
        bin_watch_content = (TOOLKIT_ROOT / "bin" / "herdr-watch").read_text(encoding="utf-8")
        self.assertNotIn("wsl -e", core_watch_content)
        self.assertNotIn("wsl.exe -e", core_watch_content)
        self.assertNotIn("wsl -e", bin_watch_content)
        self.assertNotIn("wsl.exe", bin_watch_content)

        # 2. 验证 Linux / WSL 下 resolve_herdr_cmd 返回原生 herdr，动态路径测试且绝不包含 wsl 命令包装
        with tempfile.TemporaryDirectory() as tmp_dir:
            fake_herdr_bin = str(Path(tmp_dir) / "bin" / "herdr")
            Path(fake_herdr_bin).parent.mkdir(parents=True, exist_ok=True)
            Path(fake_herdr_bin).touch()

            # 2.1 模拟 ~/.local/bin/herdr (expanduser) 存在原生路径
            with patch("sys.platform", "linux"):
                with patch("os.path.expanduser", return_value=fake_herdr_bin):
                    with patch("os.path.exists", side_effect=lambda p: str(p) == fake_herdr_bin):
                        cmd = resolve_herdr_cmd()
                        self.assertEqual(cmd, [fake_herdr_bin])
                        self.assertFalse(any("wsl" in part for part in cmd))

            # 2.2 模拟 PATH 中命中原生 herdr (shutil.which)
            with patch("sys.platform", "linux"):
                with patch("os.path.expanduser", return_value="/nonexistent/herdr"):
                    with patch("shutil.which", return_value=fake_herdr_bin):
                        with patch("os.path.exists", side_effect=lambda p: str(p) == fake_herdr_bin):
                            cmd = resolve_herdr_cmd()
                            self.assertEqual(cmd, [fake_herdr_bin])
                            self.assertFalse(any("wsl" in part for part in cmd))

        # 3. 验证 README.md 和 docs/03-troubleshooting.md 严格遵循本机直接 herdr、仅 Windows PowerShell 可使用 wsl.exe 及无 WSL 降级规范
        readme_content = (TOOLKIT_ROOT / "README.md").read_text(encoding="utf-8")
        trouble_content = (TOOLKIT_ROOT / "docs" / "03-troubleshooting.md").read_text(encoding="utf-8")
        self.assertIn("严禁误调用 wsl -e", readme_content)
        self.assertIn("严禁误调用 `wsl -e`", trouble_content)
        self.assertIn("仅当主控在 Windows PowerShell 时", readme_content)
        self.assertIn("仅 Windows PowerShell 下使用 `wsl.exe`", trouble_content)
        self.assertIn("绝不作为任务失败", readme_content)
        self.assertIn("绝不把单端探针失败当任务失败", trouble_content)
        self.assertIn("优雅降级", readme_content)
        self.assertIn("平滑降级", trouble_content)

    def test_resolve_herdr_cmd_windows_without_wsl(self):
        """Ensure resolve_herdr_cmd returns native Windows command on win32 without wsl."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from unittest.mock import patch
        from core.herdr_watch import resolve_herdr_cmd

        with tempfile.TemporaryDirectory() as tmp_dir:
            win_herdr_exe = str(Path(tmp_dir) / "herdr.exe")
            Path(win_herdr_exe).touch()

            # 1. 命中 Windows 原生 herdr.exe
            with patch("sys.platform", "win32"):
                with patch("shutil.which", side_effect=lambda name: win_herdr_exe if name == "herdr.exe" else None):
                    cmd = resolve_herdr_cmd()
                    self.assertEqual(cmd, [win_herdr_exe])
                    self.assertFalse(any("wsl" in part for part in cmd))

            # 2. 命中 Windows 原生 herdr (无 .exe 后缀命令)
            with patch("sys.platform", "win32"):
                with patch("shutil.which", side_effect=lambda name: win_herdr_exe if name == "herdr" else None):
                    cmd = resolve_herdr_cmd()
                    self.assertEqual(cmd, [win_herdr_exe])
                    self.assertFalse(any("wsl" in part for part in cmd))

            # 3. PATH 未命中时回退到默认原生命令 ["herdr"]
            with patch("sys.platform", "win32"):
                with patch("shutil.which", return_value=None):
                    cmd = resolve_herdr_cmd()
                    self.assertEqual(cmd, ["herdr"])
                    self.assertFalse(any("wsl" in part for part in cmd))

    def test_is_pane_id_format(self):
        """Test is_pane_id_format detection."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from core.herdr_watch import is_pane_id_format

        self.assertTrue(is_pane_id_format("w0:p8"))
        self.assertTrue(is_pane_id_format("w16:p1"))
        self.assertTrue(is_pane_id_format("w2S:p3H"))
        self.assertTrue(is_pane_id_format("w2S:p1G"))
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
                    res = notify_coordinator(["herdr"], "w0:p8", "prompt success", logger, max_wait_seconds=5)
                    self.assertTrue(res, "notify_coordinator should return True when prompt succeeds")

        # 场景 B: Prompt 失败且无法获取 pane_id / agent_not_found -> 必须返回 False (原代码错误返回 True)
        def mock_run_prompt_fail(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_not_found")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="agent_not_found")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=(None, None, "not found")):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "unknown", "data": {}}):
                with patch("subprocess.run", side_effect=mock_run_prompt_fail):
                    res = notify_coordinator(["herdr"], "codex", "unknown agent", logger, max_wait_seconds=1)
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
                    res = notify_coordinator(["herdr"], "w0:p8", "pane fallback", logger, max_wait_seconds=5)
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
                    res = notify_coordinator(["herdr"], "w0:p8", "both channels failed", logger, max_wait_seconds=5)
                    self.assertFalse(res, "notify_coordinator must return False when both prompt and pane fallback fail")

        # 场景 E (核心回归测试): returncode != 0 但 stdout 包含 "working" 关键字，且 Pane 回退失败 -> 坚决不能假成功，必须返回 False
        def mock_run_nonzero_with_working_stdout(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout="error: timed out waiting for working state", stderr="")
            if "pane" in cmd and ("send-text" in cmd or "send-keys" in cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="pane not found")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_nonzero_with_working_stdout):
                    res = notify_coordinator(["herdr"], "w0:p8", "nonzero result", logger, max_wait_seconds=5)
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
                    res = notify_coordinator(["herdr"], "w0:p8", "structured error", logger, max_wait_seconds=5)
                    self.assertFalse(res, "notify_coordinator must return False when prompt output contains json error")

        # 场景 G (重复发送回归): agent_prompt_stalled 表示文本已投递但状态翻转慢，
        # 必须视为送达成功返回 True，且绝不触发 pane send-text 回退（否则主控收到两条重复消息）。
        def mock_run_stalled(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1,
                    stdout="",
                    stderr='{"error":{"code":"agent_prompt_stalled","message":"agent prompt produced no observed working or blocked state within 5000 ms; current status is done"},"id":"cli:agent:prompt"}',
                )
            if "pane" in cmd and "send-text" in cmd:
                raise AssertionError("agent_prompt_stalled 不应触发 pane send-text 回退重发")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "done", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_stalled):
                    res = notify_coordinator(["herdr"], "w0:p8", "stalled", logger, max_wait_seconds=5)
                    self.assertTrue(res, "agent_prompt_stalled 应视为已送达并返回 True，不得回退重发")

        # 场景 H: timeout 错误码同样表示已投递，必须返回 True 且不回退。
        def mock_run_timeout(cmd, *args, **kwargs):
            if "agent" in cmd and "prompt" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1,
                    stdout='{"error":{"code":"timeout","message":"caller timeout expired"},"id":"cli:agent:prompt"}',
                    stderr="",
                )
            if "pane" in cmd and "send-text" in cmd:
                raise AssertionError("timeout 不应触发 pane send-text 回退重发")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        with patch("core.herdr_watch.resolve_coordinator_target", return_value=("w0:p8", "w0:p8", None)):
            with patch("core.herdr_watch.get_agent_info", return_value={"status": "idle", "data": {"pane_id": "w0:p8"}}):
                with patch("subprocess.run", side_effect=mock_run_timeout):
                    res = notify_coordinator(["herdr"], "w0:p8", "timeout", logger, max_wait_seconds=5)
                    self.assertTrue(res, "timeout 应视为已送达并返回 True，不得回退重发")

    def test_idle_alert_parser_arguments(self):
        """Test that --idle-alert-grace and --idle-grace are supported."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        from core.herdr_watch import build_parser

        parser = build_parser()
        args = parser.parse_args(["start", "-c", "w0:p8", "-w", "worker1"])
        self.assertEqual(args.idle_alert_grace, 300)

        args2 = parser.parse_args(["start", "-c", "w0:p8", "-w", "worker1", "--idle-alert-grace", "600"])
        self.assertEqual(args2.idle_alert_grace, 600)

        args3 = parser.parse_args(["start", "-c", "w0:p8", "-w", "worker1", "--idle-grace", "120"])
        self.assertEqual(args3.idle_alert_grace, 120)

    def test_idle_alert_flag_mode_single_notification(self):
        """Regression test: continuous idle in flag mode without delivery sends single alert and continues watching."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_idle_alert")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=300,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker1",
            "coordinator": "w0:p8",
            "group": "default",
            "elapsed_seconds": 100,
            "idle_alert": False,
            "idle_seconds": 0,
        }

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            # 1. 刚进入 idle (t=100)
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=None,
                idle_alert_sent=False,
                logger=logger,
                current_time=100.0,
            )
            self.assertEqual(idle_start, 100.0)
            self.assertFalse(sent)
            self.assertFalse(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 0)
            mock_notify.assert_not_called()

            # 2. 未达到宽限 (t=300, idle 200s < 300s)
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=300.0,
            )
            self.assertEqual(idle_start, 100.0)
            self.assertFalse(sent)
            self.assertFalse(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 200)
            mock_notify.assert_not_called()

            # 3. 达到宽限 (t=400, idle 300s == 300s) -> 触发单次提醒
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=400.0,
            )
            self.assertEqual(idle_start, 100.0)
            self.assertTrue(sent)
            self.assertTrue(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 300)
            mock_notify.assert_called_once()
            called_msg = mock_notify.call_args[0][2]
            self.assertIn("worker1", called_msg)
            self.assertIn("idle", called_msg)
            self.assertIn("核查", called_msg)
            self.assertIn("继续保持监听", called_msg)

            # 4. 继续持续 idle (t=450) -> 单次提醒机制生效，不再重复通知
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=450.0,
            )
            self.assertEqual(idle_start, 100.0)
            self.assertTrue(sent)
            self.assertTrue(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 350)
            self.assertEqual(mock_notify.call_count, 1)  # 保持单次提醒，不刷屏

    def test_idle_alert_reset_on_working(self):
        """Test that idle alert state resets when worker resumes working, and can re-alert if idle again."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_idle_reset")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=60,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker1",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": True,
            "idle_seconds": 80,
            "idle_alert_message": "old alert",
        }

        # 模拟 Worker 状态恢复为 working
        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="working",
                completed=False,
                idle_start_time=100.0,
                idle_alert_sent=True,
                logger=logger,
                current_time=200.0,
            )
            self.assertIsNone(idle_start)
            self.assertFalse(sent)
            self.assertFalse(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 0)
            self.assertNotIn("idle_alert_message", task_state)
            mock_notify.assert_not_called()

            # Worker 之后再次变为空闲 (t=300)
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=300.0,
            )
            self.assertEqual(idle_start, 300.0)
            self.assertFalse(sent)

            # 再次达到宽限 (t=370, 70s >= 60s) -> 再次触发单次提醒
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=370.0,
            )
            self.assertTrue(task_state["idle_alert"])
            self.assertTrue(sent)
            mock_notify.assert_called_once()

    def test_idle_alert_git_mode_and_done_status(self):
        """Test idle alert triggers in git mode when worker status is done without delivery."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_git_idle")
        args = argparse.Namespace(
            worker="worker_git",
            coordinator="w0:p8",
            idle_alert_grace=120,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker_git",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": False,
            "idle_seconds": 0,
        }

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="git",
                worker_status="done",
                completed=False,
                idle_start_time=10.0,
                idle_alert_sent=False,
                logger=logger,
                current_time=140.0,  # idle 130s >= 120s
            )
            self.assertTrue(task_state["idle_alert"])
            self.assertTrue(sent)
            mock_notify.assert_called_once()
            self.assertIn("git", mock_notify.call_args[0][2])

    def test_idle_alert_no_false_positives_probing_cooling_blocked(self):
        """Ensure probing, cooling, and blocked states do NOT falsely trigger idle alerts."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_no_false_positives")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=60,
            idle_alert_message=None,
        )

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            # 1. 探活中 (probing)
            task_probing = {"status": "probing", "worker": "worker1", "idle_alert": False, "idle_seconds": 0}
            check_and_handle_idle_alert(
                ["herdr"], args, task_probing, "flag", "idle", False, 10.0, False, logger, 200.0
            )
            self.assertFalse(task_probing["idle_alert"])
            mock_notify.assert_not_called()

            # 2. 冷却中 (cooling)
            task_cooling = {"status": "cooling", "worker": "worker1", "idle_alert": False, "idle_seconds": 0}
            check_and_handle_idle_alert(
                ["herdr"], args, task_cooling, "flag", "idle", False, 10.0, False, logger, 200.0
            )
            self.assertFalse(task_cooling["idle_alert"])
            mock_notify.assert_not_called()

            # 3. 阻塞中 (blocked)
            task_blocked = {"status": "running", "worker": "worker1", "idle_alert": False, "idle_seconds": 0}
            check_and_handle_idle_alert(
                ["herdr"], args, task_blocked, "flag", "blocked", False, 10.0, False, logger, 200.0
            )
            self.assertFalse(task_blocked["idle_alert"])
            mock_notify.assert_not_called()

            # 4. 交付已满足 (completed=True)
            task_completed = {"status": "running", "worker": "worker1", "idle_alert": False, "idle_seconds": 0}
            check_and_handle_idle_alert(
                ["herdr"], args, task_completed, "flag", "idle", True, 10.0, False, logger, 200.0
            )
            self.assertFalse(task_completed["idle_alert"])
            mock_notify.assert_not_called()

    def test_cmd_ps_displays_abnormal_idle(self):
        """Test cmd_ps displays [IDLE_WARN] and abnormal idle notice."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import io
        from unittest.mock import patch
        from core.herdr_watch import cmd_ps

        sample_tasks = [
            {
                "worker": "normal_worker",
                "group": "group_a",
                "coordinator": "w0:p1",
                "mode": "git",
                "status": "running",
                "pid": 1111,
                "start_time": 1000.0,
                "updated_at": 1050.0,
                "worker_status": "working",
                "idle_alert": False,
            },
            {
                "worker": "idle_worker",
                "group": "group_b",
                "coordinator": "w0:p2",
                "mode": "flag",
                "status": "running",
                "pid": 2222,
                "start_time": 1000.0,
                "updated_at": 1400.0,
                "worker_status": "idle",
                "idle_alert": True,
                "idle_seconds": 360,
            },
        ]

        with patch("core.herdr_watch.list_all_tasks", return_value=sample_tasks):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                ret = cmd_ps(argparse.Namespace(all=True, group=None, json=False))
            out = buf.getvalue()
            self.assertEqual(ret, 0)
            self.assertIn("IDLE_WARN", out)
            self.assertIn("异常闲置", out)
            self.assertIn("6m00s", out)

    def test_idle_alert_timeout_zero_still_fires_and_keeps_watching(self):
        """Test that timeout=0 still allows idle alert to fire and continue watching."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_timeout_zero")
        args = argparse.Namespace(
            worker="worker_t0",
            coordinator="w0:p8",
            timeout=0,  # 无限超时
            idle_alert_grace=100,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker_t0",
            "coordinator": "w0:p8",
            "group": "default",
            "timeout": 0,
            "idle_alert": False,
            "idle_seconds": 0,
        }

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            # 持续 idle 超过 100s
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=10.0,
                idle_alert_sent=False,
                logger=logger,
                current_time=120.0,  # idle 110s >= 100s
            )
            # 告警触发但看门狗仍保持 running (不认定失败退出)
            self.assertTrue(task_state["idle_alert"])
            self.assertEqual(task_state["status"], "running")
            self.assertTrue(sent)
            mock_notify.assert_called_once()
            self.assertIn("继续保持监听", mock_notify.call_args[0][2])

    def test_idle_alert_brief_idle_no_alert(self):
        """Test that brief idle (e.g. background tasks or short pauses) does not trigger false alerts."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_brief_idle")
        args = argparse.Namespace(
            worker="worker_bg",
            coordinator="w0:p8",
            idle_alert_grace=300,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker_bg",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": False,
            "idle_seconds": 0,
        }

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            # 短暂 idle 60s (< 300s)
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="idle",
                completed=False,
                idle_start_time=100.0,
                idle_alert_sent=False,
                logger=logger,
                current_time=160.0,
            )
            self.assertFalse(task_state["idle_alert"])
            self.assertFalse(sent)
            mock_notify.assert_not_called()

            # 后台任务完成，Worker 恢复 working
            idle_start, sent = check_and_handle_idle_alert(
                herdr_cmd=["herdr"],
                args=args,
                task_state=task_state,
                mode="flag",
                worker_status="working",
                completed=False,
                idle_start_time=idle_start,
                idle_alert_sent=sent,
                logger=logger,
                current_time=170.0,
            )
            self.assertIsNone(idle_start)
            self.assertFalse(sent)
            self.assertFalse(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 0)
            mock_notify.assert_not_called()

    def test_idle_alert_completed_clears_idle(self):
        """Test that when delivery is met (completed=True), idle alert state is cleared."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_completed_clears_idle")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=60,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker1",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": True,
            "idle_seconds": 120,
        }

        idle_start, sent = check_and_handle_idle_alert(
            herdr_cmd=["herdr"],
            args=args,
            task_state=task_state,
            mode="flag",
            worker_status="idle",
            completed=True,  # 成功交付
            idle_start_time=10.0,
            idle_alert_sent=True,
            logger=logger,
            current_time=130.0,
        )
        self.assertIsNone(idle_start)
        self.assertFalse(sent)
        self.assertFalse(task_state["idle_alert"])
        self.assertEqual(task_state["idle_seconds"], 0)

    def test_idle_alert_unknown_resets_continuous_idle(self):
        """Test that worker_status=unknown terminates continuous idle cycle to prevent false idle accumulation."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_unknown_reset")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=300,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker1",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": False,
            "idle_seconds": 0,
        }

        with patch("core.herdr_watch.notify_coordinator", return_value=True) as mock_notify:
            # 1. 进入 idle (t=100)
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, None, False, logger, 100.0
            )
            self.assertEqual(idle_start, 100.0)

            # 2. 持续 idle 50s 到 t=150
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 150.0
            )
            self.assertEqual(task_state["idle_seconds"], 50)

            # 3. 出现 unknown 状态 (t=160)，必须终止连续闲置周期
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "unknown", False, idle_start, sent, logger, 160.0
            )
            self.assertIsNone(idle_start)
            self.assertFalse(sent)
            self.assertFalse(task_state["idle_alert"])
            self.assertEqual(task_state["idle_seconds"], 0)

            # 4. 重新变为 idle (t=200)，开启全新闲置周期
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 200.0
            )
            self.assertEqual(idle_start, 200.0)

            # 5. 到 t=450 (新周期仅持续 250s < 300s 宽限，若未重置则 50+250=300s 会误报)
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 450.0
            )
            self.assertFalse(task_state["idle_alert"])
            self.assertFalse(sent)
            mock_notify.assert_not_called()

            # 6. 到 t=500 (新周期持续 300s == 300s 宽限)，正式触发告警
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 500.0
            )
            self.assertTrue(task_state["idle_alert"])
            self.assertTrue(sent)
            mock_notify.assert_called_once()

    def test_idle_alert_retry_on_initial_notify_failure(self):
        """Test throttled retry (>=60s) when initial notify_coordinator fails and stops once delivered."""
        sys.path.insert(0, str(TOOLKIT_ROOT))
        import argparse
        import logging
        from unittest.mock import patch
        from core.herdr_watch import check_and_handle_idle_alert

        logger = logging.getLogger("test_retry")
        args = argparse.Namespace(
            worker="worker1",
            coordinator="w0:p8",
            idle_alert_grace=300,
            idle_alert_message=None,
        )
        task_state = {
            "status": "running",
            "worker": "worker1",
            "coordinator": "w0:p8",
            "group": "default",
            "idle_alert": False,
            "idle_seconds": 0,
        }

        # 首次通知失败，重试成功
        notify_results = [False, True]

        with patch("core.herdr_watch.notify_coordinator", side_effect=notify_results) as mock_notify:
            # 1. 达到宽限 (t=400, idle 300s >= 300s)，首次尝试通知 -> 失败
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, 100.0, False, logger, 400.0
            )
            self.assertTrue(task_state["idle_alert"])
            self.assertEqual(task_state["notification_status"], "failed")
            self.assertFalse(sent, "Notification failed so sent flag must be False")
            self.assertFalse(task_state["idle_alert_sent"])
            self.assertEqual(mock_notify.call_count, 1)

            # 2. 30 秒后再次轮询 (t=430, 未达 60 秒节流间隔)，不应重复尝试
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 430.0
            )
            self.assertFalse(sent)
            self.assertEqual(task_state["notification_status"], "failed")
            self.assertEqual(mock_notify.call_count, 1, "Should be throttled within 60s")

            # 3. 65 秒后再次轮询 (t=465, 达到 >=60 秒重试间隔)，执行重试并成功送达
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 465.0
            )
            self.assertTrue(sent, "Notification recovered and delivered")
            self.assertEqual(task_state["notification_status"], "delivered")
            self.assertTrue(task_state["idle_alert_sent"])
            self.assertEqual(mock_notify.call_count, 2)

            # 4. 再次轮询 (t=550)，因本次周期已成功送达，不再重复通知
            idle_start, sent = check_and_handle_idle_alert(
                ["herdr"], args, task_state, "flag", "idle", False, idle_start, sent, logger, 550.0
            )
            self.assertTrue(sent)
            self.assertEqual(mock_notify.call_count, 2, "No duplicate notification once delivered in same cycle")


if __name__ == "__main__":
    unittest.main()

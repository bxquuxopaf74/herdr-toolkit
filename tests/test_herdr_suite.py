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


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
scripts/verify_cc_switch_sync.py 的单元测试。

不依赖真实 ~/.cc-switch，全部在临时目录中进行。
"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

TOOLKIT_ROOT = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "verify_cc_switch_sync", TOOLKIT_ROOT / "scripts" / "verify_cc_switch_sync.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


verify = _load_module()


class TestCollectDiffs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src = self.root / "src"
        self.dst = self.root / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, base: Path, rel: str, content: str):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    def test_identical_is_clean(self):
        self._write(self.src, "SKILL.md", "hello")
        self._write(self.dst, "SKILL.md", "hello")
        self.assertEqual(verify.collect_diffs(self.src, self.dst), [])

    def test_content_mismatch_detected(self):
        self._write(self.src, "SKILL.md", "new")
        self._write(self.dst, "SKILL.md", "old")
        diffs = verify.collect_diffs(self.src, self.dst)
        self.assertTrue(any("内容不一致" in d and "SKILL.md" in d for d in diffs), diffs)

    def test_missing_in_deployed_detected(self):
        self._write(self.src, "scripts/run.py", "x")
        diffs = verify.collect_diffs(self.src, self.dst)
        self.assertTrue(any("缺少" in d and "scripts/run.py" in d for d in diffs), diffs)

    def test_extra_in_deployed_detected(self):
        self._write(self.dst, "scripts/__pycache__/x.pyc", "junk")
        diffs = verify.collect_diffs(self.src, self.dst)
        self.assertTrue(any("多余" in d for d in diffs), diffs)

    def test_stray_symlink_detected(self):
        (self.dst / "herdr-watch").symlink_to(self.src)
        diffs = verify.collect_diffs(self.src, self.dst)
        self.assertTrue(any("多余软链" in d for d in diffs), diffs)

    def test_missing_deployed_dir_detected(self):
        diffs = verify.collect_diffs(self.src, self.root / "nope")
        self.assertTrue(any("部署副本缺失" in d for d in diffs), diffs)

    def test_nested_prefix_reported(self):
        self._write(self.src, "scripts/a/b.py", "1")
        self._write(self.dst, "scripts/a/b.py", "2")
        diffs = verify.collect_diffs(self.src, self.dst)
        self.assertTrue(any("scripts/a/b.py" in d for d in diffs), diffs)


class TestMain(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _patch_toolkit(self, skills_root: Path):
        original = verify.TOOLKIT_ROOT
        verify.TOOLKIT_ROOT = skills_root
        self.addCleanup(setattr, verify, "TOOLKIT_ROOT", original)

    def test_skip_when_cc_switch_absent(self):
        self._patch_toolkit(self.root)
        rc = verify.main(["--cc-switch-root", str(self.root / "does-not-exist")])
        self.assertEqual(rc, 0)

    def test_ok_when_all_match(self):
        toolkit = self.root / "toolkit"
        cc = self.root / "cc"
        for skill in verify.DISTRIBUTED_SKILLS:
            (toolkit / "skills" / skill).mkdir(parents=True)
            (toolkit / "skills" / skill / "SKILL.md").write_text("same")
            (cc / skill).mkdir(parents=True)
            (cc / skill / "SKILL.md").write_text("same")
        self._patch_toolkit(toolkit)
        self.assertEqual(verify.main(["--cc-switch-root", str(cc)]), 0)

    def test_drift_returns_nonzero(self):
        toolkit = self.root / "toolkit"
        cc = self.root / "cc"
        for skill in verify.DISTRIBUTED_SKILLS:
            (toolkit / "skills" / skill).mkdir(parents=True)
            (toolkit / "skills" / skill / "SKILL.md").write_text("source")
            (cc / skill).mkdir(parents=True)
            (cc / skill / "SKILL.md").write_text("drifted")
        self._patch_toolkit(toolkit)
        self.assertEqual(verify.main(["--cc-switch-root", str(cc)]), 1)


if __name__ == "__main__":
    unittest.main()

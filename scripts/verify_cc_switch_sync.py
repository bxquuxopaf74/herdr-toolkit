#!/usr/bin/env python3
"""
校验 cc-switch 已部署技能副本与单源仓库是否一致（漂移检测）。

背景：
herdr 技能同时以两种方式分发——
  1. `~/.codex/skills/<skill>`、`~/.claude/skills/<skill>` 软链回本仓库（单源直读）；
  2. `~/.cc-switch/skills/<skill>` 为**派生副本**，供 cc-switch 云同步分发到其他 machine。
第 2 类副本一旦被手工修改，就会与单源分叉，并随云同步扩散到其他机器
（历史事故：部署副本先行加入 copilot 支持，core/ 单源未同步）。

本脚本用于检出该类分叉。仓库内部「core/ -> skills/」的一致性由
`scripts/package_failover.py --check` 与测试套件负责，不在此重复。

用法：
    python3 scripts/verify_cc_switch_sync.py
    python3 scripts/verify_cc_switch_sync.py --cc-switch-root <dir>

退出码：
    0  一致，或本机未安装 cc-switch（自动跳过）；
    1  检测到漂移。

注意：仅覆盖存在明确上游（本仓库）的 herdr 技能。cc-switch 中其余
技能没有单源可比对，本脚本不涉及。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

TOOLKIT_ROOT = Path(__file__).resolve().parent.parent
DISTRIBUTED_SKILLS = ("herdr-agent-runner", "herdr-watch", "herdr-failover")


def _iter_tree(root: Path) -> list[str]:
    """列出 root 下全部条目（相对路径）；目录以 / 结尾，软链标注目标。"""
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if p.is_symlink():
            out.append(f"{rel} -> {p.resolve()}")
        elif p.is_dir():
            out.append(f"{rel}/")
        else:
            out.append(str(rel))
    return out


def _walk(src: Path, dst: Path, diffs: list[str], prefix: str = "") -> None:
    """逐字节深度比较 src 与 dst（不使用 filecmp 的 shallow 比较）。"""
    src_items = {p.name: p for p in src.iterdir()}
    dst_items = {p.name: p for p in dst.iterdir()}

    for name in sorted(src_items.keys() - dst_items.keys()):
        p = src_items[name]
        if p.is_dir() and not p.is_symlink():
            for e in _iter_tree(p):
                diffs.append(f"缺少（仓库有、cc-switch 无）: {prefix}{name}/{e}")
        else:
            diffs.append(f"缺少（仓库有、cc-switch 无）: {prefix}{name}")

    for name in sorted(dst_items.keys() - src_items.keys()):
        p = dst_items[name]
        if p.is_symlink():
            diffs.append(f"多余软链: {prefix}{name} -> {p.resolve()}")
        elif p.is_dir():
            for e in _iter_tree(p):
                diffs.append(f"多余（cc-switch 有、仓库无）: {prefix}{name}/{e}")
        else:
            diffs.append(f"多余（cc-switch 有、仓库无）: {prefix}{name}")

    for name in sorted(src_items.keys() & dst_items.keys()):
        s, d = src_items[name], dst_items[name]
        if d.is_symlink():
            diffs.append(f"多余软链: {prefix}{name} -> {d.resolve()}")
        elif s.is_symlink():
            diffs.append(f"单源侧为软链（异常）: {prefix}{name} -> {s.resolve()}")
        elif s.is_dir() and d.is_dir():
            _walk(s, d, diffs, f"{prefix}{name}/")
        elif s.is_dir() != d.is_dir():
            diffs.append(f"类型不一致（目录/文件不匹配）: {prefix}{name}")
        elif s.read_bytes() != d.read_bytes():
            diffs.append(f"内容不一致: {prefix}{name}")


def collect_diffs(src: Path, dst: Path) -> list[str]:
    """递归比较单源技能目录 src 与部署副本 dst，返回人类可读的差异列表。"""
    if not src.is_dir():
        return [f"单源技能目录缺失: {src}"]
    if not dst.exists():
        return [f"部署副本缺失: {dst}"]
    diffs: list[str] = []
    _walk(src, dst, diffs)
    return diffs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验 cc-switch 技能副本与单源仓库是否一致")
    ap.add_argument(
        "--cc-switch-root",
        default=str(Path.home() / ".cc-switch" / "skills"),
        help="cc-switch 技能目录（默认 ~/.cc-switch/skills）",
    )
    args = ap.parse_args(argv)

    cc_root = Path(args.cc_switch_root).expanduser()
    if not cc_root.is_dir():
        print(f"[SKIP] 未发现 cc-switch 技能目录（{cc_root}），已跳过。")
        return 0

    drifted = 0
    for skill in DISTRIBUTED_SKILLS:
        src = TOOLKIT_ROOT / "skills" / skill
        dst = cc_root / skill
        diffs = collect_diffs(src, dst)
        if diffs:
            drifted += 1
            print(f"[DRIFT] {skill}")
            for d in diffs:
                print(f"        - {d}")
        else:
            print(f"[OK]    {skill} 与单源一致")

    if drifted:
        print(
            f"\n[FAIL] 检测到 {drifted} 个技能副本与单源漂移。"
            "请勿手改 ~/.cc-switch/skills/，改为修改仓库单源并重跑 scripts/install.sh。"
        )
        return 1

    print("\n[OK] cc-switch 已部署技能副本与单源完全一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

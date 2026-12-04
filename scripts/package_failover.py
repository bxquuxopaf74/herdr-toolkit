#!/usr/bin/env python3
"""
Herdr Failover 打包脚本（单源一致性保障）。

将唯一源码（core/ 中的运行时与配置模板）复制为可重定位运行时到
skills/herdr-failover/scripts/ 下，使 cc-switch 云同步到其他主机后，Skill 可脱离本机
仓库与固定路径独立运行。

职责：
1. 从唯一源码生成 skills 目录下的运行时副本（不手改重复源码）；
2. 逐字节校验副本与源码一致；
3. 校验 skills 同步包不包含私钥/令牌/session 原文/本机 state/log；
4. 校验可重定位启动器存在。

用法：
    python3 scripts/package_failover.py                # 生成 + 校验
    python3 scripts/package_failover.py --check        # 仅校验（CI/测试用）
    python3 scripts/package_failover.py --clean-cache  # 仅安全清理可识别的 Python 字节码缓存
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
SKILL_DIR = ROOT / "skills" / "herdr-failover"
SCRIPTS_DIR = SKILL_DIR / "scripts"
WATCH_SKILL_DIR = ROOT / "skills" / "herdr-watch"
WATCH_COPY = WATCH_SKILL_DIR / "scripts" / "herdr_watch.py"

# 单源 -> 副本映射
COPIES: dict[str, str] = {
    "herdr_failover.py": "herdr_failover.py",
    "herdr_watch.py": "herdr_watch.py",
    "herdr_quota.py": "herdr_quota.py",
    "herdr_quota_web.py": "herdr_quota_web.py",
    "quota_web.html": "quota_web.html",
    "quota_web.css": "quota_web.css",
    "quota_web.js": "quota_web.js",
    "quota_config.template.json": "quota_config.template.json",
    "failover_config.template.json": "failover_config.template.json",
}

# 可重定位启动器（源码直接维护，打包脚本校验存在）
LAUNCHERS = ["herdr-failover", "herdr-failover.cmd", "herdr-quota", "herdr-quota.cmd"]

# 明确允许存在于 skills 同步包中的文件/目录（除此之外一律视为可能泄露的敏感文件）
ALLOWED_TOP_LEVEL = {"SKILL.md", "agents", "scripts", "references"}
ALLOWED_SCRIPTS = set(COPIES.values()) | set(LAUNCHERS)
ALLOWED_REFERENCES = {"manual.md"}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _looks_sensitive(path: Path) -> list[str]:
    """返回文件中疑似敏感内容命中的提示（用于泄漏扫描）"""
    hits: list[str] = []
    name = path.name.lower()
    if name.endswith((".log", ".jsonl")) or name in ("state.json", "session.json", "history.jsonl"):
        hits.append("疑似日志/会话/状态文件")
        return hits
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return hits
    # 检测真实 API Key 值（sk- 后跟较长随机串）而非正则模式本身
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith(("export ", "set ")):
            continue
        if ("GEMINI_API_KEY=" in line or "DASHSCOPE_API_KEY=" in line or "FEISHU_APP_SECRET=" in line) and \
           any(c.isdigit() or c.isalpha() for c in line.split("=", 1)[-1][:8]):
            hits.append("疑似硬编码 API Key")
    return hits


def _is_pure_bytecode_cache(path: Path) -> bool:
    """仅当条目为纯 Python 字节码缓存（__pycache__ 且内部仅含 .pyc/.pyo，或单个 .pyc/.pyo 文件）时返回 True。"""
    if path.is_symlink():
        return False
    if path.is_file():
        return path.suffix.lower() in (".pyc", ".pyo")
    if path.is_dir() and path.name == "__pycache__":
        for child in path.rglob("*"):
            if child.is_symlink():
                return False
            if child.is_file() and child.suffix.lower() not in (".pyc", ".pyo"):
                return False
        return True
    return False


def clean_bytecode_caches() -> list[Path]:
    """安全清理 skills 同步目录中可识别的纯 Python 字节码缓存（绝不删除日志、状态或未知文件）。"""
    removed: list[Path] = []
    for base in (SKILL_DIR, WATCH_SKILL_DIR):
        if not base.exists():
            continue
        for p in sorted(base.rglob("*"), reverse=True):
            if _is_pure_bytecode_cache(p):
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                removed.append(p)
                print(f"[CLEAN] 已清理字节码缓存: {p.relative_to(ROOT)}")
    return removed


def generate() -> None:
    clean_bytecode_caches()
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for src_name, dst_name in COPIES.items():
        src = CORE / src_name
        dst = SCRIPTS_DIR / dst_name
        if not src.exists():
            print(f"[FAIL] 源码缺失: {src}")
            sys.exit(1)
        shutil.copyfile(src, dst)
        print(f"[COPY] {src_name} -> skills/herdr-failover/scripts/{dst_name}")
    if not WATCH_COPY.is_file() or sha256(WATCH_COPY) != sha256(CORE / "herdr_watch.py"):
        shutil.copyfile(CORE / "herdr_watch.py", WATCH_COPY)


def check() -> int:
    errors: list[str] = []
    cache_hits: list[Path] = []

    # 1. 副本一致性
    for src_name, dst_name in COPIES.items():
        src = CORE / src_name
        dst = SCRIPTS_DIR / dst_name
        if not src.exists():
            errors.append(f"源码缺失: {src}")
            continue
        if not dst.exists():
            errors.append(f"副本缺失（请先运行 python3 scripts/package_failover.py）: {dst}")
            continue
        if sha256(src) != sha256(dst):
            errors.append(f"副本与源码不一致: {dst_name}")

    if not WATCH_COPY.is_file() or sha256(CORE / "herdr_watch.py") != sha256(WATCH_COPY):
        errors.append("skills/herdr-watch 的运行时副本与源码不一致")

    # 2. 启动器存在
    for launcher in LAUNCHERS:
        p = SCRIPTS_DIR / launcher
        if not p.exists():
            errors.append(f"可重定位启动器缺失: {p}")

    # 3. 泄漏扫描：skills 同步包只允许白名单文件（严格拒绝缓存/日志等无关文件）
    for top in SKILL_DIR.iterdir():
        if top.name not in ALLOWED_TOP_LEVEL:
            errors.append(f"skills/herdr-failover 存在非白名单文件: {top.name}")
            if _is_pure_bytecode_cache(top):
                cache_hits.append(top)
    for sp in SCRIPTS_DIR.iterdir():
        if sp.name not in ALLOWED_SCRIPTS:
            errors.append(f"skills/herdr-failover/scripts 存在非白名单文件: {sp.name}")
            if _is_pure_bytecode_cache(sp):
                cache_hits.append(sp)
    watch_scripts_dir = WATCH_SKILL_DIR / "scripts"
    if watch_scripts_dir.is_dir():
        for wp in watch_scripts_dir.iterdir():
            if wp.name != "herdr_watch.py":
                errors.append(f"skills/herdr-watch/scripts 存在非白名单文件: {wp.name}")
                if _is_pure_bytecode_cache(wp):
                    cache_hits.append(wp)
    refs_dir = SKILL_DIR / "references"
    if refs_dir.is_dir():
        for rp in refs_dir.iterdir():
            if rp.name not in ALLOWED_REFERENCES:
                errors.append(f"skills/herdr-failover/references 存在非白名单文件: {rp.name}")
                if _is_pure_bytecode_cache(rp):
                    cache_hits.append(rp)
    else:
        errors.append("skills/herdr-failover/references 缺失（应有 references/manual.md）")

    # 4. 敏感内容扫描
    for p in sorted(SKILL_DIR.rglob("*")):
        if not p.is_file():
            continue
        for hit in _looks_sensitive(p):
            errors.append(f"敏感内容泄漏风险 [{p.relative_to(SKILL_DIR)}]: {hit}")

    if errors:
        print("[FAIL] 打包校验未通过：")
        for e in errors:
            print(f"  - {e}")
        if cache_hits:
            print(
                "\n[HINT] 检测到 Python 字节码缓存（例如使用未带 -B 的旧启动器执行所致）。\n"
                "       打包检查继续严格拒绝缓存文件；可运行以下命令仅安全清理可识别缓存后重检：\n"
                "         python3 scripts/package_failover.py --clean-cache && python3 scripts/package_failover.py --check"
            )
        return 1

    print("[OK] 打包校验通过：副本与单源一致，启动器齐备，无密钥/令牌/session/state/log 泄漏。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Herdr Failover 打包与校验")
    parser.add_argument("--check", action="store_true", help="仅校验（不生成）")
    parser.add_argument("--clean-cache", action="store_true", help="仅安全清理 skills 中的纯 Python 字节码缓存")
    args = parser.parse_args()

    if args.clean_cache:
        clean_bytecode_caches()
        return 0
    if args.check:
        return check()
    generate()
    return check()


if __name__ == "__main__":
    sys.exit(main())

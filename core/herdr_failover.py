#!/usr/bin/env python3
"""
Herdr Failover (herdr-failover)
主控 Coordinator 额度耗尽时的自动接替与交还守护进程。

当被监控的主控 Coordinator 因额度耗尽（429/503/quota exhausted）停止工作时，
本守护进程会按固定优先级自动拉起备用 CLI（cby -> pi -> agy）接替主控角色，
并在原主控额度恢复后自动完成交还。

状态机：
    MONITORING → COORDINATOR_DOWN → FAILOVER_ACTIVE → RECOVERY_DETECTED → HANDBACK → EXIT

设计要点：
- 直接复用 herdr_watch.py 中的工具函数（不复制代码）
- 全局互斥锁：~/.ai-cli/state/herdr_failover.lock
- 状态持久化：~/.ai-cli/state/failover/<group>.json
- 分组隔离日志：~/.ai-cli/logs/failover/<group>/failover.log
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# 复用同目录下 herdr_watch.py 的工具函数（严禁复制粘贴实现）
from herdr_watch import (
    detect_rate_limit_or_quota,
    find_cli_executable,
    format_duration,
    get_agent_info,
    get_all_herdr_agents,
    get_all_herdr_panes,
    get_base_dir,
    get_pane_info,
    infer_group,
    infer_worker_cli_type,
    is_pane_id_format,
    is_pid_alive,
    kill_pid,
    normalize_path,
    probe_cli_command,
    probe_worker_quota_recovery,
    read_agent_output,
    resolve_coordinator_target,
    resolve_herdr_cmd,
    safe_print,
    setup_logger,
)

# ==============================================================================
# 终端编码安全初始化
# ==============================================================================

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass


# ==============================================================================
# 备用 CLI 优先级（固定，不可配置）
# ==============================================================================

# 优先级固定：1.cby -> 2.pi -> 3.agy
# - name:        逻辑名称（用于日志/标签/状态）
# - probe_binary: 探活时查找的可执行文件（通过 find_cli_executable 解析）
# - probe_args:   探活参数（probe_binary 之后的参数）
# - start_cmd:    在新 Tab 中拉起备用 CLI 的 wrapper 命令
BACKUP_CLI_PRIORITY: list[dict[str, Any]] = [
    {
        "name": "cby",
        "probe_binary": "cby",
        "probe_args": ["-p", "1"],
        "start_cmd": "cby",
    },
    {
        "name": "pi",
        "probe_binary": "pi",
        "probe_args": ["-p", "--no-tools", "1"],
        "start_cmd": "piy",
    },
    {
        "name": "agy",
        "probe_binary": "agy",
        "probe_args": ["-p", "1", "--dangerously-skip-permissions"],
        "start_cmd": "agy",
    },
]


# ==============================================================================
# 基础路径与目录规范
# ==============================================================================

def get_failover_state_dir() -> Path:
    """获取 failover 状态持久化目录 ~/.ai-cli/state/failover"""
    state_dir = get_base_dir() / "state" / "failover"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def get_failover_logs_dir(group: str = "default") -> Path:
    """获取分组隔离的 failover 日志目录 ~/.ai-cli/logs/failover/<group>"""
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    logs_dir = get_base_dir() / "logs" / "failover" / safe_group
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_failover_state_file(group: str) -> Path:
    """获取指定分组的 failover 状态文件路径"""
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    return get_failover_state_dir() / f"{safe_group}.json"


def get_failover_lock_file() -> Path:
    """获取全局互斥锁文件路径"""
    return get_base_dir() / "state" / "herdr_failover.lock"


# ==============================================================================
# 状态持久化 (State Registry)
# ==============================================================================

def save_failover_state(state: dict[str, Any]) -> None:
    """持久化保存 failover 状态到 JSON 文件"""
    group = state.get("group", "default")
    target_path = get_failover_state_file(group)

    state["updated_at"] = time.time()
    state["updated_at_iso"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    tmp_path = target_path.with_suffix(".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        tmp_path.replace(target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def load_failover_state(group: str) -> Optional[dict[str, Any]]:
    """读取指定分组的 failover 状态"""
    target_path = get_failover_state_file(group)
    if not target_path.exists():
        return None
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_failover_states(group_filter: Optional[str] = None) -> list[dict[str, Any]]:
    """列出所有已注册的 failover 状态，自动标记僵尸进程"""
    state_dir = get_failover_state_dir()
    states: list[dict[str, Any]] = []

    for file_path in state_dir.glob("*.json"):
        if file_path.name.endswith(".tmp"):
            continue
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            continue

        pid = state.get("pid", 0)
        status = state.get("status", "unknown")
        if status in ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running"):
            if not is_pid_alive(pid):
                state["status"] = "stale"
                state["result_message"] = "守护进程异常终止（已自动标记为陈旧）"
                save_failover_state(state)

        state_group = state.get("group", "default")
        if group_filter and state_group != group_filter:
            continue
        states.append(state)

    states.sort(key=lambda s: s.get("updated_at", 0), reverse=True)
    return states


# ==============================================================================
# 全局互斥锁 (Mutex)
# ==============================================================================

def acquire_failover_lock(logger: Optional[logging.Logger] = None) -> Optional[Any]:
    """获取全局互斥锁，确保同一时刻只存在一个 failover 实例。失败返回 None。"""
    lock_path = get_failover_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        fh = open(lock_path, "a+")
    except Exception as exc:
        if logger:
            logger.error(f"无法打开互斥锁文件: {exc}")
        return None

    try:
        if sys.platform.startswith("win32"):
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        fh.close()
        if logger:
            logger.warning("检测到已有 failover 实例正在运行（互斥锁被占用）。")
        return None

    # 写入当前 PID 供诊断
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except Exception:
        pass

    return fh


def release_failover_lock(fh: Optional[Any]) -> None:
    """释放全局互斥锁"""
    if fh is None:
        return
    try:
        if sys.platform.startswith("win32"):
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


# ==============================================================================
# 备用 CLI 探活与启动
# ==============================================================================

def resolve_cli_binary(name: str) -> str:
    """解析 CLI 可执行文件路径，找不到时回退为原始名称"""
    return find_cli_executable(name) or name


def probe_backup_cli(cli: dict[str, Any], logger: Optional[logging.Logger] = None) -> bool:
    """探活指定备用 CLI 是否可用（返回 True 表示通道可用）"""
    binary = resolve_cli_binary(cli["probe_binary"])
    cmd = [binary, *cli["probe_args"]]
    return probe_cli_command(cmd, timeout=25, logger=logger, client_name=cli["name"].upper())


def select_backup_cli(logger: logging.Logger) -> Optional[dict[str, Any]]:
    """按固定优先级选择第一个可用的备用 CLI，全部不可用返回 None"""
    for cli in BACKUP_CLI_PRIORITY:
        logger.info(f"[SELECT] 探活备用 CLI [{cli['name']}] (命令: {cli['probe_binary']} {' '.join(cli['probe_args'])})...")
        if probe_backup_cli(cli, logger=logger):
            logger.info(f"[SELECT] 备用 CLI [{cli['name']}] 可用，选定为临时主控。")
            return cli
        logger.warning(f"[SELECT] 备用 CLI [{cli['name']}] 不可用，尝试下一个...")
    logger.error("[SELECT] 所有备用 CLI 均不可用，无法完成 failover 接替。")
    return None


def _find_key(obj: Any, key: str) -> Optional[Any]:
    """递归在 JSON 结构中查找指定 key 的值"""
    if isinstance(obj, dict):
        if key in obj and obj[key]:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r:
                return r
    return None


def _extract_pane_id(text: str) -> Optional[str]:
    """从 JSON 输出中递归提取 pane_id"""
    if not text or not text.strip():
        return None
    try:
        data = json.loads(text)
        pid = _find_key(data, "pane_id")
        if pid and isinstance(pid, str):
            return pid
    except Exception:
        pass
    # 兜底：正则匹配标准 pane_id
    m = re.search(r'"pane_id"\s*:\s*"([^"]+)"', text)
    if m:
        return m.group(1)
    return None


def create_failover_tab(herdr_cmd: list[str], label: str, cwd: Optional[str] = None) -> Optional[str]:
    """在新 Tab 中创建带标签的终端，返回 pane_id"""
    cmd = [*herdr_cmd, "tab", "create", "--label", label]
    if cwd:
        cmd += ["--cwd", cwd]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except Exception:
        return None

    pane_id = _extract_pane_id(proc.stdout) or _extract_pane_id(proc.stderr)
    if pane_id:
        return pane_id

    # 兜底：按 label 在 pane 列表中查找
    for p in get_all_herdr_panes(herdr_cmd):
        if p.get("label") == label or p.get("name") == label:
            pid = p.get("pane_id")
            if pid:
                return pid
    return None


def run_cli_in_pane(herdr_cmd: list[str], pane_id: str, start_cmd: str) -> bool:
    """在指定 Pane 中拉起备用 CLI"""
    try:
        proc = subprocess.run(
            [*herdr_cmd, "pane", "run", pane_id, start_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc.returncode == 0
    except Exception:
        return False


def send_prompt_to_pane(herdr_cmd: list[str], pane_id: str, prompt: str) -> bool:
    """向指定 Pane 注入 Prompt（send-text + send-keys enter，兼容不被 herdr agent 识别的 CLI）"""
    try:
        r1 = subprocess.run(
            [*herdr_cmd, "pane", "send-text", pane_id, prompt],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        time.sleep(0.25)
        r2 = subprocess.run(
            [*herdr_cmd, "pane", "send-keys", pane_id, "Enter"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return r1.returncode == 0 and r2.returncode == 0
    except Exception:
        return False


def wait_for_pane_ready(herdr_cmd: list[str], pane_id: str, timeout: int = 90) -> bool:
    """等待新创建的 Pane 就绪（出现可查询的 pane 信息）"""
    start = time.time()
    while time.time() - start < timeout:
        try:
            pane_info = get_pane_info(herdr_cmd, pane_id)
            if pane_info:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


# ==============================================================================
# 主控失效检测
# ==============================================================================

def detect_service_unavailable(output_text: str) -> Optional[dict[str, Any]]:
    """补充检测 503/502/服务不可用 等 5xx 错误（detect_rate_limit_or_quota 覆盖 429 与配额）"""
    if not output_text or not output_text.strip():
        return None
    text_lower = output_text.lower()
    patterns = [
        r"\b503\b",
        r"\b502\b",
        r"service unavailable",
        r"service temporarily unavailable",
        r"server overloaded",
        r"capacity overloaded",
        r"internal server error",
    ]
    if any(re.search(p, text_lower) for p in patterns):
        return {
            "limit_type": "service_unavailable",
            "duration_seconds": 900,
            "target_time": time.time() + 900,
            "target_time_str": datetime.fromtimestamp(time.time() + 900).strftime("%Y-%m-%d %H:%M:%S"),
            "reason": "服务不可用(5xx)",
        }
    return None


def detect_coordinator_down(output_text: str) -> Optional[dict[str, Any]]:
    """综合检测主控是否失效：429/503/quota exhausted"""
    limit_info = detect_rate_limit_or_quota(output_text)
    if limit_info:
        return limit_info
    return detect_service_unavailable(output_text)


# ==============================================================================
# 上下文收集 (COORDINATOR_DOWN 阶段)
# ==============================================================================

def collect_worker_list(herdr_cmd: list[str], coordinator_pane_id: Optional[str]) -> list[dict[str, Any]]:
    """收集当前同 workspace 下的所有 worker（pane_id/name/status/cwd）"""
    workers: list[dict[str, Any]] = []
    for agent in get_all_herdr_agents(herdr_cmd):
        pid = agent.get("pane_id") or agent.get("id")
        if not pid:
            continue
        name = agent.get("name") or agent.get("agent") or pid
        status = agent.get("agent_status") or agent.get("status") or "unknown"
        cwd = agent.get("cwd") or agent.get("workdir") or ""
        workers.append({
            "pane_id": pid,
            "name": name,
            "status": status,
            "cwd": cwd,
        })
    return workers


def collect_flag_files(workers: list[dict[str, Any]], coordinator_cwd: str) -> list[str]:
    """收集各 worker 与主控 cwd 下的 .done / .blocked 标志文件"""
    flags: list[str] = []
    seen: set[str] = set()
    cwds: list[str] = []
    if coordinator_cwd:
        cwds.append(coordinator_cwd)
    for w in workers:
        cwd = w.get("cwd")
        if cwd:
            cwds.append(cwd)
    if not cwds:
        cwds.append(str(Path.cwd()))

    for cwd in cwds:
        try:
            for pattern in ("*.done", "*.blocked"):
                import glob as _glob
                for p in _glob.glob(os.path.join(cwd, pattern)):
                    if p not in seen:
                        seen.add(p)
                        flags.append(p)
        except Exception:
            continue
    return flags


def format_worker_table(workers: list[dict[str, Any]]) -> str:
    """将 worker 列表格式化为可读文本"""
    if not workers:
        return "(无活跃 worker)"
    lines = [f"{'PANE_ID':<12} {'NAME':<16} {'STATUS':<10} {'CWD'}"]
    for w in workers:
        lines.append(
            f"{str(w.get('pane_id', '-')):<12} {str(w.get('name', '-')):<16} "
            f"{str(w.get('status', '-')):<10} {str(w.get('cwd', '-'))}"
        )
    return "\n".join(lines)


def build_handover_prompt(
    coordinator_pane_id: str,
    coordinator_cli_type: str,
    coordinator_last_output: str,
    worker_list: list[dict[str, Any]],
    flag_files: list[str],
) -> str:
    """构造交接 Prompt（原主控身份、状态摘要、待办事项、Worker 列表）"""
    worker_table = format_worker_table(worker_list)
    pending = "\n".join(f"- {f}" for f in flag_files) if flag_files else "(无待处理标志文件)"
    last_output = (coordinator_last_output or "(未能读取到主控最近输出)")[-3000:]

    return (
        "## 主控失效自动接替通知\n\n"
        f"原主控 [{coordinator_pane_id}] ({coordinator_cli_type}) 因额度耗尽无法继续工作。\n"
        "你被自动拉起作为临时主控，请接替其完成以下工作。\n\n"
        "### 原主控最后状态\n"
        f"{last_output}\n\n"
        "### 当前 Worker 列表\n"
        f"{worker_table}\n\n"
        "### 待处理的通知\n"
        f"{pending}\n\n"
        "### 操作指南\n"
        "1. 使用 herdr-watch 工具分配 agy 继续进行任务的开发\n"
        "2. 原主控额度恢复后，failover 系统会通知你交还\n"
        f"3. 交还时请通过 herdr agent prompt 向原主控 [{coordinator_pane_id}] 发送完整进度摘要"
    )


def build_handback_prompt(coordinator_pane_id: str) -> str:
    """构造交还指令 Prompt（发送给备用 CLI）"""
    return (
        "【主控恢复交还通知】原主控额度已恢复。"
        "请整理当前进度，通过 herdr agent prompt 向原主控 "
        f"[{coordinator_pane_id}] 发送交接摘要。"
    )


def build_recovery_notification(group: str) -> str:
    """构造发送给原主控的恢复通知"""
    return (
        f"Herdr Failover 通知：主控额度已恢复，分组 [{group}] 的临时主控已完成交还，"
        "请接收临时主控发来的进度摘要并继续后续工作。"
    )


# ==============================================================================
# 子命令实现 (cmd_ps / cmd_stop / cmd_logs)
# ==============================================================================

def cmd_ps(args: argparse.Namespace) -> int:
    """展示 failover 状态看板 (herdr-failover ps)"""
    group_filter = getattr(args, "group", None)
    states = list_failover_states(group_filter=group_filter)

    if getattr(args, "json", False):
        safe_print(json.dumps(states, indent=2, ensure_ascii=False))
        return 0

    if not states:
        scope = f"分组 [{group_filter}] 下" if group_filter else "系统内"
        safe_print(f"当前{scope}没有发现 failover 守护实例。")
        safe_print("提示：使用 `herdr-failover start --coordinator <pane_id> --daemon` 启动一个 failover 守护。")
        return 0

    header = f"{'GROUP':<16} {'COORDINATOR':<16} {'STATUS':<20} {'BACKUP':<8} {'PID':<8} {'ELAPSED':<9} {'DETAIL'}"
    safe_print("=" * 120)
    safe_print(header)
    safe_print("-" * 120)

    for s in states:
        group = str(s.get("group", "default"))[:15]
        coordinator = str(s.get("coordinator", "-"))[:15]
        status = str(s.get("status", "-")).upper()
        backup = str((s.get("backup_cli") or {}).get("name", "-"))[:7]
        pid = str(s.get("pid", "-"))[:7]

        start_t = s.get("start_time", 0)
        updated_t = s.get("updated_at", 0)
        active_statuses = ("MONITORING", "COORDINATOR_DOWN", "FAILOVER_ACTIVE", "RECOVERY_DETECTED", "HANDBACK", "RUNNING")
        elapsed_secs = (time.time() - start_t) if status in active_statuses else (updated_t - start_t)
        elapsed_str = format_duration(max(0, elapsed_secs))[:8]

        detail = str(s.get("result_message") or s.get("detail") or "")
        backup_pane = (s.get("backup_cli") or {}).get("pane_id")
        if backup_pane:
            detail = f"备用主控: {backup}@{backup_pane}" + (f" | {detail}" if detail else "")

        safe_print(f"{group:<16} {coordinator:<16} {status:<20} {backup:<8} {pid:<8} {elapsed_str:<9} {detail}")

    safe_print("=" * 120)
    safe_print(f"共计 {len(states)} 个 failover 守护实例。")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    """安全停止 failover 守护进程 (herdr-failover stop [coordinator_pane_id])"""
    group_filter = getattr(args, "group", None)
    coordinator_filter = getattr(args, "coordinator", None)

    states = list_failover_states(group_filter=group_filter)
    if coordinator_filter:
        matched = [s for s in states if s.get("coordinator") == coordinator_filter or s.get("coordinator_pane_id") == coordinator_filter]
    else:
        matched = states

    if not matched:
        if coordinator_filter:
            safe_print(f"未找到 Coordinator [{coordinator_filter}] 的 failover 守护记录。")
        else:
            safe_print("未找到任何 failover 守护记录。")
        return 1

    for s in matched:
        pid = s.get("pid", 0)
        group = s.get("group", "default")
        coord = s.get("coordinator", "-")
        if s.get("status") in ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running") and is_pid_alive(pid):
            kill_pid(pid)
            s["status"] = "killed"
            s["result_message"] = "由用户手动执行 herdr-failover stop 中止"
            save_failover_state(s)
            safe_print(f"[OK] 已终止 Coordinator [{coord}]（分组: [{group}]）的 failover 守护进程 (PID: {pid})。")
        else:
            s["status"] = "killed"
            s["result_message"] = "守护已不在运行中，已标记为 killed"
            save_failover_state(s)
            safe_print(f"[INFO] Coordinator [{coord}]（分组: [{group}]）当前已不在运行中，已标记为 killed。")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    """查看或跟踪 failover 日志 (herdr-failover logs [-f])"""
    group_filter = getattr(args, "group", None)
    target_log: Optional[Path] = None

    if group_filter:
        p = get_failover_logs_dir(group_filter) / "failover.log"
        if p.exists():
            target_log = p
    else:
        states = list_failover_states()
        for s in states:
            log_file = s.get("log_file")
            if log_file and os.path.exists(log_file):
                target_log = Path(log_file)
                break
        if not target_log:
            # 检索最近的分组日志
            base = get_base_dir() / "logs" / "failover"
            candidates = sorted(base.glob("*/failover.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            if candidates:
                target_log = candidates[0]

    if not target_log or not target_log.exists():
        safe_print("未找到 failover 日志文件。")
        safe_print(f"检索路径: {get_base_dir() / 'logs' / 'failover'}")
        return 1

    safe_print(f"==> 日志源: {target_log} <==")
    lines_count = getattr(args, "lines", 50)
    follow = getattr(args, "follow", False)

    try:
        with open(target_log, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            for line in all_lines[-lines_count:]:
                sys.stdout.write(line)
            sys.stdout.flush()

            if follow:
                f.seek(0, os.SEEK_END)
                while True:
                    cur_line = f.readline()
                    if cur_line:
                        sys.stdout.write(cur_line)
                        sys.stdout.flush()
                    else:
                        time.sleep(0.5)
    except KeyboardInterrupt:
        safe_print("\n已停止日志跟踪。")
    return 0


# ==============================================================================
# 核心状态机守护 (cmd_start)
# ==============================================================================

def cmd_start(args: argparse.Namespace) -> int:
    """启动 failover 守护进程"""
    herdr_cmd = resolve_herdr_cmd()

    # 校验并解析 Coordinator 目标，防止通用 CLI 名称导致歧义
    target_coord, coord_pane_id, coord_err = resolve_coordinator_target(herdr_cmd, args.coordinator)
    if coord_err and not is_pane_id_format(args.coordinator):
        safe_print(f"[ERROR] Coordinator 目标解析失败: {coord_err}")
        safe_print("提示：必须指定唯一的 pane_id（如 --coordinator $HERDR_PANE_ID 或具体 pane_id 如 w0:p8）或唯一 Agent 名称。")
        return 2

    final_coord = coord_pane_id if (coord_pane_id and not is_pane_id_format(args.coordinator)) else args.coordinator
    group = infer_group(args.group, final_coord, herdr_cmd)

    if args.log_file:
        log_file = normalize_path(args.log_file) or args.log_file
    else:
        log_file = str(get_failover_logs_dir(group) / "failover.log")

    # 互斥锁检测（全局仅允许一个 failover 实例）
    existing = list_failover_states()
    for s in existing:
        if s.get("status") in ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running"):
            old_pid = s.get("pid", 0)
            if is_pid_alive(old_pid):
                if not getattr(args, "force", False):
                    safe_print(f"[CONFLICT] 已存在正在运行的 failover 守护实例！")
                    safe_print(f"   Group: {s.get('group')} | Coordinator: {s.get('coordinator')} | PID: {old_pid} | 状态: {s.get('status')}")
                    safe_print("\n操作提示：")
                    safe_print(f"   - 查看状态:   herdr-failover ps")
                    safe_print(f"   - 查看日志:   herdr-failover logs -f")
                    safe_print(f"   - 停止旧实例: herdr-failover stop {s.get('coordinator')}")
                    safe_print("   - 强制覆盖:   在启动命令末尾追加 --force")
                    return 2
                else:
                    safe_print(f"[WARN] 检测到活跃 failover 实例 (PID {old_pid})，因指定 --force，正在强制终止并重启...")
                    kill_pid(old_pid)
            else:
                safe_print(f"[INFO] 检测到残留陈旧记录 (PID {old_pid} 已退出)，自动清理并接管。")

    # 后台守护启动 (Daemon)
    if args.daemon:
        filtered_args = []
        raw_args = sys.argv[1:]
        for a in raw_args:
            if a in ("--daemon", "-d", "--background", "start"):
                continue
            filtered_args.append(a)
        daemon_cmd_args = ["start", *filtered_args]
        if "--group" not in daemon_cmd_args and "-g" not in daemon_cmd_args:
            daemon_cmd_args.extend(["--group", group])
        if "--log-file" not in daemon_cmd_args:
            daemon_cmd_args.extend(["--log-file", log_file])

        script_abs = os.path.abspath(__file__)
        python_bin = sys.executable
        cmd = [python_bin, script_abs, *daemon_cmd_args]

        if sys.platform.startswith("win32"):
            CREATE_NO_WINDOW = 0x08000000
            proc = subprocess.Popen(
                cmd,
                creationflags=CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        safe_print(f"[OK] Herdr Failover 已在后台静默运行 (PID: {proc.pid})")
        safe_print(f"   Coordinator: {final_coord}")
        safe_print(f"   分组 (Group):  {group}")
        safe_print(f"   检测间隔:     {args.check_interval}s | 恢复探活间隔: {args.probe_interval}s")
        safe_print(f"   隔离日志:     {log_file}")
        safe_print(f"   看板命令:     herdr-failover ps")
        safe_print(f"   日志跟踪:     herdr-failover logs -f")
        return 0

    # 前台/守护进程实际运行主逻辑
    logger = setup_logger(log_file)
    lock_fh = acquire_failover_lock(logger=logger)
    if lock_fh is None:
        logger.error("无法获取全局互斥锁，可能存在另一个正在运行的 failover 实例，本次启动终止。")
        return 2

    try:
        return _run_failover_loop(args, herdr_cmd, final_coord, coord_pane_id, group, log_file, logger)
    finally:
        release_failover_lock(lock_fh)


def _run_failover_loop(
    args: argparse.Namespace,
    herdr_cmd: list[str],
    final_coord: str,
    coord_pane_id: Optional[str],
    group: str,
    log_file: str,
    logger: logging.Logger,
) -> int:
    """failover 核心状态机主循环"""
    start_time = time.time()
    current_pid = os.getpid()

    logger.info("=" * 80)
    logger.info(
        f"Herdr Failover 启动 | Coordinator: [{final_coord}] | Group: [{group}] | "
        f"check_interval: {args.check_interval}s | probe_interval: {args.probe_interval}s"
    )
    logger.info("=" * 80)

    state: dict[str, Any] = {
        "task_id": f"{group}__failover",
        "coordinator": final_coord,
        "coordinator_pane_id": coord_pane_id or (final_coord if is_pane_id_format(final_coord) else ""),
        "coordinator_cli_type": "generic",
        "group": group,
        "pid": current_pid,
        "status": "monitoring",
        "start_time": start_time,
        "start_time_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "check_interval": args.check_interval,
        "probe_interval": args.probe_interval,
        "log_file": log_file,
        "backup_cli": None,
        "result_message": "",
        "detail": "",
    }
    save_failover_state(state)

    # 状态机
    # MONITORING → COORDINATOR_DOWN → FAILOVER_ACTIVE → RECOVERY_DETECTED → HANDBACK → EXIT
    consecutive_recovery_success = 0
    down_confirmed = False

    while True:
        # 支持外部 stop 动态终止：检测自身状态是否被外部置为 killed
        live_state = load_failover_state(group)
        if live_state and live_state.get("status") in ("killed", "stopped"):
            logger.info("检测到外部停止指令，failover 守护退出。")
            state["status"] = "stopped"
            save_failover_state(state)
            return 0

        loop_now = time.time()

        # ----------------------------------------------------------------------
        # MONITORING：定时读取主控终端输出，检测 429/503/quota exhausted
        # ----------------------------------------------------------------------
        if state.get("status") == "monitoring":
            state["detail"] = f"监控主控中（每 {args.check_interval}s 检测一次）"
            save_failover_state(state)

            coord_output = read_agent_output(herdr_cmd, final_coord, lines=50)
            coord_info = get_agent_info(herdr_cmd, final_coord)
            coord_status = coord_info.get("status", "unknown")
            coord_cli_type = infer_worker_cli_type(final_coord, group, coord_output, coord_info)
            state["coordinator_cli_type"] = coord_cli_type
            state["coordinator_status"] = coord_status

            down_info = detect_coordinator_down(coord_output)
            if down_info:
                logger.warning(
                    f"[MONITORING] 检测到主控 [{final_coord}] 可能失效 ({down_info.get('reason')})，进入二次确认阶段..."
                )
                state["status"] = "coordinator_down"
                state["detail"] = f"首次检测到失效 ({down_info.get('reason')})，等待二次确认"
                state["down_info"] = down_info
                state["down_first_detect_time"] = loop_now
                save_failover_state(state)
                time.sleep(30)
                continue

            save_failover_state(state)
            time.sleep(args.check_interval)
            continue

        # ----------------------------------------------------------------------
        # COORDINATOR_DOWN：二次确认 + 收集上下文
        # ----------------------------------------------------------------------
        if state.get("status") == "coordinator_down":
            state["detail"] = "二次确认主控失效中..."
            save_failover_state(state)

            coord_output = read_agent_output(herdr_cmd, final_coord, lines=100)
            down_info = detect_coordinator_down(coord_output)

            if not down_info:
                logger.info("[COORDINATOR_DOWN] 二次检测未复现失效，判定为误判，返回监控状态。")
                state["status"] = "monitoring"
                state["detail"] = "二次确认未复现，恢复监控"
                state.pop("down_info", None)
                save_failover_state(state)
                continue

            logger.warning(f"[COORDINATOR_DOWN] 二次确认主控 [{final_coord}] 已失效 ({down_info.get('reason')})，开始收集上下文...")

            # 收集上下文
            workers = collect_worker_list(herdr_cmd, coord_pane_id)
            last_output = read_agent_output(herdr_cmd, final_coord, lines=100)
            flag_files = collect_flag_files(workers, str(Path.cwd()))
            coord_cli_type = state.get("coordinator_cli_type", "generic")

            state["workers"] = workers
            state["last_output"] = last_output
            state["flag_files"] = flag_files
            state["down_confirmed_time"] = loop_now
            state["status"] = "failover_active"
            state["detail"] = f"主控失效已确认 ({down_info.get('reason')})，准备拉起备用 CLI"
            save_failover_state(state)

            logger.info(f"[CONTEXT] 收集到 {len(workers)} 个 worker，{len(flag_files)} 个标志文件。")
            continue

        # ----------------------------------------------------------------------
        # FAILOVER_ACTIVE：按优先级拉起备用 CLI，注入交接 Prompt，启动 probe 循环
        # ----------------------------------------------------------------------
        if state.get("status") == "failover_active":
            backup_cli = state.get("backup_cli")
            if not backup_cli:
                logger.warning("[FAILOVER_ACTIVE] 按固定优先级选择备用 CLI (cby -> pi -> agy)...")
                selected = select_backup_cli(logger)
                if selected is None:
                    # 全部不可用，继续停留在本状态并等待下一个 probe 周期重试
                    state["detail"] = "所有备用 CLI 均不可用，等待下一周期重试"
                    state["result_message"] = "备用 CLI 全部不可用，failover 接替暂未完成"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                label = f"failover-{selected['name']}"
                logger.info(f"[FAILOVER_ACTIVE] 在新 Tab 中拉起备用 CLI [{selected['name']}] (label: {label})...")
                pane_id = create_failover_tab(herdr_cmd, label, cwd=str(Path.cwd()))
                if not pane_id:
                    logger.error("[FAILOVER_ACTIVE] 创建 failover Tab 失败，无法获取 pane_id，等待重试...")
                    state["detail"] = "创建 failover Tab 失败，等待重试"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                logger.info(f"[FAILOVER_ACTIVE] 新 Tab pane_id: [{pane_id}]，拉起 CLI [{selected['start_cmd']}]...")
                if not run_cli_in_pane(herdr_cmd, pane_id, selected["start_cmd"]):
                    logger.warning(f"[FAILOVER_ACTIVE] 在 pane [{pane_id}] 中拉起 CLI [{selected['start_cmd']}] 失败，等待重试...")
                    state["detail"] = "拉起备用 CLI 失败，等待重试"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                # 等待就绪
                logger.info("[FAILOVER_ACTIVE] 等待备用 CLI 就绪...")
                if not wait_for_pane_ready(herdr_cmd, pane_id, timeout=90):
                    logger.warning("[FAILOVER_ACTIVE] 备用 CLI 未在预期时间内就绪，仍尝试注入交接 Prompt...")

                backup_cli = {
                    "name": selected["name"],
                    "pane_id": pane_id,
                    "label": label,
                }
                state["backup_cli"] = backup_cli
                state["backup_launch_time"] = time.time()

                prompt = build_handover_prompt(
                    coordinator_pane_id=state.get("coordinator_pane_id") or final_coord,
                    coordinator_cli_type=state.get("coordinator_cli_type", "generic"),
                    coordinator_last_output=state.get("last_output", ""),
                    worker_list=state.get("workers", []),
                    flag_files=state.get("flag_files", []),
                )
                logger.info("[FAILOVER_ACTIVE] 注入交接 Prompt (send-text + send-keys enter)...")
                if send_prompt_to_pane(herdr_cmd, pane_id, prompt):
                    logger.info(f"[FAILOVER_ACTIVE] 交接 Prompt 已注入备用主控 [{selected['name']}]@{pane_id}。")
                    state["result_message"] = f"已拉起备用主控 {selected['name']}@{pane_id}"
                else:
                    logger.error("[FAILOVER_ACTIVE] 交接 Prompt 注入失败！")
                    state["result_message"] = f"备用主控 {selected['name']}@{pane_id} 已拉起，但 Prompt 注入失败"

                state["detail"] = f"备用主控 {selected['name']}@{pane_id} 已接管，进入恢复探活阶段"
                state["status"] = "recovery_detected"
                state["next_probe_time"] = time.time() + args.probe_interval
                state["probe_count"] = 0
                save_failover_state(state)
                continue

            # 已有 backup_cli（理论上不会走到这里，防御性保留）
            state["status"] = "recovery_detected"
            state["next_probe_time"] = time.time() + args.probe_interval
            save_failover_state(state)
            continue

        # ----------------------------------------------------------------------
        # RECOVERY_DETECTED：定时 probe 原主控 API，连续 2 次成功确认恢复
        # ----------------------------------------------------------------------
        if state.get("status") == "recovery_detected":
            now = time.time()
            next_probe = state.get("next_probe_time", 0)
            if now < next_probe:
                rem_secs = max(0, int(next_probe - now))
                state["detail"] = f"等待原主控额度恢复探活（下次剩余: {format_duration(rem_secs)}）"
                save_failover_state(state)
                time.sleep(min(args.check_interval, 15))
                continue

            state["probe_count"] = state.get("probe_count", 0) + 1
            probe_count = state["probe_count"]
            cli_type = state.get("coordinator_cli_type") or infer_worker_cli_type(final_coord, group)
            logger.info(f"[RECOVERY_DETECTED] 第 {probe_count} 次探活原主控 [{final_coord}] (客户端: {cli_type.upper()})...")

            recovered = probe_worker_quota_recovery(
                cli_type=cli_type,
                worker_name=final_coord,
                group=group,
                logger=logger,
            )

            if recovered:
                consecutive_recovery_success += 1
                logger.info(f"[RECOVERY_DETECTED] 探活成功 ({consecutive_recovery_success}/2)，等待 30s 二次确认...")
                if consecutive_recovery_success >= 2:
                    logger.info("[RECOVERY_DETECTED] 原主控额度已连续 2 次探活成功，确认恢复，进入交还阶段。")
                    state["status"] = "handback"
                    state["detail"] = "原主控额度已恢复，开始交还"
                    save_failover_state(state)
                    continue
                state["next_probe_time"] = time.time() + 30
                save_failover_state(state)
                time.sleep(1)
                continue
            else:
                consecutive_recovery_success = 0
                logger.info(f"[RECOVERY_DETECTED] 第 {probe_count} 次探活未通过，原主控额度仍未恢复。")
                state["next_probe_time"] = time.time() + args.probe_interval
                save_failover_state(state)
                continue

        # ----------------------------------------------------------------------
        # HANDBACK：通知备用 CLI 交还，等待 idle，通知原主控，退出
        # ----------------------------------------------------------------------
        if state.get("status") == "handback":
            backup_cli = state.get("backup_cli") or {}
            backup_pane = backup_cli.get("pane_id")
            backup_name = backup_cli.get("name", "备用主控")

            logger.info(f"[HANDBACK] 向备用主控 [{backup_name}] 发送交还指令...")
            handback_prompt = build_handback_prompt(state.get("coordinator_pane_id") or final_coord)
            if backup_pane:
                send_prompt_to_pane(herdr_cmd, backup_pane, handback_prompt)

            # 等待备用 CLI 变为 idle
            logger.info("[HANDBACK] 等待备用主控变为 idle...")
            wait_start = time.time()
            while time.time() - wait_start < 300:
                backup_status = "unknown"
                if backup_pane:
                    backup_info = get_agent_info(herdr_cmd, backup_pane)
                    backup_status = backup_info.get("status", "unknown")
                if backup_status == "idle":
                    break
                time.sleep(10)

            # 向原主控发送恢复通知
            recovery_msg = build_recovery_notification(group)
            logger.info(f"[HANDBACK] 向原主控 [{final_coord}] 发送恢复通知...")
            try:
                subprocess.run(
                    [*herdr_cmd, "agent", "prompt", final_coord, recovery_msg],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            except Exception as exc:
                logger.warning(f"[HANDBACK] 向原主控发送恢复通知异常: {exc}")

            state["status"] = "exited"
            state["detail"] = "交还完成，守护退出"
            state["result_message"] = f"已交还：原主控 [{final_coord}] 已恢复，备用主控 [{backup_name}] 已通知交还"
            state["end_time"] = time.time()
            save_failover_state(state)

            logger.info("=" * 80)
            logger.info(f"[HANDBACK] 交还完成。原主控 [{final_coord}] 已恢复，failover 守护正常退出。")
            logger.info("=" * 80)
            return 0

        # ----------------------------------------------------------------------
        # EXIT 或其他未知状态：安全退出
        # ----------------------------------------------------------------------
        if state.get("status") in ("exited", "killed", "stopped", "error"):
            logger.info(f"failover 守护退出 (状态: {state.get('status')})。")
            return 0

        # 防御性兜底：未知状态退回监控
        logger.warning(f"未知状态 [{state.get('status')}]，退回监控状态。")
        state["status"] = "monitoring"
        save_failover_state(state)
        time.sleep(args.check_interval)


# ==============================================================================
# 命令行参数入口解析
# ==============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="herdr-failover",
        description="Herdr Failover: 主控 Coordinator 额度耗尽时的自动接替与交还守护进程",
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="子命令")

    # 1. ps 看板子命令
    p_ps = subparsers.add_parser("ps", aliases=["list"], help="列出 failover 守护实例")
    p_ps.add_argument("-g", "--group", help="按分组过滤")
    p_ps.add_argument("-a", "--all", action="store_true", help="显示包含已退出/陈旧的历史记录")
    p_ps.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    # 2. stop 停止子命令
    p_stop = subparsers.add_parser("stop", aliases=["kill"], help="停止 failover 守护进程")
    p_stop.add_argument("coordinator", nargs="?", help="被监控的主控 pane_id（可选，缺省停止全部）")
    p_stop.add_argument("-g", "--group", help="按分组过滤")

    # 3. logs 日志查看子命令
    p_logs = subparsers.add_parser("logs", help="查看 failover 日志")
    p_logs.add_argument("-g", "--group", help="按分组过滤")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="输出末尾行数 (默认 50)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续跟踪日志输出 (类似 tail -f)")

    # 4. start 启动子命令
    p_start = subparsers.add_parser("start", help="启动 failover 后台守护")
    p_start.add_argument("-c", "--coordinator", required=True, help="被监控的主控 Agent 的 pane_id 或名称 (如 $HERDR_PANE_ID)")
    p_start.add_argument("-g", "--group", help="所属分组/Session/项目 (默认自动推断)")
    p_start.add_argument("--check-interval", type=int, default=45, help="检测间隔秒数 (默认 45 秒)")
    p_start.add_argument("--probe-interval", type=int, default=300, help="额度恢复探活间隔秒数 (默认 300 秒 = 5分钟)")
    p_start.add_argument("-d", "--daemon", "--background", action="store_true", help="以后台守护进程模式静默运行")
    p_start.add_argument("--force", action="store_true", help="强制覆盖已有的 failover 守护实例")
    p_start.add_argument("--log-file", help="自定义日志输出文件（默认按分组隔离自动存放）")

    return parser


def main() -> int:
    parser = build_parser()

    known_subcommands = {"ps", "list", "stop", "kill", "logs", "start"}
    argv = sys.argv[1:]

    if not argv:
        parser.print_help()
        return 0

    first_arg = argv[0]
    if first_arg not in known_subcommands and not first_arg.startswith(("-h", "--help")):
        argv = ["start", *argv]

    args = parser.parse_args(argv)

    subcmd = args.subcommand
    if subcmd in ("ps", "list"):
        return cmd_ps(args)
    elif subcmd in ("stop", "kill"):
        return cmd_stop(args)
    elif subcmd == "logs":
        return cmd_logs(args)
    elif subcmd == "start":
        return cmd_start(args)
    else:
        parser.print_help()
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        crash_log = get_base_dir() / "crash.log"
        try:
            with open(crash_log, "a", encoding="utf-8") as f:
                f.write(f"\n[{datetime.now().isoformat()}] herdr-failover CRASH:\n")
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise

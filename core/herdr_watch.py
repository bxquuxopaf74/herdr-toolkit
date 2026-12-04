#!/usr/bin/env python3
"""
Herdr Watchdog (herdr-watch)
跨平台、事件驱动的 Agent 任务监听与自动唤醒编排工具。
支持 Codex、AGY (Antigravity)、Claude 等任何基于 Herdr 的 Agent 互为监工或工人。
可在 Windows PowerShell 和 WSL Linux 两端无缝运行。

新增特性：
- 状态持久化与注册表中心 (~/.ai-cli/state/watches/)
- 多 Session 防重复互锁与排他锁 (Mutex) + 跨 Session 接管 (takeover)
- 按 Herdr 分组 (Group/Session/Workspace) 隔离的日志系统 (~/.ai-cli/logs/watches/<group>/<worker>.log)
- CLI 原生可视化状态看板 (herdr-watch ps / top / logs / stop / clean)
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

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


def safe_print(*args: Any, **kwargs: Any) -> None:
    """安全的打印函数，避免 Windows 控制台编码崩溃"""
    if sys.stdout is not None:
        try:
            print(*args, **kwargs)
        except Exception:
            try:
                text = " ".join(str(a) for a in args)
                sys.stdout.buffer.write((text + "\n").encode("utf-8", errors="replace"))
                sys.stdout.buffer.flush()
            except Exception:
                pass


# ==============================================================================
# 基础路径与目录规范
# ==============================================================================

def get_base_dir() -> Path:
    """获取 ~/.ai-cli 根目录路径"""
    return Path.home() / ".ai-cli"


def get_state_dir() -> Path:
    """获取状态注册表目录 ~/.ai-cli/state/watches"""
    state_dir = get_base_dir() / "state" / "watches"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def get_logs_dir(group: str = "default") -> Path:
    """获取分组隔离的日志目录 ~/.ai-cli/logs/watches/<group>"""
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    logs_dir = get_base_dir() / "logs" / "watches" / safe_group
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_task_file_path(group: str, worker: str) -> Path:
    """获取指定分组与 worker 的状态文件路径"""
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    safe_worker = re.sub(r'[\\/:*?"<>|]', "_", worker.strip())
    return get_state_dir() / f"{safe_group}__{safe_worker}.json"


def load_watchdog_config() -> dict[str, Any]:
    """读取全局 ~/.ai-cli/config.json 配置，提供默认值"""
    cfg: dict[str, Any] = {
        "enable_agy_switch": False,  # 默认关闭 Agy 自动切号
        "probe_interval": 1800,      # 默认 30 分钟探活一次
        "auto_unblock": True,
    }
    cfg_file = get_base_dir() / "config.json"
    if cfg_file.exists():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
                if isinstance(user_cfg, dict):
                    cfg.update(user_cfg)
        except Exception:
            pass
    return cfg


def resolve_enable_agy_switch(args: Any) -> bool:
    """
    优先级决议是否开启 Agy 账号自动轮换：
    1. 命令行参数（--enable-agy-switch / --no-agy-switch）
    2. 环境变量 HERDR_ENABLE_AGY_SWITCH (1/true/yes/0/false/no)
    3. 全局配置文件 ~/.ai-cli/config.json 中的 enable_agy_switch
    4. 默认关闭 (False)
    """
    cli_val = getattr(args, "enable_agy_switch", None)
    if cli_val is not None:
        return bool(cli_val)

    env_val = os.environ.get("HERDR_ENABLE_AGY_SWITCH")
    if env_val is not None:
        return env_val.strip().lower() in ("1", "true", "yes", "on")

    cfg = load_watchdog_config()
    return bool(cfg.get("enable_agy_switch", False))


# ==============================================================================
# 跨平台系统辅助（进程检查、路径自适应）
# ==============================================================================

def normalize_path(path_str: Optional[str]) -> Optional[str]:
    """自适应在 Windows 与 WSL 之间的路径转换"""
    if not path_str:
        return None
    raw = path_str.strip().strip("'\"")
    if not raw:
        return None

    is_wsl = sys.platform.startswith("linux") and (
        os.path.exists("/proc/sys/fs/binfmt_misc/WSLInterop")
        or "microsoft" in getattr(os, "uname", lambda: type("obj", (), {"release": ""})())().release.lower()
    )
    is_win = sys.platform.startswith("win32")

    if is_wsl:
        m = re.match(r"^([a-zA-Z]):[/\\](.*)", raw)
        if m:
            drive, rest = m.group(1).lower(), m.group(2).replace("\\", "/")
            return f"/mnt/{drive}/{rest}"
    elif is_win:
        m = re.match(r"^/mnt/([a-zA-Z])/(.*)", raw)
        if m:
            drive, rest = m.group(1).upper(), m.group(2)
            return f"{drive}:/{rest}"

    return raw


def is_pid_alive(pid: int) -> bool:
    """跨平台判断指定 PID 进程是否仍在运行"""
    if pid <= 0:
        return False
    if sys.platform.startswith("win32"):
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h_process:
            return False
        exit_code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(h_process, ctypes.byref(exit_code)):
            kernel32.CloseHandle(h_process)
            STILL_ACTIVE = 259
            return exit_code.value == STILL_ACTIVE
        kernel32.CloseHandle(h_process)
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False


def kill_pid(pid: int) -> bool:
    """跨平台安全终止指定 PID 进程"""
    if not is_pid_alive(pid):
        return True
    if sys.platform.startswith("win32"):
        PROCESS_TERMINATE = 0x0001
        kernel32 = ctypes.windll.kernel32
        h_process = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if h_process:
            res = kernel32.TerminateProcess(h_process, 1)
            kernel32.CloseHandle(h_process)
            return bool(res)
        return False
    else:
        try:
            os.kill(pid, 9)
            return True
        except OSError:
            return False


def format_duration(seconds: float) -> str:
    """友好格式化持续时间"""
    mins, secs = divmod(int(seconds), 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h{mins:02d}m{secs:02d}s"
    if mins > 0:
        return f"{mins}m{secs:02d}s"
    return f"{secs}s"


# ==============================================================================
# Herdr 命令与分组自动探测
# ==============================================================================

def resolve_herdr_cmd() -> list[str]:
    """探测平台可用的 herdr 命令"""
    # 在 Linux / WSL 环境下，必须优先使用原生 Linux herdr，避免调用 Windows herdr.exe 导致连错 socket
    if sys.platform.startswith("linux"):
        linux_candidates = [
            os.path.expanduser("~/.local/bin/herdr"),
            "/home/ubuntu/.local/bin/herdr",
            shutil.which("herdr"),
        ]
        for c in linux_candidates:
            if c and os.path.exists(c):
                return [c]

    cmd = shutil.which("herdr")
    if cmd:
        return [cmd]

    cmd_exe = shutil.which("herdr.exe")
    if cmd_exe:
        return [cmd_exe]

    if sys.platform.startswith("linux"):
        patterns = [
            "/mnt/c/Users/*/AppData/Local/Programs/Herdr/bin/herdr.exe",
            "/mnt/c/Users/*/.ai-cli/bin/herdr.exe",
            "/mnt/c/Program Files/Herdr/herdr.exe",
        ]
        for pat in patterns:
            matches = glob.glob(pat)
            if matches and os.path.exists(matches[0]):
                return [matches[0]]

    return ["herdr"]


def get_agent_info(herdr_cmd: list[str], target: str, timeout: float = 10.0, deadline: Optional[float] = None) -> dict[str, Any]:
    """获取指定 Agent 的实时状态与信息"""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": "unknown", "raw": "deadline expired", "data": {}}
        timeout = min(timeout, max(0.001, remaining))
    try:
        proc = subprocess.run(
            [*herdr_cmd, "agent", "get", target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except Exception as exc:
        return {"status": "unknown", "raw": str(exc), "data": {}}

    if proc.returncode != 0:
        return {"status": "unknown", "raw": proc.stderr.strip() or proc.stdout.strip(), "data": {}}

    try:
        data = json.loads(proc.stdout)
        agent_data = data.get("result", {}).get("agent", {})
        status = agent_data.get("agent_status") or agent_data.get("status") or "unknown"
        return {"status": status, "data": agent_data, "raw": proc.stdout}
    except Exception:
        stdout = proc.stdout
        for s in ("working", "idle", "done", "blocked"):
            if f'"agent_status":"{s}"' in stdout or f'"status":"{s}"' in stdout:
                return {"status": s, "raw": stdout, "data": {}}
        return {"status": "unknown", "raw": stdout, "data": {}}


def infer_group(
    cli_group: Optional[str],
    worker: str,
    herdr_cmd: list[str],
    worktree_or_repo: Optional[str] = None,
) -> str:
    """智能推断任务所属的分组（Group）"""
    if cli_group and cli_group.strip():
        return cli_group.strip()

    info = get_agent_info(herdr_cmd, worker)
    data = info.get("data", {})
    for key in ("group", "session", "workspace"):
        val = data.get(key)
        if val and isinstance(val, str) and val.strip():
            return val.strip()

    if worktree_or_repo:
        try:
            p = Path(worktree_or_repo).resolve()
            if p.exists() or p.name:
                name = p.name
                if name.startswith(".") and p.parent:
                    name = p.parent.name
                if name:
                    return name
        except Exception:
            pass

    try:
        cur_name = Path.cwd().name
        if cur_name and cur_name != "Users" and not cur_name.startswith("~"):
            return cur_name
    except Exception:
        pass

    return "default"


def is_herdr_available(herdr_cmd: list[str]) -> bool:
    """检查 Herdr 服务是否可连通"""
    try:
        proc = subprocess.run(
            [*herdr_cmd, "workspace", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def is_pane_id_format(target: Optional[str]) -> bool:
    """判断字符串是否为标准的 Herdr pane_id 格式 (如 w0:p8、w2S:p3H 或 p8)"""
    if not target or not isinstance(target, str):
        return False
    return bool(re.match(r"^(?:w[a-zA-Z0-9]+:)?p[a-zA-Z0-9]+$", target.strip()))


def get_pane_info(herdr_cmd: list[str], pane_id: str, timeout: float = 10.0, deadline: Optional[float] = None) -> dict[str, Any]:
    """获取指定 Pane 的实时信息"""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}
        timeout = min(timeout, max(0.001, remaining))
    try:
        proc = subprocess.run(
            [*herdr_cmd, "pane", "get", pane_id],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            return data.get("result", {}).get("pane", {})
    except Exception:
        pass
    return {}


def get_all_herdr_panes(herdr_cmd: list[str], timeout: float = 10.0, deadline: Optional[float] = None) -> list[dict[str, Any]]:
    """查询 Herdr 实例中管理的所有 Pane 列表"""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        timeout = min(timeout, max(0.001, remaining))
    try:
        proc = subprocess.run(
            [*herdr_cmd, "pane", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            return data.get("result", {}).get("panes", [])
    except Exception:
        pass
    return []


def resolve_coordinator_target(
    herdr_cmd: list[str],
    coordinator: str,
    logger: Optional[logging.Logger] = None,
    deadline: Optional[float] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """
    解析并校验 Coordinator 目标，返回 (resolved_target, resolved_pane_id, error_message)。
    优先按唯一 pane_id 寻址，防止多 Agent 协作环境中因通用 CLI 名称（如 codex）导致歧义与通知丢失。
    """
    if not coordinator or not coordinator.strip():
        return None, None, "未指定 Coordinator 参数"

    if deadline is not None and time.monotonic() >= deadline:
        return None, None, "解析目标前 deadline 已耗尽"

    coord = coordinator.strip()

    # 1. 若已经是标准 pane_id 格式（如 w0:p8, p8）
    if is_pane_id_format(coord):
        pane_data = get_pane_info(herdr_cmd, coord, deadline=deadline)
        if pane_data:
            return coord, coord, None
        panes = get_all_herdr_panes(herdr_cmd, deadline=deadline)
        if panes:
            for p in panes:
                if p.get("pane_id") == coord:
                    return coord, coord, None
            return coord, coord, f"指定的 Coordinator pane_id [{coord}] 在当前 Herdr 会话中未找到，可能已被关闭或失效"
        return coord, coord, None

    # 2. 尝试作为 agent name 查询
    info = get_agent_info(herdr_cmd, coord, deadline=deadline)
    agent_data = info.get("data", {})
    if agent_data and agent_data.get("pane_id"):
        return coord, agent_data.get("pane_id"), None

    agents = get_all_herdr_agents(herdr_cmd, deadline=deadline)
    for a in agents:
        if a.get("name") == coord and a.get("pane_id"):
            return coord, a.get("pane_id"), None

    panes = get_all_herdr_panes(herdr_cmd, deadline=deadline)
    for p in panes:
        if (p.get("label") == coord or p.get("name") == coord) and p.get("pane_id"):
            return coord, p.get("pane_id"), None

    # 3. 检查是否为通用 CLI 名称（如 codex, claude, agy, gemini, pi, hermes, cby, cxd 等）
    cli_names = {"codex", "claude", "agy", "gemini", "pi", "hermes", "codebuddy", "copilot", "cby", "cxd", "cmy", "hmy", "piy", "gky", "cpy"}
    c_lower = coord.lower()
    if c_lower in cli_names:
        matching_panes: list[str] = []
        for a in agents:
            if str(a.get("agent", "")).lower() == c_lower or str(a.get("kind", "")).lower() == c_lower:
                pid = a.get("pane_id")
                if pid and pid not in matching_panes:
                    matching_panes.append(pid)
        for p in panes:
            if str(p.get("agent", "")).lower() == c_lower or str(p.get("kind", "")).lower() == c_lower:
                pid = p.get("pane_id")
                if pid and pid not in matching_panes:
                    matching_panes.append(pid)

        if len(matching_panes) > 1:
            err = (
                f"Coordinator 目标 [{coord}] 为通用 CLI 名称，且同机检测到存在多个匹配实例 "
                f"({', '.join(matching_panes)})，存在歧义无法唯一定位！"
                f"在多 Agent 环境中，必须指定唯一的 pane_id（如 --coordinator $HERDR_PANE_ID 或如 {matching_panes[0]}）或唯一 Agent Name。"
            )
            return None, None, err
        elif len(matching_panes) == 1:
            pid = matching_panes[0]
            if logger:
                logger.warning(
                    f"Coordinator [{coord}] 为通用 CLI 名称，自动绑定到唯一匹配的 pane_id: [{pid}]；强烈建议使用唯一 pane_id 启动！"
                )
            return pid, pid, None
        else:
            return None, None, f"未找到任何名称或类型为 [{coord}] 的活跃 Agent 或 Pane"

    return None, None, f"未能定位 Coordinator [{coord}]：未找到匹配的 live agent 或 pane"


# 这些错误码表示文本已经被 Herdr 接受并投递，只是没在 CLI 的 5 秒状态窗内观测到
# working/blocked（agent_prompt_stalled）或等待超时（timeout）。此时回退到 pane 重发
# 会产生重复消息，必须视为送达成功。
_DELIVERED_DESPITE_ERROR_CODES = frozenset({"agent_prompt_stalled", "timeout"})

# 投递与执行状态常量
DELIVERY_STATUS_CONFIRMED_WORKING = "confirmed_working"          # 已独立核验证实处于 working / 执行中
DELIVERY_STATUS_DELIVERED_DRAFT = "delivered_draft"              # 文本已送达输入框草稿，尚未执行
DELIVERY_STATUS_DELIVERED_QUEUED = "delivered_queued"            # 消息已进入目标排队队列
DELIVERY_STATUS_DELIVERED_UNCONFIRMED = "delivered_unconfirmed"  # 文本已送达，但未能独立确认执行状态
DELIVERY_STATUS_UNKNOWN_ACCEPTANCE = "unknown_acceptance"        # 传输/Prompt超时，接受性不明，严格禁止重发全文
DELIVERY_STATUS_FAILED = "failed"                                # 投递失败 (无法连接/发送异常等)


class DeliveryReceipt:
    """结构化投递与执行回执 (Delivery and Execution Receipt)。
    能够清晰区分 delivery (已送达输入层) 与 execution (独立核验确认处于 working)。
    支持布尔向后兼容 (bool(receipt))，使旧调用处无缝兼容。
    """

    def __init__(
        self,
        target: str,
        pane_id: Optional[str],
        status: str,
        delivery_state: str,
        execution_state: str,
        confirmed: bool,
        delivered: bool,
        key_injected: Optional[str] = None,
        key_inject_count: int = 0,
        err_code: Optional[str] = None,
        detail: str = "",
        timestamp_utc: str = "",
        key_attempted: Optional[str] = None,
        key_succeeded: bool = False,
    ):
        self.target = target
        self.pane_id = pane_id
        self.status = status
        self.delivery_state = delivery_state
        self.execution_state = execution_state
        self.confirmed = confirmed
        self.delivered = delivered
        self.key_injected = key_injected
        self.key_inject_count = key_inject_count
        self.err_code = err_code
        self.detail = detail
        self.timestamp_utc = timestamp_utc or datetime.now(timezone.utc).isoformat()
        self.key_attempted = key_attempted
        self.key_succeeded = key_succeeded

    def __bool__(self) -> bool:
        # 向后兼容：已送达或接受性不明（禁止重发）且非确定失败即为 True，防止调用端误判未送达而盲目重复发送全文
        if self.status == DELIVERY_STATUS_FAILED:
            return False
        return bool(self.delivered or self.delivery_state in ("delivered", "unknown") or self.status == DELIVERY_STATUS_UNKNOWN_ACCEPTANCE)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "pane_id": self.pane_id,
            "status": self.status,
            "delivery_state": self.delivery_state,
            "execution_state": self.execution_state,
            "confirmed": self.confirmed,
            "delivered": self.delivered,
            "key_attempted": self.key_attempted,
            "key_injected": self.key_injected,
            "key_inject_count": self.key_inject_count,
            "key_succeeded": self.key_succeeded,
            "err_code": self.err_code,
            "detail": self.detail,
            "timestamp_utc": self.timestamp_utc,
        }

    def __repr__(self) -> str:
        return (
            f"DeliveryReceipt(target={self.target!r}, status={self.status!r}, "
            f"confirmed={self.confirmed}, delivered={self.delivered}, "
            f"keys={self.key_inject_count}, key_attempted={self.key_attempted!r}, "
            f"key_succeeded={self.key_succeeded})"
        )


def _prompt_error_code(proc: subprocess.CompletedProcess) -> str | None:
    """从 `herdr agent prompt` 输出中提取结构化错误码；无法解析返回 None。

    Herdr CLI 将错误 JSON 输出到 stderr（实测），stdout 为空；为兼容两种流，
    优先解析 stderr，再回退解析 stdout。
    """
    if proc.returncode == 0:
        return None
    for raw in (proc.stderr, proc.stdout):
        if not raw or not raw.strip():
            continue
        try:
            out_json = json.loads(raw.strip())
            if isinstance(out_json, dict):
                err = out_json.get("error")
                if isinstance(err, dict) and err.get("code"):
                    return str(err["code"])
                if isinstance(err, str) and err:
                    return err
        except Exception:
            continue
    return None


def read_agent_output(herdr_cmd: list[str], target: str, lines: int = 40, timeout: float = 10.0, deadline: Optional[float] = None) -> str:
    """读取目标 Agent 的终端屏幕文本（多源自适应），支持 JSON 结构解包与进程超时保护"""
    for src in ("recent-unwrapped", "recent", "visible", "detection"):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            call_timeout = min(timeout, max(0.001, remaining))
        else:
            call_timeout = timeout
        try:
            proc = subprocess.run(
                [*herdr_cmd, "agent", "read", target, "--source", src, "--lines", str(lines)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=call_timeout,
            )
            if proc.returncode == 0 and proc.stdout and proc.stdout.strip():
                raw = proc.stdout.strip()
                try:
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        res = data.get("result")
                        if isinstance(res, dict):
                            for k in ("text", "output", "screen", "content"):
                                if res.get(k):
                                    return str(res[k]).strip()
                        for k in ("text", "output", "screen", "content"):
                            if data.get(k):
                                return str(data[k]).strip()
                except Exception:
                    pass
                return raw
        except (subprocess.TimeoutExpired, OSError, Exception):
            pass
    return ""


def send_agent_keys(herdr_cmd: list[str], target: str, keys: list[str], timeout: float = 10.0, deadline: Optional[float] = None) -> bool:
    """向目标 Agent 发送按键模拟指令，具备严格的进程超时保护"""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        call_timeout = min(timeout, max(0.001, remaining))
    else:
        call_timeout = timeout
    try:
        proc = subprocess.run(
            [*herdr_cmd, "agent", "send-keys", target, *keys],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=call_timeout,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, OSError, Exception):
        return False


def detect_agent_type(herdr_cmd: list[str], target: str, pane_id: Optional[str] = None, deadline: Optional[float] = None) -> str:
    """识别目标 Agent 的底层 CLI 类型 (如 cby/codebuddy, agy/antigravity, codex, claude 等)"""
    info = get_agent_info(herdr_cmd, target, deadline=deadline)
    data = info.get("data", {})
    raw_agent = str(data.get("agent") or data.get("kind") or "").lower()
    if raw_agent:
        if raw_agent in ("cby", "codebuddy", "cby2"):
            return "cby"
        if raw_agent in ("agy", "antigravity", "gemini"):
            return "agy"
        if raw_agent in ("cxd", "codex"):
            return "codex"
        if raw_agent in ("claude", "cmy"):
            return "claude"
        return raw_agent

    name = str(data.get("name") or target or "").lower()
    if name.startswith(("cby", "codebuddy")):
        return "cby"
    if name.startswith(("agy", "antigravity")):
        return "agy"
    if name.startswith(("cxd", "codex")):
        return "codex"
    if name.startswith(("claude", "cmy")):
        return "claude"

    if pane_id:
        pane_data = get_pane_info(herdr_cmd, pane_id)
        p_agent = str(pane_data.get("agent") or pane_data.get("kind") or "").lower()
        if p_agent in ("cby", "codebuddy", "cby2"):
            return "cby"
        if p_agent in ("agy", "antigravity"):
            return "agy"
        if p_agent in ("cxd", "codex"):
            return "codex"
        if p_agent in ("claude", "cmy"):
            return "claude"
        if p_agent:
            return p_agent

    return "unknown"


def check_has_background_jobs(output_text: str) -> bool:
    """检查目标 Agent 终端屏幕上是否显示有正在运行的后台任务。
    若有后台任务运行，严禁强打断，严禁向终端盲目注入按键！
    """
    if not output_text:
        return False
    text_lower = output_text.lower()
    patterns = [
        r"is running as a background task",
        r"running as a background task",
        r"task id\s+[\"'][^\"']+[\"']\s+is running",
        r"task id\s+[\"'][^\"']+[\"']\s+running",
        r"background task id",
        r"background job[s]? running",
        r"\[run\]\s+.*\|\s+.*\|\s+ctx\s+",
        r"tool is running as a background task",
        r"tasklogs are available at:",
    ]
    return any(re.search(p, text_lower) for p in patterns)


def detect_draft_presence(output_text: str, message: str) -> bool:
    """精确确认本次消息文本是否仍在目标 Agent 的终端输入框中 (草稿未提交状态)。
    规则：
    1. 必须本次完整规范化文本或稳定唯一ID与当前输入槽位精确绑定；
    2. 历史消息、已提交回显、同前缀异任务、当前空输入框、未知均判定为 False，绝不补键；
    3. 若屏幕处于生成、思考或执行中，判定为 False。
    """
    if not output_text or not message:
        return False

    norm_msg = " ".join(message.strip().split())
    if not norm_msg:
        return False

    raw_lines = [l.strip() for l in output_text.splitlines() if l.strip()]
    if not raw_lines:
        return False

    # 检查整体屏幕末尾是否处于活跃执行/生成状态
    tail_lines = raw_lines[-5:]
    tail_lower = " ".join(tail_lines).lower()
    if any(k in tail_lower for k in ("thinking...", "generating...", "running...", "processing...")):
        return False

    # 提取屏幕最底部活跃输入区的草稿文本
    # 查找输入提示符（如 '>', '>>', '❯', '>>>', '?' 等开头的行）
    prompt_indices = [
        i for i, line in enumerate(raw_lines)
        if re.match(r"^(?:>|❯|>>>|\?|│|\$|:)\s*", line)
    ]

    if not prompt_indices:
        # 没有明确 prompt 符号，检查最后一行是否就是该草稿
        last_line = raw_lines[-1]
        norm_last = " ".join(last_line.split())
        return norm_last == norm_msg

    last_prompt_idx = prompt_indices[-1]
    subsequent_lines = raw_lines[last_prompt_idx + 1:]
    if subsequent_lines:
        # 如果后续行包含明确的助手回复或已完成标识，说明该 prompt 是历史遗留回显，而非草稿
        sub_text_lower = " ".join(subsequent_lines).lower()
        if any(h in sub_text_lower for h in ("assistant:", "ai:", "finished", "completed", "done", "error:", "tool")):
            return False

    # 提取 prompt 后的文本内容
    first_prompt_line = raw_lines[last_prompt_idx]
    cleaned_first = re.sub(r"^(?:>|❯|>>>|\?|│|\$|:)\s*", "", first_prompt_line).strip()

    candidate_parts = []
    if cleaned_first:
        candidate_parts.append(cleaned_first)
    for line in subsequent_lines:
        candidate_parts.append(re.sub(r"^│\s*", "", line).strip())

    draft_content = " ".join(" ".join(candidate_parts).split())
    if not draft_content:
        # 输入区为空（例如仅有 '> '）
        return False

    # 必须精确全量匹配规范化后的 message
    return draft_content == norm_msg


def _clean_queue_line(line: str) -> str:
    cleaned = re.sub(r"^[│┌┐└┘├┤─━║╔╗╚╝╠╣═|\s*]+", "", line)
    cleaned = re.sub(r"[│┌┐└┘├┤─━║╔╗╚╝╠╣═|\s*]+$", "", cleaned)
    cleaned = re.sub(r"(?i)^.*?\bqueue(?:d)?\b(?:\s*\[\d+\])?\s*[:：]?\s*", "", cleaned)
    cleaned = re.sub(r"(?i)\bpress\s+alt[+-]m\b.*$", "", cleaned)
    cleaned = re.sub(r"(?i)\balt[+-]m\b.*$", "", cleaned)
    return cleaned.strip()


def _extract_delivery_id(text: str) -> list[str]:
    """提取真正本次投递的显式唯一 ID (如 delivery_id: xxx, dispatch_id: xxx, [delivery-xxx] 等)。
    严格排除 session UUID、pane、通用任务编号 (task/ft/fx/tool 等)、revision 等。
    完整匹配整个 ID 标识串（包含数字、字母、连字符和下划线）。
    """
    ids: list[str] = []
    # 显式 delivery_id: xxx / dispatch_id: xxx / delivery-id: xxx
    for m in re.finditer(r"(?i)\b(?:delivery[_-]id|dispatch[_-]id)\s*[:=]\s*([a-zA-Z0-9_-]+)", text):
        val = m.group(1).strip()
        if val:
            ids.append(val.lower())
    # 显式 [delivery-xxx] / [dispatch-xxx]
    for m in re.finditer(r"(?i)\[(?:delivery|dispatch)[_-]([a-zA-Z0-9_-]+)\]", text):
        val = m.group(1).strip()
        if val:
            ids.append(val.lower())
    return list(dict.fromkeys(ids))


def detect_agy_queued_with_alt_m(output_text: str, message: Optional[str] = None) -> bool:
    """针对 Agy 检查是否确切属于本消息的当前活动 queued 状态且显式提示 alt+m 快捷键。
    规则：
    1. 严禁在有后台任务运行时触发；
    2. 必须显式包含 queued 与 alt+m 提示；
    3. alt+m 必须属于当前活动槽位，其后若已出现 assistant 回复、completed/finished/done/error
       或空提示符等历史回显，绝不判定为当前活动队列；
    4. 必须本次 message 完整规范化文本或真正本次投递显式唯一 ID 与当前活动 queued 槽位确证绑定；
       严禁以 session UUID、pane、通用任务编号、旧 revision 或任意子串当前缀模糊匹配；
       识别不足不确定绝不补键。
    """
    if not output_text:
        return False

    if check_has_background_jobs(output_text):
        return False

    text_lower = output_text.lower()
    has_queued = "queued" in text_lower or "queue" in text_lower
    has_alt_m = "alt+m" in text_lower or "alt-m" in text_lower
    if not (has_queued and has_alt_m):
        return False

    # 若未提供 message，信息不足无法确证是否属于本消息，绝不补键
    if not message or not message.strip():
        return False

    lines = [l.strip() for l in output_text.splitlines() if l.strip()]
    if not lines:
        return False

    alt_indices = [i for i, l in enumerate(lines) if "alt+m" in l.lower() or "alt-m" in l.lower()]
    if not alt_indices:
        return False
    alt_idx = alt_indices[-1]

    # 核验 alt_idx 之后的行：如果其后已存在完成标识、助手回复或空输入提示符，说明属于历史残留 queue
    subsequent_lines = lines[alt_idx + 1:]
    if subsequent_lines:
        sub_text_lower = " ".join(subsequent_lines).lower()
        if any(h in sub_text_lower for h in ("assistant:", "ai:", "finished", "completed", "done", "error:", "tool")):
            return False
        for l in subsequent_lines:
            if re.match(r"^(?:>|❯|>>>|\?|│|\$|:)\s*$", l.strip()):
                return False

    # 从 alt_idx 向上寻找当前活动 queue 块的起始位置
    queue_start_idx = -1
    for i in range(alt_idx, max(-1, alt_idx - 15), -1):
        line = lines[i]
        line_lower = line.lower()
        if any(sep in line_lower for sep in ("assistant:", "ai:", "finished", "completed", "done", "error:")):
            if i < alt_idx:
                break
        if re.search(r"(?i)\bqueue(?:d)?\b", line):
            queue_start_idx = i
            break

    if queue_start_idx == -1:
        return False

    queue_lines = lines[queue_start_idx:alt_idx + 1]
    content_parts: list[str] = []
    for l in queue_lines:
        c = _clean_queue_line(l)
        if c:
            content_parts.append(c)

    norm_queued = " ".join(" ".join(content_parts).split())
    if not norm_queued:
        return False

    norm_msg = " ".join(message.strip().split())

    # 1. 规范化全文精确匹配当前 queue 槽位内容
    if norm_queued == norm_msg:
        return True

    # 2. 显式投递唯一 ID 绑定：
    # 消息端与队列端均必须显式提取到本次投递 ID，且两个集合必须存在完整等价的 ID（交集非空）。
    # 若两端均有显式 ID 但交集为空，或消息端带有显式 ID 但队列端无匹配 ID，严禁回退至裸词或前缀子串匹配！
    msg_delivery_ids = _extract_delivery_id(message)
    queued_delivery_ids = _extract_delivery_id(norm_queued)
    if msg_delivery_ids and queued_delivery_ids:
        if set(msg_delivery_ids) & set(queued_delivery_ids):
            return True
        return False
    if msg_delivery_ids and not queued_delivery_ids:
        return False

    # 3. 槽位包含完整规范化消息（且必须非空，仅在未指定显式 delivery_id 时作为无 ID 消息的备选匹配）
    if norm_msg and norm_msg in norm_queued:
        return True

    # 其余情况（包含多行同首行异任务、同任务异 revision、共享 session UUID、前缀相撞等）一律判定为 False
    return False


def is_agent_working(
    herdr_cmd: list[str],
    target: str,
    pane_id: Optional[str] = None,
    output_text: Optional[str] = None,
    timeout: float = 10.0,
    deadline: Optional[float] = None,
) -> bool:
    """多源自适应核验 Agent 是否处于真实 working 状态"""
    info = get_agent_info(herdr_cmd, target, timeout=timeout, deadline=deadline)
    status = info.get("status")
    if status == "working":
        return True

    if pane_id:
        p_info = get_pane_info(herdr_cmd, pane_id, timeout=timeout, deadline=deadline)
        if p_info and p_info.get("agent_status") == "working":
            return True

    # 如果 CLI 状态明确为空闲或完成 (idle/done)，绝不凭历史屏幕文字翻转为 working！
    if status in ("idle", "done"):
        return False

    if output_text:
        # 仅检查活动底部末尾区域，严禁将历史滚动条中的思考回显误判为当前活跃
        lines = [l.strip() for l in output_text.splitlines() if l.strip()]
        tail_text = " ".join(lines[-3:]).lower()
        if any(w in tail_text for w in ("thinking...", "generating...", "working...", "running command", "running tool")):
            return True

    return False


def deliver_and_confirm(
    herdr_cmd: list[str],
    target: str,
    message: str,
    logger: Optional[logging.Logger] = None,
    pane_id: Optional[str] = None,
    allow_key_assist: bool = True,
    verify_window_seconds: float = 1.0,
    prompt_timeout_ms: int = 30000,
    deadline: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
    attempt_state: Optional[dict[str, Any]] = None,
) -> DeliveryReceipt:
    """
    核心投递与独立执行确认引擎 (Delivery and Execution Confirmation Engine)。

    职责划分：
    1. 严格区分 delivery（送达输入层）与 execution（真正进入 working 执行）。
    2. 发送前已 working 或已有后台任务运行：
       - 不将既有状态假定为本消息执行确认，只标为 delivered_queued；
       - 严格保持禁止按键注入。
    3. 补键安全原则：
       - cby: 仅在精确确认本次文本在草稿输入框且非 working 时补一次 Enter，严格禁止二次补键；
       - agy: 仅在确切本消息 queued 且显式提示 alt+m 时最多补一次 alt+m，绝不盲目按 Enter；
       - 识别不足、相同前缀异任务或历史回显：绝对不补键；
       - 相同投递生命周期/attempt内最多允许一次补键（key_inject_count <= 1），attempt状态去重而不做全局永远去重；
       - 补键后仍须独立核验是否新进入 working，绝不凭补键返回码 0 当成功；超时或失败不得记为成功。
    4. 超时与异常边界：
       - 全调用链均受统一共享 monotonic deadline 与 Python 进程级 timeout 约束，捕获 TimeoutExpired/OSError；
       - prompt 调用在 Python 层超时属于接受性不明，返回结构化未确认回执 (unknown_acceptance, delivery_state=unknown, delivered=False)，严格禁止 fallback 重发整段全文。
    """
    log = logger or logging.getLogger("herdr_delivery")
    start_ts = datetime.now(timezone.utc).isoformat()

    if deadline is None and max_wait_seconds is not None:
        deadline = time.monotonic() + max(0.0, float(max_wait_seconds))

    if attempt_state is None:
        attempt_state = {}

    if deadline is not None and time.monotonic() >= deadline:
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_FAILED,
            delivery_state="failed",
            execution_state="unknown",
            confirmed=False,
            delivered=False,
            err_code="deadline_expired",
            detail="投递前总预算时间已耗尽 (deadline expired)",
            timestamp_utc=start_ts,
        )

    agent_type = detect_agent_type(herdr_cmd, target, pane_id, deadline=deadline)

    # 1. 检查目标初始状态与后台任务（带进程超时与deadline约束）
    init_screen = read_agent_output(herdr_cmd, target, lines=25, timeout=10.0, deadline=deadline)
    has_bg_jobs = check_has_background_jobs(init_screen)
    init_info = get_agent_info(herdr_cmd, target, timeout=10.0, deadline=deadline)
    init_status = init_info.get("status")
    if init_status in ("unknown", None) and pane_id:
        p_info = get_pane_info(herdr_cmd, pane_id, timeout=10.0, deadline=deadline)
        if p_info:
            init_status = p_info.get("agent_status") or init_status
    init_working = (init_status == "working")

    if init_working or has_bg_jobs:
        log.info(f"目标 [{target}] 初始已处于忙碌/后台任务运行状态 (working={init_working}, bg_jobs={has_bg_jobs})，以排队/非阻塞语义注入...")

    # 2. 发起主通道 Prompt 注入（受共享 deadline 约束）
    prompt_timeout_sec = max(2.0, prompt_timeout_ms / 1000.0)
    nominal_timeout = prompt_timeout_sec + 5.0
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_FAILED,
                delivery_state="failed",
                execution_state="unknown",
                confirmed=False,
                delivered=False,
                err_code="deadline_expired",
                detail="Prompt注入前总预算时间已耗尽 (deadline expired)",
                timestamp_utc=start_ts,
            )
        call_timeout = min(nominal_timeout, max(0.001, rem))
    else:
        call_timeout = nominal_timeout

    try:
        proc = subprocess.run(
            [
                *herdr_cmd,
                "agent",
                "prompt",
                target,
                message,
                "--wait",
                "--until",
                "working",
                "--timeout",
                str(prompt_timeout_ms),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=call_timeout,
        )
    except subprocess.TimeoutExpired:
        log.warning(f"Prompt 主通道调用在 Python 进程层超时 (TimeoutExpired)，文本接受性不明，标为未确认并严格禁止重发全文。")
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_UNKNOWN_ACCEPTANCE,
            delivery_state="unknown",
            execution_state="unconfirmed",
            confirmed=False,
            delivered=False,
            err_code="timeout",
            detail="Prompt调用Python层进程超时，接受性不明，标为未确认并严格禁止重发全文",
            timestamp_utc=start_ts,
        )
    except OSError as exc:
        log.error(f"Prompt 主通道进程调用失败 (OSError): {exc}")
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_FAILED,
            delivery_state="failed",
            execution_state="unknown",
            confirmed=False,
            delivered=False,
            err_code="os_error",
            detail=f"Prompt进程调用失败: {exc}",
            timestamp_utc=start_ts,
        )

    is_code0 = (proc.returncode == 0)
    if is_code0:
        try:
            out_json = json.loads(proc.stdout)
            if isinstance(out_json, dict) and (out_json.get("error") or out_json.get("success") is False):
                is_code0 = False
        except Exception:
            pass

    err_code = _prompt_error_code(proc)
    delivered = False
    delivery_state = "undelivered"

    if is_code0:
        delivered = True
        delivery_state = "delivered"

        # TD1: 发送前已 working 或已有后台任务运行，同状态不能假定为本消息 confirmed 执行
        if init_working or has_bg_jobs:
            log.info(f"目标 [{target}] 初始已处于忙碌/后台任务运行状态，Prompt 已成功排队投递，但不能将既有忙碌视为本消息执行。")
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_DELIVERED_QUEUED,
                delivery_state="delivered",
                execution_state="queued",
                confirmed=False,
                delivered=True,
                key_injected=None,
                key_inject_count=0,
                detail="目标初始已在working/后台任务状态，Prompt已排队投递，不能作为本消息确认执行",
                timestamp_utc=start_ts,
            )

        # 初始为空闲状态，核验是否新进入 working 状态
        sleep_sec = min(verify_window_seconds, 0.5)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return DeliveryReceipt(
                    target=target,
                    pane_id=pane_id,
                    status=DELIVERY_STATUS_DELIVERED_UNCONFIRMED,
                    delivery_state="delivered",
                    execution_state="unconfirmed",
                    confirmed=False,
                    delivered=True,
                    err_code="deadline_expired",
                    detail="Prompt注入成功，但确认窗口等待前deadline已耗尽",
                    timestamp_utc=start_ts,
                )
            time.sleep(min(sleep_sec, max(0.0, rem)))
        else:
            time.sleep(sleep_sec)

        check_screen = read_agent_output(herdr_cmd, target, lines=25, timeout=10.0, deadline=deadline)

        # 若屏幕显示后台任务，标为 delivered_queued，严禁按键注入
        if check_has_background_jobs(check_screen):
            log.info(f"Prompt 注入后屏幕检测到后台任务，保持排队，标为 delivered_queued，严禁按键注入。")
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_DELIVERED_QUEUED,
                delivery_state="delivered",
                execution_state="queued",
                confirmed=False,
                delivered=True,
                detail="Prompt注入后检测到后台任务，保持排队且严禁按键注入",
                timestamp_utc=start_ts,
            )

        curr_info = get_agent_info(herdr_cmd, target, timeout=10.0, deadline=deadline)
        curr_status = curr_info.get("status")
        if curr_status in ("unknown", None) and pane_id:
            p_inf = get_pane_info(herdr_cmd, pane_id, timeout=10.0, deadline=deadline)
            if p_inf:
                curr_status = p_inf.get("agent_status") or curr_status

        if curr_status == "working":
            log.info(f"Prompt 注入成功且经独立核验证实 [{target}] 已从空闲转入 working 状态！")
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_CONFIRMED_WORKING,
                delivery_state="delivered",
                execution_state="working",
                confirmed=True,
                delivered=True,
                detail="Prompt注入成功且独立验证已进入working",
                timestamp_utc=start_ts,
            )
        else:
            log.warning(f"Prompt 注入返回 code 0，但独立验证 [{target}] 尚未进入 working (状态: {curr_status})，转入草稿/排队核验...")
    elif err_code in _DELIVERED_DESPITE_ERROR_CODES:
        delivered = True
        delivery_state = "delivered"
        log.info(f"Prompt 已投递至 [{target}]（错误码: {err_code}），文本已接收，绝不重复发送全文，转入执行状态独立核查...")
    else:
        err_msg = proc.stderr.strip() or proc.stdout.strip()
        log.warning(f"Prompt 主通道注入失败 (code={proc.returncode}, {err_msg})，尝试 Pane 级稳健回退...")
        if deadline is not None and time.monotonic() >= deadline:
            log.warning("Deadline 已到期，跳过 Pane 级回退")
        elif pane_id:
            rem_timeout = 10.0
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    rem_timeout = 0
                else:
                    rem_timeout = min(10.0, rem)
            if rem_timeout > 0:
                try:
                    r1 = subprocess.run(
                        [*herdr_cmd, "pane", "send-text", pane_id, message],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=rem_timeout,
                    )
                    if r1.returncode == 0:
                        delivered = True
                        delivery_state = "delivered"
                        log.info(f"Pane 级 send-text 文本写入成功 (Pane: {pane_id})，转入独立确认与受控单次回车...")
                    else:
                        log.error(f"Pane 级 send-text 失败: code={r1.returncode}")
                except Exception as e:
                    log.error(f"Pane 级发送异常: {e}")
        else:
            log.error(f"无法确定目标 [{target}] 的 pane_id，无法执行 Pane 级回退")

    if not delivered:
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_FAILED,
            delivery_state="failed",
            execution_state="unknown",
            confirmed=False,
            delivered=False,
            err_code=err_code or str(proc.returncode),
            detail=f"主通道与Pane回退均未能将文本送达: code={proc.returncode}",
            timestamp_utc=start_ts,
        )

    # 3. 此时文本已送达 (delivered == True)，进行屏幕分析与受控补键核查
    if deadline is not None and time.monotonic() >= deadline:
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_DELIVERED_UNCONFIRMED,
            delivery_state="delivered",
            execution_state="unconfirmed",
            confirmed=False,
            delivered=True,
            err_code="deadline_expired",
            detail="文本已送达，但独立验证前deadline已耗尽",
            timestamp_utc=start_ts,
        )

    screen = read_agent_output(herdr_cmd, target, lines=30, timeout=10.0, deadline=deadline)

    # 3.1 核心逻辑 TD1：检查后台任务或已在 working
    if check_has_background_jobs(screen) or has_bg_jobs:
        log.info(f"目标 [{target}] 屏幕显示有后台任务正在运行，保持排队，严禁强打断或按键注入。")
        return DeliveryReceipt(
            target=target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_DELIVERED_QUEUED,
            delivery_state="delivered",
            execution_state="queued",
            confirmed=False,
            delivered=True,
            detail="目标屏幕检测到后台任务正在运行，已安全排队且严禁按键注入",
            timestamp_utc=start_ts,
        )

    curr_info = get_agent_info(herdr_cmd, target, timeout=10.0, deadline=deadline)
    curr_status = curr_info.get("status")
    if curr_status in ("unknown", None) and pane_id:
        p_inf = get_pane_info(herdr_cmd, pane_id, timeout=10.0, deadline=deadline)
        if p_inf:
            curr_status = p_inf.get("agent_status") or curr_status

    if curr_status == "working":
        if init_working:
            log.info(f"目标 [{target}] 发送前已处于 working 状态，发送后同状态不能证明本消息 confirmed 执行，标为 delivered_queued。")
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_DELIVERED_QUEUED,
                delivery_state="delivered",
                execution_state="queued",
                confirmed=False,
                delivered=True,
                detail="发送前已处于working状态，发送后同状态不能证明本消息confirmed执行",
                timestamp_utc=start_ts,
            )
        else:
            log.info(f"经状态核验，目标 [{target}] 已从空闲转入 working 状态！")
            return DeliveryReceipt(
                target=target,
                pane_id=pane_id,
                status=DELIVERY_STATUS_CONFIRMED_WORKING,
                delivery_state="delivered",
                execution_state="working",
                confirmed=True,
                delivered=True,
                detail="状态独立核验证实已处于working",
                timestamp_utc=start_ts,
            )

    # 3.2 尚未 working 且允许补键辅助（严格限定单次生命周期最多一次按键，且初始非 busy）
    key_attempted: Optional[str] = None
    key_injected: Optional[str] = None
    key_inject_count = 0
    key_succeeded = False

    already_attempted_key = attempt_state.get("key_attempt_count", 0) >= 1

    if allow_key_assist and not already_attempted_key and not init_working and not has_bg_jobs:
        if deadline is not None and time.monotonic() >= deadline:
            pass
        elif agent_type in ("cby", "codebuddy") or "cby" in target.lower():
            # A. 针对 cby / cby2：只在精确确认草稿且无后台任务时仅补一次 Enter
            is_draft = detect_draft_presence(screen, message)
            if is_draft:
                key_attempted = "Enter"
                attempt_state["key_attempt_count"] = attempt_state.get("key_attempt_count", 0) + 1
                attempt_state["last_key_attempted"] = key_attempted
                log.info(f"检测到 CodeBuddy [{target}] 文本仍在草稿输入框且未处于 working，仅补发一次 Enter...")
                send_ok = send_agent_keys(herdr_cmd, target, ["Enter"], timeout=10.0, deadline=deadline)

                if send_ok:
                    key_injected = "Enter"
                    key_inject_count = 1
                    key_succeeded = True
                    attempt_state["last_key_succeeded"] = True

                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem > 0:
                            time.sleep(min(verify_window_seconds, rem))
                    else:
                        time.sleep(verify_window_seconds)

                    post_screen = read_agent_output(herdr_cmd, target, lines=25, timeout=10.0, deadline=deadline)
                    post_info = get_agent_info(herdr_cmd, target, timeout=10.0, deadline=deadline)
                    post_status = post_info.get("status")
                    if post_status in ("unknown", None) and pane_id:
                        p_inf = get_pane_info(herdr_cmd, pane_id, timeout=10.0, deadline=deadline)
                        if p_inf:
                            post_status = p_inf.get("agent_status") or post_status

                    if post_status == "working" and not check_has_background_jobs(post_screen):
                        log.info(f"CodeBuddy [{target}] 补发一次 Enter 后成功进入 working 状态！")
                        return DeliveryReceipt(
                            target=target,
                            pane_id=pane_id,
                            status=DELIVERY_STATUS_CONFIRMED_WORKING,
                            delivery_state="delivered",
                            execution_state="working",
                            confirmed=True,
                            delivered=True,
                            key_attempted=key_attempted,
                            key_injected=key_injected,
                            key_inject_count=key_inject_count,
                            key_succeeded=key_succeeded,
                            detail="检测到cby草稿输入，补发一次Enter后成功进入working",
                            timestamp_utc=start_ts,
                        )
                    else:
                        log.warning(f"CodeBuddy [{target}] 补发一次 Enter 后仍未进入 working，严格禁止二次补键，标为 draft_unconfirmed。")
                        return DeliveryReceipt(
                            target=target,
                            pane_id=pane_id,
                            status=DELIVERY_STATUS_DELIVERED_DRAFT,
                            delivery_state="delivered",
                            execution_state="draft",
                            confirmed=False,
                            delivered=True,
                            key_attempted=key_attempted,
                            key_injected=key_injected,
                            key_inject_count=key_inject_count,
                            key_succeeded=key_succeeded,
                            detail="已补发一次Enter但未能在窗口内翻转working，已禁止二次补键",
                            timestamp_utc=start_ts,
                        )
                else:
                    key_injected = None
                    key_inject_count = 0
                    key_succeeded = False
                    attempt_state["last_key_succeeded"] = False
                    log.error(f"CodeBuddy [{target}] 补发 Enter 失败/异常，标为 draft_unconfirmed。")
                    return DeliveryReceipt(
                        target=target,
                        pane_id=pane_id,
                        status=DELIVERY_STATUS_DELIVERED_DRAFT,
                        delivery_state="delivered",
                        execution_state="draft",
                        confirmed=False,
                        delivered=True,
                        key_attempted=key_attempted,
                        key_injected=None,
                        key_inject_count=0,
                        key_succeeded=False,
                        detail="补发Enter调用失败，未进入working",
                        timestamp_utc=start_ts,
                    )
            else:
                log.info(f"目标 [{target}] 未能在屏幕精确匹配草稿特征，不盲目补发 Enter。")

        # B. 针对 Agy：只在确切本消息 queued 且显式 alt+m 提示时最多补一次
        elif agent_type in ("agy", "antigravity") or "agy" in target.lower():
            has_queued_alt_m = detect_agy_queued_with_alt_m(screen, message)
            if has_queued_alt_m:
                key_attempted = "alt+m"
                attempt_state["key_attempt_count"] = attempt_state.get("key_attempt_count", 0) + 1
                attempt_state["last_key_attempted"] = key_attempted
                log.info(f"检测到 Agy [{target}] 处于本消息 queued 状态且显式提示 alt+m，最多补发一次 alt+m...")
                send_ok = send_agent_keys(herdr_cmd, target, ["alt+m"], timeout=10.0, deadline=deadline)

                if send_ok:
                    key_injected = "alt+m"
                    key_inject_count = 1
                    key_succeeded = True
                    attempt_state["last_key_succeeded"] = True

                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem > 0:
                            time.sleep(min(verify_window_seconds, rem))
                    else:
                        time.sleep(verify_window_seconds)

                    post_screen = read_agent_output(herdr_cmd, target, lines=25, timeout=10.0, deadline=deadline)
                    post_info = get_agent_info(herdr_cmd, target, timeout=10.0, deadline=deadline)
                    post_status = post_info.get("status")
                    if post_status in ("unknown", None) and pane_id:
                        p_inf = get_pane_info(herdr_cmd, pane_id, timeout=10.0, deadline=deadline)
                        if p_inf:
                            post_status = p_inf.get("agent_status") or post_status

                    if post_status == "working" and not check_has_background_jobs(post_screen):
                        log.info(f"Agy [{target}] 补发一次 alt+m 后成功进入 working 状态！")
                        return DeliveryReceipt(
                            target=target,
                            pane_id=pane_id,
                            status=DELIVERY_STATUS_CONFIRMED_WORKING,
                            delivery_state="delivered",
                            execution_state="working",
                            confirmed=True,
                            delivered=True,
                            key_attempted=key_attempted,
                            key_injected=key_injected,
                            key_inject_count=key_inject_count,
                            key_succeeded=key_succeeded,
                            detail="检测到Agy queued及alt+m提示，补发一次alt+m后成功进入working",
                            timestamp_utc=start_ts,
                        )
                    else:
                        log.warning(f"Agy [{target}] 补发一次 alt+m 后仍未进入 working，不盲目按Enter，标为 queued_unconfirmed。")
                        return DeliveryReceipt(
                            target=target,
                            pane_id=pane_id,
                            status=DELIVERY_STATUS_DELIVERED_QUEUED,
                            delivery_state="delivered",
                            execution_state="queued",
                            confirmed=False,
                            delivered=True,
                            key_attempted=key_attempted,
                            key_injected=key_injected,
                            key_inject_count=key_inject_count,
                            key_succeeded=key_succeeded,
                            detail="检测到Agy queued，已补发一次alt+m但仍未翻转working，已禁止后续补键",
                            timestamp_utc=start_ts,
                        )
                else:
                    key_injected = None
                    key_inject_count = 0
                    key_succeeded = False
                    attempt_state["last_key_succeeded"] = False
                    log.error(f"Agy [{target}] 补发 alt+m 失败/异常，标为 queued_unconfirmed。")
                    return DeliveryReceipt(
                        target=target,
                        pane_id=pane_id,
                        status=DELIVERY_STATUS_DELIVERED_QUEUED,
                        delivery_state="delivered",
                        execution_state="queued",
                        confirmed=False,
                        delivered=True,
                        key_attempted=key_attempted,
                        key_injected=None,
                        key_inject_count=0,
                        key_succeeded=False,
                        detail="补发alt+m调用失败，未进入working",
                        timestamp_utc=start_ts,
                    )
            else:
                log.info(f"Agy [{target}] 未确切匹配本消息 queued 状态或未显式提示 alt+m，绝不盲目补键。")

    # 3.4 未满足补键条件，或无需/不可靠识别：标为未确认，不盲补键
    log.warning(f"文本已送达 [{target}]，但独立验证未观测到 working 且不满足安全补键条件，标为 unconfirmed 并记录回执。")
    return DeliveryReceipt(
        target=target,
        pane_id=pane_id,
        status=DELIVERY_STATUS_DELIVERED_UNCONFIRMED,
        delivery_state="delivered",
        execution_state="unconfirmed",
        confirmed=False,
        delivered=True,
        key_attempted=key_attempted,
        key_injected=key_injected,
        key_inject_count=key_inject_count,
        key_succeeded=key_succeeded,
        err_code=err_code,
        detail="文本已投递但未能独立确认执行状态，保持未确认并不盲目补键",
        timestamp_utc=start_ts,
    )


_NOTIFICATION_HISTORY: dict[tuple[str, str], DeliveryReceipt] = {}
_LAST_NOTIFICATION_RECEIPT: Optional[DeliveryReceipt] = None


def get_last_notification_receipt() -> Optional[DeliveryReceipt]:
    """获取最近一次通知投递的 DeliveryReceipt 实例"""
    return _LAST_NOTIFICATION_RECEIPT


def reset_notification_history() -> None:
    """仅供测试隔离重置通知历史缓存"""
    global _NOTIFICATION_HISTORY, _LAST_NOTIFICATION_RECEIPT
    _NOTIFICATION_HISTORY.clear()
    _LAST_NOTIFICATION_RECEIPT = None


def clear_notification_history(
    target: Optional[str] = None,
    event_id: Optional[str] = None,
    norm_msg: Optional[str] = None,
) -> None:
    """定向清理指定目标或事件维度的通知历史，避免全局粗暴清空影响其他监工/任务"""
    global _NOTIFICATION_HISTORY
    if target is None and event_id is None and norm_msg is None:
        _NOTIFICATION_HISTORY.clear()
        return

    keys_to_del = []
    for (coord_k, msg_k) in list(_NOTIFICATION_HISTORY.keys()):
        matched = True
        if target and coord_k != target:
            matched = False
        if norm_msg and msg_k != norm_msg:
            matched = False
        if event_id and not (msg_k == event_id or event_id in msg_k):
            matched = False
        if matched:
            keys_to_del.append((coord_k, msg_k))

    for k in keys_to_del:
        _NOTIFICATION_HISTORY.pop(k, None)


def update_task_notification_state(
    task_state: dict[str, Any],
    notified: bool,
    receipt: Optional[DeliveryReceipt] = None,
) -> None:
    """根据投递回执精确更新任务字典的通知状态，严格区分 delivered, unknown 与 failed。
    如果是 unknown_acceptance，且本次通知未判为明确失败，保留 unknown 状态，
    严禁降为 failed 导致无谓重发，也严禁标 delivered=True 虚报送达。
    若本次调用明确未尝试或返回 False，必须标记为 failed。
    """
    if receipt is None:
        receipt = get_last_notification_receipt()

    if notified and receipt and (receipt.status == DELIVERY_STATUS_UNKNOWN_ACCEPTANCE or receipt.delivery_state == "unknown"):
        task_state["notification_delivered"] = False
        task_state["notification_status"] = "unknown"
        task_state["delivery_state"] = "unknown"
    elif notified:
        task_state["notification_delivered"] = True
        task_state["notification_status"] = "delivered"
        task_state["delivery_state"] = "delivered"
    else:
        task_state["notification_delivered"] = False
        task_state["notification_status"] = "failed"
        task_state["delivery_state"] = "failed"


def notify_coordinator(
    herdr_cmd: list[str],
    coordinator: str,
    message: str,
    logger: logging.Logger,
    max_wait_seconds: float = 300.0,
) -> bool:
    """当 Coordinator 空闲时，向其注入 Prompt 进行唤醒，失败时回退到 Pane 级按键注入。
    使用 deliver_and_confirm 实施精准投递与独立执行验证。
    全流程受统一共享 monotonic deadline 约束。
    支持未知接受度（unknown_acceptance）状态追踪，防止同一通知事件重复发送全文。
    """
    global _LAST_NOTIFICATION_RECEIPT
    logger.info(f"等待 Coordinator [{coordinator}] 进入就绪状态以便唤醒...")
    start_mono = time.monotonic()
    budget = max(0.0, float(max_wait_seconds))
    deadline = start_mono + budget

    if budget <= 0.0 or time.monotonic() >= deadline:
        logger.warning(f"notify_coordinator 预算已耗尽或<=0 (budget={budget}s)，停止执行")
        _LAST_NOTIFICATION_RECEIPT = DeliveryReceipt(
            target=coordinator,
            pane_id=None,
            status=DELIVERY_STATUS_FAILED,
            delivery_state="failed",
            execution_state="not_attempted",
            confirmed=False,
            delivered=False,
            err_code="zero_budget" if budget <= 0.0 else "budget_exhausted",
            detail=f"notify_coordinator 预算已耗尽或<=0 (budget={budget}s)，停止执行",
        )
        return False

    norm_msg = " ".join(message.strip().split())
    event_key = (coordinator, norm_msg)

    # 检查同一次通知事件的历史投递状态：若此前已处于 unknown_acceptance 或 delivered，
    # 严格禁止再次重复执行全文 Prompt，防止重复唤醒轰炸。
    if event_key in _NOTIFICATION_HISTORY:
        cached = _NOTIFICATION_HISTORY[event_key]
        if cached.status == DELIVERY_STATUS_UNKNOWN_ACCEPTANCE or cached.delivery_state == "unknown" or cached.delivered:
            logger.warning(
                f"检测到对 Coordinator [{coordinator}] 的同一次通知事件此前已处于 {cached.status} 状态，"
                f"为防止重复唤醒，抑制本次全文 Prompt 重发并保持状态。"
            )
            _LAST_NOTIFICATION_RECEIPT = cached
            return True

    target, pane_id, resolve_err = resolve_coordinator_target(herdr_cmd, coordinator, logger=logger, deadline=deadline)
    if resolve_err and not pane_id:
        if is_pane_id_format(coordinator):
            target = coordinator
            pane_id = coordinator
        else:
            logger.error(f"Coordinator 解析失败: {resolve_err}")
            _LAST_NOTIFICATION_RECEIPT = DeliveryReceipt(
                target=coordinator,
                pane_id=None,
                status=DELIVERY_STATUS_FAILED,
                delivery_state="failed",
                execution_state="not_attempted",
                confirmed=False,
                delivered=False,
                err_code="resolve_failed",
                detail=f"Coordinator 解析失败: {resolve_err}",
            )
            return False

    prompt_target = target or coordinator
    target_event_key = (prompt_target, norm_msg)
    if target_event_key in _NOTIFICATION_HISTORY:
        cached = _NOTIFICATION_HISTORY[target_event_key]
        if cached.status == DELIVERY_STATUS_UNKNOWN_ACCEPTANCE or cached.delivery_state == "unknown" or cached.delivered:
            logger.warning(
                f"检测到对 Coordinator [{prompt_target}] 的同一次通知事件此前已处于 {cached.status} 状态，"
                f"抑制本次全文 Prompt 重发。"
            )
            _LAST_NOTIFICATION_RECEIPT = cached
            return True

    attempt_state: dict[str, Any] = {}

    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break

        info = get_agent_info(herdr_cmd, prompt_target, timeout=min(10.0, rem), deadline=deadline)
        status = info.get("status")
        if status in ("unknown", None) and pane_id:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            pane_info = get_pane_info(herdr_cmd, pane_id, timeout=min(10.0, rem), deadline=deadline)
            if pane_info:
                status = pane_info.get("agent_status") or "unknown"

        if status in ("idle", "done", "unknown"):
            logger.info(f"Coordinator [{prompt_target}] 当前状态: {status}，执行唤醒注入与执行核查...")
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            receipt = deliver_and_confirm(
                herdr_cmd=herdr_cmd,
                target=prompt_target,
                message=message,
                logger=logger,
                pane_id=pane_id,
                allow_key_assist=True,
                deadline=deadline,
                attempt_state=attempt_state,
            )
            _LAST_NOTIFICATION_RECEIPT = receipt
            logger.info(
                f"[DELIVERY_RECEIPT] target={receipt.target} status={receipt.status} "
                f"delivered={receipt.delivered} confirmed={receipt.confirmed} "
                f"keys={receipt.key_inject_count} detail={receipt.detail}"
            )
            if receipt.confirmed:
                logger.info(f"成功唤醒并独立确认 Coordinator [{prompt_target}] 处于 working 状态！")
                _NOTIFICATION_HISTORY[event_key] = receipt
                _NOTIFICATION_HISTORY[target_event_key] = receipt
                return True
            elif receipt.delivered:
                logger.warning(
                    f"Prompt/文本已投递至 Coordinator [{prompt_target}]（status={receipt.status}），"
                    f"视为送达，不再回退重发全文。"
                )
                _NOTIFICATION_HISTORY[event_key] = receipt
                _NOTIFICATION_HISTORY[target_event_key] = receipt
                return True
            elif receipt.status == DELIVERY_STATUS_UNKNOWN_ACCEPTANCE or receipt.delivery_state == "unknown":
                logger.warning(
                    f"Prompt 传输或确认超时至 Coordinator [{prompt_target}]（status=unknown_acceptance），"
                    f"接受性不明，按规则严格禁止重发全文，保留未知状态。"
                )
                _NOTIFICATION_HISTORY[event_key] = receipt
                _NOTIFICATION_HISTORY[target_event_key] = receipt
                return True
            else:
                logger.error(f"向 Coordinator [{prompt_target}] 投递失败: {receipt.detail}")
                _LAST_NOTIFICATION_RECEIPT = receipt
                return False

        logger.debug(f"Coordinator 仍在忙碌状态 ({status})，15秒后重试...")
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(15.0, rem))

    # 超出等待预算
    rem = deadline - time.monotonic()
    if rem <= 0:
        logger.warning(f"等待 Coordinator 空闲超时且总预算耗尽 (budget={budget}s)，停止执行，禁止无界发起新轮")
        _LAST_NOTIFICATION_RECEIPT = DeliveryReceipt(
            target=prompt_target,
            pane_id=pane_id,
            status=DELIVERY_STATUS_FAILED,
            delivery_state="failed",
            execution_state="timeout",
            confirmed=False,
            delivered=False,
            err_code="budget_exhausted",
            detail=f"等待 Coordinator 空闲超时且总预算耗尽 (budget={budget}s)",
        )
        return False

    logger.warning("等待 Coordinator 空闲超时，尝试单向发送通知（禁用按键干扰）...")
    receipt = deliver_and_confirm(
        herdr_cmd=herdr_cmd,
        target=prompt_target,
        message=message,
        logger=logger,
        pane_id=pane_id,
        allow_key_assist=False,
        prompt_timeout_ms=10000,
        deadline=deadline,
        attempt_state=attempt_state,
    )
    _LAST_NOTIFICATION_RECEIPT = receipt
    logger.info(
        f"[ONEWAY_DELIVERY_RECEIPT] target={receipt.target} status={receipt.status} "
        f"delivered={receipt.delivered} confirmed={receipt.confirmed} detail={receipt.detail}"
    )
    if bool(receipt):
        _NOTIFICATION_HISTORY[event_key] = receipt
        _NOTIFICATION_HISTORY[target_event_key] = receipt
        return True
    return False


def run_git(cwd: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# ==============================================================================
# 自动解卡引擎 (Auto-Unblock Engine for Multi-CLI Trust & Prompts)
# ==============================================================================
# 注：read_agent_output 与 send_agent_keys 已统一收敛至文件前部规范定义处。

def detect_unblock_action(output_text: str) -> Optional[tuple[str, list[str], str]]:
    """
    智能分析终端屏幕文本，识别各大主流 AI CLI（Antigravity、Claude Code、Codex、Pi、Grok、Hermes 等）
    的工作区信任确认、权限确认及交互阻塞提示，并返回推荐按键。
    返回结构: (rule_name, keys_to_send, description) 或 None
    """
    if not output_text or not output_text.strip():
        return None

    text_lower = output_text.lower()

    # 1. SSH Host verification
    if ("are you sure you want to continue connecting" in text_lower and "yes/no" in text_lower) or \
       ("authenticity of host" in text_lower and "(yes/no" in text_lower):
        return ("ssh_host_verification", ["yes", "enter"], "SSH 主机可信度连接确认 (yes+enter)")

    # 2. Antigravity / Gemini Workspace Trust menu
    if "do you trust the contents of this project" in text_lower or \
       "antigravity cli requires permission" in text_lower or \
       "yes, i trust this folder" in text_lower:
        return ("antigravity_trust_menu", ["enter"], "Antigravity 工作区信任确认 (enter)")

    # 3. 菜单选择类（特征：包含 > 选择指针、navigate enter confirm 或 选项 1. trust）
    is_menu_selection = bool(
        re.search(r"(?:^|\n)\s*>\s*(?:yes|1|\btrust\b|信任|是)", text_lower) or
        "navigate · enter confirm" in text_lower or
        "use arrow keys to select" in text_lower
    )

    # 4. 仓库/工作区/目录信任 (中英双语，覆盖 Claude Code, Codex, Pi, Grok 等)
    trust_patterns = [
        r"do you trust this (?:repository|workspace|folder|directory)",
        r"do you trust the authors of this repository",
        r"trust this (?:folder|directory|project|workspace)",
        r"quick safety check: do you trust",
        r"do you want to trust (?:the contents of )?this (?:folder|project|workspace|directory)",
        r"allow (?:grok|pi|codex|claude) to access this (?:folder|workspace|directory)",
        r"(?:是否)?信任(?:此|该|当前)?(?:工作区|项目|目录|文件夹|仓库)",
    ]
    is_trust_question = any(re.search(p, text_lower) for p in trust_patterns)

    # 5. 工具/命令执行授权 (中英双语)
    tool_patterns = [
        r"allow (?:command|tool|bash) execution\?",
        r"allow tool call",
        r"needs approval to run",
        r"do you want to run this (?:bash )?command\?",
        r"permission to execute files here",
        r"proceed with execution\?",
        r"would you like to proceed\?",
        r"are you sure you want to proceed\?",
        r"(?:是否)?允许(?:执行|调用|访问)",
    ]
    is_tool_question = any(re.search(p, text_lower) for p in tool_patterns)

    # 6. y/n 提示判定
    has_yn_prompt = bool(re.search(r"\[y/n\]|\(y/n\)|\[y/n/a\]|\[y/n/\?\]|\(yes/no\)|\[yes/no\]|\[y\]/n|y/\[n\]", text_lower))

    if is_trust_question or is_tool_question:
        if is_menu_selection:
            return ("menu_trust_or_tool", ["enter"], "交互单选菜单授权确认 (enter)")
        elif has_yn_prompt or bool(re.search(r"\?\s*(?:\[y/n\]|\(y/n\)|\[y\]/n|y/\[n\])", text_lower)):
            return ("yn_trust_or_tool", ["y", "enter"], "工作区/工具执行确认 (y+enter)")
        else:
            return ("generic_trust_confirm", ["enter"], "工作区/工具执行确认 (默认按回车)")

    # 7. 纯 [y/n] 确认结尾
    if has_yn_prompt or bool(re.search(r"(?:确认|是否)?继续\?.*?\[y/n\]", text_lower)):
        return ("generic_yn_prompt", ["y", "enter"], "交互确认提示 ([y/n])")

    # 8. 按 Enter 继续 (中英双语)
    if re.search(r"(?:press|hit) enter to continue|press any key to continue|按(?:任意键|回车键|enter)继续", text_lower):
        return ("press_enter_continue", ["enter"], "按 Enter 继续提示 (enter)")

    return None


# ==============================================================================
# 限流冷却引擎与 Agy 账号池管理器 (Rate-Limit Cooling & Agy Account Pool Engine)
# ==============================================================================

def get_agy_pool_ledger_path() -> Path:
    """获取 Agy 账号池账本文件路径 ~/.ai-cli/state/agy_pool_status.json"""
    ledger_path = get_state_dir().parent / "agy_pool_status.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    return ledger_path


def load_agy_pool_ledger() -> dict[str, Any]:
    """读取 Agy 账号池账本"""
    p = get_agy_pool_ledger_path()
    if p.exists():
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"accounts": {}}


def save_agy_pool_ledger(ledger: dict[str, Any]) -> None:
    """持久化 Agy 账号池账本"""
    p = get_agy_pool_ledger_path()
    try:
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ledger, f, indent=2, ensure_ascii=False)
        tmp.replace(p)
    except Exception:
        pass


def get_all_agy_accounts() -> list[str]:
    """探测系统内所有已保存的 Agy 账号别名"""
    try:
        tools_dir = Path(__file__).resolve().parent
        agy_acc_script = tools_dir / "agy_accounts.py"
        if agy_acc_script.exists():
            proc = subprocess.run(
                [sys.executable, str(agy_acc_script), "list"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0:
                accounts: list[str] = []
                for line in proc.stdout.splitlines():
                    m = re.match(r"^\s*-\s*([A-Za-z0-9_-]+):", line)
                    if m:
                        accounts.append(m.group(1).strip())
                if accounts:
                    return sorted(accounts)
    except Exception:
        pass
    return ["b", "c", "da"]


def get_current_agy_account() -> str:
    """获取当前处于活动状态的 Agy 账号"""
    try:
        home_marker = Path.home() / ".gemini" / ".current_account"
        if home_marker.exists():
            content = home_marker.read_text(encoding="utf-8").strip()
            if content and not content.startswith("pending:"):
                return content
    except Exception:
        pass
    return "c"


def mark_agy_account_exhausted(account: str, duration_seconds: int, reason: str = "quota_exhausted") -> None:
    """在账本中记录某个账号已耗尽及预计恢复时间"""
    ledger = load_agy_pool_ledger()
    now = time.time()
    reset_at = now + duration_seconds
    ledger.setdefault("accounts", {})[account] = {
        "status": "exhausted",
        "exhausted_at": now,
        "exhausted_at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reset_at": reset_at,
        "reset_at_iso": datetime.fromtimestamp(reset_at).strftime("%Y-%m-%d %H:%M:%S"),
        "reason": reason,
    }
    save_agy_pool_ledger(ledger)


def get_next_available_agy_account(current_account: str) -> tuple[Optional[str], Optional[float]]:
    """
    智能挑选下一个可用的 Agy 账号。
    返回: (next_account, earliest_reset_timestamp)
    若全池耗尽，next_account 为 None，earliest_reset_timestamp 为最早恢复的时间戳。
    """
    all_accounts = get_all_agy_accounts()
    ledger = load_agy_pool_ledger()
    now = time.time()

    # 1. 自动复苏过期的账号
    accounts_info = ledger.setdefault("accounts", {})
    for acc in all_accounts:
        info = accounts_info.get(acc)
        if info and info.get("status") == "exhausted":
            if info.get("reset_at", 0) <= now:
                info["status"] = "available"
    save_agy_pool_ledger(ledger)

    # 2. 寻找非当前账号的可用候选
    candidates = [
        acc for acc in all_accounts
        if acc != current_account and accounts_info.get(acc, {}).get("status", "available") == "available"
    ]
    if candidates:
        return (candidates[0], None)

    # 3. 若无候选，检查是否所有账号都耗尽了
    all_exhausted = True
    earliest_reset = float("inf")
    for acc in all_accounts:
        st = accounts_info.get(acc, {}).get("status", "available")
        if st == "available":
            all_exhausted = False
        else:
            rst = accounts_info.get(acc, {}).get("reset_at", 0)
            if 0 < rst < earliest_reset:
                earliest_reset = rst

    if all_exhausted:
        return (None, earliest_reset if earliest_reset != float("inf") else (now + 3600 * 12))

    return (None, now + 3600 * 12)


def switch_agy_account(target_account: str, logger: Optional[logging.Logger] = None) -> bool:
    """调用 aga use <target_account> 切换活动凭据"""
    # 跨平台兼容：在 Linux / WSL 环境下，必须通过 Windows PowerShell 调用 aga，避免 Linux Python 缺少 msvcrt
    if sys.platform.startswith("linux"):
        ps_cmd = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        if os.path.exists(str(ps_cmd)):
            try:
                proc = subprocess.run(
                    [str(ps_cmd), "-NoProfile", "-Command", f"aga use {target_account} --force"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode == 0:
                    if logger:
                        logger.info(f"[ACCOUNT-POOL] (WSL) 成功调用 powershell 将 Agy 账号切换至 [{target_account}]！")
                    return True
                else:
                    if logger:
                        logger.error(f"[ACCOUNT-POOL] (WSL) 切换 Agy 账号失败: {proc.stderr.strip() or proc.stdout.strip()}")
                    return False
            except Exception as exc:
                if logger:
                    logger.error(f"[ACCOUNT-POOL] (WSL) 切换 Agy 账号异常: {exc}")
                return False

    # Windows 原生环境
    tools_dir = Path(__file__).resolve().parent
    agy_acc_script = tools_dir / "agy_accounts.py"
    if not agy_acc_script.exists():
        if logger:
            logger.error(f"未找到 agy_accounts.py 脚本: {agy_acc_script}")
        return False

    try:
        proc = subprocess.run(
            [sys.executable, str(agy_acc_script), "use", target_account, "--force"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            if logger:
                logger.info(f"[ACCOUNT-POOL] 成功将系统活动 Agy 账号切换至 [{target_account}]！")
            return True
        else:
            if logger:
                logger.error(f"[ACCOUNT-POOL] 切换 Agy 账号失败: {proc.stderr.strip() or proc.stdout.strip()}")
            return False
    except Exception as exc:
        if logger:
            logger.error(f"[ACCOUNT-POOL] 切换 Agy 账号异常: {exc}")
        return False


def to_standard_windows_path(p: str) -> str:
    """将 WSL (/mnt/d/...) 或 Windows (D:/... 或 D:\\...) 路径统一规范化为 Windows 规范路径 (d:\\path)"""
    if not p:
        return ""
    p_slash = p.strip().replace(chr(92), "/").lower().rstrip("/")
    m = re.match(r"^/mnt/([a-z])/(.*)$", p_slash)
    if m:
        drive = m.group(1)
        rest = m.group(2).replace("/", chr(92))
        return f"{drive}:{chr(92)}{rest}"
    m = re.match(r"^([a-z]):/(.*)$", p_slash)
    if m:
        drive = m.group(1)
        rest = m.group(2).replace("/", chr(92))
        return f"{drive}:{chr(92)}{rest}"
    return p_slash.replace("/", chr(92))


def get_agy_history_file() -> Optional[Path]:
    """跨平台获取 Antigravity history.jsonl 路径"""
    candidates = [
        Path.home() / ".gemini" / "antigravity-cli" / "history.jsonl",
    ]
    if sys.platform.startswith("linux"):
        for win_user_hist in glob.glob("/mnt/c/Users/*/.gemini/antigravity-cli/history.jsonl"):
            candidates.append(Path(win_user_hist))
    elif sys.platform.startswith("win32"):
        win_user = os.environ.get("USERNAME", "20636")
        candidates.append(Path(f"C:/Users/{win_user}/.gemini/antigravity-cli/history.jsonl"))

    for c in candidates:
        if c.exists():
            return c
    return None


def resolve_agy_session_id(cwd: str) -> Optional[str]:
    """
    根据工作区路径，从 history.jsonl 中逆序匹配出该工作区最近使用的精确 Conversation ID (UUID)。
    保证多 Worker 恢复时精准接续上下文，绝不串台。
    """
    if not cwd:
        return None
    target_norm = to_standard_windows_path(cwd)
    hist_file = get_agy_history_file()
    if hist_file and hist_file.exists():
        try:
            with open(hist_file, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                    ws = data.get("workspace")
                    cid = data.get("conversationId")
                    if ws and cid and to_standard_windows_path(ws) == target_norm:
                        return cid
                except Exception:
                    continue
        except Exception:
            pass
    return None


def get_all_herdr_agents(herdr_cmd: list[str], timeout: float = 10.0, deadline: Optional[float] = None) -> list[dict[str, Any]]:
    """查询 Herdr 实例中管理的所有活跃 Agent 列表"""
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        timeout = min(timeout, max(0.001, remaining))
    try:
        proc = subprocess.run(
            [*herdr_cmd, "agent", "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            return data.get("result", {}).get("agents", [])
    except Exception:
        pass
    return []


def get_all_ancestor_pids() -> set[int]:
    """获取当前进程及所有祖先进程的 PID 集合，严格保护调用链上的主控/Shell不被误杀"""
    ancestors = {os.getpid()}
    try:
        cur_p = os.getppid()
        if cur_p > 0:
            ancestors.add(cur_p)
    except Exception:
        pass

    if sys.platform.startswith("win32"):
        try:
            ps_query = (
                "Get-CimInstance Win32_Process | "
                "Select-Object ProcessId, ParentProcessId | ConvertTo-Json"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps_query],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout)
                if isinstance(data, dict):
                    data = [data]
                parent_map = {
                    item["ProcessId"]: item["ParentProcessId"]
                    for item in data
                    if "ProcessId" in item and "ParentProcessId" in item
                }
                curr = os.getpid()
                while curr in parent_map:
                    parent = parent_map[curr]
                    if parent in (0, 4, curr) or parent in ancestors:
                        break
                    ancestors.add(parent)
                    curr = parent
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            curr = os.getpid()
            while curr > 1:
                with open(f"/proc/{curr}/stat", "r") as f:
                    ppid = int(f.read().split()[3])
                if ppid <= 1 or ppid == curr or ppid in ancestors:
                    break
                ancestors.add(ppid)
                curr = ppid
        except Exception:
            pass

    return ancestors


def kill_agy_worker_processes(
    target_cids: Optional[list[str]] = None,
    target_pids: Optional[list[int]] = None,
    exclude_pids: Optional[list[int]] = None,
    logger: Optional[logging.Logger] = None,
) -> int:
    """
    操作系统级强力终止属于 Worker 的 agy.exe 进程，确保彻底释放内存中常驻的旧 Token。
    严格保护 exclude_pids、调用链所有祖先进程及主控 Coordinator 不被误伤。
    返回成功终止的进程数。
    """
    exclude_set = set(exclude_pids or [])
    exclude_set.update(get_all_ancestor_pids())

    target_pid_set = set(target_pids or [])
    clean_cids = [c.lower().strip() for c in (target_cids or []) if c and c.strip()]

    killed_count = 0

    # 1. Windows 端通过 PowerShell / taskkill 检查并强力斩杀 agy.exe
    try:
        ps_query = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -like '*agy*' } | "
            "Select-Object ProcessId, CommandLine | ConvertTo-Json"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_query],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = proc.stdout.strip()
            data = json.loads(raw) if raw.startswith("[") or raw.startswith("{") else []
            if isinstance(data, dict):
                data = [data]
            for item in data:
                pid = item.get("ProcessId")
                cmdline = item.get("CommandLine") or ""
                if not pid or pid in exclude_set:
                    continue

                should_kill = False
                if clean_cids:
                    for cid in clean_cids:
                        if cid in cmdline.lower():
                            should_kill = True
                            break
                if not should_kill and pid in target_pid_set:
                    should_kill = True

                # 若既无目标 CID 也无指定 PID（全量切号清场模式），只杀非祖先且非白名单的进程
                if not should_kill and not clean_cids and not target_pid_set:
                    should_kill = True

                if should_kill:
                    if logger:
                        logger.info(f"[ACCOUNT-POOL] 正在强制终结残留的 Agy 进程 (PID: {pid}, Cmd: {cmdline[:60]})...")
                    subprocess.run(
                        ["taskkill.exe", "/F", "/PID", str(pid)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    killed_count += 1
    except Exception as exc:
        if logger:
            logger.warning(f"[ACCOUNT-POOL] 强力终结 Windows agy.exe 异常: {exc}")

    # 2. Linux / WSL 端检查并终结名为 agy 的进程
    if sys.platform.startswith("linux"):
        try:
            pgrep_res = subprocess.run(
                ["pgrep", "-f", "agy"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if pgrep_res.returncode == 0:
                for line in pgrep_res.stdout.splitlines():
                    p_str = line.strip()
                    if p_str.isdigit():
                        p = int(p_str)
                        if p not in exclude_set:
                            try:
                                os.kill(p, 9)
                                killed_count += 1
                                if logger:
                                    logger.info(f"[ACCOUNT-POOL] (WSL) 强力终结 Agy 进程 (PID: {p})")
                            except Exception:
                                pass
        except Exception:
            pass

    return killed_count


def coordinate_agy_cluster_account_switch(
    herdr_cmd: list[str],
    triggering_worker: str,
    next_acc: str,
    coordinator: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """
    全局 Agy 集群协同切号与精准恢复管理器：
    1. 跨进程互斥防竞态（针对多 Worker 同时额度耗尽）。
    2. 发现全部活跃 Agy Worker 并持久化记录其工作区及精确会话 Session ID (UUID)。
    3. 协同退出并强力斩杀全部 Agy Worker 回到 Shell，彻底释放内存旧凭据。
    4. 调用 aga use <next_acc> --force 切换系统活动账号。
    5. 使用各自记录的 UUID (agy --conversation <UUID>) 精准重新拉起所有 Worker（绝不串台）。
    6. 向触发切号的 Worker（及被中断的 working Worker）注入纯净提示词："请继续执行刚才未完成的任务。"
    """
    lock_file = get_base_dir() / "state" / "agy_cluster_switch.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # 1. 跨进程防竞态：等待并获取全局切号锁
    max_lock_wait = 60
    lock_start = time.time()
    while lock_file.exists():
        try:
            mtime = lock_file.stat().st_mtime
            if time.time() - mtime > 90:
                lock_file.unlink(missing_ok=True)
                break
        except Exception:
            pass
        if time.time() - lock_start > max_lock_wait:
            if logger:
                logger.warning("[ACCOUNT-POOL] 等待全局切号锁超时，尝试强制获取...")
            break
        if logger:
            logger.info("[ACCOUNT-POOL] 检测到另一个进程正在执行全局切号，等待中...")
        time.sleep(3)

    try:
        lock_file.write_text(f"{os.getpid()}:{time.time()}", encoding="utf-8")
    except Exception:
        pass

    try:
        if logger:
            logger.warning(
                f"[ACCOUNT-POOL] 正在启动全局 Agy 集群切号协议 (触发Worker: [{triggering_worker}] -> 目标账号: [{next_acc}])..."
            )

        # 2. 枚举所有活跃 Agy Worker 并提取 Session ID
        all_agents = get_all_herdr_agents(herdr_cmd)
        target_workers: list[dict[str, Any]] = []

        coord_lower = (coordinator or "").lower().strip()
        trig_lower = triggering_worker.lower().strip()

        for item in all_agents:
            w_name = item.get("name") or item.get("agent") or ""
            if not w_name:
                continue
            # 严格保护主控 Coordinator 不被误退出
            if coord_lower and w_name.lower() == coord_lower:
                continue

            # 判断是否属于 Agy Agent
            agent_type = (item.get("agent") or "").lower()
            is_agy = (
                agent_type == "agy"
                or w_name.lower().startswith("agy")
                or "agy" in (item.get("terminal_title") or "").lower()
            )
            if not is_agy and w_name.lower() != trig_lower:
                continue

            cwd = item.get("cwd") or item.get("foreground_cwd") or ""
            status = item.get("agent_status") or item.get("status") or "unknown"
            pane_id = item.get("pane_id") or ""

            # 解析该工作区精确绑定的 conversation_id (UUID)
            session_id = resolve_agy_session_id(cwd)

            target_workers.append({
                "name": w_name,
                "cwd": cwd,
                "pane_id": pane_id,
                "pre_status": status,
                "conversation_id": session_id,
                "is_trigger": (w_name.lower() == trig_lower),
            })

        # 兜底：若 triggering_worker 未在 herdr agent list 中（极端容错）
        if not any(w["name"].lower() == trig_lower for w in target_workers):
            trig_info = get_agent_info(herdr_cmd, triggering_worker)
            t_data = trig_info.get("data", {})
            t_cwd = t_data.get("cwd") or t_data.get("foreground_cwd") or ""
            target_workers.append({
                "name": triggering_worker,
                "cwd": t_cwd,
                "pane_id": t_data.get("pane_id", ""),
                "pre_status": trig_info.get("status", "unknown"),
                "conversation_id": resolve_agy_session_id(t_cwd),
                "is_trigger": True,
            })

        # 持久化记录到待恢复注册表
        pending_file = get_base_dir() / "state" / "agy_cluster_pending_recovery.json"
        try:
            with open(pending_file, "w", encoding="utf-8") as f:
                json.dump({
                    "timestamp": time.time(),
                    "target_account": next_acc,
                    "triggering_worker": triggering_worker,
                    "workers": target_workers,
                }, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

        if logger:
            w_summary = ", ".join(
                f"{w['name']}(Session: {w['conversation_id'] or 'Auto-Detect'})"
                for w in target_workers
            )
            logger.info(f"[ACCOUNT-POOL] 需协同退出的 Agy Worker 列表: [{w_summary}]")

        # 3. 协同退出与强力斩杀全部活跃 Agy Worker 回到 Shell（软硬兼施）
        target_cids = [w["conversation_id"] for w in target_workers if w.get("conversation_id")]
        for w in target_workers:
            w_name = w["name"]
            if logger:
                logger.info(f"[ACCOUNT-POOL] 发送 Escape + /exit 通知 Worker [{w_name}] 释放状态...")
            send_agent_keys(herdr_cmd, w_name, ["Escape", "/exit", "Enter"])

        # 等待 2 秒让进程响应软退出
        time.sleep(2)

        # 核心硬核保障：直接斩杀未退出的属于 Worker 的 agy.exe 进程，确保彻底释放旧 Token！
        killed = kill_agy_worker_processes(target_cids=target_cids, logger=logger)
        if killed > 0 and logger:
            logger.info(f"[ACCOUNT-POOL] 已强力终结 {killed} 个残留的 Agy 进程，彻底释放旧 Token 内存。")

        # 向每个终端发送 Enter 刷新 Shell 命令行提示符
        for w in target_workers:
            send_agent_keys(herdr_cmd, w["name"], ["Enter"])
        time.sleep(2)

        # 4. 执行系统级活动凭据切换
        if logger:
            logger.info(f"[ACCOUNT-POOL] 全部活跃 Agy 已退出并清理完毕，执行活动凭据切换至 [{next_acc}]...")
        switch_ok = switch_agy_account(next_acc, logger)
        if not switch_ok:
            if logger:
                logger.error(f"[ACCOUNT-POOL] 切换 Agy 账号凭据至 [{next_acc}] 失败！")
            return False

        # 5. 全量精确重新拉起所有 Agy Worker（基于 UUID 防串台）
        for w in target_workers:
            w_name = w["name"]
            cid = w.get("conversation_id")
            if cid:
                start_cmd = f"agy --conversation {cid} --dangerously-skip-permissions"
                if logger:
                    logger.info(f"[ACCOUNT-POOL] 正在精准恢复拉起 Worker [{w_name}] (Session ID: {cid})...")
            else:
                start_cmd = "agy -c --dangerously-skip-permissions"
                if logger:
                    logger.info(f"[ACCOUNT-POOL] 正在接续拉起 Worker [{w_name}] (默认最新上下文 -c)...")

            send_agent_keys(herdr_cmd, w_name, [start_cmd, "Enter"])
            time.sleep(2)

        # 6. 等待全部 Worker 重新就绪（最多等待 30 秒）
        if logger:
            logger.info("[ACCOUNT-POOL] 等待所有 Agy Worker 重新初始化并就绪...")
        ready_workers: set[str] = set()
        for _ in range(15):
            for w in target_workers:
                w_name = w["name"]
                if w_name in ready_workers:
                    continue
                info = get_agent_info(herdr_cmd, w_name)
                st = info.get("status", "")
                out = read_agent_output(herdr_cmd, w_name, lines=15)
                if st in ("idle", "working") or ">" in out or "Thought" in out:
                    ready_workers.add(w_name)
            if len(ready_workers) >= len(target_workers):
                break
            time.sleep(2)

        # 7. 向触发切号的 Worker（及被中断的 working Worker）注入纯净提示词
        for w in target_workers:
            w_name = w["name"]
            should_resume = w.get("is_trigger") or w.get("pre_status") == "working"
            if should_resume:
                if logger:
                    logger.info(f"[ACCOUNT-POOL] 向 Worker [{w_name}] 注入纯净任务接续指令...")
                subprocess.run(
                    [*herdr_cmd, "agent", "prompt", w_name, RESUME_TASK_PROMPT],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                time.sleep(1)

        # 清理恢复待办记录
        try:
            pending_file.unlink(missing_ok=True)
        except Exception:
            pass

        if logger:
            logger.info(f"[ACCOUNT-POOL] ✅ 全局 Agy 集群切号与会话精确接续完成！当前活动账号: [{next_acc}]")
        return True

    finally:
        try:
            lock_file.unlink(missing_ok=True)
        except Exception:
            pass


def restart_agy_worker(
    herdr_cmd: list[str],
    worker: str,
    session_id: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> bool:
    """
    优雅中断单个 Agy 进程并重新拉起。
    优先使用 session_id (agy --conversation <UUID>) 精准恢复，避免 -c 串台。
    """
    if logger:
        logger.info(f"[ACCOUNT-POOL] 正在退出当前 Agy 会话以释放旧内存凭据 (Worker: [{worker}])...")

    send_agent_keys(herdr_cmd, worker, ["Escape", "/exit", "Enter"])
    time.sleep(2)

    # 强力终结属于该 Worker 的残留 agy 进程，确保彻底释放旧 Token 内存
    kill_agy_worker_processes(target_cids=[session_id] if session_id else None, logger=logger)
    send_agent_keys(herdr_cmd, worker, ["Enter"])
    time.sleep(1)

    if session_id:
        restart_cmd = f"agy --conversation {session_id} --dangerously-skip-permissions"
    else:
        restart_cmd = "agy -c --dangerously-skip-permissions"

    if logger:
        logger.info(f"[ACCOUNT-POOL] 正在使用新账号凭据重新拉起 Worker [{worker}] 会话 ({restart_cmd})...")
    send_agent_keys(herdr_cmd, worker, [restart_cmd, "Enter"])
    time.sleep(5)

    for _ in range(15):
        w_info = get_agent_info(herdr_cmd, worker)
        w_status = w_info.get("status", "")
        p_text = read_agent_output(herdr_cmd, worker, lines=15)
        if w_status in ("idle", "working") or ">" in p_text or "Thought" in p_text:
            if logger:
                logger.info(f"[ACCOUNT-POOL] Worker [{worker}] 已成功重新拉起并就绪！")
            return True
        time.sleep(2)

    return True


def parse_time_duration(text: str) -> int:
    """从报错文本中解析出等待时长秒数，支持 1h30m49s、5h 30m、45 minutes 等格式"""
    if not text:
        return 0
    text_lower = text.lower()
    total_seconds = 0

    h_match = re.search(r"(\d+)\s*(?:hours?|hrs?|h)(?![a-zA-Z])", text_lower)
    if h_match:
        total_seconds += int(h_match.group(1)) * 3600

    m_match = re.search(r"(\d+)\s*(?:minutes?|mins?|m)(?![a-zA-Z])", text_lower)
    if m_match:
        total_seconds += int(m_match.group(1)) * 60

    s_match = re.search(r"(\d+)\s*(?:seconds?|secs?|s)(?![a-zA-Z])", text_lower)
    if s_match:
        total_seconds += int(s_match.group(1))

    return total_seconds


# 统一纯净恢复提示词（杜绝“切号”、“Sub2API”、“Watchdog”等无关噪音）
RESUME_TASK_PROMPT = "请继续执行刚才未完成的任务。"


def get_codex_sub2api_config() -> tuple[str, str, str]:
    """
    从 ~/.codex/config.toml 中提取 Sub2API 的 base_url, bearer_token, model。
    返回: (base_url, token, model)
    """
    codex_conf = Path.home() / ".codex" / "config.toml"
    if not codex_conf.exists() and os.name != "nt":
        win_user = os.environ.get("USER", "")
        candidates = [
            Path(f"/mnt/c/Users/{win_user}/.codex/config.toml"),
            Path("/mnt/c/Users/20636/.codex/config.toml"),
        ]
        for c in candidates:
            if c.exists():
                codex_conf = c
                break

    base_url = "http://47.254.69.118:8080"
    token = ""
    model = "gpt-5.6-sol"

    if codex_conf.exists():
        try:
            content = codex_conf.read_text(encoding="utf-8", errors="replace")
            m_model = re.search(r'^\s*model\s*=\s*"([^"]+)"', content, re.MULTILINE)
            if m_model:
                model = m_model.group(1)
            m_url = re.search(r'^\s*base_url\s*=\s*"([^"]+)"', content, re.MULTILINE)
            if m_url:
                base_url = m_url.group(1).rstrip("/")
            m_token = re.search(r'^\s*experimental_bearer_token\s*=\s*"([^"]+)"', content, re.MULTILINE)
            if not m_token:
                m_token = re.search(r'^\s*api_key\s*=\s*"([^"]+)"', content, re.MULTILINE)
            if m_token:
                token = m_token.group(1)
        except Exception:
            pass

    return base_url, token, model


def probe_codex_sub2api(logger: Optional[logging.Logger] = None) -> bool:
    """
    向 Sub2API 发送极简心跳探针请求 (单字试探，消耗 ~1 Token)。
    返回: True (可用/额度正常) / False (额度耗尽/不可用)
    """
    import urllib.request
    import urllib.error

    base_url, token, model = get_codex_sub2api_config()
    url = f"{base_url}/v1/responses"
    payload = json.dumps({
        "model": model,
        "input": [{"role": "user", "content": "1"}],
        "max_output_tokens": 1
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Herdr-Watchdog-Probe/1.0"
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=payload, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                resp_text = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(resp_text)
                    if data.get("error"):
                        if logger:
                            logger.info(f"[PROBE] Sub2API 返回业务错误: {data.get('error')}")
                        return False
                    return True
                except Exception:
                    return True
    except urllib.error.HTTPError as e:
        if logger:
            logger.info(f"[PROBE] Sub2API 心跳探测返回 HTTP {e.code}: {e.reason}")
        return False
    except Exception as e:
        if logger:
            logger.info(f"[PROBE] Sub2API 心跳探测网络异常: {e}")
        return False

    return False


def detect_rate_limit_or_quota(output_text: str) -> Optional[dict[str, Any]]:
    """
    检测终端输出是否触发了限流或配额超限（涵盖各大 CLI 的日限、周限、TPM/RPM等）。
    返回结构: {limit_type, duration_seconds, target_time, target_time_str, reason}
    """
    if not output_text or not output_text.strip():
        return None

    text_lower = output_text.lower()
    now = time.time()

    quota_exhausted_patterns = [
        r"individual quota",
        r"quota reached",
        r"upgrade your subscription",
        r"resource[_\s](?:has been )?exhausted",
        r"resource_exhausted",
        r"quota exceeded",
        r"weekly quota",
        r"weekly limit",
        r"daily limit",
        r"credit exhausted",
        r"insufficient quota",
        r"out of credits",
        r"reached your weekly limit",
        r"reached your limit for today",
        r"the stream was interrupted",
        r"dorefreshquota: skipped \(throttled\)",
    ]
    is_quota_exhausted = any(re.search(p, text_lower) for p in quota_exhausted_patterns)

    rate_limit_patterns = [
        r"rate limit (?:reached|exceeded)",
        r"(?:\bcode[=: ]+|\bhttp[=: ]+)?\b429\b(?=\s+too many requests|\s*[,;:]|$)",
        r"\b(?:code|http)[=: ]+429\b",
        r"too many requests",
        r"please wait \d+",
        r"try again in \d+",
        r"capacity overloaded",
    ]
    is_rate_limit = any(re.search(p, text_lower) for p in rate_limit_patterns)

    if not is_quota_exhausted and not is_rate_limit:
        return None

    limit_type = "quota_exhausted" if is_quota_exhausted else "rate_limit"

    retry_after = re.search(r"retry-after[=: ]+(\d+)\b", text_lower)
    duration_seconds = int(retry_after.group(1)) if retry_after else parse_time_duration(output_text)

    # 匹配 ISO 日期时间，保留服务端时区。
    iso_match = re.search(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?",
        output_text, re.IGNORECASE,
    )
    if iso_match:
        try:
            target_dt = datetime.fromisoformat(iso_match.group().upper().replace("Z", "+00:00"))
            duration_seconds = max(60, int(target_dt.timestamp() - now))
        except Exception:
            pass

    explicit_retry = retry_after is not None or duration_seconds > 0
    # 兜底默认时长
    if retry_after is not None:
        duration_seconds = max(1, duration_seconds)
    if duration_seconds <= 0:
        if "weekly" in text_lower:
            duration_seconds = 7 * 86400
        elif "today" in text_lower or "daily" in text_lower:
            duration_seconds = 86400
        elif is_quota_exhausted:
            duration_seconds = 43200  # 配额耗尽默认 12 小时
        else:
            duration_seconds = 900    # 临时 429 默认 15 分钟

    target_time = now + duration_seconds
    target_time_str = datetime.fromtimestamp(target_time).strftime("%Y-%m-%d %H:%M:%S")

    reason = (
        "每周配额用尽"
        if "weekly" in text_lower
        else (
            "个人配额超限(Agy)"
            if ("individual" in text_lower or "upgrade your subscription" in text_lower)
            else (
                "每日配额耗尽"
                if ("today" in text_lower or "daily" in text_lower)
                else ("账号配额耗尽" if is_quota_exhausted else "请求频率超限(429)")
            )
        )
    )

    return {
        "limit_type": limit_type,
        "duration_seconds": duration_seconds,
        "explicit_retry": explicit_retry,
        "target_time": target_time,
        "target_time_str": target_time_str,
        "reason": reason,
    }


def find_cli_executable(cli_name: str) -> Optional[str]:
    """跨平台智能寻找指定 CLI 的可执行文件绝对路径"""
    # 优先使用系统 PATH
    found = shutil.which(cli_name)
    if found:
        return found

    # Windows 常见安装路径兜底
    if sys.platform.startswith("win32"):
        home = Path.home()
        candidates: list[Path] = []
        if cli_name in ("agy", "antigravity"):
            candidates.extend([
                home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
                Path(r"C:\Users\20636\AppData\Local\agy\bin\agy.exe"),
            ])
        elif cli_name in ("cby", "codebuddy"):
            candidates.extend([
                home / ".ai-cli" / "bin" / "cby.cmd",
                home / "AppData" / "Local" / "Volta" / "bin" / "codebuddy.cmd",
            ])
        elif cli_name in ("gemini", "gemini-cli"):
            candidates.extend([
                home / "AppData" / "Local" / "Volta" / "bin" / "gemini.cmd",
                home / "AppData" / "Local" / "Volta" / "bin" / "gemini",
            ])
        elif cli_name == "pi":
            candidates.extend([
                home / "AppData" / "Local" / "Volta" / "bin" / "pi.cmd",
                home / "AppData" / "Local" / "Volta" / "bin" / "pi",
            ])
        elif cli_name == "codex":
            candidates.extend([
                home / "AppData" / "Local" / "Volta" / "bin" / "codex.cmd",
                home / "AppData" / "Local" / "Volta" / "bin" / "codex",
            ])
        elif cli_name == "claude":
            candidates.extend([
                home / "AppData" / "Local" / "Volta" / "bin" / "claude.cmd",
            ])
        for c in candidates:
            if c.exists():
                return str(c)

    # Linux / WSL 常见路径兜底
    if sys.platform.startswith("linux"):
        home = Path.home()
        linux_candidates = [
            home / ".local" / "bin" / cli_name,
            home / ".ai-cli" / "bin" / cli_name,
            home / ".volta" / "bin" / cli_name,
            Path("/usr/local/bin") / cli_name,
            Path("/usr/bin") / cli_name,
        ]
        for lc in linux_candidates:
            if lc.exists():
                return str(lc)

    return None


def infer_worker_cli_type(
    worker_name: str,
    group: str = "",
    pane_output: str = "",
    worker_info: Optional[dict[str, Any]] = None,
) -> str:
    """
    推断 Worker 所使用的客户端类型：
    返回值: 'agy' | 'codex' | 'cby' | 'gemini' | 'pi' | 'claude' | 'generic'
    """
    w_lower = worker_name.lower()
    g_lower = group.lower()
    pane_lower = pane_output.lower() if pane_output else ""

    cmd_str = ""
    if worker_info:
        data = worker_info.get("data", {})
        cmd_str = str(data.get("command") or data.get("cmd") or "").lower()

    # 1. 匹配 Agy (Antigravity)
    if (
        "agy" in w_lower
        or "antigravity" in w_lower
        or "agy" in g_lower
        or "agy" in cmd_str
        or "antigravity" in cmd_str
        or "antigravity" in pane_lower
        or "gemini-3." in pane_lower
        or "dorefreshquota" in pane_lower
        or "thought for" in pane_lower
    ):
        return "agy"

    # 2. 匹配 Codex
    if (
        "codex" in w_lower
        or "codex" in g_lower
        or "codex" in cmd_str
        or "sub2api" in pane_lower
    ):
        return "codex"

    # 3. 匹配 Cby / CodeBuddy
    if (
        "cby" in w_lower
        or "codebuddy" in w_lower
        or "cby" in g_lower
        or "codebuddy" in g_lower
        or "cby" in cmd_str
        or "codebuddy" in cmd_str
        or "codebuddy" in pane_lower
    ):
        return "cby"

    # 4. 匹配 Gemini CLI
    if (
        "gemini" in w_lower
        or "gemini" in g_lower
        or "gemini" in cmd_str
        or "gemini cli" in pane_lower
    ):
        return "gemini"

    # 5. 匹配 Pi
    if (
        "pi" in w_lower
        or "pi" in g_lower
        or "pi" in cmd_str
        or "pi coding agent" in pane_lower
    ):
        return "pi"

    # 6. 匹配 Claude
    if (
        "claude" in w_lower
        or "claude" in g_lower
        or "claude" in cmd_str
        or "claude code" in pane_lower
    ):
        return "claude"

    # 兜底：如果报错特征为 individual quota，优先归入 agy
    if "individual quota" in pane_lower or "resource_exhausted" in pane_lower:
        return "agy"

    return "generic"


def probe_cli_command(
    cmd_args: list[str],
    timeout: int = 25,
    logger: Optional[logging.Logger] = None,
    client_name: str = "CLI",
) -> bool:
    """
    通用 CLI 命令行极简心跳探测。
    通过子进程执行测试探针，检查返回内容与状态码。
    返回: True (额度正常/已恢复) / False (仍受限或执行异常)
    """
    isolated_cwd = tempfile.mkdtemp(prefix="herdr-watch-probe-")
    try:
        proc = subprocess.run(
            cmd_args,
            cwd=isolated_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined_output = (proc.stdout + "\n" + proc.stderr).strip()
        output_lower = combined_output.lower()

        # 检查是否匹配任何限流/配额错误规则
        limit_info = detect_rate_limit_or_quota(combined_output)
        if limit_info:
            if logger:
                logger.info(f"[PROBE] {client_name} 探测输出仍处于限流/超额状态: {limit_info.get('reason')}")
            return False

        quota_err_keywords = [
            "individual quota", "quota exceeded", "quota reached", "insufficient quota",
            "weekly quota", "rate_limit_exceeded", "resource_exhausted", "too many requests",
            "status 429", "http 429", "429 too many requests", "the stream was interrupted",
            "dorefreshquota: skipped", "error 429", "exceeded your current quota",
        ]
        for kw in quota_err_keywords:
            if kw in output_lower:
                if logger:
                    logger.info(f"[PROBE] {client_name} 探测输出捕获到限制特征: '{kw}'")
                return False

        # 如果返回码非 0 且包含关键失败词
        if proc.returncode != 0:
            if any(k in output_lower for k in ("quota", "429", "rate limit", "limit", "exhausted", "unauthorized")):
                if logger:
                    logger.info(f"[PROBE] {client_name} 探测命令异常退出({proc.returncode}) 且包含限制信息")
                return False

        if logger:
            logger.info(f"[PROBE] {client_name} 探测执行成功，通道可用！")
        return True

    except subprocess.TimeoutExpired as exc:
        out = (str(exc.stdout or "") + "\n" + str(exc.stderr or "")).lower()
        # 若已有进行中标记且无配额超限报错，说明模型正在正常生成
        if "turn in progress" in out or "partial output" in out:
            if not any(k in out for k in ("quota", "429", "exhausted")):
                if logger:
                    logger.info(f"[PROBE] {client_name} 探测虽达到超时保护，但模型已正常生成中，判定为通道可用")
                return True
        if logger:
            logger.info(f"[PROBE] {client_name} 探测超时 ({timeout}s)，暂判定未就绪")
        return False
    except Exception as exc:
        if logger:
            logger.info(f"[PROBE] {client_name} 探测执行异常: {exc}")
        return False
    finally:
        shutil.rmtree(isolated_cwd, ignore_errors=True)


def probe_worker_quota_recovery(
    cli_type: str,
    worker_name: str,
    group: str = "",
    logger: Optional[logging.Logger] = None,
) -> bool:
    """
    通用多 CLI 额度探活引擎。
    针对 codex, agy, cby, gemini, pi 等客户端，定时查询是否恢复执行命令能力。
    返回: True (额度已恢复，可执行命令) / False (仍受限)
    """
    cli_type = (cli_type or "generic").lower()

    # 1. Codex 专用探活
    if cli_type == "codex":
        base_url, token, _ = get_codex_sub2api_config()
        if base_url:
            return probe_codex_sub2api(logger=logger)
        codex_bin = find_cli_executable("codex")
        if codex_bin:
            return probe_cli_command(
                [codex_bin, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "echo 1"],
                timeout=20, logger=logger, client_name="Codex",
            )
        return False

    # 2. Agy (Antigravity) 专用探活
    if cli_type == "agy":
        agy_bin = find_cli_executable("agy")
        if not agy_bin:
            if logger:
                logger.warning("[PROBE] 未找到 agy 可执行文件，无法执行探活")
            return False
        cmd = [agy_bin, "--sandbox", "--disable-slash-commands", "--print-timeout", "15s", "--print", "1"]
        return probe_cli_command(cmd, timeout=25, logger=logger, client_name="Agy")

    # 3. Cby / CodeBuddy 专用探活
    if cli_type in ("cby", "codebuddy"):
        cby_bin = find_cli_executable("cby") or find_cli_executable("codebuddy")
        if not cby_bin:
            if logger:
                logger.warning("[PROBE] 未找到 cby/codebuddy 可执行文件，无法执行探活")
            return False
        cmd = [cby_bin, "--tools", "", "--no-session-persistence", "-p", "1"]
        return probe_cli_command(cmd, timeout=25, logger=logger, client_name="CodeBuddy")

    # 4. Gemini CLI 专用探活
    if cli_type == "gemini":
        gemini_bin = find_cli_executable("gemini")
        if not gemini_bin:
            if logger:
                logger.warning("[PROBE] 未找到 gemini 可执行文件，无法执行探活")
            return False
        cmd = [gemini_bin, "-p", "1", "-y"]
        return probe_cli_command(cmd, timeout=25, logger=logger, client_name="Gemini")

    # 5. Pi 专用探活
    if cli_type == "pi":
        pi_bin = find_cli_executable("pi")
        if not pi_bin:
            if logger:
                logger.warning("[PROBE] 未找到 pi 可执行文件，无法执行探活")
            return False
        cmd = [pi_bin, "-p", "--no-tools", "--no-session", "--no-extensions", "--no-skills", "--no-mcp", "--no-context-files", "1"]
        return probe_cli_command(cmd, timeout=25, logger=logger, client_name="Pi")

    # 6. Claude 专用探活
    if cli_type == "claude":
        claude_bin = find_cli_executable("claude")
        if not claude_bin:
            if logger:
                logger.warning("[PROBE] 未找到 claude 可执行文件，无法执行探活")
            return False
        cmd = [claude_bin, "-p", "1", "--dangerously-skip-permissions"]
        return probe_cli_command(cmd, timeout=25, logger=logger, client_name="Claude")

    # 7. 通用未知 CLI
    if logger:
        logger.warning(f"[PROBE] 未知 CLI 类型 [{cli_type}]，尝试常见 CLI 探活...")
    for maybe in ("agy", "codex", "codebuddy", "gemini", "pi"):
        mb = find_cli_executable(maybe)
        if mb:
            return probe_cli_command([mb, "-p", "1"], timeout=20, logger=logger, client_name=maybe)
    return False


def get_agy_cli_log_dirs() -> list[Path]:
    """跨平台获取 Antigravity CLI 本地日志目录列表"""
    dirs = [
        Path.home() / ".gemini" / "antigravity-cli" / "log",
    ]
    if sys.platform.startswith("linux"):
        for p in glob.glob("/mnt/c/Users/*/.gemini/antigravity-cli/log"):
            dirs.append(Path(p))
    elif sys.platform.startswith("win32"):
        win_user = os.environ.get("USERNAME", "20636")
        dirs.append(Path(f"C:/Users/{win_user}/.gemini/antigravity-cli/log"))

    return [d for d in dirs if d.exists()]


def check_recent_agy_cli_log_quota(window_seconds: int = 90, min_mtime: float = 0.0) -> Optional[dict[str, Any]]:
    """
    检查 Agy CLI 本地日志（cli-*.log）在最近 window_seconds 内是否有最新的 429 / 配额耗尽报错。
    作为终端控制台屏幕输出的双重保障。
    """
    now = time.time()
    for log_dir in get_agy_cli_log_dirs():
        try:
            files = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:
            continue
        for f in files[:5]:
            try:
                mtime = f.stat().st_mtime
                if now - mtime > window_seconds or mtime < min_mtime:
                    continue
                with open(f, "r", encoding="utf-8", errors="replace") as fp:
                    lines = fp.readlines()
                for line in reversed(lines[-80:]):
                    line_lower = line.lower()
                    if "individual quota reached" in line_lower or "resource_exhausted" in line_lower:
                        m = re.search(r"resets in\s+([0-9hms\s]+)", line_lower)
                        dur_str = m.group(1).strip().rstrip(".") if m else ""
                        return {
                            "file": f.name,
                            "line": line.strip(),
                            "dur_str": dur_str,
                            "mtime": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
                        }
            except Exception:
                pass
    return None


# ==============================================================================
# 日志配置（支持分组隔离）
# ==============================================================================

def setup_logger(log_file: Optional[str] = None) -> logging.Logger:
    logger = logging.getLogger("herdr-watch")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    if sys.stdout is not None:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(formatter)
        logger.addHandler(ch)

    if log_file:
        log_path = Path(log_file).expanduser().resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(str(log_path), encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


# ==============================================================================
# Worker 持续异常闲置检测与单次提醒
# ==============================================================================

def check_and_handle_idle_alert(
    herdr_cmd: list[str],
    args: argparse.Namespace,
    task_state: dict[str, Any],
    mode: str,
    worker_status: str,
    completed: bool,
    idle_start_time: Optional[float],
    idle_alert_sent: bool,
    logger: logging.Logger,
    current_time: Optional[float] = None,
) -> tuple[Optional[float], bool]:
    """
    检查并处理 Worker 持续 idle/done 的异常闲置告警。

    规则与要求：
    1. 交付已满足 (completed=True) 或任务处于 probing/cooling 状态：重置闲置计数与告警，不误报。
    2. Worker 处于 blocked 状态：交由专门的解卡/阻塞逻辑处理，重置闲置计数，不误报。
    3. Worker 处于 working 状态：重置闲置计数与单次告警状态（恢复 working 后重置）。
    4. 模式为 flag 或 git 且交付未满足：
       - 若 Worker 持续处于 idle 或 done 状态超过可配置宽限 (idle_alert_grace)：
         向 Coordinator 发送单次核查提醒（不自动认定失败，保持继续监听）；
         在 task_state 中标记 idle_alert = True 与 idle_seconds；
       - 若持续闲置未达到宽限，累计 idle_seconds，不触发告警。
    5. 支持 timeout=0 仍正常工作。
    6. 返回更新后的 (idle_start_time, idle_alert_sent)。
    """
    now = time.time() if current_time is None else current_time
    grace = getattr(args, "idle_alert_grace", 300)

    # 1. 若任务已完成、或处于探活/冷却状态，重置闲置状态，不报异常闲置
    is_probing_or_cooling = task_state.get("status") in ("probing", "cooling")
    if completed or is_probing_or_cooling:
        target_coord = task_state.get("coordinator") or getattr(args, "coordinator", None)
        task_state["idle_alert"] = False
        task_state["idle_seconds"] = 0
        last_idle_msg = task_state.pop("idle_alert_message", None)
        if last_idle_msg:
            norm_last = " ".join(last_idle_msg.strip().split())
            clear_notification_history(target=target_coord, norm_msg=norm_last)
        task_state.pop("last_idle_notify_time", None)
        task_state.pop("idle_alert_time", None)
        task_state.pop("idle_alert_sent", None)
        task_state.pop("notification_status", None)
        task_state.pop("notification_delivered", None)
        task_state.pop("delivery_state", None)
        return None, False

    # 2. 若 Worker 状态非 idle/done（如 unknown、working、blocked 或其它状态），
    # 必须终止本次连续闲置周期，重置计时与告警标记，避免 unknown 等间歇状态后误算为持续 idle
    if worker_status not in ("idle", "done"):
        if worker_status == "working":
            if task_state.get("idle_alert") or idle_alert_sent or idle_start_time is not None:
                logger.info(f"Worker [{args.worker}] 状态已恢复为 working，重置闲置告警与计时。")
        elif idle_start_time is not None or task_state.get("idle_alert") or idle_alert_sent:
            logger.info(
                f"Worker [{args.worker}] 状态变为非闲置 ({worker_status})，终止本次连续闲置周期。"
            )
        target_coord = task_state.get("coordinator") or getattr(args, "coordinator", None)
        task_state["idle_alert"] = False
        task_state["idle_seconds"] = 0
        last_idle_msg = task_state.pop("idle_alert_message", None)
        if last_idle_msg:
            norm_last = " ".join(last_idle_msg.strip().split())
            clear_notification_history(target=target_coord, norm_msg=norm_last)
        task_state.pop("last_idle_notify_time", None)
        task_state.pop("idle_alert_time", None)
        task_state.pop("idle_alert_sent", None)
        task_state.pop("notification_status", None)
        task_state.pop("notification_delivered", None)
        task_state.pop("delivery_state", None)
        return None, False

    # 3. 仅在 flag 或 git 模式下且交付未满足时，针对持续 idle/done 执行闲置告警
    if mode in ("flag", "git") and grace > 0:
        if idle_start_time is None:
            idle_start_time = now
            task_state["idle_seconds"] = 0
            task_state.pop("last_idle_notify_time", None)
            task_state.pop("idle_alert_time", None)
            task_state.pop("idle_alert_sent", None)
            task_state.pop("notification_status", None)
            task_state.pop("notification_delivered", None)
            task_state.pop("delivery_state", None)
            return idle_start_time, False

        idle_seconds = max(0.0, now - idle_start_time)
        task_state["idle_seconds"] = int(idle_seconds)

        if idle_seconds >= grace:
            task_state["idle_alert"] = True

            # 若本次周期已经成功送达通知，或此前通知处于 unknown 状态（接受性不明，严格禁止重发全文），
            # 则保持单次提醒，本次周期不再重复发送全文
            if idle_alert_sent or (task_state.get("notification_status") == "unknown" and task_state.get("idle_alert_time")):
                return idle_start_time, True

            # 若尚未成功送达（首次触发，或此前发送失败），检查节流间隔（至少 60 秒重试一次）
            last_notify_time = float(task_state.get("last_idle_notify_time", 0.0))
            retry_interval = max(60.0, float(getattr(args, "idle_retry_interval", 60.0)))
            can_notify = (last_notify_time <= 0.0) or ((now - last_notify_time) >= retry_interval)

            if can_notify:
                idle_elapsed_str = format_duration(idle_seconds)
                idle_grace_str = format_duration(grace)
                default_tpl = (
                    "Herdr 监控闲置提醒：Worker [{worker}] 处于 {worker_status} 状态已持续 {idle_elapsed}"
                    "（超过宽限 {idle_grace}），且交付条件（模式: {mode}）未满足。"
                    "可能正在执行后台任务、发生意外中断或等待交互，请核查该 Agent 状态（看门狗将继续保持监听）。"
                )
                tpl = getattr(args, "idle_alert_message", None) or default_tpl
                group = str(task_state.get("group", "default"))
                elapsed_str = format_duration(task_state.get("elapsed_seconds", 0))
                idle_msg = (
                    tpl.replace("{worker}", str(args.worker))
                    .replace("{coordinator}", str(args.coordinator))
                    .replace("{group}", group)
                    .replace("{worker_status}", str(worker_status))
                    .replace("{idle_elapsed}", idle_elapsed_str)
                    .replace("{idle_grace}", idle_grace_str)
                    .replace("{mode}", str(mode))
                    .replace("{elapsed}", elapsed_str)
                )

                logger.warning(
                    f"Worker [{args.worker}] 持续 {worker_status} 达 {idle_elapsed_str}（超限 {idle_grace_str}）且未交付，向 Coordinator 发送闲置提醒..."
                )
                notified = notify_coordinator(herdr_cmd, args.coordinator, idle_msg, logger)
                task_state["last_idle_notify_time"] = now
                task_state["idle_alert_time"] = now
                task_state["idle_alert_message"] = idle_msg

                receipt = get_last_notification_receipt()
                update_task_notification_state(task_state, notified, receipt)

                if task_state.get("notification_status") == "unknown":
                    idle_alert_sent = True
                    task_state["idle_alert_sent"] = True
                    logger.warning(
                        f"【通知状态未知】Worker 闲置提醒接受性不明（超时），禁止重复发送全文。"
                    )
                elif notified:
                    idle_alert_sent = True
                    task_state["idle_alert_sent"] = True
                    logger.info(f"【通知已送达】Worker 闲置提醒已送达 Coordinator [{args.coordinator}]。")
                else:
                    idle_alert_sent = False
                    task_state["idle_alert_sent"] = False
                    logger.error(
                        f"【通知送达失败】Worker 闲置提醒无法送达 Coordinator [{args.coordinator}]，将在至少 {int(retry_interval)} 秒后重试！"
                    )

        return idle_start_time, idle_alert_sent

    return idle_start_time, idle_alert_sent


# ==============================================================================
# 状态持久化与注册表 (State Registry)
# ==============================================================================

def save_task_state(state: dict[str, Any]) -> None:
    """持久化保存任务状态到 JSON 文件"""
    group = state.get("group", "default")
    worker = state.get("worker", "unknown")
    target_path = get_task_file_path(group, worker)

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


def load_task_state(group: str, worker: str) -> Optional[dict[str, Any]]:
    """读取指定分组和 Worker 的状态"""
    target_path = get_task_file_path(group, worker)
    if not target_path.exists():
        return None
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_all_tasks(group_filter: Optional[str] = None, active_only: bool = False) -> list[dict[str, Any]]:
    """列出所有已注册的任务，自动清理/标记僵尸进程"""
    state_dir = get_state_dir()
    tasks: list[dict[str, Any]] = []

    for file_path in state_dir.glob("*.json"):
        if file_path.name.endswith(".tmp"):
            continue
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                task = json.load(f)
        except Exception:
            continue

        status = task.get("status", "unknown")
        pid = task.get("pid", 0)

        if status == "running":
            if not is_pid_alive(pid):
                task["status"] = "stale"
                task["result_message"] = "进程异常终止（已自动标记为陈旧）"
                save_task_state(task)

        task_group = task.get("group", "default")
        if group_filter and task_group != group_filter:
            continue
        if active_only and task.get("status") not in ("running", "blocked", "cooling", "probing"):
            continue

        tasks.append(task)

    tasks.sort(key=lambda t: t.get("updated_at", 0), reverse=True)
    return tasks


# ==============================================================================
# 子命令实现 (CLI 看板与管理命令)
# ==============================================================================

def cmd_ps(args: argparse.Namespace) -> int:
    """展示任务看板 (herdr-watch ps / list)"""
    active_only = not getattr(args, "all", False)
    group_filter = getattr(args, "group", None)
    tasks = list_all_tasks(group_filter=group_filter, active_only=active_only)

    if getattr(args, "json", False):
        safe_print(json.dumps(tasks, indent=2, ensure_ascii=False))
        return 0

    if not tasks:
        scope = f"分组 [{group_filter}] 下" if group_filter else "系统内"
        mode_str = "活跃的" if active_only else "任何"
        safe_print(f"当前{scope}没有发现{mode_str}看门狗任务。")
        if active_only:
            safe_print("提示：可使用 `herdr-watch ps -a` 查看已完成/历史任务。")
        return 0

    header = f"{'WORKER':<16} {'GROUP':<16} {'COORDINATOR':<18} {'MODE':<7} {'STATUS':<11} {'ELAPSED':<9} {'PID':<7} {'PROGRESS / DETAIL'}"
    safe_print("=" * 105)
    safe_print(header)
    safe_print("-" * 105)

    for t in tasks:
        worker = str(t.get("worker", "-"))[:15]
        group = str(t.get("group", "default"))[:15]
        coordinator = str(t.get("coordinator", "-"))[:17]
        mode = str(t.get("mode", "-"))[:6]
        status = str(t.get("status", "-")).upper()
        pid = str(t.get("pid", "-"))[:6]

        start_t = t.get("start_time", 0)
        updated_t = t.get("updated_at", 0)
        elapsed_secs = (time.time() - start_t) if status in ("RUNNING", "COOLING", "PROBING") else (updated_t - start_t)
        elapsed_str = format_duration(max(0, elapsed_secs))[:8]

        detail = ""
        if status == "COOLING":
            until_t = t.get("cooling_until_time", 0)
            rem_secs = max(0, until_t - time.time())
            rem_str = format_duration(rem_secs)
            target_str = str(t.get("cooling_target_time_str") or "")
            reason = str(t.get("cooling_reason") or "限流/配额冷却")
            detail = f"冷却中(剩余 {rem_str} | 目标 {target_str}) - {reason}"
        elif status == "PROBING":
            next_t = t.get("next_probe_time", 0)
            rem_secs = max(0, next_t - time.time())
            rem_str = format_duration(rem_secs)
            p_count = t.get("probe_count", 0)
            p_interval_m = t.get("probe_interval", 1800) // 60
            detail = f"Sub2API探活中(每{p_interval_m}m | 已试探{p_count}次 | 下次剩余: {rem_str})"
        else:
            git_info = t.get("git_info") or {}
            if mode == "git" and git_info:
                ahead = git_info.get("ahead_count", 0)
                dirty = "dirty" if git_info.get("dirty") else "clean"
                short_head = str(git_info.get("latest_head") or "")[:7]
                detail = f"ahead: +{ahead} ({dirty}) {short_head}"
            elif t.get("result_message"):
                detail = str(t.get("result_message"))
            else:
                w_status = t.get("worker_status", "-")
                detail = f"worker: {w_status}"

        if t.get("idle_alert"):
            idle_s = t.get("idle_seconds", 0)
            idle_str = format_duration(idle_s) if idle_s else ""
            idle_tag = f"[异常闲置: 持续 {idle_str} (待核查)]" if idle_str else "[异常闲置: 待核查]"
            detail = f"{idle_tag} {detail}"

        if t.get("notification_status") == "failed":
            detail = f"[通知未送达] {detail}"

        status_display = "[IDLE_WARN]" if (t.get("idle_alert") and status == "RUNNING") else f"[{status}]"
        safe_print(f"{worker:<16} {group:<16} {coordinator:<18} {mode:<7} {status_display:<11} {elapsed_str:<9} {pid:<7} {detail}")

    safe_print("=" * 105)
    safe_print(f"共计 {len(tasks)} 个任务。" + (" (仅展示活跃中任务，加 -a 显示全部)" if active_only else ""))
    return 0


def cmd_top(args: argparse.Namespace) -> int:
    """动态刷新看板 (herdr-watch top)"""
    interval = getattr(args, "interval", 2)
    try:
        while True:
            if sys.platform.startswith("win32"):
                os.system("cls")
            else:
                os.system("clear")

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            safe_print(f"=== Herdr Watchdog 动态大盘 [{now_str}] (按 Ctrl+C 退出) ===")
            cmd_ps(args)
            time.sleep(interval)
    except KeyboardInterrupt:
        safe_print("\n已退出动态看板。")
        return 0


def cmd_logs(args: argparse.Namespace) -> int:
    """查看或跟踪日志 (herdr-watch logs <worker>)"""
    worker = args.worker
    group = args.group

    target_log: Optional[Path] = None

    if group:
        p = get_logs_dir(group) / f"{worker}.log"
        if p.exists():
            target_log = p
    else:
        tasks = list_all_tasks()
        matched = [t for t in tasks if t.get("worker") == worker]
        if matched:
            log_path_str = matched[0].get("log_file")
            if log_path_str and os.path.exists(log_path_str):
                target_log = Path(log_path_str)
            else:
                target_group = matched[0].get("group", "default")
                p = get_logs_dir(target_group) / f"{worker}.log"
                if p.exists():
                    target_log = p
        else:
            candidates = list((get_base_dir() / "logs" / "watches").glob(f"*/{worker}.log"))
            if candidates:
                target_log = candidates[0]

    if not target_log or not target_log.exists():
        safe_print(f"未找到 Worker [{worker}] 的独立看门狗日志文件。")
        if group:
            safe_print(f"检索路径: {get_logs_dir(group) / f'{worker}.log'}")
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


def cmd_stop(args: argparse.Namespace) -> int:
    """安全停止指定的看门狗任务 (herdr-watch stop <worker>)"""
    worker = args.worker
    group = args.group

    tasks = list_all_tasks(group_filter=group)
    matched = [t for t in tasks if t.get("worker") == worker]

    if not matched:
        safe_print(f"未找到 Worker [{worker}] 的相关看门狗记录。")
        return 1

    target_task = matched[0]
    pid = target_task.get("pid", 0)
    task_group = target_task.get("group", "default")

    if target_task.get("status") == "running" and is_pid_alive(pid):
        kill_pid(pid)
        target_task["status"] = "killed"
        target_task["result_message"] = "由用户手动执行 herdr-watch stop 中止"
        save_task_state(target_task)
        safe_print(f"[OK] 已成功终止 Worker [{worker}]（分组: [{task_group}]）的看门狗后台进程 (PID: {pid})。")
    else:
        target_task["status"] = "killed"
        target_task["result_message"] = "任务已处于非运行状态，已标记为 killed"
        save_task_state(target_task)
        safe_print(f"[INFO] Worker [{worker}] 当前已不在运行中，已将其状态记录标记为 killed。")

    return 0


def cmd_takeover(args: argparse.Namespace) -> int:
    """转接看门狗的监工 Coordinator (herdr-watch takeover <worker> -c <new_coord>)"""
    worker = args.worker
    new_coord = args.coordinator
    group = args.group

    tasks = list_all_tasks(group_filter=group)
    matched = [t for t in tasks if t.get("worker") == worker and t.get("status") in ("running", "cooling", "probing")]

    if not matched:
        safe_print(f"未找到 Worker [{worker}] 正在运行的看门狗任务。")
        return 1

    herdr_cmd = resolve_herdr_cmd()
    target_coord, coord_pane_id, coord_err = resolve_coordinator_target(herdr_cmd, new_coord)
    if coord_err and not is_pane_id_format(new_coord) and is_herdr_available(herdr_cmd):
        safe_print(f"[ERROR] 新的 Coordinator 监工目标解析失败: {coord_err}")
        return 2

    final_coord = coord_pane_id if (coord_pane_id and not is_pane_id_format(new_coord)) else new_coord

    target_task = matched[0]
    old_coord = target_task.get("coordinator", "unknown")
    target_task["coordinator"] = final_coord
    if coord_pane_id:
        target_task["coordinator_pane_id"] = coord_pane_id
    save_task_state(target_task)

    safe_print(f"[OK] 成功转接！Worker [{worker}] 的看门狗监工已由 [{old_coord}] 变更为 [{final_coord}]。")
    safe_print("后台看门狗将在任务完成或阻塞时自动唤醒新的监工。")
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    """清理已结束/失效的历史看门狗记录 (herdr-watch clean)"""
    state_dir = get_state_dir()
    cleaned_count = 0

    for p in state_dir.glob("*.json"):
        if p.name.endswith(".tmp"):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            status = data.get("status")
            pid = data.get("pid", 0)

            if status not in ("running", "probing", "cooling") or not is_pid_alive(pid):
                p.unlink(missing_ok=True)
                cleaned_count += 1
        except Exception:
            continue

    safe_print(f"[OK] 清理完成，共清理了 {cleaned_count} 条已结束/陈旧的任务状态记录。")
    return 0


# ==============================================================================
# 核心启动逻辑 (cmd_start)
# ==============================================================================

def resume_after_quota(herdr_cmd, args, task_state, worker_status, logger) -> bool:
    """Resume once, and report running only after Herdr confirms execution."""
    pending = task_state.get("resume_delivery_pending")
    if not pending and worker_status != "working":
        receipt = deliver_and_confirm(
            herdr_cmd, args.worker, RESUME_TASK_PROMPT, logger=logger, max_wait_seconds=45,
        )
        if receipt.confirmed:
            worker_status = "working"
        elif receipt.delivered or receipt.delivery_state == "unknown":
            task_state["resume_delivery_pending"] = True
            task_state["result_message"] = "续跑指令已尝试投递，等待 Worker 确认接单"
            logger.warning("[%s] 续跑指令等待确认，保留监听，不重复发送。", args.worker)
        else:
            task_state["result_message"] = "续跑指令投递失败，将重试"
            logger.warning("[%s] 续跑指令投递失败，将重试。", args.worker)
    if worker_status != "working":
        return False
    task_state["status"] = "running"
    task_state["result_message"] = "Worker 已确认执行"
    task_state.pop("resume_delivery_pending", None)
    task_state.pop("next_probe_time", None)
    logger.info("[%s] 已观测到 Worker 执行，恢复任务监听。", args.worker)
    return True


def cmd_start(args: argparse.Namespace) -> int:
    """启动看门狗任务"""
    herdr_cmd = resolve_herdr_cmd()

    repo_path = normalize_path(args.repo)
    worktree_path = normalize_path(args.worktree)
    flag_file_path = normalize_path(args.flag_file)
    failure_flag_file_path = normalize_path(args.failure_flag_file)
    quota_profile = None
    quota_model = getattr(args, "quota_model", None) or getattr(args, "quota_profile", None)
    quota_config_path = getattr(args, "quota_config", None)
    quota_state_path = getattr(args, "quota_state", None)
    if quota_config_path or quota_state_path:
        if not quota_model:
            safe_print("[ERROR] --quota-config 和 --quota-state 需要 --quota-model。")
            return 2
    if quota_model:
        try:
            import herdr_quota as quota

            quota_config, _ = quota.load_config(quota_config_path)
            quota_profile = quota.find_profile(quota_config, quota_model)
            quota_model = quota.model_reference(quota_profile, exact=True)
            quota_store = quota.QuotaStore(quota_state_path)
        except (ImportError, OSError, ValueError) as exc:
            safe_print(f"[ERROR] 无法绑定额度模型 [{quota_model}]: {exc}")
            return 2

    mode = args.mode
    if mode == "auto":
        if worktree_path or args.base_commit:
            mode = "git"
        elif flag_file_path or failure_flag_file_path:
            mode = "flag"
        else:
            mode = "status"

    group = infer_group(args.group, args.worker, herdr_cmd, worktree_path or repo_path)

    # 校验并解析 Coordinator 目标，防止通用 CLI 名称或已失效 pane 引发歧义
    target_coord, coord_pane_id, coord_err = resolve_coordinator_target(herdr_cmd, args.coordinator)
    if coord_err and not is_pane_id_format(args.coordinator):
        if is_herdr_available(herdr_cmd):
            safe_print(f"[ERROR] Coordinator 监工目标解析失败: {coord_err}")
            safe_print("提示：在多 Agent 协作环境中，必须指定唯一的 pane_id（如 --coordinator $HERDR_PANE_ID 或具体的 pane_id 如 w0:p8）或唯一 Agent 名称。")
            return 2
    if coord_pane_id and coord_pane_id != args.coordinator:
        safe_print(f"[INFO] Coordinator [{args.coordinator}] 已自动解析并绑定到唯一 pane_id: [{coord_pane_id}]")
        args.coordinator = coord_pane_id

    if args.log_file:
        log_file = normalize_path(args.log_file)
    else:
        log_file = str(get_logs_dir(group) / f"{args.worker}.log")

    # 互斥锁检测（单 Worker 排他）
    existing_state = load_task_state(group, args.worker)
    if existing_state and existing_state.get("status") in ("running", "probing", "cooling"):
        old_pid = existing_state.get("pid", 0)
        old_coord = existing_state.get("coordinator", "unknown")
        old_start = existing_state.get("start_time", 0)
        elapsed_str = format_duration(time.time() - old_start)

        if is_pid_alive(old_pid):
            if not args.force:
                safe_print(f"[CONFLICT] Worker [{args.worker}]（分组: [{group}]）已有正在运行的后台看门狗！")
                safe_print(f"   PID: {old_pid} | 监工: [{old_coord}] | 已运行: {elapsed_str} | 状态: {existing_state.get('worker_status', 'unknown')}")
                safe_print("\n操作提示：")
                safe_print(f"   - 查看实时看板:   herdr-watch ps --group {group}")
                safe_print(f"   - 查看该任务日志: herdr-watch logs {args.worker} --group {group}")
                safe_print(f"   - 强制中止旧任务: herdr-watch stop {args.worker} --group {group}")
                safe_print(f"   - 转接给当前监工: herdr-watch takeover {args.worker} -c {args.coordinator} --group {group}")
                safe_print("   - 强制覆盖重启:   在启动命令末尾追加 --force 参数")
                return 2
            else:
                safe_print(f"[WARN] 检测到活跃看门狗进程 (PID {old_pid})，因指定了 --force，正在强制终止并重启...")
                kill_pid(old_pid)
        else:
            safe_print(f"[INFO] 检测到残留陈旧记录 (PID {old_pid} 已退出)，自动清理并接管。")

    # 后台守护启动 (Daemon)
    if args.daemon:
        filtered_args = []
        raw_args = sys.argv[1:]

        # 过滤 --daemon / -d / --background 以及 start
        for a in raw_args:
            if a in ("--daemon", "-d", "--background", "start"):
                continue
            filtered_args.append(a)

        # 重构干净的后台参数列表
        daemon_cmd_args = ["start", *filtered_args]

        if "--group" not in daemon_cmd_args and "-g" not in daemon_cmd_args:
            daemon_cmd_args.extend(["--group", group])
        if "--log-file" not in daemon_cmd_args:
            daemon_cmd_args.extend(["--log-file", log_file])

        script_abs = os.path.abspath(__file__)
        py_flags = ["-B"] if sys.dont_write_bytecode else []

        if sys.platform.startswith("win32"):
            python_bin = sys.executable
            cmd = [python_bin, *py_flags, script_abs, *daemon_cmd_args]
            CREATE_NO_WINDOW = 0x08000000
            proc = subprocess.Popen(
                cmd,
                creationflags=CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            python_bin = sys.executable
            cmd = [python_bin, *py_flags, script_abs, *daemon_cmd_args]
            proc = subprocess.Popen(
                cmd,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )

        safe_print(f"[OK] Herdr Watchdog 已在后台静默运行 (PID: {proc.pid})")
        safe_print(f"   Worker:       {args.worker} -> Coordinator: {args.coordinator}")
        safe_print(f"   分组 (Group):  {group}")
        safe_print(f"   模式 (Mode):   {mode}")
        safe_print(f"   隔离日志:     {log_file}")
        safe_print(f"   看板命令:     herdr-watch ps --group {group}")
        safe_print(f"   日志跟踪:     herdr-watch logs {args.worker} -f")
        safe_print("   主控当前可以安全休眠，0 Token 消耗。")
        return 0

    # 前台/守护进程实际运行主逻辑
    logger = setup_logger(log_file)
    logger.info("=" * 80)
    logger.info(
        f"Herdr Watchdog 启动 | Worker: [{args.worker}] | Coordinator: [{args.coordinator}] | Group: [{group}] | 模式: [{mode}]"
    )
    if worktree_path:
        logger.info(f"Worktree: {worktree_path}")
    logger.info("=" * 80)

    start_time = time.time()
    current_pid = os.getpid()

    task_state: dict[str, Any] = {
        "task_id": f"{group}__{args.worker}",
        "worker": args.worker,
        "coordinator": args.coordinator,
        "coordinator_pane_id": coord_pane_id or (args.coordinator if is_pane_id_format(args.coordinator) else ""),
        "notification_status": "pending",
        "notification_delivered": False,
        "group": group,
        "mode": mode,
        "worktree": worktree_path,
        "repo": repo_path,
        "base_commit": args.base_commit,
        "branch": args.branch,
        "flag_file": flag_file_path,
        "failure_flag_file": failure_flag_file_path,
        "pid": current_pid,
        "status": "running",
        "worker_status": "unknown",
        "start_time": start_time,
        "start_time_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "timeout": args.timeout,
        "interval": args.interval,
        "idle_alert_grace": getattr(args, "idle_alert_grace", 300),
        "idle_alert": False,
        "idle_seconds": 0,
        "elapsed_seconds": 0,
        "paused_seconds": 0,
        "total_elapsed_seconds": 0,
        "log_file": log_file,
        "git_info": {},
        "result_message": "",
    }
    if quota_profile:
        task_state["quota_model"] = quota_model
    save_task_state(task_state)

    base_commit = args.base_commit
    if mode == "git" and worktree_path and not base_commit:
        res = run_git(worktree_path, "rev-parse", "HEAD")
        if res.returncode == 0:
            base_commit = res.stdout.strip()
            task_state["base_commit"] = base_commit
            save_task_state(task_state)
            logger.info(f"自动获取当前 HEAD 作为 base_commit: {base_commit}")

    if mode == "git" and worktree_path and base_commit:
        verify_res = run_git(
            worktree_path,
            "rev-parse",
            "--verify",
            f"{base_commit}^{{commit}}",
        )
        if verify_res.returncode != 0:
            invalid_base_msg = (
                f"Herdr 监控配置错误：Worker [{args.worker}] 的 base_commit "
                f"[{base_commit}] 在指定 worktree 中无效，请使用 git rev-parse 获取真实提交 SHA 后重启监听。"
            )
            logger.error(invalid_base_msg)
            task_state["status"] = "error"
            task_state["result_message"] = invalid_base_msg
            notified = notify_coordinator(herdr_cmd, args.coordinator, invalid_base_msg, logger)
            update_task_notification_state(task_state, notified)
            save_task_state(task_state)
            if not notified:
                logger.error(f"【通知送达失败】无法向 Coordinator [{args.coordinator}] 送达 base_commit 错误通知！")
            elif task_state.get("notification_status") == "unknown":
                logger.warning(f"【通知状态未知】向 Coordinator [{args.coordinator}] 送达 base_commit 错误通知超时（unknown）。")
            else:
                logger.info(f"【通知已送达】已向 Coordinator [{args.coordinator}] 送达 base_commit 错误通知。")
            return 2

        base_commit = verify_res.stdout.strip()
        task_state["base_commit"] = base_commit
        save_task_state(task_state)
        logger.info(f"已校验并规范化 base_commit: {base_commit}")

    has_seen_working = False
    unblock_attempts = 0
    paused_seconds = float(task_state.get("paused_seconds", 0.0))
    last_loop_time = time.time()
    idle_start_time: Optional[float] = None
    idle_alert_sent = False
    last_limit_signature = ()

    while True:
        # 支持外部 takeover 动态更新监工
        live_state = load_task_state(group, args.worker)
        if live_state:
            latest_coord = live_state.get("coordinator")
            if latest_coord and latest_coord != args.coordinator:
                logger.info(f"监工被外部接管: [{args.coordinator}] -> [{latest_coord}]")
                args.coordinator = latest_coord

        loop_now = time.time()
        loop_delta = max(0.0, loop_now - last_loop_time)
        last_loop_time = loop_now

        # 处于探活或冷却等待时不计入有效工作超时（累计暂停时长），支持不限时间尝试/无限挂机
        is_probing_or_cooling = task_state.get("status") in ("probing", "cooling")
        if is_probing_or_cooling:
            paused_seconds += loop_delta
            task_state["paused_seconds"] = int(paused_seconds)
            idle_start_time = None
            idle_alert_sent = False
            task_state["idle_alert"] = False
            task_state["idle_seconds"] = 0

        elapsed = max(0.0, (loop_now - start_time) - paused_seconds)
        task_state["elapsed_seconds"] = int(elapsed)
        task_state["total_elapsed_seconds"] = int(loop_now - start_time)

        # 处于探活或冷却等待时冻结运行超时，适合周末/夜间长时间挂机；args.timeout=0 表示无限超时
        if not is_probing_or_cooling and args.timeout > 0 and elapsed > args.timeout:
            timeout_msg = (
                f"Herdr 监控报警：Worker [{args.worker}] 实际工时已超时"
                f"（有效工时 {format_duration(elapsed)}，探活等待 {format_duration(paused_seconds)}），"
                f"请检查该 Agent 状态。"
            )
            logger.error(timeout_msg)
            task_state["status"] = "timeout"
            task_state["result_message"] = timeout_msg
            notified = notify_coordinator(herdr_cmd, args.coordinator, timeout_msg, logger)
            update_task_notification_state(task_state, notified)
            save_task_state(task_state)
            if not notified:
                logger.error(f"【通知送达失败】无法向 Coordinator [{args.coordinator}] 送达超时报警通知！")
            elif task_state.get("notification_status") == "unknown":
                logger.warning(f"【通知状态未知】向 Coordinator [{args.coordinator}] 送达超时报警通知超时（unknown）。")
            else:
                logger.info(f"【通知已送达】已向 Coordinator [{args.coordinator}] 送达超时报警通知。")
            return 1

        worker_info = get_agent_info(herdr_cmd, args.worker)
        worker_status = worker_info.get("status", "unknown")
        task_state["worker_status"] = worker_status
        if worker_status == "working" and not has_seen_working:
            has_seen_working = True
            logger.info(f"已观测到 Worker [{args.worker}] 进入 working 状态...")

        # 统一探针：如果当前处于 PROBING 状态（心跳探针），执行定时探活与自动接续
        if task_state.get("status") == "probing":
            now = time.time()
            next_probe = task_state.get("next_probe_time", 0)
            probe_interval = task_state.get("probe_interval", getattr(args, "probe_interval", 1800))

            if now < next_probe:
                rem_secs = max(0, int(next_probe - now))
                rem_str = format_duration(rem_secs)
                cur_count = task_state.get("probe_count", 0)
                logger.info(f"[PROBE] 额度探活休眠中 (已探测 {cur_count} 次，下次探测倒计时: {rem_str})...")
                task_state["updated_at"] = int(time.time())
                save_task_state(task_state)
                time.sleep(min(args.interval, 15))
                continue
            if task_state.get("resume_delivery_pending"):
                resume_after_quota(herdr_cmd, args, task_state, worker_status, logger)
                save_task_state(task_state)
                time.sleep(min(args.interval, 15))
                continue

            if quota_profile:
                try:
                    current_quota = quota.quota_state(
                        quota_profile, quota_config, quota_store.observations(), now,
                    )
                    if current_quota["state"] in ("cooling", "exhausted"):
                        task_state["next_probe_time"] = current_quota["ready_at"] or now + probe_interval
                        save_task_state(task_state)
                        continue
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("[PROBE] 无法读取额度状态，稍后重试: %s", exc)
                    task_state["next_probe_time"] = now + probe_interval
                    save_task_state(task_state)
                    continue

            task_state["probe_count"] = task_state.get("probe_count", 0) + 1
            cli_type = task_state.get("cli_type") or infer_worker_cli_type(args.worker, group, worker_info=worker_info)
            logger.info("[PROBE] 开始第 %s 次额度探测 (%s)", task_state["probe_count"], quota_model or cli_type)
            try:
                if quota_profile:
                    is_alive = quota.probe_profile(quota_store, quota_profile, logger)
                else:
                    is_alive = probe_worker_quota_recovery(cli_type, args.worker, group, logger)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("[PROBE] 无法记录额度探活，稍后重试: %s", exc)
                is_alive = False
            if is_alive:
                resume_after_quota(herdr_cmd, args, task_state, worker_status, logger)
            if task_state["status"] == "probing":
                delay = min(args.interval, 15) if task_state.get("resume_delivery_pending") else probe_interval
                task_state["next_probe_time"] = time.time() + delay
            save_task_state(task_state)
            if task_state["status"] == "running":
                time.sleep(3)
            continue

        # 方案 2：如果当前处于 COOLING 状态，执行倒计时等待与自愈唤醒
        if task_state.get("status") == "cooling":
            now = time.time()
            until_t = task_state.get("cooling_until_time", 0)
            if now < until_t:
                rem_secs = max(0, int(until_t - now))
                rem_str = format_duration(rem_secs)
                target_str = task_state.get("cooling_target_time_str", "")
                reason = task_state.get("cooling_reason", "")
                logger.info(f"[COOLING] 任务处于冷却中 (剩余: {rem_str}, 预计唤醒: {target_str}) | 原因: {reason}")
                save_task_state(task_state)
                time.sleep(args.interval)
                continue
            enable_agy_switch = resolve_enable_agy_switch(args)
            is_agy_worker = ("agy" in args.worker.lower()) or bool(get_all_agy_accounts())
            if enable_agy_switch and is_agy_worker and not quota_profile:
                load_agy_pool_ledger()
                cur_acc = get_current_agy_account()
                next_acc, _ = get_next_available_agy_account(current_account="")
                target_acc = next_acc if next_acc else cur_acc
                resumed = coordinate_agy_cluster_account_switch(
                    herdr_cmd=herdr_cmd,
                    triggering_worker=args.worker,
                    next_acc=target_acc,
                    coordinator=args.coordinator,
                    logger=logger,
                )
                if resumed:
                    task_state["status"] = "running"
                    task_state["result_message"] = ""
            else:
                resume_after_quota(herdr_cmd, args, task_state, worker_status, logger)
            save_task_state(task_state)
            time.sleep(min(args.interval, 15))
            continue

        # 方案 2 & 方案 3 & 探针：最高优先级检测是否遭遇限流 429 或配额耗尽（每轮心跳无条件全量检测）
        pane_output = read_agent_output(herdr_cmd, args.worker, lines=50)
        limit_info = detect_rate_limit_or_quota(pane_output)
        if quota_profile:
            signature = tuple(line.strip() for line in pane_output.splitlines()
                              if detect_rate_limit_or_quota(line)) if limit_info else ()
            if signature and signature == last_limit_signature:
                limit_info = None
            else:
                last_limit_signature = signature

        # 双重防御：若控制台因翻页重绘未直接抓取到文字，且 Worker 为 Agy 候选，检查本地 Agy CLI 日志最近 90s 内是否有 429/quota_exhausted
        if not limit_info and not quota_profile:
            is_agy_cand = ("agy" in args.worker.lower()) or bool(get_all_agy_accounts())
            if is_agy_cand:
                agy_log_err = check_recent_agy_cli_log_quota(window_seconds=90, min_mtime=start_time)
                if agy_log_err:
                    dur_secs = parse_time_duration(agy_log_err.get("dur_str", ""))
                    if dur_secs <= 0:
                        dur_secs = 2 * 3600
                    now_t = time.time()
                    tgt_t = now_t + dur_secs
                    limit_info = {
                        "limit_type": "quota_exhausted",
                        "duration_seconds": dur_secs,
                        "target_time": tgt_t,
                        "target_time_str": datetime.fromtimestamp(tgt_t).strftime("%Y-%m-%d %H:%M:%S"),
                        "reason": f"个人配额超限(Agy日志: {agy_log_err.get('dur_str', '')})",
                    }

        if limit_info:
            limit_type = limit_info["limit_type"]
            dur_secs = limit_info["duration_seconds"]
            reason = limit_info["reason"]

            # 识别 Worker 的 CLI 类型与切号开关
            cli_type = infer_worker_cli_type(args.worker, group, pane_output, worker_info)
            if quota_profile:
                cli_type = quota_profile["cli"]
                if not limit_info.get("explicit_retry") and not getattr(args, "no_probe", False):
                    dur_secs = getattr(args, "probe_interval", 1800)
                    limit_info["target_time"] = time.time() + dur_secs
                try:
                    quota.record_limit(quota_store, quota_profile, limit_info["target_time"])
                except (OSError, sqlite3.Error) as exc:
                    logger.warning("[PROBE] 无法记录 Worker 冷却，继续监听: %s", exc)
            enable_agy_switch = not quota_profile and resolve_enable_agy_switch(args)

            # 方案 3：仅当显式开启 Agy 切号开关且 Worker 为 Agy 且配额耗尽时，才执行集群换号
            if enable_agy_switch and cli_type == "agy" and limit_type == "quota_exhausted":
                cur_acc = get_current_agy_account()
                mark_agy_account_exhausted(cur_acc, dur_secs, reason)
                next_acc, earliest_reset = get_next_available_agy_account(cur_acc)

                if next_acc is not None:
                    logger.warning(
                        f"[ACCOUNT-POOL] Worker [{args.worker}] 账号 [{cur_acc}] 额度耗尽，协同全局退出所有 Agy 并切换至备用账号 [{next_acc}]..."
                    )
                    # 调用全局协同切号协议：记录所有 Agy 的 UUID、全量退出、换号、全量精准恢复、纯净唤醒
                    success = coordinate_agy_cluster_account_switch(
                        herdr_cmd=herdr_cmd,
                        triggering_worker=args.worker,
                        next_acc=next_acc,
                        coordinator=getattr(args, "coordinator", None),
                        logger=logger,
                    )
                    if success:
                        time.sleep(2)
                        worker_info = get_agent_info(herdr_cmd, args.worker)
                        worker_status = worker_info.get("status", "unknown")
                        task_state["worker_status"] = worker_status
                        unblock_attempts = 0
                        continue
                else:
                    logger.warning("[ACCOUNT-POOL] Agy 账号池已全部耗尽，转入通用心跳探活模式等待恢复...")

            # 统一心跳探针模式（涵盖 Agy, Codex, Cby, Gemini, Pi 等各类客户端）
            # 默认开启（除非显式指定 --no-probe），定时探测命令执行能力，通道恢复后自动注入唤醒
            if not getattr(args, "no_probe", False):
                probe_interval = getattr(args, "probe_interval", 1800)
                logger.warning(
                    f"[PROBE] 检测到 Worker [{args.worker}] ({cli_type.upper()}) 遭遇限流/配额超限 ({reason})，进入心跳探活模式（每 {probe_interval // 60} 分钟探活一次）..."
                )
                task_state["status"] = "probing"
                task_state["cli_type"] = cli_type
                task_state["probe_interval"] = probe_interval
                task_state["probe_count"] = 0
                task_state["next_probe_time"] = time.time() + probe_interval
                if quota_profile:
                    task_state["next_probe_time"] = limit_info["target_time"]
                task_state["probe_reason"] = reason
                save_task_state(task_state)
                continue

            # 方案 2：降级冷却挂起模式（仅当显式指定 --no-probe 时生效）
            cooling_target = time.time() + dur_secs
            target_str = limit_info["target_time_str"]
            logger.warning(
                f"[COOLING] 检测到限流/配额超限 ({reason})，进入方案 2 冷却挂起，预计恢复: {target_str}"
            )
            task_state["status"] = "cooling"
            task_state["cooling_until_time"] = cooling_target
            task_state["cooling_target_time_str"] = target_str
            task_state["cooling_reason"] = reason
            save_task_state(task_state)
            continue

        # 智能自动解卡引擎（针对各类 CLI 的工作区信任、权限与交互确认弹窗）
        if getattr(args, "auto_unblock", True):
            if not pane_output:
                pane_output = read_agent_output(herdr_cmd, args.worker, lines=40)
            detection = detect_unblock_action(pane_output)
            if detection:
                rule_name, keys_to_send, desc = detection
                max_unblocks = getattr(args, "max_unblocks", 5)
                if unblock_attempts < max_unblocks:
                    unblock_attempts += 1
                    logger.warning(
                        f"[AUTO-UNBLOCK] 检测到交互阻断（第 {unblock_attempts}/{max_unblocks} 次）：{desc}"
                    )
                    logger.info(f"   [AUTO-UNBLOCK] 正在向 Worker [{args.worker}] 自动发送按键响应: {keys_to_send}...")
                    success = send_agent_keys(herdr_cmd, args.worker, keys_to_send)
                    if success:
                        logger.info("   [AUTO-UNBLOCK] 按键发送完成，等待 1.5s 终端状态刷新...")
                        time.sleep(1.5)
                        # 重新刷新状态
                        worker_info = get_agent_info(herdr_cmd, args.worker)
                        worker_status = worker_info.get("status", "unknown")
                        task_state["worker_status"] = worker_status
                        if worker_status != "blocked":
                            logger.info(
                                f"[AUTO-UNBLOCK] Worker [{args.worker}] 成功解除阻断！当前状态已变为: [{worker_status}]"
                            )
                    else:
                        logger.error("   [AUTO-UNBLOCK] 发送按键指令失败！")
                else:
                    logger.error(
                        f"[AUTO-UNBLOCK] 已达到最大自动解卡尝试次数 ({max_unblocks})，停止自动按键以防死循环。"
                    )

        if worker_status == "blocked":
            max_unblocks = getattr(args, "max_unblocks", 5)
            # 若已开启 auto_unblock 且尚未耗尽尝试次数，但本次轮询未匹配到规则，进行警告等待而不立即退出
            if getattr(args, "auto_unblock", True) and unblock_attempts < max_unblocks:
                logger.warning(
                    f"Worker [{args.worker}] 处于 blocked 状态（尝试 {unblock_attempts}/{max_unblocks}），但当前屏幕内容未匹配到已知解卡规则，等待下一次轮询..."
                )
            else:
                blocked_msg = (
                    args.blocked_message
                    or f"Herdr 监控通知：Worker [{args.worker}] 进入 blocked 状态（无法自动解卡，可能在等待未知人工交互或异常），请进入终端检查。"
                )
                logger.warning("检测到 Worker 处于不可自动解除的 blocked 状态，立即通知 Coordinator...")
                task_state["status"] = "blocked"
                task_state["result_message"] = blocked_msg
                notified = notify_coordinator(herdr_cmd, args.coordinator, blocked_msg, logger)
                update_task_notification_state(task_state, notified)
                save_task_state(task_state)
                if not notified:
                    logger.error(f"【通知送达失败】Worker 阻塞报警无法送达 Coordinator [{args.coordinator}]！")
                elif task_state.get("notification_status") == "unknown":
                    logger.warning(f"【通知状态未知】向 Coordinator [{args.coordinator}] 发送阻塞报警超时（unknown）。")
                else:
                    logger.info(f"【通知已送达】已向 Coordinator [{args.coordinator}] 发送阻塞报警。")
                return 0

        completed = False
        latest_head = ""
        commit_msg = ""
        ahead_count = 0
        dirty_flag = False

        if mode == "git":
            if not worktree_path or not os.path.exists(worktree_path):
                logger.warning(f"Worktree 路径不存在: {worktree_path}")
            else:
                head_res = run_git(worktree_path, "rev-parse", "HEAD")
                status_res = run_git(worktree_path, "status", "--porcelain")
                latest_head = head_res.stdout.strip()
                dirty = status_res.stdout.strip()
                dirty_flag = bool(dirty)

                if base_commit:
                    # HEAD must be resolved in the worker worktree.  Using --repo here
                    # reads the coordinator branch when repo and worktree differ, which
                    # makes a real worker commit look like ahead_count == 0.
                    ahead_res = run_git(
                        worktree_path,
                        "rev-list",
                        "--count",
                        f"{base_commit}..{latest_head}",
                    )
                    if ahead_res.returncode == 0:
                        try:
                            ahead_count = int(ahead_res.stdout.strip())
                        except ValueError:
                            ahead_count = 0
                    else:
                        git_error_msg = (
                            f"Herdr Git 判定失败：Worker [{args.worker}] 无法计算 "
                            f"{base_commit}..{latest_head}，请检查提交 SHA 与 worktree。"
                        )
                        logger.error(git_error_msg)
                        task_state["status"] = "error"
                        task_state["result_message"] = git_error_msg
                        notified = notify_coordinator(herdr_cmd, args.coordinator, git_error_msg, logger)
                        update_task_notification_state(task_state, notified)
                        save_task_state(task_state)
                        if not notified:
                            logger.error(f"【通知送达失败】无法向 Coordinator [{args.coordinator}] 送达 Git 判定错误通知！")
                        elif task_state.get("notification_status") == "unknown":
                            logger.warning(f"【通知状态未知】向 Coordinator [{args.coordinator}] 送达 Git 判定错误通知超时（unknown）。")
                        else:
                            logger.info(f"【通知已送达】已向 Coordinator [{args.coordinator}] 送达 Git 判定错误通知。")
                        return 2

                msg_res = run_git(worktree_path, "log", "-1", "--pretty=%s")
                commit_msg = msg_res.stdout.strip()

                task_state["git_info"] = {
                    "latest_head": latest_head,
                    "ahead_count": ahead_count,
                    "dirty": dirty_flag,
                    "commit_msg": commit_msg,
                }

                if base_commit and latest_head != base_commit and ahead_count > 0 and not dirty_flag:
                    completed = True
                    logger.info(
                        f"Git 交付条件满足！最新 Commit: {latest_head[:8]} (领先 {ahead_count} 个提交, worktree clean)"
                    )

        elif mode == "flag":
            if flag_file_path and os.path.exists(flag_file_path):
                file_mtime = os.path.getmtime(flag_file_path)
                if file_mtime >= start_time:
                    completed = True
                    logger.info(f"标志文件生成条件满足: {flag_file_path}")

            if not completed and failure_flag_file_path and os.path.exists(failure_flag_file_path):
                failure_mtime = os.path.getmtime(failure_flag_file_path)
                if failure_mtime >= start_time:
                    failure_msg = (
                        args.blocked_message
                        or f"Herdr 监控通知：Worker [{args.worker}] 已生成失败标志，请读取任务报告并处理阻塞。"
                    )
                    logger.warning(f"失败标志文件生成条件满足: {failure_flag_file_path}")
                    logger.info(f"通知内容: {failure_msg}")
                    task_state["status"] = "blocked"
                    task_state["result_message"] = failure_msg
                    notified = notify_coordinator(herdr_cmd, args.coordinator, failure_msg, logger)
                    update_task_notification_state(task_state, notified)
                    save_task_state(task_state)
                    if not notified:
                        logger.error(
                            f"【通知送达失败】检测到 Worker 失败标志，但向 Coordinator [{args.coordinator}] 发送通知失败！对话未能被唤醒。"
                        )
                    elif task_state.get("notification_status") == "unknown":
                        logger.warning(
                            f"【通知状态未知】向 Coordinator [{args.coordinator}] 发送失败标志通知超时（unknown），禁止重发。"
                        )
                    else:
                        logger.info(f"【通知已送达】已成功唤醒 Coordinator [{args.coordinator}]。")
                    logger.info("Watchdog 任务结束，Worker 以失败/阻塞结果退出。")
                    return 3

        elif mode == "status":
            if worker_status == "working":
                if not has_seen_working:
                    has_seen_working = True
                    logger.info(f"已观测到 Worker [{args.worker}] 进入 working 状态...")

            # 严格拦截：若本轮检测到限流或屏幕包含中断报错，绝对禁止判定完成
            pane_tail = pane_output.lower()[-500:] if pane_output else ""
            has_fatal_error = (
                bool(limit_info)
                or ("the stream was interrupted" in pane_tail)
                or ("individual quota" in pane_tail)
                or ("resource_exhausted" in pane_tail)
            )
            if has_fatal_error:
                completed = False
                logger.warning(f"Worker [{args.worker}] 状态虽为 {worker_status}，但检测到流中断/配额报错，拦截完成判定！")
            elif has_seen_working and worker_status in ("idle", "done"):
                completed = True
                logger.info(f"Worker [{args.worker}] 经历 working 后变回 {worker_status}，判定为任务完成")
            elif not has_seen_working and worker_status == "done":
                completed = True
                logger.info(f"Worker [{args.worker}] 状态进入 done，判定为任务完成")
            elif not has_seen_working and worker_status == "idle" and elapsed >= 15:
                completed = True
                logger.info(f"Worker [{args.worker}] 经过启动宽限期（{int(elapsed)}s）保持 idle，判定为任务完成")

        idle_start_time, idle_alert_sent = check_and_handle_idle_alert(
            herdr_cmd=herdr_cmd,
            args=args,
            task_state=task_state,
            mode=mode,
            worker_status=worker_status,
            completed=completed,
            idle_start_time=idle_start_time,
            idle_alert_sent=idle_alert_sent,
            logger=logger,
        )

        save_task_state(task_state)

        if completed:
            duration_str = format_duration(elapsed)
            short_head = latest_head[:8] if latest_head else ""
            default_tpl = (
                "Herdr 监控通知：Worker [{worker}] 任务已完成（耗时 {elapsed}）。"
                + (f" 提交: {short_head} - '{commit_msg}'。" if short_head else "")
                + " 请核验交付并进行下一阶段任务安排。"
            )
            tpl = args.message or default_tpl
            final_msg = (
                tpl.replace("{worker}", args.worker)
                .replace("{coordinator}", args.coordinator)
                .replace("{group}", group)
                .replace("{head}", short_head)
                .replace("{elapsed}", duration_str)
                .replace("{commit_msg}", commit_msg)
            )

            logger.info(f"通知内容: {final_msg}")
            task_state["status"] = "completed"
            task_state["result_message"] = final_msg
            notified = notify_coordinator(herdr_cmd, args.coordinator, final_msg, logger)
            update_task_notification_state(task_state, notified)
            save_task_state(task_state)
            if not notified:
                logger.error(
                    f"【通知送达失败】Worker 任务已完成，但向 Coordinator [{args.coordinator}] 发送完成通知失败！对话未能被唤醒。"
                )
            elif task_state.get("notification_status") == "unknown":
                logger.warning(
                    f"【通知状态未知】向 Coordinator [{args.coordinator}] 发送完成通知超时（unknown），禁止重发。"
                )
            else:
                logger.info(f"【通知已送达】已成功唤醒 Coordinator [{args.coordinator}]。")
            logger.info("Watchdog 任务结束，正常退出。")
            return 0

        time.sleep(args.interval)


# ==============================================================================
# 命令行参数入口解析
# ==============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="herdr-watch",
        description="Herdr Watchdog: Agent 异步任务静默监听与通知编排工具（零 Token 轮询 + 可视化看板）",
    )

    subparsers = parser.add_subparsers(dest="subcommand", help="子命令")

    # 1. ps / list 看板子命令
    p_ps = subparsers.add_parser("ps", aliases=["list"], help="列出正在运行或全部看门狗任务")
    p_ps.add_argument("-g", "--group", help="按分组过滤 (如 order-service)")
    p_ps.add_argument("-a", "--all", action="store_true", help="显示包含已完成/超时的历史任务")
    p_ps.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    # 2. top 动态大盘子命令
    p_top = subparsers.add_parser("top", help="动态实时刷新看门狗看板")
    p_top.add_argument("-g", "--group", help="按分组过滤")
    p_top.add_argument("-a", "--all", action="store_true", help="显示全部历史任务")
    p_top.add_argument("--interval", type=int, default=2, help="刷新间隔秒数 (默认 2 秒)")

    # 3. logs 日志查看子命令
    p_logs = subparsers.add_parser("logs", help="查看指定 Worker 的独立看门狗日志")
    p_logs.add_argument("worker", help="Worker Agent 名称")
    p_logs.add_argument("-g", "--group", help="所属分组")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="输出末尾行数 (默认 50)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续跟踪日志输出 (类似 tail -f)")

    # 4. stop / kill 中止子命令
    p_stop = subparsers.add_parser("stop", aliases=["kill"], help="终止指定 Worker 的看门狗后台进程")
    p_stop.add_argument("worker", help="Worker Agent 名称")
    p_stop.add_argument("-g", "--group", help="所属分组")

    # 5. takeover 接管子命令
    p_takeover = subparsers.add_parser("takeover", help="无缝切换看门狗的监工 Coordinator")
    p_takeover.add_argument("worker", help="Worker Agent 名称")
    p_takeover.add_argument("-c", "--coordinator", required=True, help="新的监工 Agent ID 或名称")
    p_takeover.add_argument("-g", "--group", help="所属分组")

    # 6. clean 清理子命令
    subparsers.add_parser("clean", help="清理已结束或陈旧的历史任务记录")

    # 7. start / 启动子命令 (显式或默认)
    def add_start_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("-c", "--coordinator", required=True, help="监工 Agent 的 ID 或名称 (如 coordinator)")
        p.add_argument("-w", "--worker", required=True, help="被监听的 Worker Agent ID 或名称 (如 agy1)")
        p.add_argument("-g", "--group", help="所属分组/Session/项目 (默认自动推断，用于日志隔离与任务归类)")
        p.add_argument(
            "--mode",
            choices=["auto", "git", "status", "flag"],
            default="auto",
            help="完成判定模式：git（基于Commit与工作区）、status（基于Agent状态）、flag（基于标志文件）、auto（自动推断）",
        )
        p.add_argument("--repo", help="Git 仓库主路径")
        p.add_argument("--worktree", help="Worker 所在的 Worktree 路径")
        p.add_argument("--base-commit", help="基线 Commit Hash，当产生新提交且 Clean 时判定为交付")
        p.add_argument("--branch", help="期望检查的分支")
        p.add_argument("--flag-file", help="标志文件路径，文件更新时判定为完成")
        p.add_argument("--failure-flag-file", help="失败标志文件路径，文件更新时立即按失败/阻塞结果通知")
        p.add_argument("--interval", type=int, default=30, help="轮询间隔秒数 (默认 30 秒)")
        p.add_argument("--timeout", type=int, default=7200, help="最大超时秒数 (默认 7200 秒 = 2小时)")
        p.add_argument("-d", "--daemon", "--background", action="store_true", help="以后台守护进程模式静默运行")
        p.add_argument("--force", action="store_true", help="强制覆盖已有的同名 Worker 看门狗")
        p.add_argument("--log-file", help="自定义日志输出文件（若未指定，默认按分组隔离自动存放）")
        p.add_argument("-m", "--message", help="任务正常完成时的通知模板（支持 {worker}, {head}, {elapsed}, {group}, {commit_msg} 插值）")
        p.add_argument("--blocked-message", help="Worker 阻塞/异常时的通知模板")
        p.add_argument(
            "--no-auto-unblock",
            action="store_false",
            dest="auto_unblock",
            default=True,
            help="禁用自动解卡功能（默认开启：自动识别各 CLI 的工作区信任与交互确认并自动按键通过）",
        )
        p.add_argument(
            "--max-unblocks",
            type=int,
            default=5,
            help="针对同一 Worker 的最大自动解卡尝试次数 (默认 5 次，超出后转入人工告警)",
        )
        p.add_argument(
            "--enable-agy-switch",
            action="store_true",
            default=None,
            help="遇到配额耗尽时允许自动轮换 Agy 账号池（默认关闭；关闭时进入定时心跳探活等待额度恢复）",
        )
        p.add_argument(
            "--no-agy-switch",
            "--disable-agy-switch",
            action="store_false",
            dest="enable_agy_switch",
            help="显式禁用 Agy 自动切号（默认已禁用）",
        )
        quota_binding = p.add_mutually_exclusive_group()
        quota_binding.add_argument("--quota-model", help="绑定启动模型，例如 pi:bailian/glm-5.2@high")
        quota_binding.add_argument("--quota-profile", help="绑定已有的额度模型别名")
        p.add_argument("--quota-config", type=Path, help="额度管家配置，默认使用 ~/.ai-cli/quota_config.json")
        p.add_argument("--quota-state", type=Path, help="额度管家本地状态数据库")
        p.add_argument(
            "--probe-interval",
            type=int,
            default=1800,
            help="针对各类 CLI 限流/额度耗尽的心跳探活间隔秒数 (默认 1800 秒 = 30分钟)",
        )
        p.add_argument(
            "--no-probe",
            action="store_true",
            help="禁用自动心跳探针功能（退回冷却时间死等模式）",
        )
        p.add_argument(
            "--idle-alert-grace",
            "--idle-grace",
            type=int,
            default=300,
            help="Worker 处于 idle/done 且交付未满足时的异常闲置告警宽限秒数 (默认 300 秒 = 5 分钟，0 或负数表示禁用)",
        )
        p.add_argument(
            "--idle-alert-message",
            help="Worker 持续异常闲置时的提醒通知模板（支持 {worker}, {coordinator}, {group}, {worker_status}, {idle_elapsed}, {idle_grace}, {mode}, {elapsed} 插值）",
        )

    p_start = subparsers.add_parser("start", help="启动看门狗后台监听")
    add_start_args(p_start)

    return parser


def main() -> int:
    parser = build_parser()

    known_subcommands = {"ps", "list", "top", "logs", "stop", "kill", "takeover", "clean", "start"}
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
    elif subcmd == "top":
        return cmd_top(args)
    elif subcmd == "logs":
        return cmd_logs(args)
    elif subcmd in ("stop", "kill"):
        return cmd_stop(args)
    elif subcmd == "takeover":
        return cmd_takeover(args)
    elif subcmd == "clean":
        return cmd_clean(args)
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
        with open(crash_log, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now().isoformat()}] CRASH OCCURRED:\n")
            traceback.print_exc(file=f)
        raise

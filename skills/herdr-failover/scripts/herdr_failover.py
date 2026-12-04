#!/usr/bin/env python3
"""
Herdr Failover (herdr-failover)
主控 Coordinator 额度耗尽时的自动接替与交还守护进程（安全加固版）。

候选（备用）CLI 采用「版本化配置 schema」管理，候选含稳定 id/cli/model/provider/reasoning/enabled/order：
- 默认顺序：1 codex(gpt-6.1-sol/high) → 2 cby(deepseek-v4-pro/high) →
            3 pi(claude-opus-4-6-thinking) → 4 agy(gemini-3.8-flash/high)
- 本机用户配置（~/.ai-cli/failover_config.json）与 Skill 分发的默认模板分离；不写凭据。
- 通过 `herdr-failover config show/validate` 查看/校验。
- CLI 启动与探活使用同一候选 model/reasoning 档位参数；未知 model/档位一律 blocked，不静默降级。
- 候选选择排除原主控自身（防自己接替自己），失败后按顺序降级。

安全设计：
- 探活用唯一 nonce「反序回显」技巧，只解析模型真实响应，避免 prompt 回显伪阳性；
- 原主控额度恢复探活必须「显式注册 provider/model 与参数」（--coordinator-cli-type/--coordinator-model），
  无绑定一律 fail closed，绝不从候选默认表猜测；
- 交还 ACK 每次接管唯一 epoch/nonce，严格校验 JSON 与文件新鲜度，未知状态走 pane 真实 idle 确认；
- 恢复通知必须校验送达成功才结束，且传递交接摘要文件路径与内容，watch 转回失败可重试；
- 默认不自动启用实际接管（dry-run），失败可诊断恢复，不杀无关进程；
- 运行时随 Skill 可重定位，不依赖固定 C:\\Users\\20636、/home/ubuntu、Y 盘或本机 PATH 包装器。

状态机：
    MONITORING → COORDINATOR_DOWN → FAILOVER_ACTIVE → RECOVERY_DETECTED → HANDBACK → EXIT

复用同目录下 herdr_watch.py 的纯工具函数（不复制实现）。
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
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
    list_all_tasks,
    normalize_path,
    read_agent_output,
    resolve_coordinator_target,
    resolve_herdr_cmd,
    safe_print,
    save_task_state,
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
# 候选配置 schema（版本化）+ CLI argv 适配器（安全 argv 列表，非任意 shell）
# ==============================================================================

SCHEMA_VERSION = 1

# 默认候选顺序（模型 ID 与档位经本机 CLI 帮助 / 官方文档核对；未有统一可比数值基准部分为暂定策略）：
#   - codex:      gpt-6.2-sol              reasoning=high  (codex -c model_reasoning_effort="high"; 本地服务商可用性暂定)
#   - agy:        gemini-4-carbon-high     (agy 带档位模型名，不传 --effort)
#   - agy-neon:   gemini-4-neon-high       (agy 带档位模型名，不传 --effort)
#   - codebuddy:  deepseek-v4-pro          reasoning=high  (--effort high)
#   - pi:         claude-opus-4-6-thinking (provider=gemini, 跨主机可配置) (--thinking high)
DEFAULT_CANDIDATES: list[dict[str, Any]] = [
    {"id": "codex", "aliases": ["cxd", "codex-complex"], "cli": "codex", "model": "gpt-6.2-sol", "provider": "custom", "reasoning": "high", "enabled": True, "order": 1},
    {"id": "agy", "aliases": ["agy-carbon"], "cli": "agy", "model": "gemini-4-carbon-high", "provider": None, "reasoning": "high", "enabled": True, "order": 2},
    {"id": "agy-neon", "cli": "agy", "model": "gemini-4-neon-high", "provider": None, "reasoning": "high", "enabled": True, "order": 3},
    {"id": "cby", "aliases": ["codebuddy", "cby-pro"], "cli": "codebuddy", "model": "deepseek-v4-pro", "provider": None, "reasoning": "high", "enabled": True, "order": 4},
    {"id": "pi", "cli": "pi", "model": "claude-opus-4-6-thinking", "provider": "gemini", "reasoning": "high", "enabled": True, "order": 5},
]

# CLI argv 适配器（安全 argv 列表，绝不拼任意 shell 命令）。
# reasoning_flag + reasoning_fmt 将候选 reasoning 档位映射到该 CLI 真实支持的参数；
# supported_reasoning 之外的档位一律 blocked（不静默降级）。
# 注：所有探活参数均限制为无工具 / 只读沙箱 / 禁用会话与工作区扩展，避免访问用户工作区或数据。
CLI_ADAPTERS: dict[str, dict[str, Any]] = {
    "codex": {
        "binary": "codex",
        "reasoning_flag": ["-c"],
        "reasoning_fmt": 'model_reasoning_effort="{v}"',
        "supported_reasoning": {"minimal", "low", "medium", "high", "xhigh"},
        "probe_prefix": ["exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-m"],
        "start_prefix": ["--dangerously-bypass-approvals-and-sandbox", "-m"],
    },
    "codebuddy": {
        "binary": "codebuddy",
        "reasoning_flag": ["--effort"],
        "reasoning_fmt": "{v}",
        "supported_reasoning": {"minimal", "low", "medium", "high", "xhigh", "max"},
        "probe_prefix": ["--model"],
        "probe_suffix": ["--tools", "", "--no-session-persistence", "-p"],
        "start_prefix": ["--model"],
        "start_suffix": ["--dangerously-skip-permissions", "--permission-mode", "bypassPermissions", "--subagent-permission-mode", "bypassPermissions"],
    },
    "pi": {
        "binary": "pi",
        "reasoning_flag": ["--thinking"],
        "reasoning_fmt": "{v}",
        "supported_reasoning": {"off", "minimal", "low", "medium", "high", "xhigh", "max"},
        "probe_prefix": ["--model"],
        "probe_suffix": ["--no-tools", "--no-session", "--no-extensions", "--no-skills", "--no-mcp", "--no-context-files", "-p"],
        "start_prefix": ["--model"],
        "start_suffix": ["-a"],
    },
    "agy": {
        "binary": "agy",
        "reasoning_flag": ["--effort"],
        "reasoning_fmt": "{v}",
        "supported_reasoning": {"low", "medium", "high", "xhigh", "max"},
        "probe_prefix": ["--model"],
        "probe_suffix": ["--sandbox", "--disable-slash-commands", "--print-timeout", "15s", "--print"],
        "start_prefix": ["--model"],
        "start_suffix": ["--dangerously-skip-permissions"],
    },
}

# 事件分类
EVENT_QUOTA_EXHAUSTED = "quota_exhausted"
EVENT_RATE_LIMIT_SHORT = "rate_limit_short"
EVENT_SERVICE_UNAVAILABLE = "service_unavailable"


# ==============================================================================
# 配置加载 / 校验 / 构建命令
# ==============================================================================

def get_user_config_path() -> Path:
    """本机用户配置路径（与 Skill 分发默认模板分离，可编辑快速升级）"""
    return get_base_dir() / "failover_config.json"


def get_default_template_path() -> Path:
    """默认模板路径（随运行时同目录分发，可重定位）"""
    return Path(__file__).resolve().parent / "failover_config.template.json"


_CREDENTIAL_KEYS = {"api_key", "apikey", "api-key", "token", "secret", "password", "passwd", "credential", "bearer"}


_AGY_TIER_SUFFIX_RE = re.compile(r"(?i)(?:-|\s*\()(low|medium|high|xhigh|max)\)?$")


def agy_embedded_reasoning(model: Optional[str]) -> Optional[str]:
    """若 Agy 模型名已带思考档位后缀（如 gemini-4-hydrogen-low），返回标准化档位名，否则返回 None。"""
    if not model or not isinstance(model, str):
        return None
    m = _AGY_TIER_SUFFIX_RE.search(model.strip())
    return m.group(1).lower() if m else None


def validate_candidate_config(cfg: Any) -> tuple[bool, list[str]]:
    """校验候选配置 schema：版本、候选字段、凭据禁止、cli/reasoning 可映射。"""
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return False, ["配置必须是 JSON 对象"]
    ver = cfg.get("schema_version", SCHEMA_VERSION)
    if not isinstance(ver, int) or ver > SCHEMA_VERSION:
        errors.append(f"schema_version [{ver}] 不受支持（当前支持 {SCHEMA_VERSION}）")
    policy = cfg.get("selection_policy")
    if policy is not None and policy not in ("order", "quota"):
        errors.append(f"selection_policy [{policy}] 无效（仅支持 order 或 quota）")
    candidates = cfg.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        errors.append("candidates 必须是非空列表")
        return False, errors
    seen_ids: set[str] = set()
    for i, cand in enumerate(candidates):
        if not isinstance(cand, dict):
            errors.append(f"candidates[{i}] 必须是对象")
            continue
        for k in _CREDENTIAL_KEYS:
            if k in cand:
                errors.append(f"candidates[{i}] 含凭据字段 [{k}]（配置禁止写入凭据）")
        cid = cand.get("id")
        cli = cand.get("cli")
        model = cand.get("model")
        if not cid or not cli or not model:
            errors.append(f"candidates[{i}] 缺少 id/cli/model")
            continue
        if cid in seen_ids:
            errors.append(f"candidates[{i}] id 重复: {cid}")
        seen_ids.add(str(cid))
        aliases = cand.get("aliases")
        if aliases is not None and (not isinstance(aliases, list) or any(not isinstance(a, str) or not a.strip() for a in aliases)):
            errors.append(f"candidates[{i}] aliases 必须是非空字符串列表")
        if cand.get("deprecated") is not None and not isinstance(cand.get("deprecated"), bool):
            errors.append(f"candidates[{i}] deprecated 必须是布尔值")
        if cli not in CLI_ADAPTERS:
            errors.append(f"candidates[{i}] 未知 cli [{cli}]（无法映射，blocked）")
        reasoning = cand.get("reasoning")
        if reasoning and cli in CLI_ADAPTERS and reasoning not in CLI_ADAPTERS[cli]["supported_reasoning"]:
            errors.append(f"candidates[{i}] reasoning [{reasoning}] 不受 CLI [{cli}] 支持（blocked）")
        if cli == "agy":
            embedded = agy_embedded_reasoning(model)
            if embedded and reasoning and reasoning != embedded:
                errors.append(f"candidates[{i}] Agy 带档位模型 [{model}] 与 reasoning [{reasoning}] 冲突（blocked）")
    return (not errors), errors


def load_config_file(path: Path) -> Optional[dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_candidate_config() -> tuple[dict[str, Any], str]:
    """加载候选配置：优先本机用户配置，回退默认模板，再回退内置默认。返回 (cfg, source)。"""
    user_path = get_user_config_path()
    if user_path.exists():
        cfg = load_config_file(user_path)
        ok, _errs = validate_candidate_config(cfg) if cfg is not None else (False, ["JSON 解析失败"])
        if ok and cfg is not None:
            return cfg, "user"

    template_path = get_default_template_path()
    cfg = load_config_file(template_path)
    ok, _errs = validate_candidate_config(cfg) if cfg is not None else (False, ["模板缺失"])
    if ok and cfg is not None:
        return cfg, "default"

    return {"schema_version": SCHEMA_VERSION, "candidates": DEFAULT_CANDIDATES}, "builtin"


def config_fingerprint(cfg: dict[str, Any]) -> str:
    raw = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def pi_model_arg(model: str, provider: Optional[str]) -> str:
    if provider and not model.startswith(provider + "/"):
        return f"{provider}/{model}"
    return model


def build_candidate_commands(candidate: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    根据候选的 cli/model/provider/reasoning 构建探活与启动 argv（安全 argv 列表）。
    返回 {"binary", "probe_args", "start_args"}；未知 cli / 未知 model / 未知档位一律返回 None（blocked）。
    探活与启动使用同一 model/reasoning 档位参数；Agy 带档位模型名不传 --effort。
    """
    cli = candidate.get("cli")
    adapter = CLI_ADAPTERS.get(cli)
    if not adapter:
        return None  # 未知 cli → blocked
    model = candidate.get("model")
    if not model:
        return None  # 缺失 model → blocked
    reasoning = candidate.get("reasoning")
    reasoning_args: list[str] = []
    if cli == "agy":
        embedded = agy_embedded_reasoning(model)
        if embedded:
            if reasoning and reasoning != embedded:
                return None  # 带档位模型名与显式 reasoning 冲突 → blocked
        elif reasoning:
            if reasoning not in adapter["supported_reasoning"]:
                return None
            reasoning_args = adapter["reasoning_flag"] + [adapter["reasoning_fmt"].format(v=reasoning)]
    elif reasoning:
        if reasoning not in adapter["supported_reasoning"]:
            return None  # 档位不支持 → blocked（不静默降级）
        reasoning_args = adapter["reasoning_flag"] + [adapter["reasoning_fmt"].format(v=reasoning)]

    model_arg = pi_model_arg(model, candidate.get("provider")) if cli == "pi" else model

    binary = adapter["binary"]
    if cli == "codex":
        probe_args = adapter["probe_prefix"] + [model_arg] + reasoning_args
        start_args = adapter["start_prefix"] + [model_arg] + reasoning_args
    else:
        probe_args = adapter["probe_prefix"] + [model_arg] + reasoning_args + adapter.get("probe_suffix", [])
        start_args = adapter["start_prefix"] + [model_arg] + reasoning_args + adapter.get("start_suffix", [])

    return {"binary": binary, "probe_args": probe_args, "start_args": start_args}


def candidate_matches(candidate: dict[str, Any], cli_type: Optional[str]) -> bool:
    """判断候选是否与给定 cli_type 属于同一能力域（用于排除原主控自身）。"""
    if not cli_type:
        return False
    ct = str(cli_type).lower()
    cid = str(candidate.get("id", "")).lower()
    cli = str(candidate.get("cli", "")).lower()
    aliases = [str(a).lower() for a in (candidate.get("aliases") or [])]
    if ct in (cid, cli) or ct in aliases:
        return True
    if ct in ("cby", "codebuddy") and (cid in ("cby", "codebuddy") or cli in ("cby", "codebuddy")):
        return True
    if ct in ("cxd", "codex") and (cid in ("cxd", "codex") or cli in ("cxd", "codex")):
        return True
    return False


# ==============================================================================
# 基础路径与目录规范
# ==============================================================================

def get_failover_state_dir() -> Path:
    state_dir = get_base_dir() / "state" / "failover"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir


def get_failover_logs_dir(group: str = "default") -> Path:
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    logs_dir = get_base_dir() / "logs" / "failover" / safe_group
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_failover_state_file(group: str) -> Path:
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    return get_failover_state_dir() / f"{safe_group}.json"


def get_failover_lock_file() -> Path:
    return get_base_dir() / "state" / "herdr_failover.lock"


def get_task_manifest_path(group: str) -> Path:
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    return get_failover_state_dir() / f"manifest__{safe_group}.json"


def get_handoff_dir() -> Path:
    d = get_failover_state_dir() / "handoff"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_handoff_file(group: str, epoch: str) -> Path:
    safe_group = re.sub(r'[\\/:*?"<>|]', "_", group.strip() or "default")
    safe_epoch = re.sub(r'[\\/:*?"<>|]', "_", str(epoch))
    return get_handoff_dir() / f"{safe_group}.{safe_epoch}.handoff.json"


# ==============================================================================
# 日志脱敏
# ==============================================================================

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\b(sk-[a-zA-Z0-9\-_]{8,})\b"), "[REDACTED-SK]"),
    (re.compile(r"(?i)\b(bearer\s+)[a-zA-Z0-9\-_\.]{8,}"), r"\1[REDACTED-TOKEN]"),
    (re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd)\s*[:=]\s*[^\s'\"]{8,}"), "[REDACTED]"),
    (re.compile(r"(?i)(GEMINI_API_KEY|DASHSCOPE_API_KEY|ANTHROPIC_API_KEY|OPENAI_API_KEY|FEISHU_APP_SECRET)=[^\s]+"), r"\1=[REDACTED]"),
]


def redact_secrets(text: Any) -> str:
    if text is None:
        return ""
    s = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        s = pattern.sub(replacement, s)
    return s


def sanitize_slice(text: str, limit: int = 3000) -> str:
    if not text:
        return ""
    return redact_secrets(text[-limit:])


# ==============================================================================
# 状态持久化
# ==============================================================================

def save_failover_state(state: dict[str, Any]) -> None:
    group = state.get("group", "default")
    target_path = get_failover_state_file(group)
    state["updated_at"] = time.time()
    state["updated_at_iso"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for key in ("result_message", "detail", "last_output", "handover_summary"):
        if key in state and isinstance(state[key], str):
            state[key] = redact_secrets(state[key])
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
    target_path = get_failover_state_file(group)
    if not target_path.exists():
        return None
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_failover_states(group_filter: Optional[str] = None) -> list[dict[str, Any]]:
    state_dir = get_failover_state_dir()
    states: list[dict[str, Any]] = []
    for file_path in state_dir.glob("*.json"):
        name = file_path.name
        if name.endswith(".tmp") or name.startswith("manifest__") or name == "handoff":
            continue
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            continue
        pid = state.get("pid", 0)
        status = state.get("status", "unknown")
        active_statuses = ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running")
        if status in active_statuses and not is_pid_alive(pid):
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
# 任务 manifest
# ==============================================================================

def load_task_manifest(group: str) -> dict[str, Any]:
    path = get_task_manifest_path(group)
    if not path.exists():
        return {"tasks": [], "pending_messages": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return {"tasks": data.get("tasks", []), "pending_messages": data.get("pending_messages", [])}
    except Exception:
        pass
    return {"tasks": [], "pending_messages": []}


def save_task_manifest(group: str, manifest: dict[str, Any]) -> None:
    path = get_task_manifest_path(group)
    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
        tmp.replace(path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def register_task(group: str, task_id: str, worker: str = "", description: str = "") -> None:
    manifest = load_task_manifest(group)
    tasks = manifest.get("tasks", [])
    if not any(t.get("id") == task_id for t in tasks):
        tasks.append({
            "id": task_id, "worker": worker, "description": redact_secrets(description),
            "registered_at": time.time(),
            "registered_at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
    manifest["tasks"] = tasks
    save_task_manifest(group, manifest)


def deregister_task(group: str, task_id: str) -> bool:
    """注销一个已登记任务（完成/取消后调用）。返回是否真的移除。"""
    manifest = load_task_manifest(group)
    tasks = manifest.get("tasks", [])
    new_tasks = [t for t in tasks if t.get("id") != task_id]
    if len(new_tasks) == len(tasks):
        return False
    manifest["tasks"] = new_tasks
    save_task_manifest(group, manifest)
    return True


def load_unfinished_work(group: str, herdr_cmd: list[str]) -> dict[str, Any]:
    manifest = load_task_manifest(group)
    tasks: list[dict[str, Any]] = list(manifest.get("tasks", []))
    pending_messages: list[dict[str, Any]] = list(manifest.get("pending_messages", []))
    try:
        for t in list_all_tasks(group_filter=group, active_only=True):
            if not any(x.get("id") == t.get("task_id") for x in tasks):
                tasks.append({
                    "id": t.get("task_id", t.get("worker", "unknown")),
                    "worker": t.get("worker", ""),
                    "description": redact_secrets(t.get("result_message", "")),
                    "source": "herdr-watch",
                })
    except Exception:
        pass
    return {"tasks": tasks, "pending_messages": pending_messages}


def has_unfinished_work(group: str, herdr_cmd: list[str]) -> bool:
    work = load_unfinished_work(group, herdr_cmd)
    return bool(work.get("tasks") or work.get("pending_messages"))


# ==============================================================================
# 全局互斥锁
# ==============================================================================

def acquire_failover_lock(logger: Optional[logging.Logger] = None) -> Optional[Any]:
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
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except Exception:
        pass
    return fh


def release_failover_lock(fh: Optional[Any]) -> None:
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
# 事件分类与指纹
# ==============================================================================

def classify_event(output_text: str) -> Optional[dict[str, Any]]:
    if not output_text or not output_text.strip():
        return None
    text_lower = output_text.lower()
    quota_info = detect_rate_limit_or_quota(output_text)
    if quota_info:
        if quota_info.get("limit_type") == "quota_exhausted":
            return {"class": EVENT_QUOTA_EXHAUSTED, "reason": quota_info.get("reason", "额度耗尽")}
        return {"class": EVENT_RATE_LIMIT_SHORT, "reason": quota_info.get("reason", "请求频率超限(429)")}
    service_patterns = [r"\b503\b", r"\b502\b", r"service unavailable", r"service temporarily unavailable", r"server overloaded", r"capacity overloaded", r"internal server error"]
    if any(re.search(p, text_lower) for p in service_patterns):
        return {"class": EVENT_SERVICE_UNAVAILABLE, "reason": "服务不可用(5xx 临时故障)"}
    if re.search(r"\b429\b", text_lower) or "too many requests" in text_lower:
        return {"class": EVENT_RATE_LIMIT_SHORT, "reason": "请求频率超限(429 短限流)"}
    return None


def event_fingerprint(identity: str, event_class: str, reason: str) -> str:
    raw = f"{identity}|{event_class}|{reason}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def is_new_event(state: dict[str, Any], fingerprint: str) -> bool:
    return fingerprint not in state.get("seen_events", [])


def mark_event_seen(state: dict[str, Any], fingerprint: str) -> None:
    seen = state.get("seen_events", [])
    if fingerprint not in seen:
        seen.append(fingerprint)
    state["seen_events"] = seen[-200:]


# ==============================================================================
# 唯一 nonce 探活（反序回显防 prompt 回显伪阳性；fail closed）
# ==============================================================================

def build_nonce_prompt(nonce: str) -> str:
    """要求模型输出 nonce 的「反序」，提示词只含 nonce[::-1]，从而 stdout 回显 prompt 也不会含 nonce 本身。"""
    return (
        "Reply with only the reverse of this exact token, no code fences, no punctuation, "
        f"nothing else: {nonce[::-1]}"
    )


_LAST_PROBE_EVENT: Optional[dict[str, Any]] = None


def _run_nonce_probe(cmd: list[str], nonce: str, client_name: str, logger: Optional[logging.Logger]) -> bool:
    global _LAST_PROBE_EVENT
    _LAST_PROBE_EVENT = None
    isolated_cwd = tempfile.mkdtemp(prefix="herdr-failover-probe-")
    try:
        proc = subprocess.run(cmd, cwd=isolated_cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        if logger:
            logger.info(f"[PROBE] {client_name} nonce 探活超时，fail closed。")
        return False
    except Exception as exc:
        if logger:
            logger.info(f"[PROBE] {client_name} nonce 探活异常: {exc}，fail closed。")
        return False
    finally:
        shutil.rmtree(isolated_cwd, ignore_errors=True)

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    event = classify_event(combined)
    if event is not None:
        _LAST_PROBE_EVENT = event
    if proc.returncode != 0:
        if logger:
            logger.info(f"[PROBE] {client_name} 退出码非 0 ({proc.returncode})，fail closed。")
        return False
    if nonce not in combined:
        if logger:
            logger.info(f"[PROBE] {client_name} 输出未回显唯一 nonce，fail closed。")
        return False
    if event is not None:
        if logger:
            logger.info(f"[PROBE] {client_name} 输出仍含限流/配额/5xx 特征，fail closed。")
        return False
    if logger:
        logger.info(f"[PROBE] {client_name} nonce 探活通过（模型真实回显 nonce + 退出码 0）。")
    return True


def probe_cli_with_nonce(cli_binary: str, probe_args: list[str], client_name: str, logger: Optional[logging.Logger] = None) -> bool:
    """对候选 CLI 执行唯一 nonce 探活（反序回显 + 退出 0 + 隔离 cwd + 无工具，fail closed）。"""
    binary = find_cli_executable(cli_binary) or cli_binary
    if not binary:
        if logger:
            logger.warning(f"[PROBE] 未找到 {cli_binary} 可执行文件，fail closed。")
        return False
    nonce = "herdr-failover-probe-" + uuid.uuid4().hex
    prompt = build_nonce_prompt(nonce)
    cmd = [binary, *probe_args, prompt]
    return _run_nonce_probe(cmd, nonce, client_name, logger)


def build_coordinator_probe_spec(
    cli_type: Optional[str],
    model: Optional[str],
    provider: Optional[str] = None,
    reasoning: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """
    根据「显式注册」的原主控 cli_type + model + provider + reasoning 构建恢复探活参数。
    无绑定（缺 cli_type 或 model）或无法可靠探测 → 返回 None（blocked，fail closed，绝不猜默认）。

    安全约束：
    - Codex exec 移除 --dangerously-bypass-approvals-and-sandbox，改 read-only 沙箱 + --json 结构化输出，
      隔离 cwd（由 _run_nonce_probe 保证），仅校验模型真实回显 nonce，禁读写副作用；
    - 各 CLI 的 reasoning 档位仅在真实支持范围内映射，否则 blocked。
    """
    if not cli_type or not model:
        return None
    ct = cli_type.lower()

    if ct in ("cby", "codebuddy"):
        args = ["--model", model, "--tools", "", "--no-session-persistence"]
        if reasoning:
            if reasoning not in CLI_ADAPTERS["codebuddy"]["supported_reasoning"]:
                return None
            args += ["--effort", reasoning]
        args += ["-p"]
        return {"cli_binary": "codebuddy", "args": args}

    if ct == "pi":
        args = ["--model", pi_model_arg(model, provider), "--no-tools", "--no-session", "--no-extensions", "--no-skills", "--no-mcp", "--no-context-files"]
        if reasoning:
            if reasoning not in CLI_ADAPTERS["pi"]["supported_reasoning"]:
                return None
            args += ["--thinking", reasoning]
        args += ["-p"]
        return {"cli_binary": "pi", "args": args}

    if ct == "agy":
        args = ["--model", model, "--sandbox", "--disable-slash-commands", "--print-timeout", "15s"]
        embedded = agy_embedded_reasoning(model)
        if embedded:
            if reasoning and reasoning != embedded:
                return None
        elif reasoning:
            if reasoning not in CLI_ADAPTERS["agy"]["supported_reasoning"]:
                return None
            args += ["--effort", reasoning]
        args += ["--print"]
        return {"cli_binary": "agy", "args": args}

    if ct == "codex":
        # 安全探活：read-only 沙箱 + --ephemeral + --json 结构化输出；无 dangerously 绕过；隔离 cwd 由调用方保证
        args = ["exec", "--skip-git-repo-check", "--ephemeral", "-m", model]
        if provider:
            args += ["-c", f'model_provider="{provider}"']
        if reasoning:
            if reasoning not in CLI_ADAPTERS["codex"]["supported_reasoning"]:
                return None
            args += ["-c", f'model_reasoning_effort="{reasoning}"']
        args += ["-s", "read-only", "--json"]
        return {"cli_binary": "codex", "args": args}

    return None


def diagnose_coordinator_probe(cli_type: Optional[str], model: Optional[str], provider: Optional[str], reasoning: Optional[str]) -> Optional[str]:
    """返回原主控恢复探活无法可靠构建时的明确诊断信息；可构建则返回 None。"""
    if not cli_type or not model:
        return "未显式注册原主控 cli-type/model（--coordinator-cli-type/--coordinator-model），恢复探活 fail closed"
    ct = cli_type.lower()
    if ct not in CLI_ADAPTERS:
        return f"原主控 cli-type [{cli_type}] 未知，无法可靠探测（blocked）"
    if reasoning and reasoning not in CLI_ADAPTERS[ct]["supported_reasoning"]:
        return f"原主控 reasoning [{reasoning}] 不受 CLI [{ct}] 支持（blocked）"
    if ct == "agy":
        embedded = agy_embedded_reasoning(model)
        if embedded and reasoning and reasoning != embedded:
            return f"原主控 Agy 带档位模型 [{model}] 与 reasoning [{reasoning}] 冲突（blocked）"
    return None


def probe_coordinator_recovery(probe_spec: Optional[dict[str, Any]], logger: Optional[logging.Logger] = None) -> bool:
    """探活原主控额度是否恢复（必须显式注册，无绑定 fail closed）。"""
    if not probe_spec or not isinstance(probe_spec, dict):
        if logger:
            logger.warning("[RECOVERY] 未显式注册原主控 provider/model 探针，fail closed（不自动唤醒）。")
        return False
    binary = find_cli_executable(probe_spec.get("cli_binary", "")) or probe_spec.get("cli_binary", "")
    if not binary:
        if logger:
            logger.warning(f"[RECOVERY] 未找到原主控探针可执行文件 [{probe_spec.get('cli_binary')}]，fail closed。")
        return False
    nonce = "herdr-failover-recovery-" + uuid.uuid4().hex
    prompt = build_nonce_prompt(nonce)
    cmd = [binary, *probe_spec.get("args", []), prompt]
    return _run_nonce_probe(cmd, nonce, probe_spec.get("cli_binary", "coordinator"), logger)


def _load_quota_context(
    quota_config_path: Optional[Path] = None,
    quota_state_path: Optional[Path] = None,
) -> tuple[Any, Optional[dict[str, Any]], Any, dict[str, Any], Optional[str]]:
    """Best-effort 加载 herdr_quota 配置与本机观测库；返回 (mod, cfg, store, observations, err)。"""
    try:
        import herdr_quota as quota_mod
    except Exception as exc:
        return None, None, None, {}, f"无法导入 herdr_quota: {exc}"
    cfg = None
    err: Optional[str] = None
    try:
        cfg, _ = quota_mod.load_config(quota_config_path)
    except Exception as exc:
        cfg = None
        err = f"quota 配置不可用或校验失败: {exc}"
    store = None
    observations: dict[str, Any] = {}
    try:
        store = quota_mod.QuotaStore(quota_state_path)
        if store.path.exists():
            observations = store.observations()
    except Exception as exc:
        observations = {}
        err = err or f"quota 状态库读取失败: {exc}"
    return quota_mod, cfg, store, observations, err


def _match_quota_profile(quota_mod: Any, quota_cfg: Optional[dict[str, Any]], candidate: dict[str, Any]) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """将 failover 候选映射到 herdr_quota 的 profile（支持显式 quota_profile / 稳定 id / aliases / exact ref）。"""
    if not quota_mod or not quota_cfg:
        return None, None
    queries: list[str] = []
    if candidate.get("quota_profile"):
        queries.append(str(candidate["quota_profile"]))
    if candidate.get("id"):
        queries.append(str(candidate["id"]))
    for alias in candidate.get("aliases") or []:
        queries.append(str(alias))
    cli = str(candidate.get("cli") or "")
    model = str(candidate.get("model") or "")
    if cli and model:
        cli_short = quota_mod.CLI_NAMES.get(cli, cli)
        provider = candidate.get("provider")
        model_ref = f"{provider}/{model}" if (provider and cli == "pi" and not model.startswith(provider + "/")) else model
        reasoning = candidate.get("reasoning")
        if reasoning:
            queries.append(f"{cli_short}:{model_ref}@{reasoning}")
        queries.append(f"{cli_short}:{model_ref}")
    for q in queries:
        try:
            prof = quota_mod.find_profile(quota_cfg, q)
            return prof, quota_mod.model_reference(prof, exact=True)
        except ValueError:
            continue
    return None, None


def _record_probe_outcome_to_quota(
    quota_mod: Any,
    store: Any,
    profile: Optional[dict[str, Any]],
    ok: bool,
    event: Optional[dict[str, Any]],
) -> None:
    if not quota_mod or not store or not profile:
        return
    try:
        if ok:
            quota_mod.record_probe_result(store, profile, True) if hasattr(quota_mod, "record_probe_result") else store.record(profile, "profile", "health-ok", source="probe")
        elif event and event.get("class") in (EVENT_QUOTA_EXHAUSTED, EVENT_RATE_LIMIT_SHORT):
            duration = 1800 if event.get("class") == EVENT_QUOTA_EXHAUSTED else 120
            quota_mod.record_limit(store, profile, time.time() + duration, scope="unknown")
        else:
            store.record(profile, "profile", "health-failed", source="probe")
    except Exception:
        pass


def _quota_rejection_reason(quota_mod: Any, quota_cfg: Optional[dict[str, Any]], routed: dict[str, Any], candidate: dict[str, Any]) -> str:
    """在显式 quota 模式下，解释候选为何未进入合格路由列表。"""
    queries: list[str] = []
    if candidate.get("quota_profile"):
        queries.append(str(candidate["quota_profile"]))
    if candidate.get("id"):
        queries.append(str(candidate["id"]))
    for alias in candidate.get("aliases") or []:
        queries.append(str(alias))
    cli = str(candidate.get("cli") or "")
    model = str(candidate.get("model") or "")
    if cli and model and quota_mod:
        cli_short = quota_mod.CLI_NAMES.get(cli, cli)
        provider = candidate.get("provider")
        model_ref = f"{provider}/{model}" if (provider and cli == "pi" and not model.startswith(provider + "/")) else model
        reasoning = candidate.get("reasoning")
        if reasoning:
            queries.append(f"{cli_short}:{model_ref}@{reasoning}")
        queries.append(f"{cli_short}:{model_ref}")
    raw_profiles = (quota_cfg or {}).get("profiles", [])
    matched_refs: set[str] = set()
    if quota_mod:
        for prof in raw_profiles:
            for q in queries:
                if quota_mod.matches_profile(prof, q):
                    matched_refs.add(quota_mod.model_reference(prof, exact=True))
                    if prof.get("id"):
                        matched_refs.add(str(prof["id"]))
    for rej in routed.get("rejected", []):
        if rej.get("reference") in matched_refs or rej.get("profile") in matched_refs or rej.get("profile") in queries:
            return ",".join(rej.get("reasons", [])) or "rejected-by-quota-route"
    return "unmatched-in-quota-config"


def select_backup_cli(
    candidates: list[dict[str, Any]],
    self_cli_type: Optional[str],
    logger: logging.Logger,
    *,
    selection_policy: str = "order",
    quota_config_path: Optional[Path] = None,
    quota_state_path: Optional[Path] = None,
    exclude_ids: tuple[str, ...] | list[str] = (),
    record_quota: bool = False,
    task: str = "implement",
    difficulty: str = "complex",
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """
    选择第一个可用候选，排除原主控自身与已耗尽候选，结合 herdr-quota 状态与选择策略顺序降级。
    - selection_policy="order"（默认）：保留手动 order 顺序，跳过 quota 状态为 cooling/exhausted 的候选，
      将近期探活失败（unverified）排在健康/未知余额之后；未知余额可用且不虚构。
    - selection_policy="quota"（显式严格模式）：仅从 herdr_quota.route() 合格候选中按路由顺序选择，
      配置/路由不可用或无合格候选时 fail closed，绝不回退手动 order 或减弱任务难度。
    返回 (candidate, commands)。
    """
    if selection_policy not in ("order", "quota"):
        logger.error(f"[SELECT] 未知候选选择策略 [{selection_policy}]，fail closed。")
        return None, None

    quota_mod, quota_cfg, quota_store, observations, quota_err = _load_quota_context(quota_config_path, quota_state_path)
    excluded_set = {str(x).lower() for x in exclude_ids if x}
    now = time.time()

    eligible: list[tuple[tuple[Any, ...], dict[str, Any], dict[str, Any], Optional[dict[str, Any]], str]] = []
    quota_rank: dict[str, int] = {}
    quota_reasons: dict[str, str] = {}
    routed: dict[str, Any] = {}
    if selection_policy == "quota":
        if not quota_mod or not quota_cfg or quota_err:
            logger.error(
                f"[SELECT] 显式 quota 策略不可用（{quota_err or '未找到有效的 quota_config'}），"
                "不回退手动顺序，不减弱任务难度，返回无可用候选。"
            )
            return None, None
        try:
            routed = quota_mod.route(quota_cfg, observations, task, difficulty, now=now)
            for idx, item in enumerate(routed.get("candidates", [])):
                quota_rank[item["reference"]] = idx
                quota_reasons[item["reference"]] = item.get("reason", "")
        except Exception as exc:
            logger.error(f"[SELECT] 显式 quota 路由失败（{exc}），不回退手动顺序，不减弱任务难度，返回无可用候选。")
            return None, None
        if not quota_rank:
            logger.error(
                f"[SELECT] 显式 quota 策略无合格候选（task={task}, difficulty={difficulty}），"
                "不回退手动顺序，不减弱任务难度。"
            )
            return None, None

    for cand in sorted([c for c in candidates if c.get("enabled", True)], key=lambda c: c.get("order", 999)):
        cid = str(cand.get("id", ""))
        if cid.lower() in excluded_set:
            logger.info(f"[SELECT] 跳过候选 [{cid}]（已在本次接管中耗尽或被排除）。")
            continue
        if cand.get("deprecated"):
            rep = cand.get("replaced_by")
            hint = f"（建议迁移至 {rep}）" if rep else ""
            logger.warning(f"[SELECT] 跳过已下线/弃用候选 [{cid}]{hint}。")
            continue
        if candidate_matches(cand, self_cli_type):
            logger.info(f"[SELECT] 跳过候选 [{cid}]（排除原主控自身，防自接替）。")
            continue
        commands = build_candidate_commands(cand)
        if commands is None:
            logger.warning(f"[SELECT] 候选 [{cid}] model/档位无法映射，blocked（不静默降级）。")
            continue

        matched_profile, qref = _match_quota_profile(quota_mod, quota_cfg, cand)
        qstate = "unknown"
        q_ready = None
        if matched_profile and quota_mod:
            qs = quota_mod.quota_state(matched_profile, quota_cfg, observations, now)
            qstate = qs.get("state", "unknown")
            q_ready = qs.get("ready_at")
            if qstate in ("cooling", "exhausted"):
                ready_str = f"，预计恢复时间戳={int(q_ready)}" if q_ready else ""
                logger.info(f"[SELECT] 跳过候选 [{cid}]（herdr-quota 状态={qstate}{ready_str}）。")
                continue

        order_val = cand.get("order", 999)
        if selection_policy == "quota":
            if not qref or qref not in quota_rank:
                rej_reason = _quota_rejection_reason(quota_mod, quota_cfg, routed, cand)
                logger.info(
                    f"[SELECT] 跳过候选 [{cid}]（显式 quota 模式拒绝/未入选: {rej_reason}；"
                    "不回退手动顺序，不减弱难度）。"
                )
                continue
            sort_key = (quota_rank[qref], order_val)
            rationale = f"quota路由位次#{quota_rank[qref] + 1}; {quota_reasons.get(qref, f'state={qstate}')}"
        else:
            sort_key = (qstate == "unverified", order_val)
            rationale = f"手动order={order_val}; quota_state={qstate}（未知余额不虚构）"

        eligible.append((sort_key, cand, commands, matched_profile, rationale))

    for _, cand, commands, matched_profile, rationale in sorted(eligible, key=lambda x: x[0]):
        cid = cand.get("id")
        logger.info(
            f"[SELECT] 探活候选 [{cid}] (cli={cand.get('cli')} model={cand.get('model')} "
            f"provider={cand.get('provider')} reasoning={cand.get('reasoning')}) | 理由: {rationale}..."
        )
        ok = probe_cli_with_nonce(commands["binary"], commands["probe_args"], str(cid), logger=logger)
        if record_quota or quota_state_path is not None:
            _record_probe_outcome_to_quota(quota_mod, quota_store, matched_profile, ok, _LAST_PROBE_EVENT)
        if ok:
            logger.info(f"[SELECT] 候选 [{cid}] 可用，选定为临时主控（理由: {rationale}）。")
            return cand, commands
        logger.warning(f"[SELECT] 候选 [{cid}] 不可用，顺序降级到下一个...")

    if selection_policy == "quota":
        logger.error(f"[SELECT] 显式 quota 策略下无合格可用候选（task={task}, difficulty={difficulty}），无法完成 failover 接替。")
    else:
        logger.error("[SELECT] 所有可用候选均不可用，无法完成 failover 接替。")
    return None, None


# ==============================================================================
# 备用 CLI 启动（Tab 绑定原 workspace/cwd/session）
# ==============================================================================

def _find_key(obj: Any, key: str) -> Optional[Any]:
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
    if not text or not text.strip():
        return None
    try:
        data = json.loads(text)
        pid = _find_key(data, "pane_id")
        if pid and isinstance(pid, str):
            return pid
    except Exception:
        pass
    m = re.search(r'"pane_id"\s*:\s*"([^"]+)"', text)
    if m:
        return m.group(1)
    return None


def get_coordinator_binding(herdr_cmd: list[str], coordinator: str, coord_pane_id: Optional[str]) -> dict[str, Any]:
    binding: dict[str, Any] = {"workspace": None, "cwd": None, "session": None}
    info = get_agent_info(herdr_cmd, coordinator)
    data = info.get("data", {})
    binding["workspace"] = data.get("workspace_id") or data.get("workspace")
    binding["cwd"] = data.get("cwd") or data.get("workdir")
    binding["session"] = data.get("session") or data.get("session_id")
    if not binding["cwd"] and coord_pane_id:
        pane = get_pane_info(herdr_cmd, coord_pane_id)
        binding["cwd"] = pane.get("cwd") or pane.get("workdir") or binding["cwd"]
        binding["workspace"] = binding["workspace"] or pane.get("workspace_id")
    if not binding["cwd"]:
        binding["cwd"] = str(Path.cwd())
    return binding


def create_failover_tab(herdr_cmd: list[str], label: str, workspace: Optional[str] = None, cwd: Optional[str] = None) -> Optional[str]:
    cmd = [*herdr_cmd, "tab", "create", "--label", label, "--no-focus"]
    if workspace:
        cmd += ["--workspace", str(workspace)]
    if cwd:
        cmd += ["--cwd", str(cwd)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except Exception:
        return None
    pane_id = _extract_pane_id(proc.stdout) or _extract_pane_id(proc.stderr)
    if pane_id:
        return pane_id
    for p in get_all_herdr_panes(herdr_cmd):
        if p.get("label") == label or p.get("name") == label:
            pid = p.get("pane_id")
            if pid:
                return pid
    return None


def build_start_command_string(binary: str, start_args: list[str]) -> str:
    args = [binary] + list(start_args)
    if sys.platform.startswith("win32"):
        return subprocess.list2cmdline(args)
    return shlex.join(args)


def run_cli_in_pane(herdr_cmd: list[str], pane_id: str, start_command: str) -> bool:
    try:
        proc = subprocess.run([*herdr_cmd, "pane", "run", pane_id, start_command], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return proc.returncode == 0
    except Exception:
        return False


def send_prompt_to_pane(herdr_cmd: list[str], pane_id: str, prompt: str) -> bool:
    try:
        r1 = subprocess.run([*herdr_cmd, "pane", "send-text", pane_id, prompt], capture_output=True, text=True, encoding="utf-8", errors="replace")
        time.sleep(0.25)
        r2 = subprocess.run([*herdr_cmd, "pane", "send-keys", pane_id, "Enter"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        return r1.returncode == 0 and r2.returncode == 0
    except Exception:
        return False


def read_pane_output(herdr_cmd: list[str], pane_id: str, lines: int = 40) -> str:
    try:
        proc = subprocess.run([*herdr_cmd, "pane", "read", pane_id], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode == 0 and proc.stdout and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def wait_for_pane_ready(herdr_cmd: list[str], pane_id: str, cli_name: str, timeout: int = 90) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            pane_info = get_pane_info(herdr_cmd, pane_id)
            if not pane_info:
                time.sleep(2)
                continue
            if cli_name in ("cby", "codebuddy"):
                out = read_pane_output(herdr_cmd, pane_id, lines=20)
                if out:
                    return True
            else:
                if pane_info.get("agent_status") in ("idle", "working", "ready", "interactive"):
                    return True
                out = read_pane_output(herdr_cmd, pane_id, lines=20)
                if out:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


# ==============================================================================
# 交接 / 交还 Prompt 构造
# ==============================================================================

def format_worker_table(workers: list[dict[str, Any]]) -> str:
    if not workers:
        return "(无活跃 worker)"
    lines = [f"{'PANE_ID':<12} {'NAME':<16} {'STATUS':<10} {'CWD'}"]
    for w in workers:
        lines.append(
            f"{redact_secrets(str(w.get('pane_id', '-'))):<12} "
            f"{redact_secrets(str(w.get('name', '-'))):<16} "
            f"{redact_secrets(str(w.get('status', '-'))):<10} "
            f"{redact_secrets(str(w.get('cwd', '-')))}"
        )
    return "\n".join(lines)


def collect_worker_list(herdr_cmd: list[str], coordinator_pane_id: Optional[str]) -> list[dict[str, Any]]:
    workers: list[dict[str, Any]] = []
    for agent in get_all_herdr_agents(herdr_cmd):
        pid = agent.get("pane_id") or agent.get("id")
        if not pid:
            continue
        workers.append({
            "pane_id": pid,
            "name": agent.get("name") or agent.get("agent") or pid,
            "status": agent.get("agent_status") or agent.get("status") or "unknown",
            "cwd": agent.get("cwd") or agent.get("workdir") or "",
        })
    return workers


def build_handover_prompt(coordinator_pane_id: str, coordinator_cli_type: str, coordinator_last_output: str, worker_list: list[dict[str, Any]], unfinished_tasks: list[dict[str, Any]]) -> str:
    worker_table = format_worker_table(worker_list)
    task_lines = []
    for t in unfinished_tasks[:20]:
        task_lines.append(
            f"- [{redact_secrets(str(t.get('id', '?')))}] worker={redact_secrets(str(t.get('worker', '-')))} {redact_secrets(str(t.get('description', '')))[:120]}"
        )
    task_summary = "\n".join(task_lines) if task_lines else "(无)"
    last_output = sanitize_slice(coordinator_last_output, 3000) or "(未能读取到主控最近输出)"
    return (
        "## 主控失效自动接替通知\n\n"
        f"原主控 [{coordinator_pane_id}] ({coordinator_cli_type}) 因额度耗尽无法继续工作。\n"
        "你被自动拉起作为临时主控，请接替其完成以下工作。\n\n"
        "### 原主控最后状态（已脱敏切片）\n"
        f"{last_output}\n\n"
        "### 当前 Worker 列表\n"
        f"{worker_table}\n\n"
        "### 待完成的已登记任务\n"
        f"{task_summary}\n\n"
        "### 操作指南\n"
        "1. 使用 herdr-watch / herdr-quota 工具分配合适模型继续进行任务的开发\n"
        "2. 原主控额度恢复后，failover 系统会通知你交还\n"
        f"3. 交还时请先停止派发新任务，将进度摘要写入交接文件，再通过 herdr agent prompt 向原主控 [{coordinator_pane_id}] 发送完整进度摘要"
    )


def build_handback_prompt(coordinator_pane_id: str, backup_pane: str, handoff_file: str, epoch: str) -> str:
    return (
        "【主控恢复交还通知】原主控额度已恢复。请立即停止派发任何新任务，"
        f"将进度摘要写入交接文件：{handoff_file}\n"
        "文件内容必须是严格 JSON，且包含以下字段（逐字回显给定的 epoch/backup_pane/original_session）：\n"
        f'{{"epoch": "{epoch}", "backup_pane": "{backup_pane}", "original_session": "{coordinator_pane_id}", "stopped_dispatch": true, "summary": "<你的进度摘要>"}}\n'
        "写入后请回到空闲状态。随后通过 herdr agent prompt 向原主控 "
        f"[{coordinator_pane_id}] 发送完整进度摘要。"
    )


def build_recovery_notification(group: str, summary_path: str, summary_content: str) -> str:
    snippet = sanitize_slice(summary_content, 2000)
    return (
        f"Herdr Failover 通知：主控额度已恢复，临时主控已完成交还（交接文件 ACK 已确认）。\n"
        f"交接摘要文件路径：{summary_path}\n"
        f"交接摘要内容：\n{snippet}\n"
        f"请接收临时主控进度并继续后续工作。"
    )


# ==============================================================================
# 转接 herdr-watch 监听
# ==============================================================================

def transfer_watch_listeners(group: str, old_coord: str, new_coord_pane_id: str, logger: logging.Logger) -> int:
    transferred = 0
    try:
        for task in list_all_tasks(group_filter=group, active_only=True):
            if task.get("coordinator") == old_coord or task.get("coordinator_pane_id") == old_coord:
                task["coordinator"] = new_coord_pane_id
                task["coordinator_pane_id"] = new_coord_pane_id
                save_task_state(task)
                transferred += 1
                logger.info(f"[TRANSFER] 已转接 herdr-watch 监听 worker [{task.get('worker')}] -> [{new_coord_pane_id}]")
    except Exception as exc:
        logger.warning(f"[TRANSFER] 转接 herdr-watch 监听异常: {exc}")
        return -1
    return transferred


# ==============================================================================
# 交还 ACK 校验与备用 idle 确认
# ==============================================================================

def validate_handoff_ack(handoff_file: str, epoch: str, backup_pane: str, coord_pane_id: str, min_mtime: float) -> tuple[bool, str]:
    if not os.path.exists(handoff_file):
        return False, ""
    try:
        mtime = os.path.getmtime(handoff_file)
        if mtime < min_mtime:
            return False, ""
        with open(handoff_file, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception:
        return False, ""
    if not isinstance(data, dict):
        return False, ""
    if data.get("epoch") != epoch:
        return False, ""
    if data.get("backup_pane") != backup_pane:
        return False, ""
    if data.get("original_session") != coord_pane_id:
        return False, ""
    if data.get("stopped_dispatch") is not True:
        return False, ""
    summary = data.get("summary")
    if not summary or not str(summary).strip():
        return False, ""
    return True, str(summary)


def confirm_backup_idle(herdr_cmd: list[str], backup_pane: str, logger: Optional[logging.Logger] = None) -> bool:
    info = get_agent_info(herdr_cmd, backup_pane)
    status = info.get("status", "unknown")
    if status in ("idle", "done"):
        return True
    if status != "unknown":
        return False
    pane = get_pane_info(herdr_cmd, backup_pane)
    pane_status = pane.get("agent_status") or pane.get("status")
    if pane_status in ("idle", "ready", "interactive", "done"):
        return True
    if logger:
        logger.info("[HANDBACK] 备用主控状态未知且 pane 级未确认 idle，不放行。")
    return False


# ==============================================================================
# 消息持久化与去重
# ==============================================================================

def record_message(state: dict[str, Any], message_id: str, target: str, content: str) -> bool:
    messages = state.get("messages", [])
    if any(m.get("id") == message_id for m in messages):
        return False
    messages.append({"id": message_id, "target": target, "content": redact_secrets(content)[:500], "sent_at": time.time(), "sent_at_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    state["messages"] = messages[-100:]
    return True


def message_id_for(kind: str, target: str, content: str) -> str:
    return hashlib.sha256(f"{kind}|{target}|{content}".encode("utf-8", "replace")).hexdigest()[:16]


# ==============================================================================
# 恢复通知送达
# ==============================================================================

def notify_original(herdr_cmd: list[str], coordinator: str, pane_id: Optional[str], message: str, logger: logging.Logger) -> bool:
    try:
        proc = subprocess.run(
            [*herdr_cmd, "agent", "prompt", coordinator, message, "--wait", "--timeout", "30000"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        ok = proc.returncode == 0
        if ok:
            try:
                data = json.loads(proc.stdout)
                if isinstance(data, dict) and (data.get("error") or data.get("success") is False):
                    ok = False
            except Exception:
                pass
        if ok:
            logger.info(f"[HANDBACK] 恢复通知已送达原主控 [{coordinator}]。")
            return True
        logger.warning(f"[HANDBACK] agent prompt 送达失败 (code={proc.returncode})，回退 pane 注入...")
    except Exception as exc:
        logger.warning(f"[HANDBACK] agent prompt 异常: {exc}，回退 pane 注入...")

    if pane_id:
        try:
            r1 = subprocess.run([*herdr_cmd, "pane", "send-text", pane_id, message], capture_output=True, text=True, encoding="utf-8", errors="replace")
            time.sleep(0.25)
            r2 = subprocess.run([*herdr_cmd, "pane", "send-keys", pane_id, "Enter"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            if r1.returncode == 0 and r2.returncode == 0:
                logger.info(f"[HANDBACK] 恢复通知通过 pane 回退送达原主控 [{coordinator}]。")
                return True
        except Exception as exc:
            logger.warning(f"[HANDBACK] pane 回退异常: {exc}")
    return False


# ==============================================================================
# 子命令实现
# ==============================================================================

def cmd_ps(args: argparse.Namespace) -> int:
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
    header = f"{'GROUP':<16} {'COORDINATOR':<16} {'STATUS':<22} {'BACKUP':<8} {'PID':<8} {'ELAPSED':<9} {'DETAIL'}"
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
        safe_print(f"{group:<16} {coordinator:<16} {status:<22} {backup:<8} {pid:<8} {elapsed_str:<9} {detail}")
    safe_print("=" * 120)
    safe_print(f"共计 {len(states)} 个 failover 守护实例。")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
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
        active = ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running")
        if s.get("status") in active and is_pid_alive(pid):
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


def cmd_manifest(args: argparse.Namespace) -> int:
    herdr_cmd = resolve_herdr_cmd()
    group = getattr(args, "group", None) or infer_group(None, "failover", herdr_cmd)
    work = load_unfinished_work(group, herdr_cmd)
    if getattr(args, "json", False):
        safe_print(json.dumps({"group": group, **work}, indent=2, ensure_ascii=False))
        return 0
    safe_print(f"分组 [{group}] 的已登记任务与待处理消息：")
    tasks = work.get("tasks", [])
    msgs = work.get("pending_messages", [])
    if not tasks and not msgs:
        safe_print("  (无已登记未完成任务 / 待处理消息，failover 不会触发切换)")
        return 0
    safe_print(f"  任务 ({len(tasks)}):")
    for t in tasks:
        safe_print(f"    - [{t.get('id')}] worker={t.get('worker', '-')} {t.get('description', '')}")
    safe_print(f"  待处理消息 ({len(msgs)}):")
    for m in msgs:
        safe_print(f"    - [{m.get('id')}] target={m.get('target', '-')} {m.get('snippet', '')}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    """herdr-failover config show/validate"""
    action = getattr(args, "config_action", "show")
    if action == "validate":
        user_path = get_user_config_path()
        if not user_path.exists():
            safe_print(f"[INFO] 未找到本机用户配置 {user_path}，将使用默认模板。")
            safe_print("[OK] 默认模板校验通过。")
            return 0
        cfg = load_config_file(user_path)
        ok, errs = validate_candidate_config(cfg) if cfg is not None else (False, ["JSON 解析失败"])
        if ok:
            safe_print(f"[OK] 用户配置校验通过: {user_path}")
            return 0
        safe_print(f"[FAIL] 用户配置校验失败: {user_path}")
        for e in errs:
            safe_print(f"  - {e}")
        return 1

    # show
    cfg, source = load_candidate_config()
    policy = cfg.get("selection_policy", "order")
    quota_mod, quota_cfg, _, observations, _ = _load_quota_context()
    now = time.time()
    safe_print(f"候选配置 (source={source}, schema_version={cfg.get('schema_version')}, selection_policy={policy}):")
    if getattr(args, "json", False):
        safe_print(json.dumps(cfg, indent=2, ensure_ascii=False))
        return 0
    ordered = sorted([c for c in cfg.get("candidates", [])], key=lambda c: c.get("order", 999))
    safe_print(f"{'ID':<12} {'CLI':<10} {'MODEL':<26} {'PROVIDER':<10} {'REASON':<8} {'EN':<4} {'ORDER':<5} {'QUOTA':<18} {'映射'}")
    for c in ordered:
        commands = build_candidate_commands(c)
        if c.get("deprecated"):
            rep = c.get("replaced_by")
            mapped = f"DEPRECATED->{rep}" if rep else "DEPRECATED"
        else:
            mapped = "OK" if commands is not None else "BLOCKED"
        qstate = "unknown"
        matched_profile, _ = _match_quota_profile(quota_mod, quota_cfg, c)
        if matched_profile and quota_mod:
            qstate = quota_mod.quota_state(matched_profile, quota_cfg, observations, now).get("state", "unknown")
        safe_print(
            f"{str(c.get('id','')):<12} {str(c.get('cli','')):<10} {str(c.get('model','')):<26} "
            f"{str(c.get('provider') or '-')[:9]:<10} {str(c.get('reasoning') or '-')[:7]:<8} "
            f"{'yes' if c.get('enabled', True) else 'no':<4} {str(c.get('order','')):<5} {qstate[:17]:<18} {mapped}"
        )
    return 0


# ==============================================================================
# 核心状态机守护
# ==============================================================================

def cmd_start(args: argparse.Namespace) -> int:
    herdr_cmd = resolve_herdr_cmd()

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

    existing = list_failover_states()
    for s in existing:
        active = ("monitoring", "coordinator_down", "failover_active", "recovery_detected", "handback", "running")
        if s.get("status") in active:
            old_pid = s.get("pid", 0)
            if is_pid_alive(old_pid):
                if not getattr(args, "force", False):
                    safe_print("[CONFLICT] 已存在正在运行的 failover 守护实例！")
                    safe_print(f"   Group: {s.get('group')} | Coordinator: {s.get('coordinator')} | PID: {old_pid} | 状态: {s.get('status')}")
                    safe_print("操作提示：")
                    safe_print("   - 查看状态:   herdr-failover ps")
                    safe_print("   - 查看日志:   herdr-failover logs -f")
                    safe_print(f"   - 停止旧实例: herdr-failover stop {s.get('coordinator')}")
                    safe_print("   - 强制覆盖:   在启动命令末尾追加 --force")
                    return 2
                else:
                    safe_print(f"[WARN] 检测到活跃 failover 实例 (PID {old_pid})，因指定 --force，正在强制终止并重启...")
                    kill_pid(old_pid)
            else:
                safe_print(f"[INFO] 检测到残留陈旧记录 (PID {old_pid} 已退出)，自动清理并接管。")

    if args.daemon:
        filtered_args = []
        for a in sys.argv[1:]:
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
        py_flags = ["-B"] if sys.dont_write_bytecode else []
        cmd = [python_bin, *py_flags, script_abs, *daemon_cmd_args]
        if sys.platform.startswith("win32"):
            CREATE_NO_WINDOW = 0x08000000
            proc = subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            proc = subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        safe_print(f"[OK] Herdr Failover 已在后台静默运行 (PID: {proc.pid})")
        safe_print(f"   Coordinator: {final_coord}")
        safe_print(f"   分组 (Group):  {group}")
        safe_print(f"   检测间隔:     {args.check_interval}s | 恢复探活间隔: {args.probe_interval}s")
        safe_print(f"   模式:         {'dry-run（仅诊断，不实际接管）' if args.dry_run else 'execute（实际接管）'}")
        safe_print(f"   隔离日志:     {log_file}")
        safe_print(f"   看板命令:     herdr-failover ps")
        safe_print(f"   日志跟踪:     herdr-failover logs -f")
        return 0

    logger = setup_logger(log_file)
    lock_fh = acquire_failover_lock(logger=logger)
    if lock_fh is None:
        logger.error("无法获取全局互斥锁，可能存在另一个正在运行的 failover 实例，本次启动终止。")
        return 2
    try:
        return _run_failover_loop(args, herdr_cmd, final_coord, coord_pane_id, group, log_file, logger)
    finally:
        release_failover_lock(lock_fh)


def _run_failover_loop(args, herdr_cmd, final_coord, coord_pane_id, group, log_file, logger) -> int:
    start_time = time.time()
    current_pid = os.getpid()
    dry_run = bool(getattr(args, "dry_run", True))

    logger.info("=" * 80)
    logger.info(f"Herdr Failover 启动 | Coordinator: [{final_coord}] | Group: [{group}] | mode: {'dry-run' if dry_run else 'execute'}")
    logger.info("=" * 80)

    coord_cli_type = getattr(args, "coordinator_cli_type", None)
    coord_model = getattr(args, "coordinator_model", None)
    coord_provider = getattr(args, "coordinator_provider", None)
    coord_reasoning = getattr(args, "coordinator_reasoning", None)

    coordinator_probe = build_coordinator_probe_spec(coord_cli_type, coord_model, coord_provider, coord_reasoning)
    if coordinator_probe is None:
        diag = diagnose_coordinator_probe(coord_cli_type, coord_model, coord_provider, coord_reasoning)
        logger.warning(f"[RECOVERY] {diag}，原主控额度恢复后不会被自动唤醒。")

    cfg, cfg_source = load_candidate_config()

    state: dict[str, Any] = {
        "task_id": f"{group}__failover",
        "coordinator": final_coord,
        "coordinator_pane_id": coord_pane_id or (final_coord if is_pane_id_format(final_coord) else ""),
        "coordinator_cli_type": coord_cli_type,
        "coordinator_model": coord_model,
        "coordinator_provider": coord_provider,
        "coordinator_reasoning": coord_reasoning,
        # 原主控配置快照（用于恢复探活与诊断，不默认全局 model_provider）
        "coordinator_snapshot": {
            "cli_type": coord_cli_type,
            "model": coord_model,
            "provider": coord_provider,
            "reasoning": coord_reasoning,
        },
        "coordinator_probe": coordinator_probe,
        "group": group,
        "pid": current_pid,
        "status": "monitoring",
        "dry_run": dry_run,
        "baselined": False,
        "start_time": start_time,
        "start_time_iso": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "check_interval": args.check_interval,
        "probe_interval": args.probe_interval,
        "log_file": log_file,
        "backup_cli": None,
        "seen_events": [],
        "exhausted_backups": [],
        "backup_baselined": False,
        "messages": [],
        "candidates": cfg.get("candidates", []),
        "selection_policy": getattr(args, "selection_policy", None) or cfg.get("selection_policy", "order"),
        "quota_task": getattr(args, "quota_task", None) or cfg.get("quota_task", "implement"),
        "quota_difficulty": getattr(args, "quota_difficulty", None) or cfg.get("quota_difficulty", "complex"),
        "config_source": cfg_source,
        "config_version": cfg.get("schema_version", SCHEMA_VERSION),
        "config_fingerprint": config_fingerprint(cfg),
        "result_message": "",
        "detail": "",
    }
    save_failover_state(state)

    consecutive_recovery_success = 0

    while True:
        live_state = load_failover_state(group)
        if live_state and live_state.get("status") in ("killed", "stopped"):
            logger.info("检测到外部停止指令，failover 守护退出。")
            state["status"] = "stopped"
            save_failover_state(state)
            return 0

        # ----------------------------------------------------------------------
        # MONITORING
        # ----------------------------------------------------------------------
        if state.get("status") == "monitoring":
            # 安全点：重载候选配置（仅在 monitoring 应用；运行中接管快照不受影响，交还中不热切换）
            cfg, cfg_source = load_candidate_config()
            fp = config_fingerprint(cfg)
            if fp != state.get("config_fingerprint"):
                state["config_fingerprint"] = fp
                state["config_source"] = cfg_source
                state["config_version"] = cfg.get("schema_version", SCHEMA_VERSION)
                state["candidates"] = cfg.get("candidates", [])
                state["config_reloaded_at"] = time.time()
                logger.info(f"[CONFIG] 重载候选配置 (source={cfg_source}, version={cfg.get('schema_version')}, 候选数={len(state['candidates'])})")

            state["detail"] = f"监控主控中（每 {args.check_interval}s 检测一次）"
            save_failover_state(state)

            coord_output = read_agent_output(herdr_cmd, final_coord, lines=50)
            coord_info = get_agent_info(herdr_cmd, final_coord)
            coord_status = coord_info.get("status", "unknown")
            coord_cli_type = state.get("coordinator_cli_type") or infer_worker_cli_type(final_coord, group, coord_output, coord_info)
            state["coordinator_status"] = coord_status

            event = classify_event(coord_output)

            # 首次读取作为基线：现存额度耗尽视为历史错误，标记已见，绝不触发（防首次历史错误）
            if not state.get("baselined"):
                if event and event["class"] == EVENT_QUOTA_EXHAUSTED:
                    identity = f"{state.get('coordinator_pane_id') or final_coord}|{coord_cli_type}|{group}"
                    fp = event_fingerprint(identity, event["class"], event["reason"])
                    mark_event_seen(state, fp)
                    logger.info(f"[MONITORING] 首次基线：现存额度耗尽视为历史错误，不触发 (fingerprint={fp})。")
                state["baselined"] = True
                save_failover_state(state)
                time.sleep(args.check_interval)
                continue

            identity = f"{state.get('coordinator_pane_id') or final_coord}|{coord_cli_type}|{group}"
            has_work = has_unfinished_work(group, herdr_cmd)

            if event is None:
                # 通道恢复正常，重置持续故障跟踪
                state.pop("service_fault", None)
                save_failover_state(state)
                time.sleep(args.check_interval)
                continue

            event_class = event["class"]
            reason = event["reason"]
            fingerprint = event_fingerprint(identity, event_class, reason)

            trigger = False
            trigger_reason = reason
            down_trigger_class = event_class

            if event_class == EVENT_QUOTA_EXHAUSTED:
                if not has_work:
                    mark_event_seen(state, fingerprint)
                    state["detail"] = f"检测到额度耗尽但无已登记任务，不切换 ({reason})"
                    logger.info(f"[MONITORING] 额度耗尽 ({reason})，但无已登记任务，不切换。")
                elif not is_new_event(state, fingerprint):
                    state["detail"] = f"历史错误不触发 ({reason})"
                    logger.info(f"[MONITORING] 额度耗尽为历史/重复指纹 ({fingerprint})，不重复触发。")
                else:
                    trigger = True
                    logger.warning(f"[MONITORING] 检测到主控额度耗尽 ({reason})，且存在已登记任务，进入二次确认...")

            else:  # 429 短限流 / 503 临时故障：仅持续故障确证通道阻断才切换（区别短波动）
                sf = state.get("service_fault") or {}
                if sf.get("fingerprint") == fingerprint:
                    sf["count"] = int(sf.get("count", 0)) + 1
                    sf["last_seen"] = time.time()
                    sf["duration"] = time.time() - float(sf.get("first_seen", time.time()))
                else:
                    sf = {"fingerprint": fingerprint, "class": event_class, "reason": reason,
                          "first_seen": time.time(), "last_seen": time.time(), "count": 1, "duration": 0.0}
                state["service_fault"] = sf

                window = int(getattr(args, "service_fault_window", 600))
                probes = int(getattr(args, "service_fault_probes", 3))
                sustained = sf["count"] >= probes and sf["duration"] >= window

                if sustained and has_work and is_new_event(state, fingerprint):
                    trigger = True
                    trigger_reason = f"{reason}（持续 {format_duration(sf['duration'])} / {sf['count']} 次，通道阻断）"
                    logger.warning(f"[MONITORING] 429/503 持续故障确证（窗口 {window}s / {probes} 次），判定通道阻断，进入二次确认...")
                elif sustained and not has_work:
                    mark_event_seen(state, fingerprint)
                    logger.info(f"[MONITORING] 429/503 持续故障但无已登记任务，不切换。")
                elif sustained:
                    logger.info(f"[MONITORING] 429/503 持续故障为历史/重复指纹，不重复触发。")
                else:
                    state["detail"] = f"临时异常 ({reason})，持续 {sf['count']}/{probes} 次 {format_duration(sf['duration'])}，未达阈值，不切换"
                    logger.info(f"[MONITORING] 429/503 短波动 ({reason})，持续 {sf['count']}/{probes} 次，未达阈值，不切换。")

            if trigger:
                mark_event_seen(state, fingerprint)
                state["status"] = "coordinator_down"
                state["detail"] = f"首次检测到故障 ({trigger_reason})，等待二次确认"
                state["down_event"] = event
                state["down_trigger_class"] = down_trigger_class
                state["down_first_detect_time"] = time.time()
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
            trigger_class = state.get("down_trigger_class", EVENT_QUOTA_EXHAUSTED)
            state["detail"] = "二次确认主控故障中..."
            save_failover_state(state)

            coord_output = read_agent_output(herdr_cmd, final_coord, lines=100)
            event = classify_event(coord_output)

            if trigger_class == EVENT_QUOTA_EXHAUSTED:
                confirmed = event is not None and event["class"] == EVENT_QUOTA_EXHAUSTED
            else:
                confirmed = event is not None and event["class"] in (EVENT_RATE_LIMIT_SHORT, EVENT_SERVICE_UNAVAILABLE)

            if not confirmed:
                logger.info("[COORDINATOR_DOWN] 二次检测未复现故障，判定为误判，返回监控状态。")
                state["status"] = "monitoring"
                state["detail"] = "二次确认未复现，恢复监控"
                state.pop("down_event", None)
                state.pop("down_trigger_class", None)
                save_failover_state(state)
                continue

            reason = event["reason"] if event else state.get("down_event", {}).get("reason", "通道阻断")
            logger.warning(f"[COORDINATOR_DOWN] 二次确认主控故障 ({reason})，开始收集上下文...")

            workers = collect_worker_list(herdr_cmd, coord_pane_id)
            last_output = read_agent_output(herdr_cmd, final_coord, lines=100)
            unfinished = load_unfinished_work(group, herdr_cmd).get("tasks", [])

            state["workers"] = workers
            state["last_output"] = sanitize_slice(last_output, 3000)
            state["unfinished_tasks"] = unfinished
            state["down_confirmed_time"] = time.time()
            state["status"] = "failover_active"
            state["detail"] = f"主控额度耗尽已确认 ({event['reason']})，准备拉起备用 CLI"
            save_failover_state(state)

            logger.info(f"[CONTEXT] 收集到 {len(workers)} 个 worker，{len(unfinished)} 个未完成任务。")

            if dry_run:
                logger.warning("[DRY-RUN] 已确认主控额度耗尽，但当前为 dry-run 模式，不实际拉起备用 CLI。如需实际接管请使用 --execute 重启守护。")
                state["status"] = "monitoring"
                state["detail"] = "dry-run：已诊断额度耗尽但不实际接管（用 --execute 启用接管）"
                state["result_message"] = f"dry-run 诊断：主控额度耗尽 ({event['reason']})，未实际接管"
                save_failover_state(state)
                time.sleep(args.probe_interval)
                continue
            continue

        # ----------------------------------------------------------------------
        # FAILOVER_ACTIVE：按配置顺序拉起候选，注入交接 Prompt
        # ----------------------------------------------------------------------
        if state.get("status") == "failover_active":
            backup_cli = state.get("backup_cli")
            if not backup_cli:
                coord_cli_type = state.get("coordinator_cli_type") or infer_worker_cli_type(final_coord, group)
                policy = state.get("selection_policy", "order")
                exclude_ids = tuple(state.get("exhausted_backups", []))
                quota_cfg_path = getattr(args, "quota_config", None)
                quota_st_path = getattr(args, "quota_state", None)
                logger.warning(f"[FAILOVER_ACTIVE] 按策略 ({policy}) 选择候选 CLI（排除原主控自身，失败顺序降级）...")
                try:
                    sig = inspect.signature(select_backup_cli)
                    supports_kwargs = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "selection_policy"
                        for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    supports_kwargs = False
                if supports_kwargs and (policy != "order" or exclude_ids or quota_cfg_path or quota_st_path):
                    selected, commands = select_backup_cli(
                        state.get("candidates", []),
                        coord_cli_type,
                        logger,
                        selection_policy=policy,
                        quota_config_path=quota_cfg_path,
                        quota_state_path=quota_st_path,
                        exclude_ids=exclude_ids,
                        record_quota=True,
                        task=state.get("quota_task", "implement"),
                        difficulty=state.get("quota_difficulty", "complex"),
                    )
                else:
                    selected, commands = select_backup_cli(state.get("candidates", []), coord_cli_type, logger)
                if selected is None or commands is None:
                    state["detail"] = "所有候选均不可用，等待下一周期重试"
                    state["result_message"] = "候选 CLI 全部不可用，failover 接替暂未完成"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                label = f"failover-{selected['id']}"
                binding = get_coordinator_binding(herdr_cmd, final_coord, coord_pane_id)
                logger.info(f"[FAILOVER_ACTIVE] 在新 Tab 中拉起候选 [{selected['id']}] (label: {label}, cwd: {binding.get('cwd')})...")
                pane_id = create_failover_tab(herdr_cmd, label, workspace=binding.get("workspace"), cwd=binding.get("cwd"))
                if not pane_id:
                    logger.error("[FAILOVER_ACTIVE] 创建 failover Tab 失败，无法获取 pane_id，等待重试...")
                    state["detail"] = "创建 failover Tab 失败，等待重试"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                start_command = build_start_command_string(commands["binary"], commands["start_args"])
                logger.info(f"[FAILOVER_ACTIVE] 新 Tab pane_id: [{pane_id}]，拉起 CLI [{selected['id']}]...")
                if not run_cli_in_pane(herdr_cmd, pane_id, start_command):
                    logger.warning(f"[FAILOVER_ACTIVE] 在 pane [{pane_id}] 中拉起 CLI 失败，等待重试...")
                    state["detail"] = "拉起候选 CLI 失败，等待重试"
                    save_failover_state(state)
                    time.sleep(args.probe_interval)
                    continue

                if not wait_for_pane_ready(herdr_cmd, pane_id, selected["cli"], timeout=90):
                    logger.error("[FAILOVER_ACTIVE] 候选 CLI 未在预期时间内就绪，不算接管，回退监控。")
                    state["status"] = "monitoring"
                    state["detail"] = "候选 CLI 未就绪，不算接管，回退监控"
                    save_failover_state(state)
                    time.sleep(args.check_interval)
                    continue

                prompt = build_handover_prompt(
                    coordinator_pane_id=state.get("coordinator_pane_id") or final_coord,
                    coordinator_cli_type=state.get("coordinator_cli_type", "generic"),
                    coordinator_last_output=state.get("last_output", ""),
                    worker_list=state.get("workers", []),
                    unfinished_tasks=state.get("unfinished_tasks", []),
                )
                logger.info("[FAILOVER_ACTIVE] 注入交接 Prompt (send-text + send-keys enter)...")
                if not send_prompt_to_pane(herdr_cmd, pane_id, prompt):
                    logger.error("[FAILOVER_ACTIVE] 交接 Prompt 注入失败，不算接管，回退监控。")
                    state["status"] = "monitoring"
                    state["detail"] = "交接 Prompt 注入失败，不算接管，回退监控"
                    save_failover_state(state)
                    time.sleep(args.check_interval)
                    continue

                backup_cli = {
                    "name": selected["id"],
                    "model": selected.get("model", ""),
                    "cli": selected.get("cli", ""),
                    "pane_id": pane_id,
                    "label": label,
                }
                state["backup_cli"] = backup_cli
                state["backup_launch_time"] = time.time()
                state["handback_epoch"] = uuid.uuid4().hex

                transferred = transfer_watch_listeners(group, final_coord, pane_id, logger)
                state["transferred_watch_listeners"] = transferred

                mid = message_id_for("handover", pane_id, prompt)
                if record_message(state, mid, pane_id, prompt):
                    logger.info(f"[FAILOVER_ACTIVE] 交接 Prompt 已注入临时主控 [{selected['id']}]@{pane_id}。")

                state["result_message"] = f"已拉起临时主控 {selected['id']}@{pane_id}"
                state["detail"] = f"临时主控 {selected['id']}@{pane_id} 已接管，进入恢复探活阶段"
                state["status"] = "recovery_detected"
                state["backup_baselined"] = False
                state["next_probe_time"] = time.time() + args.probe_interval
                state["probe_count"] = 0
                save_failover_state(state)
                continue

            state["status"] = "recovery_detected"
            state["next_probe_time"] = time.time() + args.probe_interval
            save_failover_state(state)
            continue

        # ----------------------------------------------------------------------
        # RECOVERY_DETECTED
        # ----------------------------------------------------------------------
        if state.get("status") == "recovery_detected":
            backup_cli_info = state.get("backup_cli") or {}
            backup_pane = backup_cli_info.get("pane_id")
            if backup_pane and backup_pane != final_coord:
                b_output = read_agent_output(herdr_cmd, backup_pane, lines=50)
                b_event = classify_event(b_output)
                b_identity = f"{backup_pane}|{backup_cli_info.get('cli', 'generic')}|{group}"
                if not state.get("backup_baselined"):
                    if b_event and b_event["class"] == EVENT_QUOTA_EXHAUSTED:
                        mark_event_seen(state, event_fingerprint(b_identity, b_event["class"], b_event["reason"]))
                    state["backup_baselined"] = True
                elif b_event and b_event["class"] == EVENT_QUOTA_EXHAUSTED:
                    b_fp = event_fingerprint(b_identity, b_event["class"], b_event["reason"])
                    if is_new_event(state, b_fp):
                        mark_event_seen(state, b_fp)
                        if has_unfinished_work(group, herdr_cmd):
                            logger.warning(
                                f"[RECOVERY_DETECTED] 临时主控 [{backup_cli_info.get('name')}] 额度耗尽 ({b_event['reason']})，"
                                "且存在已登记任务，记录冷却并切换下一个候选..."
                            )
                            quota_mod, quota_cfg, quota_store, _, _ = _load_quota_context(
                                getattr(args, "quota_config", None), getattr(args, "quota_state", None),
                            )
                            matched_prof, _ = _match_quota_profile(
                                quota_mod, quota_cfg, {"id": backup_cli_info.get("name"), **backup_cli_info},
                            )
                            if quota_mod and quota_store and matched_prof:
                                try:
                                    quota_mod.record_limit(quota_store, matched_prof, time.time() + 1800, scope="unknown")
                                except Exception:
                                    pass
                            exhausted = list(state.get("exhausted_backups", []))
                            if backup_cli_info.get("name"):
                                exhausted.append(str(backup_cli_info["name"]))
                            state["exhausted_backups"] = exhausted
                            state["backup_cli"] = None
                            state["status"] = "failover_active"
                            state["detail"] = f"临时主控 [{backup_cli_info.get('name')}] 额度耗尽，切换替代候选"
                            save_failover_state(state)
                            continue
                        logger.info(
                            f"[RECOVERY_DETECTED] 临时主控 [{backup_cli_info.get('name')}] 额度耗尽，但无已登记未完成任务，不切换。"
                        )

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
            logger.info(f"[RECOVERY_DETECTED] 第 {probe_count} 次探活原主控 [{final_coord}]...")

            recovered = probe_coordinator_recovery(state.get("coordinator_probe"), logger=logger)

            if recovered:
                consecutive_recovery_success += 1
                logger.info(f"[RECOVERY_DETECTED] 探活成功 ({consecutive_recovery_success}/2)，等待 30s 二次确认...")
                if consecutive_recovery_success >= 2:
                    logger.info("[RECOVERY_DETECTED] 原主控额度已连续 2 次探活成功，确认恢复，进入交还阶段。")
                    state["status"] = "handback"
                    state["detail"] = "原主控额度已恢复，等待临时主控交还 ACK"
                    save_failover_state(state)
                    continue
                state["next_probe_time"] = time.time() + 30
                save_failover_state(state)
                time.sleep(1)
                continue
            else:
                consecutive_recovery_success = 0
                logger.info(f"[RECOVERY_DETECTED] 第 {probe_count} 次探活未通过，原主控额度仍未恢复。")
                state["next_probe_time"] = time.time() + max(args.probe_interval, 15)
                save_failover_state(state)
                time.sleep(min(args.check_interval, 15))
                continue

        # ----------------------------------------------------------------------
        # HANDBACK
        # ----------------------------------------------------------------------
        if state.get("status") == "handback":
            backup_cli = state.get("backup_cli") or {}
            backup_pane = backup_cli.get("pane_id")
            backup_name = backup_cli.get("name", "临时主控")
            coord_id = state.get("coordinator_pane_id") or final_coord
            epoch = state.get("handback_epoch") or uuid.uuid4().hex
            state["handback_epoch"] = epoch
            handoff_file = str(get_handoff_file(group, epoch))
            state["handoff_file"] = handoff_file
            if not state.get("handback_start_time"):
                state["handback_start_time"] = time.time()

            if not state.get("ack_obtained"):
                logger.info(f"[HANDBACK] 向临时主控 [{backup_name}] 发送交还指令（停止派发 + 写交接文件 epoch={epoch[:8]}）...")
                handback_prompt = build_handback_prompt(coord_id, backup_pane or "", handoff_file, epoch)
                sent = send_prompt_to_pane(herdr_cmd, backup_pane, handback_prompt) if backup_pane else False
                if not sent:
                    logger.error("[HANDBACK] 交还指令送达失败，不唤醒原主控，进入可重试等待。")
                    state["status"] = "handback_pending"
                    state["detail"] = "交还指令送达失败，不唤醒原主控，等待重试"
                    state["next_handback_retry"] = time.time() + args.check_interval
                    save_failover_state(state)
                    time.sleep(args.check_interval)
                    continue

                logger.info("[HANDBACK] 等待临时主控停止派发并写入唯一 epoch 交接文件 ACK...")
                wait_start = time.time()
                ack_ok = False
                summary = ""
                while time.time() - wait_start < args.handback_timeout:
                    ack_ok, summary = validate_handoff_ack(handoff_file, epoch, backup_pane or "", coord_id, min_mtime=state["handback_start_time"])
                    if ack_ok and confirm_backup_idle(herdr_cmd, backup_pane, logger):
                        break
                    ack_ok = False
                    time.sleep(5)

                if not ack_ok:
                    logger.error("[HANDBACK] 临时主控未在超时内完成交还 ACK，为防双主控冲突，不唤醒原主控，进入待确认状态。")
                    state["status"] = "handback_failed"
                    state["detail"] = "临时主控未 ACK，未唤醒原主控（防双主控），等待诊断"
                    state["result_message"] = "交还超时未获 ACK，原主控未唤醒，需人工诊断"
                    save_failover_state(state)
                    return 1

                state["ack_obtained"] = True
                state["handover_summary"] = sanitize_slice(summary, 2000)
                save_failover_state(state)

            # 阶段 1：先转回 watch（持久化成功标记；避免先 notify 再转回导致重复唤醒）
            if not state.get("handback_watch_transferred"):
                transfer_back = transfer_watch_listeners(group, backup_pane or "", coord_id, logger) >= 0
                if not transfer_back:
                    logger.warning("[HANDBACK] watch 未转回，进入可重试等待（不通知原主控）。")
                    state["status"] = "handback_pending"
                    state["detail"] = "watch 未转回，等待重试"
                    state["next_handback_retry"] = time.time() + args.check_interval
                    save_failover_state(state)
                    time.sleep(args.check_interval)
                    continue
                state["handback_watch_transferred"] = True
                save_failover_state(state)
                logger.info("[HANDBACK] watch 已转回原主控。")

            # 阶段 2：向原主控发送一次恢复通知（持久化成功标记 + 消息 id 去重）
            if not state.get("handback_notified"):
                summary = state.get("handover_summary", "")
                recovery_msg = build_recovery_notification(group, handoff_file, summary)
                mid = message_id_for("recovery", final_coord, recovery_msg)
                notify_ok = notify_original(herdr_cmd, final_coord, coord_id, recovery_msg, logger)
                if not notify_ok:
                    logger.warning("[HANDBACK] 恢复通知未送达，进入可重试等待（不结束）。")
                    state["status"] = "handback_pending"
                    state["detail"] = "恢复通知未送达，等待重试"
                    state["next_handback_retry"] = time.time() + args.check_interval
                    save_failover_state(state)
                    time.sleep(args.check_interval)
                    continue
                state["handback_notified"] = True
                state["handback_notify_message_id"] = mid
                record_message(state, mid, final_coord, recovery_msg)  # 成功消息 id 持久化去重
                save_failover_state(state)

            state["status"] = "exited"
            state["detail"] = "交还完成（ACK 已确认 + watch 已转回 + 恢复通知送达），守护退出"
            state["result_message"] = f"已交还：原主控 [{final_coord}] 已恢复，临时主控 [{backup_name}] 已停止派发并完成交接文件 ACK"
            state["end_time"] = time.time()
            save_failover_state(state)
            logger.info("=" * 80)
            logger.info(f"[HANDBACK] 交还完成。原主控 [{final_coord}] 已恢复，failover 守护正常退出。")
            logger.info("=" * 80)
            return 0

        # ----------------------------------------------------------------------
        # handback_pending：交还各步骤失败后的重试
        # ----------------------------------------------------------------------
        if state.get("status") == "handback_pending":
            retry_at = state.get("next_handback_retry", 0)
            if time.time() < retry_at:
                time.sleep(min(args.check_interval, 15))
                continue
            state["status"] = "handback"
            save_failover_state(state)
            continue

        # ----------------------------------------------------------------------
        # EXIT 或异常状态
        # ----------------------------------------------------------------------
        if state.get("status") in ("exited", "killed", "stopped", "error", "handback_failed"):
            logger.info(f"failover 守护退出 (状态: {state.get('status')})。")
            return 0 if state.get("status") != "handback_failed" else 1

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
        description="Herdr Failover: 主控 Coordinator 额度耗尽时的自动接替与交还守护进程（安全加固版）",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="子命令")

    p_ps = subparsers.add_parser("ps", aliases=["list"], help="列出 failover 守护实例")
    p_ps.add_argument("-g", "--group", help="按分组过滤")
    p_ps.add_argument("-a", "--all", action="store_true", help="显示包含已退出/陈旧的历史记录")
    p_ps.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_stop = subparsers.add_parser("stop", aliases=["kill"], help="停止 failover 守护进程")
    p_stop.add_argument("coordinator", nargs="?", help="被监控的主控 pane_id（可选，缺省停止全部）")
    p_stop.add_argument("-g", "--group", help="按分组过滤")

    p_logs = subparsers.add_parser("logs", help="查看 failover 日志")
    p_logs.add_argument("-g", "--group", help="按分组过滤")
    p_logs.add_argument("-n", "--lines", type=int, default=50, help="输出末尾行数 (默认 50)")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续跟踪日志输出 (类似 tail -f)")

    p_manifest = subparsers.add_parser("manifest", help="查看已登记任务 / 待处理消息")
    p_manifest.add_argument("-g", "--group", help="按分组过滤")
    p_manifest.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_register = subparsers.add_parser("register-task", help="登记一个未完成任务（供主控登记）")
    p_register.add_argument("task_id", help="任务唯一 ID")
    p_register.add_argument("-g", "--group", required=True, help="所属分组")
    p_register.add_argument("-w", "--worker", default="", help="关联 worker")
    p_register.add_argument("--description", default="", help="任务描述")

    p_deregister = subparsers.add_parser("deregister-task", help="注销一个已登记任务（完成/取消后调用）")
    p_deregister.add_argument("task_id", help="任务唯一 ID")
    p_deregister.add_argument("-g", "--group", required=True, help="所属分组")

    p_config = subparsers.add_parser("config", help="查看/校验候选配置")
    p_config.add_argument("config_action", nargs="?", default="show", choices=["show", "validate"], help="show 或 validate")
    p_config.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    p_start = subparsers.add_parser("start", help="启动 failover 后台守护")
    p_start.add_argument("-c", "--coordinator", required=True, help="被监控的主控 Agent 的 pane_id 或名称 (如 $HERDR_PANE_ID)")
    p_start.add_argument("-g", "--group", help="所属分组/Session/项目 (默认自动推断)")
    p_start.add_argument("--check-interval", type=int, default=45, help="检测间隔秒数 (默认 45 秒)")
    p_start.add_argument("--probe-interval", type=int, default=300, help="额度恢复探活间隔秒数 (默认 300 秒 = 5分钟)")
    p_start.add_argument("--handback-timeout", type=int, default=300, help="交还 ACK 等待超时秒数 (默认 300 秒)")
    p_start.add_argument("--coordinator-cli-type", help="显式注册原主控 CLI 类型 (cby/pi/agy/codex)，用于恢复探活")
    p_start.add_argument("--coordinator-model", help="显式注册原主控模型 ID，用于恢复探活（未注册则恢复探活 fail closed）")
    p_start.add_argument("--coordinator-provider", help="显式注册原主控 provider（如 custom/gemini），不默认全局 model_provider")
    p_start.add_argument("--coordinator-reasoning", help="显式注册原主控 reasoning 档位（如 high），未知档位 blocked")
    p_start.add_argument("--service-fault-window", type=int, default=600, help="429/503 持续故障判定窗口秒数 (默认 600 秒)")
    p_start.add_argument("--service-fault-probes", type=int, default=3, help="429/503 持续故障判定所需失败探针次数 (默认 3 次)")
    p_start.add_argument("--selection-policy", choices=["order", "quota"], help="候选选择策略（order 手动顺序兼容 / quota 能力与额度路由）")
    p_start.add_argument("--quota-config", type=Path, help="herdr-quota 配置文件路径")
    p_start.add_argument("--quota-state", type=Path, help="herdr-quota SQLite 状态库路径")
    p_start.add_argument("--quota-task", help="quota 路由任务类型（默认 implement）")
    p_start.add_argument("--quota-difficulty", choices=["light", "standard", "complex"], help="quota 路由任务难度（默认 complex）")
    p_start.add_argument("-d", "--daemon", "--background", action="store_true", help="以后台守护进程模式静默运行")
    p_start.add_argument("--force", action="store_true", help="强制覆盖已有的 failover 守护实例")
    p_start.add_argument("--log-file", help="自定义日志输出文件（默认按分组隔离自动存放）")
    p_start.add_argument("--dry-run", action="store_true", default=True, help="仅诊断不实际接管（默认开启，安全默认）")
    p_start.add_argument("--execute", "--takeover", action="store_false", dest="dry_run", help="实际启用接管（关闭 dry-run）")

    return parser


def main() -> int:
    parser = build_parser()
    known_subcommands = {"ps", "list", "stop", "kill", "logs", "manifest", "register-task", "deregister-task", "config", "start"}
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
    elif subcmd == "manifest":
        return cmd_manifest(args)
    elif subcmd == "config":
        return cmd_config(args)
    elif subcmd == "register-task":
        register_task(getattr(args, "group"), args.task_id, getattr(args, "worker", ""), getattr(args, "description", ""))
        safe_print(f"[OK] 已登记任务 [{args.task_id}] 到分组 [{args.group}]。")
        return 0
    elif subcmd == "deregister-task":
        removed = deregister_task(getattr(args, "group"), args.task_id)
        if removed:
            safe_print(f"[OK] 已注销任务 [{args.task_id}]（分组 [{args.group}]）。")
            return 0
        safe_print(f"[INFO] 任务 [{args.task_id}]（分组 [{args.group}]）不存在或已注销。")
        return 1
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

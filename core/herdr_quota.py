#!/usr/bin/env python3
"""Model routing and local quota observations for Herdr Toolkit."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any

from herdr_watch import find_cli_executable, get_base_dir


LEVELS = {"light": 1, "standard": 2, "complex": 3}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")
SCOPES = ("model", "account", "pool", "unknown")
SOURCES = ("manual", "provider", "watch", "probe")
CLI_NAMES = {"codebuddy": "cby", "codex": "cxd"}
CLI_ALIASES = {alias: cli for cli, alias in CLI_NAMES.items()}
# Initial policy tiers by task. Exact model IDs avoid guessing from a brand or suffix.
# Official docs / benchmarks verified:
# - gemini-4-hydrogen / carbon / neon: Google Gemini API docs (aistudio.google.com); cross-family numeric tie-break is provisional.
# - deepseek-v4.1-flash (DeepSeek-V4.1-Flash-1017) & deepseek-v4-pro (DeepSeek-V4-Pro-0813): DeepSeek API docs (api-docs.deepseek.com/updates).
# - gpt-6.2-sol / gpt-6.1-sol: OpenAI API/Codex docs (developers.openai.com); local provider availability & cross-family numeric comparison are provisional.
TASK_TYPES = ("read", "diagnose", "implement", "review")
BUILTIN_CAPABILITIES = {
    "gemini-4-hydrogen-low": (1, 1, 1, 1),
    "gemini-4-hydrogen-medium": (2, 2, 2, 2),
    "gemini-4-hydrogen": (2, 2, 2, 2),
    "gemini-4-hydrogen-high": (2, 2, 2, 2),
    "gemini-4-hydrogen-xhigh": (2, 2, 2, 2),
    "gemini-4-argon-low": (1, 1, 1, 1),
    "gemini-4-argon-medium": (2, 1, 1, 1),
    "gemini-4-argon-high": (2, 2, 2, 2),
    "deepseek-v4.1-flash": (2, 1, 1, 1),
    "deepseek-v4-flash-0731": (2, 1, 1, 1),
    "deepseek-flash": (2, 1, 1, 1),
    "deepseek-v4-pro": (3, 3, 3, 3),
    "deepseek-v4-pro-0813": (3, 3, 3, 3),
    "glm-5.2": (2, 2, 2, 2),
    "glm-5.3": (2, 2, 2, 2),
    "glm-5.3-flash": (2, 1, 1, 1),
    "gpt-6.2-sol": (3, 3, 3, 3),
    "gpt-6.1-sol": (3, 3, 3, 3),
    "gemini-4-carbon": (3, 3, 3, 3),
    "gemini-4-carbon-low": (2, 2, 2, 2),
    "gemini-4-carbon-medium": (2, 2, 2, 2),
    "gemini-4-carbon-high": (3, 3, 3, 3),
    "gemini-4-neon": (3, 3, 3, 3),
    "gemini-4-neon-low": (2, 2, 2, 2),
    "gemini-4-neon-medium": (2, 2, 2, 2),
    "gemini-4-neon-high": (3, 3, 3, 3),
    "gemini-4-neon-xhigh": (3, 3, 3, 3),
    "claude-opus-4-6-thinking": (3, 3, 3, 3),
    "claude-sonnet-4-6": (2, 2, 2, 2),
    "gemini-3.8-flash": (2, 1, 1, 1),
    "gemini-3.8-flash-low": (1, 1, 1, 1),
    "gemini-3.8-flash-medium": (2, 1, 1, 1),
    "gemini-3.8-flash-high": (2, 2, 1, 1),
    "qwen3.8-flash": (2, 1, 1, 1),
    "qwen3.8-max": (2, 2, 2, 2),
    "qwen3.8-max-0902": (2, 2, 2, 2),
}


def require_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} 必须是有效标识")
    return value


def number(value: Any, field: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} 必须是 {minimum} 到 {maximum} 的整数")
    return value


def model_reference(profile: dict, *, exact: bool = False) -> str:
    cli = CLI_NAMES.get(profile["cli"], profile["cli"])
    provider = profile.get("provider")
    model = f'{provider}/{profile["model"]}' if provider else profile["model"]
    reference = f"{cli}:{model}"
    if exact and profile.get("reasoning"):
        return f'{reference}@{profile["reasoning"]}'
    return f"{reference}@default" if exact else reference


def matches_profile(profile: dict, query: str) -> bool:
    if query == profile.get("id") or query in (profile.get("aliases") or ()):
        return True
    cli, separator, model = query.partition(":")
    if not separator:
        return False
    reference = f"{CLI_NAMES.get(cli, cli)}:{model}"
    return reference in (model_reference(profile), model_reference(profile, exact=True))


def model_commands(profile: dict, *, resolve: bool = True) -> dict | None:
    # Failover imports Watch. Defer this import until the caller has initialized.
    from herdr_failover import build_candidate_commands

    commands = build_candidate_commands(profile)
    if commands is None:
        return None
    if profile["cli"] == "codex" and profile.get("provider"):
        provider_arg = ["-c", f'model_provider="{profile["provider"]}"']
        for args in ("probe_args", "start_args"):
            commands[args] += provider_arg
    if not resolve:
        return commands
    binary = find_cli_executable("cby") if profile["cli"] == "codebuddy" else None
    binary = binary or find_cli_executable(commands["binary"])
    return {**commands, "binary": binary} if binary else None


def load_config(path: Path | None = None) -> tuple[dict, Path]:
    if path is None:
        path = get_base_dir() / "quota_config.json"
        if not path.exists():
            path = Path(__file__).with_name("quota_config.template.json")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return validate_config(data), path


def validate_config(data: Any) -> dict:
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("quota_config.json 需要 schema_version=1")
    if set(data) - {"schema_version", "profiles", "pools", "fresh_seconds", "expiry_seconds"}:
        raise ValueError("额度配置含未知字段")
    data["fresh_seconds"] = number(data.get("fresh_seconds", 3600), "fresh_seconds", 1, 604800)
    data["expiry_seconds"] = number(data.get("expiry_seconds", 21600), "expiry_seconds", 1, 604800)
    pools = data.get("pools", {})
    if not isinstance(pools, dict):
        raise ValueError("pools 必须是对象")
    for key, reserve in pools.items():
        require_id(key, "额度池")
        number(reserve, "额度池预留百分比", 0, 99)
    data["pools"] = pools
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError("profiles 至少需要一个模型配置")
    seen = set()
    aliases = set()
    accounts = {}
    for profile in profiles:
        fields = {"id", "aliases", "cli", "model", "account", "provider", "reasoning", "pool",
                  "capabilities", "tools", "permissions", "priority", "weight", "enabled",
                  "deprecated", "replaced_by", "notes"}
        if not isinstance(profile, dict) or set(profile) - fields:
            raise ValueError("模型配置含未知字段")
        for field in ("cli", "model", "account"):
            require_id(profile.get(field), field)
        profile["cli"] = CLI_ALIASES.get(profile["cli"], profile["cli"])
        alias = profile.get("id")
        if alias is not None:
            require_id(alias, "id")
            if alias in aliases:
                raise ValueError(f"模型配置 ID 重复 [{alias}]")
            aliases.add(alias)
        extra_aliases = profile.get("aliases", [])
        if not isinstance(extra_aliases, list):
            raise ValueError("aliases 必须是数组")
        for item in extra_aliases:
            require_id(item, "aliases")
            if item in aliases:
                raise ValueError(f"模型配置别名重复 [{item}]")
            aliases.add(item)
        profile["aliases"] = extra_aliases
        if "deprecated" in profile and type(profile["deprecated"]) is not bool:
            raise ValueError("deprecated 必须是布尔值")
        profile["deprecated"] = profile.get("deprecated", False)
        if profile.get("replaced_by") is not None:
            require_id(profile["replaced_by"], "replaced_by")
        if profile.get("notes") is not None and not isinstance(profile["notes"], str):
            raise ValueError("notes 必须是字符串")
        for field in ("provider", "reasoning", "pool"):
            if profile.get(field) is not None:
                require_id(profile[field], field)
        if profile["cli"] == "pi":
            provider = profile.get("provider")
            if provider and profile["model"].startswith(provider + "/"):
                profile["model"] = profile["model"][len(provider) + 1:]
                require_id(profile["model"], "Pi 模型")
            elif not provider and "/" in profile["model"]:
                profile["provider"], profile["model"] = profile["model"].split("/", 1)
                require_id(profile["model"], "Pi 模型")
            elif not provider and alias is None:
                raise ValueError("Pi 模型需要 provider，或使用 provider/model")
        key = model_reference(profile, exact=True)
        if profile.get("pool") is not None and profile["pool"] not in pools:
            raise ValueError(f"模型 [{key}] 的额度池未定义")
        profile["enabled"] = profile.get("enabled", True)
        if type(profile["enabled"]) is not bool:
            raise ValueError(f"模型 [{key}] 的 enabled 必须是布尔值")
        if profile["enabled"] and not profile["deprecated"]:
            if key in seen:
                raise ValueError(f"已启用的模型和推理档位重复 [{key}]")
            seen.add(key)
            channel = (profile["cli"], profile.get("provider") if profile["cli"] == "pi" else None)
            account = accounts.setdefault(channel, profile["account"])
            if account != profile["account"]:
                raise ValueError(f"模型 [{key}] 只能使用当前服务商登录对应的一个账号标识")
        profile["priority"] = number(profile.get("priority", 100), "priority", 0, 10000)
        profile["weight"] = number(profile.get("weight", 1), "weight", 1, 10000)
        builtin = dict(zip(TASK_TYPES, BUILTIN_CAPABILITIES.get(profile["model"], ())))
        source = "config" if "capabilities" in profile else "builtin"
        capabilities = profile.get("capabilities", builtin)
        if not isinstance(capabilities, dict):
            raise ValueError(f"模型 [{key}] 的 capabilities 必须是对象")
        profile["capabilities"] = capabilities
        profile["capability_source"] = source
        for kind, level in capabilities.items():
            require_id(kind, "任务类型")
            number(level, "任务能力", 0, 3)
        for field in ("tools", "permissions"):
            profile[field] = profile.get(field, [])
            if not isinstance(profile[field], list):
                raise ValueError(f"{field} 必须是数组")
            for value in profile[field]:
                require_id(value, field)
        if model_commands(profile, resolve=False) is None:
            raise ValueError(f"模型 [{key}] 的 CLI 或推理档位无法映射")
    return data


def find_profile(config: dict, key: str) -> dict:
    active = [profile for profile in config["profiles"] if profile["enabled"] and not profile.get("deprecated")]
    matches = [profile for profile in active if matches_profile(profile, key)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        choices = ", ".join(model_reference(profile, exact=True) for profile in matches)
        raise ValueError(f"模型 [{key}] 有多个匹配项，请选择 {choices}")
    raise ValueError(f"找不到已启用的模型 [{key}]")


def scope_key(profile: dict, scope: str) -> str:
    if scope == "pool":
        if not profile.get("pool"):
            raise ValueError("该模型没有配置额度池")
        parts = [profile["pool"]]
    else:
        parts = [profile["cli"], profile.get("provider"), profile["account"]]
        if scope in ("model", "unknown", "profile"):
            parts.append(profile["model"])
        if scope == "profile":
            parts.append(profile.get("reasoning"))
    return json.dumps(parts, separators=(",", ":"))


class QuotaStore:
    def __init__(self, path: Path | None = None):
        self.path = path or get_base_dir() / "state" / "herdr_quota.sqlite3"

    def record(self, profile: dict, scope: str, window: str, *, source: str,
               remaining: int | None = None, until: float | None = None,
               now: float | None = None) -> None:
        key = scope_key(profile, scope)
        now = time.time() if now is None else now
        self.save([(scope, key, window, source, remaining, until, now)])

    def save(self, rows: list[tuple]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS observation (
                    scope TEXT, subject TEXT, window TEXT, source TEXT, remaining INTEGER,
                    until_at REAL, observed_at REAL, PRIMARY KEY (scope, subject, window)
                )
            """)
            connection.executemany("""
                INSERT INTO observation VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, subject, window) DO UPDATE SET
                    source = excluded.source, remaining = excluded.remaining,
                    until_at = excluded.until_at, observed_at = excluded.observed_at
                WHERE excluded.observed_at >= observation.observed_at
                  AND (excluded.window != 'cooldown' OR excluded.until_at >= observation.until_at)
            """, rows)

    def observations(self) -> dict:
        if not self.path.exists():
            return {}
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'observation'").fetchone():
                return {}
            rows = {}
            for row in connection.execute("SELECT * FROM observation ORDER BY scope, window"):
                entry = dict(row)
                key = (entry["scope"], entry.pop("subject"))
                rows.setdefault(key, []).append(entry)
            return rows


def quota_state(profile: dict, config: dict, observations: dict, now: float) -> dict:
    rows = {}
    for scope in (*SCOPES, "profile"):
        if scope == "pool" and not profile.get("pool"):
            continue
        keys = [scope_key(profile, scope)]
        provider = profile.get("provider")
        if profile["cli"] == "pi" and provider and scope in ("model", "unknown", "profile"):
            qualified = {**profile, "model": f'{provider}/{profile["model"]}'}
            keys += [scope_key(qualified, scope), scope_key({**qualified, "provider": None}, scope)]
        for key in keys:
            for row in observations.get((scope, key), []):
                window = (scope, row["window"])
                previous = rows.get(window)
                field = "until_at" if row["window"] == "cooldown" else "observed_at"
                if previous is None or row[field] > previous[field]:
                    rows[window] = row
    active = []
    for row in rows.values():
        until = row["until_at"]
        recent = now - row["observed_at"] <= config["fresh_seconds"]
        # A zero balance with a known reset stays exhausted until that reset.
        usable = (until is None or now < until) and (
            row["window"] == "cooldown" or recent or (until is not None and row["remaining"] == 0)
        )
        active.append({**row, "active": usable})
    cooling = [row["until_at"] for row in active if row["active"] and row["window"] == "cooldown"]
    balances = [row for row in active if row["active"] and row["remaining"] is not None]
    exhausted = [row for row in balances if row["remaining"] == 0]
    failed = next((row for row in active if row["active"] and row["window"] == "health-failed"), None)
    ok = next((row for row in active if row["active"] and row["window"] == "health-ok"), None)
    if cooling or exhausted:
        state = "cooling" if cooling else "exhausted"
    elif failed and (not ok or failed["observed_at"] >= ok["observed_at"]):
        state = "unverified"
    elif balances:
        state = "reported"
    elif ok:
        state = "recently-available"
    else:
        state = "unknown"
    reset_times = cooling + [row["until_at"] for row in exhausted if row["until_at"]]
    ready_at = max(reset_times, default=None) if all(row["until_at"] for row in exhausted) else None
    return {"state": state, "ready_at": ready_at, "observations": active}


def rank_models(config: dict, kind: str) -> list[dict]:
    ranked = []
    for profile in config["profiles"]:
        if profile["enabled"] and not profile.get("deprecated"):
            ranked.append({
                "reference": model_reference(profile, exact=True),
                "capability": profile["capabilities"].get(kind, 0),
                "source": profile["capability_source"] if kind in profile["capabilities"] else "unranked",
            })
    return sorted(ranked, key=lambda model: (-model["capability"], model["reference"]))


def _selection_reason(profile: dict, kind: str, difficulty: str, level: int, quota: dict,
                      expires_at: float | None, task_id: str | None) -> str:
    parts = [
        f"capability={level}>={difficulty}({LEVELS[difficulty]})[{profile['capability_source']}]",
        f"priority={profile['priority']}",
        f"weight={profile['weight']}",
        f"quota={quota['state']}",
    ]
    if expires_at is not None:
        parts.append("known-expiring-balance")
    if profile.get("pool"):
        parts.append(f"pool={profile['pool']}")
    if task_id:
        parts.append(f"weighted-rendezvous({task_id})")
    return "; ".join(parts)


def route(config: dict, observations: dict, kind: str, difficulty: str, *,
          tools=(), permissions=(), exclude=(), task_id: str | None = None,
          now: float | None = None) -> dict:
    now = time.time() if now is None else now
    eligible = []
    rejected = []
    for profile in config["profiles"]:
        reference = model_reference(profile, exact=True)
        key = profile.get("id") or reference
        level = profile["capabilities"].get(kind, 0)
        quota = quota_state(profile, config, observations, now)
        reasons = []
        if profile.get("deprecated"):
            reasons.append("deprecated-model")
        if not profile["enabled"] or any(matches_profile(profile, item) for item in exclude):
            reasons.append("excluded-or-disabled")
        if level < LEVELS[difficulty]:
            reasons.append("insufficient-capability")
        if set(tools) - set(profile["tools"]):
            reasons.append("missing-tools")
        if set(permissions) - set(profile["permissions"]):
            reasons.append("missing-permissions")
        if quota["state"] in ("cooling", "exhausted"):
            reasons.append(quota["state"])

        reserve = config["pools"].get(profile.get("pool"), 0)
        balances = [row for row in quota["observations"] if row["active"] and row["remaining"] is not None]
        protected = [row for row in balances if row["scope"] == "pool"]
        if difficulty != "complex" and reserve and any(row["remaining"] <= reserve for row in protected):
            reasons.append("reserved-for-complex")
        commands = None if reasons else model_commands(profile)
        if not reasons and commands is None:
            reasons.append("cli-unavailable")
        if reasons:
            rejected_entry = {"profile": key, "reference": reference, "reasons": reasons, "ready_at": quota["ready_at"]}
            if profile.get("replaced_by"):
                rejected_entry["replaced_by"] = profile["replaced_by"]
            rejected.append(rejected_entry)
            continue

        expiring = [row["until_at"] for row in balances if row["remaining"] > (reserve if row["scope"] == "pool" else 0)
                    and row["until_at"] and row["until_at"] - now <= config["expiry_seconds"]]
        expires_at = min(expiring, default=None)
        weight = profile["weight"]
        order = (level, -weight)
        if task_id:
            # Weighted rendezvous: a stable draw per task and model with an expected share of weight / total.
            digest = hashlib.sha256(f"{task_id}\0{reference}".encode()).digest()
            draw = (int.from_bytes(digest[:6], "big") + 1) / (2**48 + 1)
            order = (-math.log(draw) / weight,)
        score = (
            quota["state"] == "unverified",
            profile["priority"],
            expires_at is None,
            expires_at or 0,
            *order,
            reference,
        )
        reason = _selection_reason(profile, kind, difficulty, level, quota, expires_at, task_id)
        result = {
            "profile": key, "reference": reference, "cli": profile["cli"], "model": profile["model"],
            "provider": profile.get("provider"),
            "account": profile["account"], "reasoning": profile.get("reasoning"),
            "capability": level, "capability_source": profile["capability_source"],
            "priority": profile["priority"], "weight": weight, "quota_state": quota["state"],
            "confirmed_balance_expires_at": expires_at,
            "reason": reason,
            "argv": [commands["binary"], *commands["start_args"]],
            "watch_args": ["--quota-model", reference],
        }
        eligible.append((score, result))
    candidates = [result for _, result in sorted(eligible, key=lambda item: item[0])]
    selected = candidates[0] if candidates else None
    rationale = (
        f"selected {selected['reference']}: {selected['reason']}"
        if selected else "no eligible candidate matched task requirements and quota availability"
    )
    return {"dry_run": True, "selected": selected, "rationale": rationale,
            "candidates": candidates, "rejected": rejected}


def diagnose_config_raw(raw_data: Any, observations: dict, now: float) -> dict:
    """Per-profile diagnostics for invalid, deprecated, disabled, or unavailable models without failing fast."""
    if not isinstance(raw_data, dict) or not isinstance(raw_data.get("profiles"), list):
        raise ValueError("配置文件缺少有效的 profiles 列表")
    pools = raw_data.get("pools") if isinstance(raw_data.get("pools"), dict) else {}
    fresh_seconds = raw_data.get("fresh_seconds", 3600)
    if type(fresh_seconds) is not int or fresh_seconds < 1:
        fresh_seconds = 3600
    tmp_cfg = {"pools": pools, "fresh_seconds": fresh_seconds}
    reports = []
    counts = {"healthy": 0, "deprecated": 0, "disabled": 0, "invalid": 0, "unavailable": 0}
    for index, raw_profile in enumerate(raw_data["profiles"]):
        if not isinstance(raw_profile, dict):
            counts["invalid"] += 1
            reports.append({"index": index, "status": "invalid", "errors": ["profile 必须是对象"]})
            continue
        profile = dict(raw_profile)
        raw_cli = profile.get("cli")
        profile["cli"] = CLI_ALIASES.get(raw_cli, raw_cli)
        pid = profile.get("id") or f"{profile.get('cli', '?')}:{profile.get('model', '?')}"
        issues: list[str] = []
        status = "healthy"
        for field in ("cli", "model", "account"):
            if not isinstance(profile.get(field), str) or not IDENTIFIER.fullmatch(profile[field]):
                issues.append(f"无效或缺失字段: {field}")
        if profile.get("pool") and profile["pool"] not in pools:
            issues.append(f"额度池未定义: {profile['pool']}")
        if not issues:
            mapped = model_commands(profile, resolve=False)
            if mapped is None:
                issues.append("CLI / 模型 / 推理档位无法映射（含 Agy 带档位冲突检查）")
        if issues:
            status = "invalid"
        elif profile.get("deprecated"):
            status = "deprecated"
            if profile.get("replaced_by"):
                issues.append(f"已标记下线/弃用，建议迁移至 {profile['replaced_by']}")
            else:
                issues.append("已标记下线/弃用")
        elif profile.get("enabled", True) is False:
            status = "disabled"
        else:
            resolved = model_commands(profile, resolve=True)
            if resolved is None:
                status = "unavailable"
                issues.append(f"本机未找到可执行 CLI [{profile['cli']}]")
        counts[status] += 1
        qstate = "unknown"
        if not issues and profile.get("account"):
            try:
                qstate = quota_state(profile, tmp_cfg, observations, now)["state"]
            except Exception:
                qstate = "unknown"
        entry = {
            "id": pid,
            "cli": profile.get("cli"),
            "model": profile.get("model"),
            "reasoning": profile.get("reasoning"),
            "status": status,
            "quota_state": qstate,
            "issues": issues,
        }
        if profile.get("replaced_by"):
            entry["replaced_by"] = profile["replaced_by"]
        if profile.get("notes"):
            entry["notes"] = profile["notes"]
        reports.append(entry)
    return {"summary": counts, "profiles": reports}


def record_limit(store: QuotaStore, profile: dict, until: float, *, scope: str = "unknown") -> None:
    store.record(profile, scope, "cooldown", until=until, source="watch")


def probe_profile(store: QuotaStore, profile: dict, logger=None) -> bool:
    from herdr_failover import probe_cli_with_nonce

    commands = model_commands(profile)
    ok = bool(commands and probe_cli_with_nonce(
        commands["binary"], commands["probe_args"], model_reference(profile, exact=True), logger=logger,
    ))
    store.record(profile, "profile", "health-ok" if ok else "health-failed", source="probe")
    return ok


def read_codex_limits(binary: str) -> dict:
    """Fetch the installed Codex CLI's account snapshot over stdio JSON-RPC."""
    responses = queue.Queue()
    deadline = time.monotonic() + 20
    isolated_cwd = tempfile.mkdtemp(prefix="herdr-quota-codex-")
    proc = subprocess.Popen(
        [binary, "app-server", "--listen", "stdio://"],
        cwd=isolated_cwd,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )

    def receive_output():
        try:
            with proc.stdout:
                for line in proc.stdout:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and "id" in message:
                        responses.put(message)
        finally:
            responses.put(None)

    reader = threading.Thread(target=receive_output, daemon=True)
    reader.start()

    def send(method: str, **fields) -> None:
        proc.stdin.write(json.dumps({"method": method, **fields}) + "\n")
        proc.stdin.flush()

    def receive(request_id: int) -> dict:
        while True:
            try:
                response = responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                raise ValueError("Codex 账户额度查询超时") from None
            if response is None:
                raise ValueError("Codex app-server 已关闭，请检查 CLI 版本和登录状态")
            if response["id"] == request_id:
                result = response.get("result")
                if not isinstance(result, dict):
                    raise ValueError("Codex CLI 未返回账户额度，请检查登录和服务商支持")
                return result

    try:
        send("initialize", id=1, params={"clientInfo": {"name": "herdr-quota", "version": "1"}})
        receive(1)
        send("initialized")
        send("account/rateLimits/read", id=2)
        return receive(2)
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        reader.join(timeout=1)
        shutil.rmtree(isolated_cwd, ignore_errors=True)


def refresh_codex(store: QuotaStore, profile: dict) -> int:
    if profile["cli"] != "codex" or not profile.get("pool"):
        raise ValueError("refresh 支持已绑定额度池的 Codex 模型")
    binary = find_cli_executable("codex")
    if not binary:
        raise ValueError("未找到 Codex CLI")
    result = read_codex_limits(binary)
    buckets = result.get("rateLimitsByLimitId")
    bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    if bucket is None:
        legacy = result.get("rateLimits")
        if isinstance(legacy, dict) and legacy.get("limitId") in (None, "codex"):
            bucket = legacy
    if not isinstance(bucket, dict):
        raise ValueError("Codex CLI 未返回标准订阅额度池")
    now = time.time()
    key = scope_key(profile, "pool")
    rows = []
    for name in ("primary", "secondary"):
        window = bucket.get(name)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise ValueError("Codex 额度窗口无效")
        used = number(window.get("usedPercent"), "Codex 已用百分比", 0, 100)
        reset = window.get("resetsAt")
        if reset is not None and type(reset) is not int:
            raise ValueError("Codex 刷新时间无效")
        rows.append(("pool", key, f"codex-{name}", "provider", 100 - used, reset, now))
    if not rows:
        raise ValueError("Codex CLI 未返回可读取的额度窗口")
    store.save(rows)
    return len(rows)


def parse_time(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("刷新时间需要包含时区，例如 2026-11-23T00:00:00Z")
    return parsed.timestamp()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="herdr-quota", description="Herdr 的模型能力与额度路由")
    parser.add_argument("--config", type=Path, help="指定配置文件")
    parser.add_argument("--state", type=Path, help="指定 SQLite 状态文件")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("web", help="在本机浏览器中编辑模型和预演派发")
    web.add_argument("--port", type=int, default=8765, help="本机端口，默认 8765，0 自动选择")
    web.add_argument("--bind", type=IPv4Address, default="127.0.0.1", help="指定监听的 IPv4 地址，默认 127.0.0.1")
    status = sub.add_parser("status", help="显示模型及额度状态")
    status.add_argument("profile", nargs="?", metavar="MODEL", help="如 cby:glm-5.3 或 pi:bailian/glm-5.2")
    rank = sub.add_parser("rank", help="按任务查看已配置模型的能力分档")
    rank.add_argument("--task", default="implement", help="任务类型，默认 implement")
    rank.add_argument("--catalog", action="store_true", help="查看全部内置模型分档")
    choose = sub.add_parser("route", help="预演模型选择并输出 argv")
    choose.add_argument("--dry-run", action="store_true", help="只输出选择结果（默认）")
    choose.add_argument("--task", required=True, help="任务类型，如 diagnose 或 implement")
    choose.add_argument("--difficulty", choices=LEVELS, required=True)
    choose.add_argument("--task-id", help="稳定任务编号，用于同优先级候选的按权重分配")
    choose.add_argument("--require-tool", action="append", default=[])
    choose.add_argument("--require-permission", action="append", default=[])
    choose.add_argument("--exclude", action="append", default=[], help="排除指定模型，可重复")
    record = sub.add_parser("record", help="录入会员额度窗口或冷却时间")
    record.add_argument("profile", metavar="MODEL")
    record.add_argument("--scope", choices=SCOPES, required=True)
    record.add_argument("--source", choices=SOURCES[:2], default="manual")
    value = record.add_mutually_exclusive_group(required=True)
    value.add_argument("--remaining-percent", type=int)
    value.add_argument("--cooldown-seconds", type=int)
    record.add_argument("--window", default="default", help="额度窗口，例如 daily 或 weekly")
    record.add_argument("--reset-at", help="带时区的 ISO 8601 刷新时间")
    probe = sub.add_parser("probe", help="向指定模型发起一次探活，会产生模型请求")
    probe.add_argument("profile", metavar="MODEL")
    refresh = sub.add_parser("refresh", help="读取 Codex 订阅额度窗口")
    refresh.add_argument("profile", metavar="MODEL")
    sub.add_parser("diagnose", help="诊断配置中无效、已下线或本机不可用的模型")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "web":
            from herdr_quota_web import serve

            if args.bind.is_unspecified:
                raise ValueError("--bind 需要具体网卡地址")
            return serve(args.config, QuotaStore(args.state), number(args.port, "port", 0, 65535),
                         bind=str(args.bind))
        if args.command == "rank" and args.catalog:
            task = require_id(args.task, "任务类型")
            ranked = [
                {"model": model, "capability": dict(zip(TASK_TYPES, tiers)).get(task, 0), "source": "builtin"}
                for model, tiers in BUILTIN_CAPABILITIES.items()
            ]
            ranked.sort(key=lambda model: (-model["capability"], model["model"]))
            print(json.dumps({"task": task, "ranking": ranked}, indent=2))
            return 0
        if args.command == "diagnose":
            target = args.config
            if target is None:
                target = get_base_dir() / "quota_config.json"
                if not target.exists():
                    target = Path(__file__).with_name("quota_config.template.json")
            raw_data = json.loads(target.read_text(encoding="utf-8-sig"))
            store = QuotaStore(args.state)
            report = diagnose_config_raw(raw_data, store.observations(), time.time())
            report["config"] = str(target)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 1 if report["summary"]["invalid"] else 0
        config, config_path = load_config(args.config)
        store = QuotaStore(args.state)
        now = time.time()
        code = 0
        if args.command == "route":
            if args.task_id is not None and not args.task_id.strip():
                raise ValueError("任务编号不能为空")
            output = route(config, store.observations(), require_id(args.task, "任务类型"),
                           args.difficulty, tools=args.require_tool, permissions=args.require_permission,
                           exclude=args.exclude, task_id=args.task_id, now=now)
            code = 0 if output["selected"] else 1
            if args.config:
                for result in output["candidates"]:
                    result["watch_args"] += ["--quota-config", str(args.config.absolute())]
            if args.state:
                for result in output["candidates"]:
                    result["watch_args"] += ["--quota-state", str(args.state.absolute())]
        elif args.command == "rank":
            task = require_id(args.task, "任务类型")
            output = {"task": task, "ranking": rank_models(config, task)}
        elif args.command == "status":
            observations = store.observations()
            profiles = [find_profile(config, args.profile)] if args.profile else config["profiles"]
            output = {"config": str(config_path), "profiles": [
                {**profile, "reference": model_reference(profile, exact=True),
                 "quota": quota_state(profile, config, observations, now)} for profile in profiles
            ]}
        else:
            profile = find_profile(config, args.profile)
            if args.command == "probe":
                if quota_state(profile, config, store.observations(), now)["state"] in ("cooling", "exhausted"):
                    raise ValueError("已记录的冷却或耗尽窗口仍有效")
                ok = probe_profile(store, profile)
                output = {"profile": args.profile, "probe_ok": ok}
                code = 0 if ok else 1
            elif args.command == "refresh":
                output = {"profile": args.profile, "windows_recorded": refresh_codex(store, profile)}
            else:
                if args.cooldown_seconds is not None:
                    if args.reset_at is not None or args.window != "default":
                        raise ValueError("录入冷却只需要 --cooldown-seconds")
                    duration = number(args.cooldown_seconds, "cooldown_seconds", 1, 31536000)
                    store.record(profile, args.scope, "cooldown", until=now + duration, source=args.source, now=now)
                else:
                    if args.scope == "unknown":
                        raise ValueError("数值额度需要明确范围")
                    window = require_id(args.window, "额度窗口")
                    if window in {"cooldown", "health-ok", "health-failed"}:
                        raise ValueError("额度窗口名已保留")
                    remaining = number(args.remaining_percent, "remaining_percent", 0, 100)
                    reset = parse_time(args.reset_at) if args.reset_at else None
                    if reset is not None and reset <= now:
                        raise ValueError("刷新时间需要晚于当前时间")
                    store.record(profile, args.scope, window, remaining=remaining, until=reset, source=args.source, now=now)
                output = {"profile": args.profile, "recorded": True}
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return code
    except (OSError, ValueError, OverflowError, sqlite3.Error) as exc:
        print(f"herdr-quota: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

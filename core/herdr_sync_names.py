#!/usr/bin/env python3
"""Synchronize Herdr pane labels to live agent names."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from typing import Any


VALID_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def run_herdr(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["herdr", *args],
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )


def load_panes() -> list[dict[str, Any]]:
    result = run_herdr("pane", "list")
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"herdr pane list failed: {message}")

    try:
        payload = json.loads(result.stdout)
        return payload["result"]["panes"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("unexpected JSON from herdr pane list") from exc


def load_agent_names() -> dict[str, str]:
    result = run_herdr("agent", "list")
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"herdr agent list failed: {message}")

    try:
        payload = json.loads(result.stdout)
        agents = payload["result"]["agents"]
        return {
            str(agent["pane_id"]): str(agent["name"])
            for agent in agents
            if agent.get("pane_id") and agent.get("name")
        }
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("unexpected JSON from herdr agent list") from exc


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Rename live Herdr agents to match their pane labels."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show changes without renaming agents"
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true", help="suppress output and exit cleanly on failure"
    )
    args = parser.parse_args()

    try:
        panes = load_panes()
        agent_names = load_agent_names()
    except Exception as exc:
        if args.quiet:
            return 0
        print(f"ERROR {exc}", file=sys.stderr)
        return 1

    labels = [str(pane.get("label") or "").strip() for pane in panes]
    counts = Counter(label for label in labels if label)
    failures = 0

    for pane, label in zip(panes, labels):
        pane_id = str(pane.get("pane_id") or "?")
        agent = str(pane.get("agent") or "").strip()

        if not label:
            if not args.quiet:
                print(f"SKIP {pane_id}: no pane label")
            continue
        if not agent:
            if not args.quiet:
                print(f"SKIP {pane_id} ({label}): no live agent")
            continue
        if not VALID_NAME.fullmatch(label):
            if not args.quiet:
                print(f"SKIP {pane_id} ({label}): invalid agent name")
            continue
        if counts[label] > 1:
            if not args.quiet:
                print(f"SKIP {pane_id} ({label}): duplicate pane label")
            continue
        current_name = agent_names.get(pane_id)
        if current_name == label:
            if not args.quiet:
                print(f"OK   {pane_id}: already named {label}")
            continue
        if args.dry_run:
            if not args.quiet:
                print(f"PLAN {pane_id}: {current_name or agent} -> {label}")
            continue

        result = run_herdr("agent", "rename", pane_id, label)
        if result.returncode == 0:
            if not args.quiet:
                print(f"DONE {pane_id}: {current_name or agent} -> {label}")
        else:
            message = result.stderr.strip() or result.stdout.strip()
            if not args.quiet:
                print(f"FAIL {pane_id} ({label}): {message}", file=sys.stderr)
            failures += 1

    return 1 if failures and not args.quiet else 0


if __name__ == "__main__":
    raise SystemExit(main())

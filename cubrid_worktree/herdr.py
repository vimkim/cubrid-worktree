"""hc-commander (`hcc`) terminal placement for CUBRID worktrees."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .errors import CliError
from .naming import extract_ticket_from_title, review_space_label

_TICKET_RE = re.compile(r"\b(CBRD-\d+)\b", re.IGNORECASE)
_HC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _sanitize_hc_name(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-")
    candidate = candidate[:32]
    if _HC_NAME_RE.fullmatch(candidate):
        return candidate
    return None


def _run_hcc_json(cmd: list[str]) -> dict[str, Any]:
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise CliError(
            "MISSING_COMMAND",
            f"Required orchestration command is not installed: {cmd[0]}",
            fix="Install hc-commander (`hcc`) or pass --no-herdr.",
        ) from exc

    payload: dict[str, Any] = {}
    if result.stdout.strip():
        try:
            decoded = json.loads(result.stdout)
            if isinstance(decoded, dict):
                payload = decoded
        except json.JSONDecodeError:
            payload = {}

    if result.returncode != 0 or payload.get("ok") is False:
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        detail = str(err.get("message") or result.stderr or result.stdout).strip()
        raise CliError(
            "HERDR_FAILED",
            f"hcc command failed ({' '.join(cmd)}): {detail or f'exit {result.returncode}'}",
            fix=str(err.get("fix") or "Check `hcc status` or open the worktree manually."),
        )
    return payload


def _in_orchestrator_env(env: Mapping[str, str]) -> bool:
    return bool(env.get("HC_TERMINAL_ID")) or env.get("HERDR_ENV") == "1"


def _extract_ticket(label: str) -> str | None:
    m = _TICKET_RE.search(label)
    return m.group(1).upper() if m else None


def _spawn_via_hcc(
    target_path: Path,
    *,
    group: str,
    kind: str,
    ticket: str | None,
    pr_number: int | None = None,
    tab_label: str | None = None,
    role: str = "lead",
    on_existing: str = "reuse",
) -> dict[str, Any]:
    wt_str = os.fspath(target_path)
    cmd = [
        "hcc",
        "spawn",
        "--group",
        group,
        "--role",
        role,
        "--cwd",
        wt_str,
        "--launcher",
        "shell",
        "--label",
        f"cubrid.kind={kind}",
        "--label",
        f"cubrid.worktree={wt_str}",
        "--on-existing",
        on_existing,
        "--actor",
        "cubrid-worktree",
    ]
    if ticket:
        cmd.extend(["--label", f"cubrid.ticket={ticket}"])
    if pr_number is not None:
        cmd.extend(["--label", f"cubrid.pr={pr_number}"])
    hc_name = _sanitize_hc_name(tab_label)
    if hc_name:
        cmd.extend(["--name", hc_name])
    cmd.append("--json")

    payload = _run_hcc_json(cmd)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    target = data.get("target") if isinstance(data.get("target"), dict) else {}
    address = str(target.get("address") or "")
    terminal_key = str(data.get("terminal_key") or target.get("terminal_key") or "")
    reused = bool(data.get("reused", False))
    return {
        "status": "reused" if reused else "terminal_created",
        "terminal_key": terminal_key,
        "address": address,
        "workspace_id": address,
        "tab_id": address,
        "pane_id": address,
        "space_label": group,
        "tab_label": tab_label,
    }


def open_in_herdr(
    target_path: Path,
    space_label: str,
    tab_label: str | None = None,
    *,
    focus: bool = True,
    new_tab: bool = True,
    force: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Open or reuse a managed `hc` terminal for a CUBRID implementation worktree."""
    del focus  # hc-commander does not steal focus.
    active_env = os.environ if env is None else env
    if not _in_orchestrator_env(active_env):
        if force:
            raise CliError(
                "HERDR_UNAVAILABLE",
                "Neither HC_TERMINAL_ID nor HERDR_ENV=1 is set; cannot open terminal.",
                fix="Run inside an hc/Herdr terminal or pass --no-herdr.",
            )
        return {"status": "skipped", "reason": "not inside hc/Herdr"}

    if dry_run:
        return {
            "status": "dry_run",
            "space_label": space_label,
            "tab_label": tab_label,
            "cwd": os.fspath(target_path),
            "new_tab": new_tab,
        }

    ticket = _extract_ticket(space_label) or _extract_ticket(target_path.name)
    on_existing = "new" if (new_tab and tab_label) else "reuse"
    return _spawn_via_hcc(
        target_path,
        group=space_label,
        kind="impl",
        ticket=ticket,
        tab_label=tab_label,
        role="lead",
        on_existing=on_existing,
    )


def open_review_in_herdr(
    target_path: Path,
    pr_number: int,
    *,
    ticket: str | None = None,
    title: str | None = None,
    tab_label: str | None = None,
    focus: bool = True,
    new_tab: bool = True,
    force: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Open or reuse a managed `hc` review terminal with canonical `cubrid.*` labels."""
    del focus
    resolved_ticket: str | None = None
    if isinstance(ticket, str) and ticket.strip():
        resolved_ticket = ticket.strip().upper()
    elif title is not None:
        resolved_ticket = extract_ticket_from_title(title)

    space_label = review_space_label(pr_number, ticket=resolved_ticket, title=title)
    effective_tab = tab_label or f"review-pr-{pr_number}"
    active_env = os.environ if env is None else env
    if not _in_orchestrator_env(active_env):
        if force:
            raise CliError(
                "HERDR_UNAVAILABLE",
                "Neither HC_TERMINAL_ID nor HERDR_ENV=1 is set; cannot open review terminal.",
                fix="Run inside an hc/Herdr terminal or pass --no-herdr.",
            )
        return {"status": "skipped", "reason": "not inside hc/Herdr"}

    if dry_run:
        return {
            "status": "dry_run",
            "space_label": space_label,
            "tab_label": effective_tab,
            "cwd": os.fspath(target_path),
            "new_tab": new_tab,
        }

    return _spawn_via_hcc(
        target_path,
        group=space_label,
        kind="review",
        ticket=resolved_ticket,
        pr_number=pr_number,
        tab_label=effective_tab,
        role="worker",
        on_existing="reuse",
    )

"""CLI entrypoint, command handlers, and output formatting for cubrid-worktree."""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import re
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config, resolve_config
from .errors import CliError, SelectionCancelled
from .git_ops import (
    PR_NUMBER_URL_RE,
    ExactConflict,
    WorktreeRecord,
    add_worktree,
    add_worktree_existing_branch,
    audit_worktree_staleness,
    delete_worktree,
    ensure_control_worktree,
    fetch_base_if_remote,
    find_exact_conflict,
    find_ticket_siblings,
    get_branch_role,
    list_worktrees,
    local_branch_exists,
    patch_id_cache_scope,
    resolve_audit_target_ref,
    validate_branch_name,
)
from .herdr import open_in_herdr, open_review_in_herdr
from .naming import extract_single_ticket, normalize_ticket, parse_target, review_space_label
from .prepare import is_worktree_prepared, run_prepare
from .review import (
    existing_candidate_numbers,
    load_review_candidates,
    name_pr,
    review_all,
    review_pr,
    select_candidate_interactive,
)

PR_NUM_RE = re.compile(r"PR-([1-9][0-9]*)$", re.IGNORECASE)
TICKET_PR_SUFFIX_RE = re.compile(r"-pr-([1-9][0-9]*)$", re.IGNORECASE)
LEGACY_NOTICKET_RE = re.compile(r"review-noticket-pr-([1-9][0-9]*)$", re.IGNORECASE)


def _emit_json(payload: dict[str, Any], *, ok: bool = True, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    envelope = {"ok": True, "data": payload} if ok else {"ok": False, "error": payload}
    print(json.dumps(envelope, ensure_ascii=False), file=target)


def _note_siblings(siblings: list[dict[str, str]], *, quiet: bool) -> None:
    if quiet or not siblings:
        return
    print("Existing worktrees/directories for this ticket:", file=sys.stderr)
    for item in siblings:
        branch_part = f" [{item['branch']}]" if item.get("branch") else ""
        role_part = f" ({item['role']})" if item.get("role") else ""
        print(f"  - [{item['source']}] {item['path']}{branch_part}{role_part}", file=sys.stderr)


def _resolve_existing_for_reuse(
    worktrees: list[WorktreeRecord],
    target_path: Path,
    branch: str,
) -> WorktreeRecord:
    resolved = target_path.resolve()
    by_path = next((wt for wt in worktrees if wt.path == resolved), None)
    if by_path is None:
        raise CliError(
            "REUSE_MISMATCH",
            f"Cannot reuse '{target_path}': branch '{branch}' exists or path is not a registered worktree.",
            fix="Inspect `cubrid-worktree list` and `git status`, or choose another summary.",
        )
    if not os.path.lexists(target_path):
        raise CliError(
            "REUSE_MISMATCH",
            f"Cannot reuse '{target_path}': registered worktree directory is missing on disk.",
            fix="Run 'git worktree prune' in the control checkout and retry.",
        )
    if by_path.branch and by_path.branch != branch:
        raise CliError(
            "REUSE_MISMATCH",
            f"Worktree at '{target_path}' is on branch '{by_path.branch}', expected '{branch}'.",
            fix="Pass --branch matching that worktree or run `cubrid-worktree open` directly.",
        )
    return by_path


def _local_branch_fix(target_name: str, branch: str) -> str:
    branch_flag = f" --branch {branch}" if branch != target_name else ""
    return (
        f"Attach it with: cubrid-worktree create {target_name}{branch_flag} --existing-branch, "
        f"delete it with: git branch -D {branch}, or choose another --summary."
    )


def _create_conflict_error(
    target_name: str,
    target_path: Path,
    branch: str,
    conflict: ExactConflict,
) -> CliError:
    if conflict.kind == "registered_worktree":
        fix = f"Pass --reuse or open it with: cubrid-worktree open {target_name}"
    elif conflict.kind == "registered_worktree_branch_mismatch":
        actual = conflict.worktree.branch if conflict.worktree and conflict.worktree.branch else "detached"
        fix = (
            f"Open it with: cubrid-worktree open {target_name}, "
            f"pass --branch {actual} --reuse, or choose another --summary."
        )
    elif conflict.kind == "prunable_worktree":
        fix = "Run 'git worktree prune' in the control checkout and retry."
    elif conflict.kind == "unregistered_path":
        fix = f"Remove or move '{target_path}', or choose another --summary."
    elif conflict.kind == "branch_checked_out":
        other = conflict.worktree.name if conflict.worktree is not None else branch
        fix = f"Open the existing worktree with: cubrid-worktree open {other}, or choose a different --branch or --summary."
    elif conflict.kind == "local_branch":
        fix = _local_branch_fix(target_name, branch)
    else:
        fix = f"Inspect existing worktrees with `cubrid-worktree list` or choose another --summary."
    return CliError("ALREADY_EXISTS", f"Cannot create worktree '{target_name}': {conflict.message}", fix=fix)


def handle_create(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> tuple[dict[str, Any], int]:
    if args.existing_branch and args.base is not None:
        raise CliError(
            "INVALID_USAGE",
            "--existing-branch cannot be combined with --base.",
            fix="Omit --base when attaching an existing local branch, or omit --existing-branch to create a new branch.",
            exit_code=2,
        )

    base_ref: str | None = None if args.existing_branch else (args.base or "origin/develop")
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)
    target = parse_target(args.target, summary=args.summary)
    branch = args.branch or target.name
    validate_branch_name(control_dir, branch)

    target_path = config.parent_dir / target.name
    worktrees = list_worktrees(control_dir)
    siblings = find_ticket_siblings(worktrees, config.parent_dir, target.ticket, exclude_path=target_path)

    conflict = find_exact_conflict(control_dir, target_path, branch, worktrees)
    if conflict is not None:
        if args.reuse and conflict.kind != "local_branch":
            existing = _resolve_existing_for_reuse(worktrees, target_path, branch)
            _note_siblings(siblings, quiet=args.quiet or args.json)
            prep_result = (
                {"status": "skipped", "reason": "already prepared"}
                if (args.no_prepare or is_worktree_prepared(existing.path))
                else run_prepare(config, existing.path, dry_run=args.dry_run)
            )
            herdr_result = (
                open_in_herdr(
                    existing.path,
                    target.space_label,
                    tab_label=target.tab_label,
                    focus=not args.no_focus,
                    new_tab=False,
                    force=bool(args.herdr),
                    dry_run=args.dry_run,
                    env=env,
                )
                if not args.no_herdr
                else {"status": "skipped", "reason": "disabled"}
            )
            return {
                "action": "create",
                "created": False,
                "reused": True,
                "existing_branch": False,
                "name": target.name,
                "ticket": target.ticket,
                "summary": target.summary,
                "branch": existing.branch or branch,
                "base": base_ref,
                "role": existing.role or "implement",
                "path": os.fspath(existing.path),
                "siblings": siblings,
                "fetch": {"status": "skipped", "reason": "reused"},
                "prepare": prep_result,
                "herdr": herdr_result,
                "dry_run": bool(args.dry_run),
            }, 0
        if args.existing_branch and conflict.kind == "local_branch":
            pass
        elif args.reuse:
            raise CliError(
                "REUSE_MISMATCH",
                f"Cannot reuse '{target_path}': local branch '{branch}' exists without a registered worktree.",
                fix=_local_branch_fix(target.name, branch),
            )
        else:
            raise _create_conflict_error(target.name, target_path, branch, conflict)
    elif args.existing_branch:
        raise CliError(
            "BRANCH_NOT_FOUND",
            f"Cannot attach branch '{branch}': local branch does not exist.",
            fix=f"Omit --existing-branch to create a new branch: cubrid-worktree create {target.name}",
        )

    _note_siblings(siblings, quiet=args.quiet or args.json)

    if args.dry_run:
        if args.existing_branch:
            fetch_result = {"status": "skipped", "reason": "existing branch"}
            role = get_branch_role(control_dir, branch) or "implement"
        else:
            assert base_ref is not None
            fetch_result = (
                {"status": "skipped", "reason": "disabled"}
                if args.no_fetch
                else {"status": "dry_run", "ref": base_ref}
            )
            role = "implement"
        prep_result = (
            {"status": "skipped", "reason": "disabled"}
            if args.no_prepare
            else run_prepare(config, target_path, dry_run=True)
        )
        herdr_result = (
            {"status": "skipped", "reason": "disabled"}
            if args.no_herdr
            else open_in_herdr(
                target_path,
                target.space_label,
                tab_label=target.tab_label,
                focus=not args.no_focus,
                new_tab=True,
                force=bool(args.herdr),
                dry_run=True,
                env=env,
            )
        )
        return {
            "action": "create",
            "created": False,
            "reused": False,
            "existing_branch": bool(args.existing_branch),
            "name": target.name,
            "ticket": target.ticket,
            "summary": target.summary,
            "branch": branch,
            "base": base_ref,
            "role": role,
            "path": os.fspath(target_path),
            "siblings": siblings,
            "fetch": fetch_result,
            "prepare": prep_result,
            "herdr": herdr_result,
            "dry_run": True,
        }, 0

    if args.existing_branch:
        fetch_result = {"status": "skipped", "reason": "existing branch"}
        role = add_worktree_existing_branch(control_dir, target_path, branch)
    else:
        assert base_ref is not None
        fetch_result = (
            {"status": "skipped", "reason": "disabled"}
            if args.no_fetch
            else fetch_base_if_remote(control_dir, base_ref)
        )
        add_worktree(control_dir, target_path, branch, base_ref)
        role = "implement"
    prep_result = (
        {"status": "skipped", "reason": "disabled"}
        if args.no_prepare
        else run_prepare(config, target_path, dry_run=False)
    )
    herdr_result = (
        {"status": "skipped", "reason": "disabled"}
        if args.no_herdr
        else open_in_herdr(
            target_path,
            target.space_label,
            tab_label=target.tab_label,
            focus=not args.no_focus,
            new_tab=True,
            force=bool(args.herdr),
            dry_run=False,
            env=env,
        )
    )
    return {
        "action": "create",
        "created": True,
        "reused": False,
        "existing_branch": bool(args.existing_branch),
        "name": target.name,
        "ticket": target.ticket,
        "summary": target.summary,
        "branch": branch,
        "base": base_ref,
        "role": role,
        "path": os.fspath(target_path),
        "siblings": siblings,
        "fetch": fetch_result,
        "prepare": prep_result,
        "herdr": herdr_result,
        "dry_run": False,
    }, 0


def handle_review(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> tuple[dict[str, Any], int]:
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)

    if args.all:
        herdr_enabled = bool(args.herdr) and not args.no_herdr
        return review_all(
            config,
            control_dir,
            prepare=not args.no_prepare,
            herdr=herdr_enabled,
            force_herdr=bool(args.herdr),
            focus=not args.no_focus,
            dry_run=bool(args.dry_run),
            env=env,
        )

    if args.interactive:
        candidates = load_review_candidates(config, control_dir)
        if not candidates:
            return {
                "action": "review",
                "created": False,
                "reused": False,
                "message": "No pull requests currently request your review.",
            }, 0
        worktrees = list_worktrees(control_dir)
        existing_nums = existing_candidate_numbers(candidates, worktrees)
        selected = select_candidate_interactive(candidates, existing_nums, control_dir)
        if selected is None:
            return {
                "action": "review",
                "created": False,
                "reused": False,
                "message": "No pull requests currently request your review.",
            }, 0
        selector = selected.url
    else:
        selector = args.pr

    herdr_enabled = not args.no_herdr
    result = review_pr(
        selector,
        config,
        control_dir,
        prepare=not args.no_prepare,
        herdr=herdr_enabled,
        force_herdr=bool(args.herdr),
        focus=not args.no_focus,
        reuse=bool(args.reuse),
        dry_run=bool(args.dry_run),
        env=env,
    )
    _note_siblings(result.get("siblings", []), quiet=args.quiet or args.json)
    return result, 0


def _resolve_worktree_record(raw_target: str, config: Config, control_dir: Path) -> WorktreeRecord:
    stripped = raw_target.strip()
    if not stripped:
        raise CliError(
            "INVALID_USAGE",
            "Worktree target must not be empty.",
            fix="Pass a worktree directory name, path, or branch.",
            exit_code=2,
        )

    worktrees = list_worktrees(control_dir)
    resolved_direct = (
        Path(stripped).expanduser().resolve()
        if (os.path.sep in stripped or stripped.startswith(".") or stripped.startswith("~"))
        else None
    )
    resolved_under_parent = (config.parent_dir / stripped).resolve()

    matched: WorktreeRecord | None = None
    if resolved_direct is not None:
        matched = next((record for record in worktrees if record.path == resolved_direct), None)
    if matched is None:
        matched = next((record for record in worktrees if record.path == resolved_under_parent), None)
    if matched is None:
        matched = next(
            (record for record in worktrees if record.path.name.casefold() == stripped.casefold()),
            None,
        )
    if matched is None:
        matched = next(
            (record for record in worktrees if record.branch and record.branch.casefold() == stripped.casefold()),
            None,
        )

    if matched is None:
        raise CliError(
            "WORKTREE_NOT_FOUND",
            f"No registered CUBRID worktree matches '{raw_target}'.",
            fix="List available worktrees with `cubrid-worktree list` or create one with `cubrid-worktree create`.",
        )
    return matched


def _extract_review_pr_number(record: WorktreeRecord) -> int | None:
    if record.role == "review" and record.pr_url:
        match = PR_NUMBER_URL_RE.search(record.pr_url)
        if match:
            return int(match.group(1))
    candidates = [record.path.name]
    if record.branch:
        candidates.append(record.branch)
    for candidate in candidates:
        for pattern in (PR_NUM_RE, LEGACY_NOTICKET_RE, TICKET_PR_SUFFIX_RE):
            match = pattern.search(candidate) if pattern is TICKET_PR_SUFFIX_RE else pattern.match(candidate)
            if match:
                return int(match.group(1))
    return None


def _resolve_open_target(
    raw_target: str, config: Config, control_dir: Path
) -> tuple[WorktreeRecord, str, str | None, int | None]:
    matched = _resolve_worktree_record(raw_target, config, control_dir)

    ticket = matched.ticket or extract_single_ticket(matched.path.name) or (
        extract_single_ticket(matched.branch) if matched.branch else None
    )
    is_review = (
        matched.role == "review"
        or PR_NUM_RE.match(matched.path.name) is not None
        or LEGACY_NOTICKET_RE.match(matched.path.name) is not None
        or TICKET_PR_SUFFIX_RE.search(matched.path.name) is not None
    )
    review_pr_num = _extract_review_pr_number(matched) if is_review else None
    if review_pr_num is not None:
        return matched, review_space_label(review_pr_num, ticket=ticket), None, review_pr_num

    if ticket:
        space_label = ticket
        if matched.path.name.casefold() == ticket.casefold():
            default_tab_label = None
        elif matched.path.name.casefold().startswith(f"{ticket.casefold()}-"):
            default_tab_label = matched.path.name[len(ticket) + 1 :]
        else:
            default_tab_label = matched.path.name
    else:
        space_label = matched.path.name
        default_tab_label = None

    return matched, space_label, default_tab_label, None


def handle_open(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> tuple[dict[str, Any], int]:
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)
    record, space_label, default_tab_label, review_pr_num = _resolve_open_target(
        args.target, config, control_dir
    )
    tab_label = args.tab_label if args.tab_label is not None else default_tab_label
    if review_pr_num is not None:
        herdr_result = open_review_in_herdr(
            record.path,
            review_pr_num,
            ticket=record.ticket or extract_single_ticket(record.path.name) or (
                extract_single_ticket(record.branch) if record.branch else None
            ),
            tab_label=tab_label,
            focus=not args.no_focus,
            new_tab=bool(args.new_tab),
            force=not args.dry_run,
            dry_run=bool(args.dry_run),
            env=env,
        )
    else:
        herdr_result = open_in_herdr(
            record.path,
            space_label,
            tab_label=tab_label,
            focus=not args.no_focus,
            new_tab=bool(args.new_tab),
            force=not args.dry_run,
            dry_run=bool(args.dry_run),
            env=env,
        )
    return {
        "action": "open",
        "name": record.path.name,
        "path": os.fspath(record.path),
        "branch": record.branch,
        "ticket": record.ticket,
        "role": record.role,
        "space_label": space_label,
        "herdr": herdr_result,
        "dry_run": bool(args.dry_run),
    }, 0


def handle_name(args: argparse.Namespace, config: Config) -> tuple[dict[str, Any], int]:
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)
    return name_pr(args.pr, config, control_dir, title=args.title), 0


def _format_stale_tag(stale: dict[str, Any], row: dict[str, Any]) -> str:
    if stale.get("error") and not stale.get("merged"):
        return "error"
    if stale.get("stale_candidate"):
        return f"stale:{stale.get('merge_kind') or 'merged'}"
    if stale.get("merged"):
        kind = stale.get("merge_kind") or "merged"
        if row.get("is_main"):
            return f"merged-main:{kind}"
        if row.get("locked"):
            return f"merged-locked:{kind}"
        if row.get("prunable"):
            return f"merged-prunable:{kind}"
        if stale.get("clean") is False:
            return f"merged-dirty:{kind}"
        return f"merged:{kind}"
    return "unmerged"


def handle_list(args: argparse.Namespace, config: Config) -> tuple[dict[str, Any], int]:
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)
    worktrees = list_worktrees(control_dir)
    ticket_filter = normalize_ticket(args.ticket) if args.ticket else None

    if ticket_filter:
        pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(ticket_filter)}(?![A-Za-z0-9])", re.IGNORECASE)
        filtered = [
            record
            for record in worktrees
            if record.ticket == ticket_filter
            or pattern.search(record.path.name)
            or (record.branch and pattern.search(record.branch))
        ]
    else:
        filtered = worktrees

    stale_mode = bool(getattr(args, "stale", False) or getattr(args, "only_stale", False))
    if not stale_mode:
        return {
            "action": "list",
            "control_dir": os.fspath(control_dir),
            "parent_dir": os.fspath(config.parent_dir),
            "ticket_filter": ticket_filter,
            "worktrees": [record.to_dict() for record in filtered],
        }, 0

    target_ref = resolve_audit_target_ref(control_dir, getattr(args, "target", "origin/develop"))
    with patch_id_cache_scope():
        if len(filtered) > 1:
            def _audit(rec: WorktreeRecord) -> dict[str, Any]:
                return audit_worktree_staleness(control_dir, rec, target_ref=target_ref)

            with ThreadPoolExecutor(max_workers=min(8, len(filtered))) as executor:
                futures = [
                    executor.submit(contextvars.copy_context().run, _audit, rec)
                    for rec in filtered
                ]
                audits = [fut.result() for fut in futures]
        else:
            audits = [
                audit_worktree_staleness(control_dir, rec, target_ref=target_ref)
                for rec in filtered
            ]

    rows: list[dict[str, Any]] = []
    only_stale = bool(getattr(args, "only_stale", False))
    for record, stale_info in zip(filtered, audits):
        if only_stale and not stale_info["stale_candidate"]:
            continue
        row = record.to_dict()
        row["stale"] = stale_info
        rows.append(row)

    return {
        "action": "list",
        "control_dir": os.fspath(control_dir),
        "parent_dir": os.fspath(config.parent_dir),
        "ticket_filter": ticket_filter,
        "stale_audit": True,
        "only_stale": only_stale,
        "target_ref": target_ref,
        "worktrees": rows,
    }, 0


def handle_delete(args: argparse.Namespace, config: Config, env: Mapping[str, str]) -> tuple[dict[str, Any], int]:
    control_dir = ensure_control_worktree(config.control_dir, config.parent_dir)
    record = _resolve_worktree_record(args.target, config, control_dir)
    result = delete_worktree(
        control_dir,
        record,
        force=bool(args.force),
        delete_branch=bool(args.delete_branch),
        dry_run=bool(args.dry_run),
        keep_install=bool(args.keep_install),
        env=env,
    )
    return result, 0


def _format_human(data: dict[str, Any]) -> str:
    action = data.get("action")
    if action == "list":
        rows = data.get("worktrees", [])
        if not rows:
            suffix = f" for {data['ticket_filter']}" if data.get("ticket_filter") else ""
            if data.get("only_stale"):
                return f"No stale worktrees found{suffix}."
            return f"No worktrees found{suffix}."
        lines = []
        for row in rows:
            branch = row["branch"] or "(detached)"
            extras = [x for x in (row.get("role"), row.get("pr_url")) if x]
            suffix = f" ({', '.join(extras)})" if extras else ""
            stale = row.get("stale")
            if isinstance(stale, dict):
                tag = _format_stale_tag(stale, row)
                lines.append(f"{row['name']}\t{branch}\t{row['path']}{suffix}\t[{tag}]")
            else:
                lines.append(f"{row['name']}\t{branch}\t{row['path']}{suffix}")
        return "\n".join(lines)

    if action == "name":
        return "\t".join(
            [
                str(data.get("ticket") or "-"),
                str(data.get("name") or ""),
                str(data.get("space_label") or ""),
            ]
        )
    if action == "review-all":
        lines = []
        skipped = data.get("skipped", [])
        created = data.get("created", [])
        failed = data.get("failed", [])
        if created:
            lines.append("Review worktrees created:")
            for item in created:
                lines.append(f"  #{item['pr_number']} -> {item['path']} [{item['branch']}]")
        if skipped:
            lines.append("Review worktrees skipped [existing]:")
            for item in skipped:
                lines.append(f"  #{item['pr_number']} {item['title']}")
        if failed:
            lines.append("Review worktrees failed:")
            for item in failed:
                lines.append(f"  #{item['pr_number']}: {item['error']['message']}")
        if not lines:
            return "No pull requests currently request your review."
        return "\n".join(lines)

    if action == "delete":
        prefix = "[dry-run] " if data.get("dry_run") else ""
        lines = [f"{prefix}Deleted worktree: {data['path']}"]
        if data.get("branch"):
            branch_del = data.get("branch_deletion") or {}
            if branch_del.get("deleted"):
                branch_state = "deleted"
            elif branch_del.get("status") == "dry_run":
                branch_state = "would delete"
            else:
                branch_state = "kept"
            lines.append(f"Branch: {data['branch']} ({branch_state})")
        if data.get("role"):
            lines.append(f"Role: {data['role']}")
        sub = data.get("submodules") or {}
        populated = sub.get("populated") or []
        cleaned = sub.get("cleaned_paths") or []
        if populated or cleaned or sub.get("modules_gitdir_present"):
            names = ", ".join(populated or cleaned or sub.get("discovered") or [])
            if data.get("dry_run"):
                mod_note = "; modules gitdir present" if sub.get("modules_gitdir_present") else ""
                lines.append(f"Submodules: {names or 'present'}{mod_note}")
            else:
                mod_note = "; modules gitdir removed" if sub.get("modules_gitdir_removed") else ""
                lines.append(f"Submodules: cleaned ({names or 'none'}){mod_note}")
        installation = data["installation"]
        if installation["status"] == "would_remove":
            lines.append(f"Would remove install: {installation['path']}")
        elif installation["status"] == "removed":
            lines.append(f"Removed install: {installation['path']}")
        return "\n".join(lines)

    if action == "name":
        lines = [
            f"PR: {data.get('pr_url') or data.get('pr_number')}",
            f"Ticket: {data.get('ticket') or '-'}",
            f"Worktree: {data['name']} ({data['path']})",
            f"Space: {data['space_label']}",
        ]
        return "\n".join(lines)

    if data.get("message") and not data.get("path"):
        return str(data["message"])

    lines = []
    prefix = "[dry-run] " if data.get("dry_run") else ""
    if action == "open":
        lines.append(f"{prefix}Opened worktree: {data['path']}")
    elif data.get("reused"):
        lines.append(f"{prefix}Reused worktree: {data['path']}")
    else:
        lines.append(f"{prefix}Created worktree: {data['path']}")
    if data.get("branch"):
        lines.append(f"Branch: {data['branch']}")
    if data.get("role"):
        lines.append(f"Role: {data['role']}")
    if data.get("pr_url"):
        lines.append(f"PR: {data['pr_url']}")
    sync = data.get("sync") or {}
    if isinstance(sync, dict) and sync.get("status"):
        lines.append(f"Sync: {sync['status']}")
    prep = data.get("prepare") or {}
    if prep.get("status"):
        lines.append(f"Prepare: {prep['status']}")
    herdr = data.get("herdr") or {}
    if herdr.get("status") and herdr["status"] != "skipped":
        details = [herdr["status"]]
        if herdr.get("space_label"):
            details.append(f"space={herdr['space_label']}")
        if herdr.get("tab_label"):
            details.append(f"tab={herdr['tab_label']}")
        if herdr.get("tab_id"):
            details.append(f"tab_id={herdr['tab_id']}")
        if herdr.get("pane_id"):
            details.append(f"pane_id={herdr['pane_id']}")
        lines.append(f"Herdr: {' '.join(details)}")
    elif herdr.get("reason"):
        lines.append(f"Herdr: skipped ({herdr['reason']})")
    return "\n".join(lines)


def _format_plain(data: dict[str, Any]) -> str:
    action = data.get("action")
    if action == "list":
        lines = []
        for row in data.get("worktrees", []):
            fields = [
                row["name"],
                row.get("ticket") or "-",
                row.get("role") or "-",
                row.get("branch") or "detached",
                row["path"],
                row.get("pr_url") or "-",
            ]
            stale = row.get("stale")
            if isinstance(stale, dict):
                fields.append(_format_stale_tag(stale, row))
            lines.append("\t".join(fields))
        return "\n".join(lines)
    if action == "name":
        return "\t".join(
            [
                str(data.get("ticket") or "-"),
                str(data.get("name") or ""),
                str(data.get("space_label") or ""),
            ]
        )
    if action == "review-all":
        return "\n".join(
            f"PR-{item['pr_number']}\t{item['branch']}\t{item['path']}"
            for item in data.get("created", [])
        )
    if data.get("path"):
        return "\t".join(
            [
                str(data.get("name", "")),
                str(data.get("branch") or "-"),
                str(data.get("role") or "-"),
                str(data["path"]),
            ]
        )
    return ""


class _UsageArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError("INVALID_USAGE", message, fix="Run `cubrid-worktree --help` for usage.", exit_code=2)


def _add_common_path_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--control-dir",
        help="Path to control Git checkout (default: ~/gh/cb/develop, or ~/gh/<repo>/develop for --repo)",
    )
    parser.add_argument("--parent-dir", help="Parent directory for sibling worktrees (default: <control-dir>/..)")


def _add_output_flags(parser: argparse.ArgumentParser) -> None:
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Emit structured JSON envelope on stdout")
    fmt.add_argument("--plain", action="store_true", help="Emit stable tab-separated lines on stdout")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress non-essential diagnostics")


def _add_herdr_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--herdr", action="store_true", help="Require Herdr placement (fail if HERDR_ENV!=1)")
    group.add_argument("--no-herdr", action="store_true", help="Do not create/open Herdr Spaces or tabs")
    parser.add_argument("--no-focus", action="store_true", help="Do not switch Herdr UI focus")


def build_parser() -> argparse.ArgumentParser:
    root = _UsageArgumentParser(
        prog="cubrid-worktree",
        description="Manage ticket-first CUBRID Git worktrees and Herdr workspaces from any directory.",
        epilog=(
            "Examples:\n"
            "  cubrid-worktree create CBRD-28099\n"
            "  cubrid-worktree create CBRD-28099-bench --base origin/develop\n"
            "  cubrid-worktree review 7887\n"
            "  cubrid-worktree open CBRD-28099-bench\n"
            "  cubrid-worktree list CBRD-28099 --json\n"
            "  cubrid-worktree delete CBRD-28099-bench"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = root.add_subparsers(dest="subcommand", required=True)

    create_p = subparsers.add_parser("create", help="Create a primary or summary-scoped CUBRID worktree")
    create_p.add_argument("target", help="Ticket (CBRD-28099) or summary name (CBRD-28099-bench)")
    create_p.add_argument("--summary", help="Optional summary suffix when target is a bare ticket")
    create_p.add_argument("--base", default=None, help="Base ref for the new branch (default: origin/develop)")
    create_p.add_argument("--branch", help="Explicit branch name (default: worktree name)")
    create_p.add_argument(
        "--existing-branch",
        action="store_true",
        help="Attach an existing local branch that is not checked out in any worktree",
    )
    create_p.add_argument("--no-fetch", action="store_true", help="Skip fetching remote base ref before branch creation")
    create_p.add_argument("--no-prepare", action="store_true", help="Skip running prepare-build")
    create_p.add_argument("--prepare-justfile", help="Path to justfile containing prepare-build")
    create_p.add_argument("--reuse", action="store_true", help="Reuse an existing matching worktree instead of failing")
    create_p.add_argument("-n", "--dry-run", action="store_true", help="Preview actions without creating worktrees or tabs")
    _add_herdr_flags(create_p)
    _add_common_path_flags(create_p)
    _add_output_flags(create_p)

    review_p = subparsers.add_parser("review", help="Check out a CUBRID PR into a ticket-first review worktree")
    review_p.add_argument("pr", nargs="?", help="PR number or GitHub URL")
    review_p.add_argument("--interactive", action="store_true", help="Interactively choose a requested PR with fzf")
    review_p.add_argument("--all", action="store_true", help="Check out every missing requested review PR")
    review_p.add_argument("--repo", help="GitHub repository OWNER/REPO (default: CUBRID/cubrid)")
    review_p.add_argument("--no-prepare", action="store_true", help="Skip running prepare-build")
    review_p.add_argument("--prepare-justfile", help="Path to justfile containing prepare-build")
    review_p.add_argument("--reuse", action="store_true", help="Reuse an existing review worktree for the PR")
    review_p.add_argument("-n", "--dry-run", action="store_true", help="Preview actions without modifying Git or Herdr")
    _add_herdr_flags(review_p)
    _add_common_path_flags(review_p)
    _add_output_flags(review_p)

    name_p = subparsers.add_parser("name", help="Resolve worktree and Herdr Space names without creating anything")
    name_p.add_argument("--pr", required=True, help="PR number or GitHub URL")
    name_p.add_argument("--repo", help="GitHub repository OWNER/REPO (default: CUBRID/cubrid)")
    name_p.add_argument("--title", help="Optional PR title override (avoids querying GitHub)")
    _add_common_path_flags(name_p)
    _add_output_flags(name_p)

    open_p = subparsers.add_parser("open", help="Open an existing worktree in its ticket Herdr Space/Tab")
    open_p.add_argument("target", help="Worktree directory name, path, or branch")
    open_p.add_argument("--new-tab", action="store_true", help="Always create a new tab instead of focusing a matching cwd tab")
    open_p.add_argument("--tab-label", help="Override Herdr tab label")
    open_p.add_argument("--no-focus", action="store_true", help="Do not switch Herdr UI focus")
    open_p.add_argument("-n", "--dry-run", action="store_true", help="Preview Herdr placement without modifying Herdr")
    _add_common_path_flags(open_p)
    _add_output_flags(open_p)

    list_p = subparsers.add_parser("list", help="List registered CUBRID worktrees")
    list_p.add_argument("ticket", nargs="?", help="Optional JIRA ticket key filter (e.g. CBRD-28099)")
    list_p.add_argument(
        "--stale",
        action="store_true",
        help="Audit each worktree against --target (read-only) and report merge/clean status",
    )
    list_p.add_argument(
        "--only-stale",
        action="store_true",
        help="Show only clean, unlocked, non-main worktrees already merged into --target (implies --stale)",
    )
    list_p.add_argument(
        "--target",
        default="origin/develop",
        help="Target ref for --stale/--only-stale merge audit (default: origin/develop)",
    )
    _add_common_path_flags(list_p)
    _add_output_flags(list_p)

    delete_p = subparsers.add_parser(
        "delete",
        help="Safely delete a linked CUBRID worktree (including submodules)",
    )
    delete_p.add_argument("target", help="Worktree directory name, path, or branch")
    delete_p.add_argument(
        "--delete-branch",
        action="store_true",
        help="Also delete the worktree's local branch (git branch -d, or -D with --force)",
    )
    delete_p.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Remove even if the worktree is dirty or referenced by running CUBRID processes",
    )
    delete_p.add_argument(
        "--keep-install",
        action="store_true",
        help="Keep the installation under ~/.cub/install/<worktree-name>",
    )
    delete_p.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview checks and actions without modifying Git or the filesystem",
    )
    _add_common_path_flags(delete_p)
    _add_output_flags(delete_p)

    return root


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    active_argv = sys.argv[1:] if argv is None else argv
    active_env = os.environ if env is None else env
    json_mode = "--json" in active_argv

    try:
        parser = build_parser()
        args = parser.parse_args(active_argv)

        if args.subcommand == "review":
            mode_count = sum((args.pr is not None, bool(args.interactive), bool(args.all)))
            if mode_count != 1:
                raise CliError(
                    "INVALID_USAGE",
                    "Provide exactly one of PR, --interactive, or --all.",
                    fix="Run `cubrid-worktree review --help` for examples.",
                    exit_code=2,
                )
            if args.all and args.reuse:
                raise CliError(
                    "INVALID_USAGE",
                    "--reuse cannot be combined with --all.",
                    fix="Use --reuse with a single PR or --interactive.",
                    exit_code=2,
                )

        config = resolve_config(
            control_dir=getattr(args, "control_dir", None),
            parent_dir=getattr(args, "parent_dir", None),
            repository=getattr(args, "repo", None),
            prepare_justfile=getattr(args, "prepare_justfile", None),
            env=active_env,
        )

        if args.subcommand == "create":
            data, code = handle_create(args, config, active_env)
        elif args.subcommand == "review":
            data, code = handle_review(args, config, active_env)
        elif args.subcommand == "name":
            data, code = handle_name(args, config)
        elif args.subcommand == "open":
            data, code = handle_open(args, config, active_env)
        elif args.subcommand == "list":
            data, code = handle_list(args, config)
        elif args.subcommand == "delete":
            data, code = handle_delete(args, config, active_env)
            for warning in data["warnings"]:
                print(f"warning: {warning}", file=sys.stderr)
        else:
            raise CliError("INVALID_USAGE", f"Unknown subcommand: {args.subcommand}", exit_code=2)

        if args.json:
            if code != 0:
                failed = data.get("failed", [])
                _emit_json(
                    {
                        "code": "PARTIAL_FAILURE",
                        "message": f"Operation completed with {len(failed)} failure(s).",
                        "fix": "Inspect error.details.failed and retry the failed items.",
                        "details": data,
                    },
                    ok=False,
                    stream=sys.stderr,
                )
            else:
                _emit_json(data, ok=True)
        elif args.plain:
            text = _format_plain(data)
            if text:
                print(text)
            if code != 0 and data.get("failed"):
                print(
                    f"error: PARTIAL_FAILURE — {len(data['failed'])} item(s) failed.",
                    file=sys.stderr,
                )
        elif not args.quiet:
            print(_format_human(data))
            if code != 0 and data.get("failed"):
                print(
                    f"error: PARTIAL_FAILURE — {len(data['failed'])} item(s) failed.",
                    file=sys.stderr,
                )
        return code

    except SelectionCancelled as exc:
        if json_mode:
            _emit_json(
                {"code": "CANCELLED", "message": str(exc), "fix": "Re-run to select a PR."},
                ok=False,
                stream=sys.stderr,
            )
        else:
            print(str(exc), file=sys.stderr)
        return SelectionCancelled.exit_code
    except CliError as exc:
        if json_mode:
            err_payload: dict[str, Any] = {"code": exc.code, "message": exc.message}
            if exc.fix:
                err_payload["fix"] = exc.fix
            if exc.details is not None:
                err_payload["details"] = exc.details
            _emit_json(err_payload, ok=False, stream=sys.stderr)
        else:
            for warning in (exc.details or {}).get("warnings", []):
                print(f"warning: {warning}", file=sys.stderr)
            print(f"error: {exc.code} — {exc.message}", file=sys.stderr)
            if exc.fix:
                print(f"fix: {exc.fix}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        if json_mode:
            _emit_json(
                {"code": "INTERRUPTED", "message": "Interrupted by user."},
                ok=False,
                stream=sys.stderr,
            )
        else:
            print("Interrupted.", file=sys.stderr)
        return 130

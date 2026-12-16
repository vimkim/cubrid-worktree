"""Pull-request discovery, interactive selection, and review worktree creation."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config, is_engine_repository
from .errors import CliError, SelectionCancelled
from .git_ops import (
    CONFIG_LOCK_RETRY_DELAYS,
    WorktreeRecord,
    branch_metadata,
    classify_branch_merged,
    control_repo_lock,
    discover_direct_submodule_paths,
    find_exact_conflict,
    find_existing_pr_worktree,
    find_ticket_siblings,
    git_status_porcelain,
    inspect_worktree_submodules,
    is_git_config_lock_error,
    list_worktrees,
    local_branch_exists,
    resolve_audit_target_ref,
    resolve_commit_oid,
    resolve_pr_remote,
    run_git,
    set_branch_pr_url,
    set_branch_role,
)
from .herdr import open_review_in_herdr
from .naming import choose_review_target, extract_ticket_from_title, parse_pr_selector, review_space_label
from .prepare import is_worktree_prepared, run_prepare


@dataclass(frozen=True)
class ReviewCandidate:
    number: int
    title: str
    url: str
    author_login: str
    created_at: str
    approved_count: int
    reviewer_pool_count: int
    review_state: str


def _run_capture(command: list[str], cwd: Path) -> str:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise CliError(
            "MISSING_COMMAND",
            f"Required command is not installed: {command[0]}",
            fix=f"Install {command[0]} and ensure it is on PATH.",
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        suffix = f": {detail}" if detail else ""
        raise CliError(
            "EXTERNAL_COMMAND_FAILED",
            f"Command failed ({shlex.join(command)}){suffix}",
        )
    return result.stdout.strip()


def load_pr_details(pr_selector: str, config: Config, control_dir: Path) -> tuple[int, str, str]:
    requested_number, canonical_url = parse_pr_selector(pr_selector, config.repository)
    output = _run_capture(
        [
            "gh",
            "pr",
            "view",
            canonical_url,
            "--repo",
            config.repository,
            "--json",
            "number,title,url",
        ],
        cwd=control_dir,
    )
    try:
        details = json.loads(output)
        number = details["number"]
        title = details["title"]
        resolved_url = details["url"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise CliError("GH_METADATA_ERROR", "Could not read PR number, title, and URL from gh output.") from exc

    if not isinstance(number, int) or number <= 0 or not isinstance(title, str) or not title.strip() or not isinstance(resolved_url, str):
        raise CliError("GH_METADATA_ERROR", "gh returned incomplete PR metadata.")
    resolved_number, normalized_url = parse_pr_selector(resolved_url, config.repository)
    if resolved_number != requested_number or resolved_number != number:
        raise CliError(
            "GH_METADATA_ERROR",
            f"Requested PR #{requested_number}, but gh resolved PR #{number} ({resolved_url}).",
        )
    return number, title.strip(), normalized_url


def _required_string(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise CliError("CANDIDATE_PARSE_ERROR", f"Candidate row has an invalid {field!r}.")
    return value


def _required_count(row: dict[str, Any], field: str) -> int:
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CliError("CANDIDATE_PARSE_ERROR", f"Candidate row has an invalid {field!r}.")
    return value


def parse_review_candidates(output: str, repository: str) -> list[ReviewCandidate]:
    try:
        rows = json.loads(output)
    except json.JSONDecodeError as exc:
        raise CliError("CANDIDATE_PARSE_ERROR", "Could not parse review candidates JSON output.") from exc
    if not isinstance(rows, list):
        raise CliError("CANDIDATE_PARSE_ERROR", "Review candidates JSON output must be an array.")

    candidates: list[ReviewCandidate] = []
    for raw_row in rows:
        if not isinstance(raw_row, dict):
            raise CliError("CANDIDATE_PARSE_ERROR", "Review candidates array contains a non-object row.")
        number = _required_count(raw_row, "number")
        if number == 0:
            raise CliError("CANDIDATE_PARSE_ERROR", "Candidate row has an invalid 'number'.")
        url = _required_string(raw_row, "url")
        resolved_number, canonical_url = parse_pr_selector(url, repository)
        if resolved_number != number:
            raise CliError(
                "CANDIDATE_PARSE_ERROR",
                f"Candidate metadata mismatch: number {number}, URL {url}",
            )
        if "requested" in raw_row and raw_row.get("requested") is not True:
            raise CliError("CANDIDATE_PARSE_ERROR", f"Candidate PR #{number} is not requested.")

        if isinstance(raw_row.get("author"), dict):
            author_login = str(raw_row["author"].get("login") or "unknown")
        else:
            author_login = _required_string(raw_row, "author_login")

        created_at = str(raw_row.get("created_at") or raw_row.get("createdAt") or "")
        if not created_at:
            raise CliError("CANDIDATE_PARSE_ERROR", "Candidate row is missing creation timestamp.")

        approved_count = (
            _required_count(raw_row, "approved_count") if "approved_count" in raw_row else 0
        )
        reviewer_pool_count = (
            _required_count(raw_row, "reviewer_pool_count") if "reviewer_pool_count" in raw_row else 0
        )
        review_state = str(raw_row.get("review_state") or ("draft" if raw_row.get("isDraft") else "requested"))

        candidates.append(
            ReviewCandidate(
                number=number,
                title=_required_string(raw_row, "title"),
                url=canonical_url,
                author_login=author_login,
                created_at=created_at,
                approved_count=approved_count,
                reviewer_pool_count=reviewer_pool_count,
                review_state=review_state,
            )
        )
    return candidates


def load_review_candidates(config: Config, control_dir: Path) -> list[ReviewCandidate]:
    if config.review_candidates_cmd:
        cmd = shlex.split(config.review_candidates_cmd)
    elif config.repository.casefold() == "cubrid/cubrid" and shutil.which("cubrid-dev2-pr"):
        cmd = ["cubrid-dev2-pr", "--json", "--requested-only"]
    else:
        cmd = [
            "gh",
            "pr",
            "list",
            "--repo",
            config.repository,
            "--state",
            "open",
            "--search",
            "review-requested:@me",
            "--json",
            "number,title,url,author,createdAt,isDraft",
        ]
    output = _run_capture(cmd, cwd=control_dir)
    return parse_review_candidates(output, config.repository)


def _single_line(value: str) -> str:
    return " ".join(value.split())


def candidate_display(candidate: ReviewCandidate, existing: bool = False) -> str:
    marker = "[existing] " if existing else ""
    counts = (
        f"  {candidate.approved_count}/{candidate.reviewer_pool_count}"
        if candidate.reviewer_pool_count > 0
        else ""
    )
    return (
        f"{marker}#{candidate.number}  {candidate.author_login}  "
        f"{candidate.created_at[:10]}{counts}  "
        f"{_single_line(candidate.review_state)}  {_single_line(candidate.title)}"
    )


def select_candidate_interactive(
    candidates: list[ReviewCandidate],
    existing_numbers: set[int],
    control_dir: Path,
) -> ReviewCandidate | None:
    if not candidates:
        return None
    by_url = {candidate.url: candidate for candidate in candidates}
    rows = [
        f"{candidate.url}\t{candidate_display(candidate, existing=candidate.number in existing_numbers)}"
        for candidate in candidates
    ]
    command = [
        "fzf",
        "--height=40%",
        "--layout=reverse",
        "--border",
        "--no-multi",
        "--no-preview",
        "--prompt=Review PR> ",
        "--delimiter=\t",
        "--with-nth=2",
        "--accept-nth=1",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=control_dir,
            check=False,
            capture_output=True,
            input="\n".join(rows) + "\n",
            text=True,
        )
    except FileNotFoundError as exc:
        raise CliError("MISSING_COMMAND", "Interactive selection requires fzf on PATH.", fix="Install fzf or pass a PR number/URL.") from exc

    if result.returncode in (1, 130):
        raise SelectionCancelled("Selection cancelled.")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise CliError("FZF_FAILED", f"fzf failed with exit status {result.returncode}: {detail}")

    selected_url = result.stdout.strip()
    if selected_url not in by_url:
        raise CliError("FZF_FAILED", "fzf returned an unknown or empty pull-request URL.")
    return by_url[selected_url]


def _is_pr_review_branch_name(branch: str, pr_number: int, ticket: str | None) -> bool:
    candidates = {f"pr-{pr_number}", f"review-noticket-pr-{pr_number}"}
    if ticket:
        t = ticket.casefold()
        candidates.add(f"{t}-pr-{pr_number}")
        candidates.add(f"review-{t}-pr-{pr_number}")
    return branch.casefold() in candidates


def _is_adoptable_stale_review_branch(
    control_dir: Path,
    branch: str,
    pr_number: int,
    canonical_url: str,
    repository: str,
    ticket: str | None,
    all_meta: Mapping[str, Mapping[str, str]],
) -> bool:
    meta = all_meta.get(branch, {})
    role = meta.get("cubrid-role")
    pr_url = meta.get("pr-url")
    if role == "implement":
        return False
    if pr_url and pr_url.rstrip("/").casefold() == canonical_url.rstrip("/").casefold():
        return True
    if role == "review" and _is_pr_review_branch_name(branch, pr_number, ticket):
        return True
    if role is None and pr_url is None and _is_pr_review_branch_name(branch, pr_number, ticket):
        target_ref = resolve_audit_target_ref(control_dir, "origin/develop")
        if classify_branch_merged(control_dir, branch, target_ref)["merged"]:
            return True
        branch_oid = resolve_commit_oid(control_dir, f"refs/heads/{branch}")
        if branch_oid:
            remote = resolve_pr_remote(control_dir, repository)
            ls_res = run_git(
                ["ls-remote", "--", remote, f"refs/pull/{pr_number}/head"],
                cwd=control_dir,
                allowed=(0, 1, 128),
            )
            if ls_res.returncode == 0:
                first_line = next((line.strip() for line in ls_res.stdout.splitlines() if line.strip()), "")
                remote_oid = first_line.split()[0] if first_line else ""
                if remote_oid and remote_oid == branch_oid:
                    return True
        return False
    return False


def _is_review_target_occupied(
    control_dir: Path,
    parent_dir: Path,
    name: str,
    worktrees: list[WorktreeRecord],
    *,
    pr_number: int,
    canonical_url: str,
    repository: str,
    ticket: str | None,
    all_meta: Mapping[str, Mapping[str, str]],
) -> bool:
    target_path = parent_dir / name
    if os.path.lexists(target_path):
        return True
    resolved_target = target_path.resolve()
    if any(record.path == resolved_target or record.branch == name for record in worktrees):
        return True
    if not local_branch_exists(control_dir, name):
        return False
    return not _is_adoptable_stale_review_branch(
        control_dir,
        name,
        pr_number,
        canonical_url,
        repository,
        ticket,
        all_meta,
    )


def name_pr(
    pr_selector: str,
    config: Config,
    control_dir: Path,
    *,
    title: str | None = None,
) -> dict[str, Any]:
    """Resolve PR review ticket, worktree name, and Herdr space_label without mutating state."""
    if title is not None:
        number, canonical_url = parse_pr_selector(pr_selector, config.repository)
        clean_title = title.strip()
    else:
        number, clean_title, canonical_url = load_pr_details(pr_selector, config, control_dir)

    worktrees = list_worktrees(control_dir)
    ticket = extract_ticket_from_title(clean_title)
    existing = find_existing_pr_worktree(worktrees, number, canonical_url, ticket)
    if existing is not None:
        resolved_ticket = existing.ticket or ticket
        space_label = review_space_label(number, ticket=resolved_ticket)
        return {
            "action": "name",
            "pr_number": number,
            "pr_url": canonical_url,
            "title": clean_title,
            "ticket": resolved_ticket,
            "name": existing.path.name,
            "space_label": space_label,
            "path": os.fspath(existing.path),
            "existing": True,
        }

    all_meta = branch_metadata(control_dir)
    target = choose_review_target(
        number,
        clean_title,
        lambda name: _is_review_target_occupied(
            control_dir,
            config.parent_dir,
            name,
            worktrees,
            pr_number=number,
            canonical_url=canonical_url,
            repository=config.repository,
            ticket=ticket,
            all_meta=all_meta,
        ),
    )
    return {
        "action": "name",
        "pr_number": number,
        "pr_url": canonical_url,
        "title": clean_title,
        "ticket": target.ticket,
        "name": target.name,
        "space_label": target.space_label,
        "path": os.fspath(config.parent_dir / target.name),
        "existing": False,
    }


def _cleanup_partial_review_checkout(control_dir: Path, target_path: Path, branch: str) -> None:
    try:
        if os.path.lexists(target_path):
            run_git(["worktree", "remove", "--force", os.fspath(target_path)], cwd=control_dir, allowed=(0, 128))
        if local_branch_exists(control_dir, branch):
            run_git(["branch", "-D", branch], cwd=control_dir, allowed=(0, 1))
    except CliError:
        pass


def _checkout_pr_worktree(
    control_dir: Path,
    repository: str,
    number: int,
    branch: str,
    target_path: Path,
) -> None:
    command = [
        "gh",
        "pr",
        "checkout",
        str(number),
        "--repo",
        repository,
        "--branch",
        branch,
        "--worktree",
        os.fspath(target_path),
    ]
    for attempt in range(len(CONFIG_LOCK_RETRY_DELAYS) + 1):
        try:
            _run_capture(command, cwd=control_dir)
            return
        except CliError as exc:
            if is_git_config_lock_error(exc.message) and attempt < len(CONFIG_LOCK_RETRY_DELAYS):
                time.sleep(CONFIG_LOCK_RETRY_DELAYS[attempt])
                _cleanup_partial_review_checkout(control_dir, target_path, branch)
                continue
            _cleanup_partial_review_checkout(control_dir, target_path, branch)
            raise


def _sync_reused_review_worktree(
    control_dir: Path,
    existing: WorktreeRecord,
    number: int,
    repository: str,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if existing.prunable or not existing.path.exists():
        raise CliError(
            "WORKTREE_MISSING_DIR",
            f"Registered review worktree directory is missing on disk: {existing.path}",
            fix=f"Prune stale worktree metadata with: git -C {control_dir} worktree prune",
        )
    pr_ref = f"refs/pull/{number}/head"
    if dry_run:
        return {"status": "dry_run", "ref": pr_ref}

    super_status = git_status_porcelain(existing.path, ignore_submodules="all")
    sub_info = inspect_worktree_submodules(existing.path)
    if sub_info["broken"]:
        broken_names = ", ".join(item["path"] for item in sub_info["broken"])
        raise CliError(
            "SUBMODULE_STATUS_FAILED",
            f"Cannot inspect submodule state in '{existing.path}': {broken_names}",
            fix="Repair the submodule checkout or clean it before reusing.",
            details={"broken_submodules": sub_info["broken"]},
        )
    if sub_info["dirty"]:
        dirty_names = ", ".join(item["path"] for item in sub_info["dirty"])
        raise CliError(
            "DIRTY_SUBMODULE",
            f"Refusing to update reused review worktree '{existing.path}': dirty submodule(s): {dirty_names}.",
            fix="Commit, stash, or clean the listed submodule(s) before reusing.",
            details={"dirty_submodules": sub_info["dirty"]},
        )
    if super_status:
        raise CliError(
            "DIRTY_WORKTREE",
            f"Refusing to update reused review worktree '{existing.path}' ({len(super_status)} uncommitted/untracked change(s)).",
            fix="Commit, stash, or clean local changes before reusing.",
            details={"status": super_status[:20], "total_changes": len(super_status)},
        )

    remote = resolve_pr_remote(control_dir, repository)
    run_git(["fetch", "--", remote, pr_ref], cwd=existing.path)

    before_oid = resolve_commit_oid(existing.path, "HEAD")
    target_oid = resolve_commit_oid(existing.path, "FETCH_HEAD")
    if before_oid is None or target_oid is None:
        raise CliError(
            "GIT_FAILED",
            f"Could not resolve HEAD or FETCH_HEAD for PR #{number} in {existing.path}.",
            fix="Inspect the repository and remote PR refs.",
        )

    if before_oid == target_oid:
        sync_status = "up_to_date"
    else:
        ancestor = run_git(
            ["merge-base", "--is-ancestor", before_oid, target_oid],
            cwd=existing.path,
            allowed=(0, 1),
        )
        if ancestor.returncode == 0:
            if existing.branch:
                run_git(["merge", "--ff-only", target_oid], cwd=existing.path)
            else:
                run_git(["checkout", "--detach", target_oid], cwd=existing.path)
            sync_status = "fast_forwarded"
        elif existing.role == "review":
            run_git(["reset", "--hard", target_oid], cwd=existing.path)
            sync_status = "reset"
        else:
            raise CliError(
                "NON_FAST_FORWARD",
                f"Cannot fast-forward non-review worktree '{existing.path}' from {before_oid[:12]} to PR #{number} head {target_oid[:12]}.",
                fix=f"Inspect local commits in '{existing.path}' or reset manually if intended.",
            )

    submodules_updated: list[str] = []
    if is_engine_repository(repository):
        after_top = set(discover_direct_submodule_paths(existing.path))
        to_update = [p for p in sub_info["populated"] if p in after_top]
        if to_update:
            run_git(["submodule", "update", "--init", "--", *to_update], cwd=existing.path)
            submodules_updated = to_update

    return {
        "status": sync_status,
        "remote": remote,
        "ref": pr_ref,
        "before": before_oid,
        "after": target_oid,
        "submodules_updated": submodules_updated,
    }


def _prepare_review_worktree(
    config: Config,
    target_path: Path,
    *,
    prepare: bool,
    dry_run: bool,
    check_already_prepared: bool = False,
) -> dict[str, Any]:
    if not prepare:
        return {"status": "skipped", "reason": "disabled"}
    if not is_engine_repository(config.repository):
        return {"status": "skipped", "reason": f"non-engine repository ({config.repository})"}
    if check_already_prepared and is_worktree_prepared(target_path):
        return {"status": "skipped", "reason": "already prepared"}
    return run_prepare(config, target_path, dry_run=dry_run)


def review_pr(
    pr_selector: str,
    config: Config,
    control_dir: Path,
    *,
    prepare: bool = True,
    herdr: bool = True,
    force_herdr: bool = False,
    focus: bool = True,
    reuse: bool = False,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    number, title, canonical_url = load_pr_details(pr_selector, config, control_dir)
    ticket = extract_ticket_from_title(title)

    existing: WorktreeRecord | None = None
    target = None
    target_path: Path | None = None
    siblings: list[dict[str, str]] = []
    sync_result: dict[str, Any] | None = None
    adopted_stale_branch = False

    lock_ctx = nullcontext() if dry_run else control_repo_lock(control_dir)
    with lock_ctx:
        worktrees = list_worktrees(control_dir)
        existing = find_existing_pr_worktree(worktrees, number, canonical_url, ticket)
        if existing is not None:
            if not reuse:
                raise CliError(
                    "ALREADY_EXISTS",
                    f"Review worktree for PR #{number} already exists at {existing.path} (branch: {existing.branch or 'detached'}).",
                    fix=f"Pass --reuse or run: cubrid-worktree open {existing.path.name}",
                )
            sync_result = _sync_reused_review_worktree(
                control_dir,
                existing,
                number,
                config.repository,
                dry_run=dry_run,
            )
            siblings = find_ticket_siblings(worktrees, config.parent_dir, existing.ticket, exclude_path=existing.path)
        else:
            all_meta = branch_metadata(control_dir)
            target = choose_review_target(
                number,
                title,
                lambda name: _is_review_target_occupied(
                    control_dir,
                    config.parent_dir,
                    name,
                    worktrees,
                    pr_number=number,
                    canonical_url=canonical_url,
                    repository=config.repository,
                    ticket=ticket,
                    all_meta=all_meta,
                ),
            )
            target_path = config.parent_dir / target.name
            conflict = find_exact_conflict(control_dir, target_path, target.name, worktrees)
            if conflict is not None:
                if conflict.kind == "local_branch" and _is_adoptable_stale_review_branch(
                    control_dir,
                    target.name,
                    number,
                    canonical_url,
                    config.repository,
                    target.ticket,
                    all_meta,
                ):
                    adopted_stale_branch = True
                else:
                    fix_hint = (
                        f"Delete the branch with: git -C {control_dir} branch -D {target.name} (if safe) "
                        f"or inspect with `cubrid-worktree list`."
                        if conflict.kind == "local_branch"
                        else "Inspect existing worktrees with `cubrid-worktree list`."
                    )
                    raise CliError(
                        "ALREADY_EXISTS",
                        f"Cannot create review worktree '{target.name}': {conflict.message}",
                        fix=fix_hint,
                    )

            siblings = find_ticket_siblings(worktrees, config.parent_dir, target.ticket, exclude_path=target_path)
            if not dry_run:
                old_oid: str | None = None
                if adopted_stale_branch:
                    old_oid = resolve_commit_oid(control_dir, f"refs/heads/{target.name}")
                    run_git(["branch", "-D", target.name], cwd=control_dir)
                try:
                    _checkout_pr_worktree(control_dir, config.repository, number, target.name, target_path)
                except CliError:
                    if adopted_stale_branch and old_oid and not local_branch_exists(control_dir, target.name):
                        run_git(["branch", target.name, old_oid], cwd=control_dir, allowed=(0, 128))
                    raise
                try:
                    set_branch_pr_url(target_path, target.name, canonical_url)
                    set_branch_role(target_path, target.name, "review")
                except CliError as exc:
                    raise CliError(
                        "METADATA_FAILED",
                        f"{exc.message}\nThe review worktree remains at: {target_path}",
                        fix=f"Record PR association with: gh-pr-associate {canonical_url}",
                    ) from exc

    if existing is not None:
        prep_result = _prepare_review_worktree(
            config,
            existing.path,
            prepare=prepare,
            dry_run=dry_run,
            check_already_prepared=True,
        )
        resolved_ticket = existing.ticket or ticket
        space_label = review_space_label(number, ticket=resolved_ticket)
        herdr_result = (
            open_review_in_herdr(
                existing.path,
                number,
                ticket=resolved_ticket,
                tab_label=None,
                focus=focus,
                new_tab=False,
                force=force_herdr,
                dry_run=dry_run,
                env=env,
            )
            if herdr
            else {"status": "skipped", "reason": "disabled"}
        )
        return {
            "action": "review",
            "created": False,
            "reused": True,
            "pr_number": number,
            "pr_url": canonical_url,
            "title": title,
            "ticket": resolved_ticket,
            "name": existing.path.name,
            "space_label": space_label,
            "branch": existing.branch,
            "role": existing.role or "review",
            "path": os.fspath(existing.path),
            "siblings": siblings,
            "sync": sync_result,
            "prepare": prep_result,
            "herdr": herdr_result,
            "dry_run": dry_run,
        }

    assert target is not None and target_path is not None
    if dry_run:
        prep_result = _prepare_review_worktree(
            config,
            target_path,
            prepare=prepare,
            dry_run=True,
        )
        herdr_result = (
            open_review_in_herdr(
                target_path,
                number,
                ticket=target.ticket,
                tab_label=target.tab_label,
                focus=focus,
                new_tab=True,
                force=force_herdr,
                dry_run=True,
                env=env,
            )
            if herdr
            else {"status": "skipped", "reason": "disabled"}
        )
        return {
            "action": "review",
            "created": False,
            "reused": False,
            "pr_number": number,
            "pr_url": canonical_url,
            "title": title,
            "ticket": target.ticket,
            "name": target.name,
            "space_label": target.space_label,
            "branch": target.name,
            "role": "review",
            "path": os.fspath(target_path),
            "siblings": siblings,
            "adopted_stale_branch": adopted_stale_branch,
            "prepare": prep_result,
            "herdr": herdr_result,
            "dry_run": True,
        }

    prep_result = _prepare_review_worktree(
        config,
        target_path,
        prepare=prepare,
        dry_run=False,
    )
    herdr_result = (
        open_review_in_herdr(
            target_path,
            number,
            ticket=target.ticket,
            tab_label=target.tab_label,
            focus=focus,
            new_tab=True,
            force=force_herdr,
            dry_run=False,
            env=env,
        )
        if herdr
        else {"status": "skipped", "reason": "disabled"}
    )
    return {
        "action": "review",
        "created": True,
        "reused": False,
        "pr_number": number,
        "pr_url": canonical_url,
        "title": title,
        "ticket": target.ticket,
        "name": target.name,
        "space_label": target.space_label,
        "branch": target.name,
        "role": "review",
        "path": os.fspath(target_path),
        "siblings": siblings,
        "adopted_stale_branch": adopted_stale_branch,
        "prepare": prep_result,
        "herdr": herdr_result,
        "dry_run": False,
    }


def existing_candidate_numbers(
    candidates: list[ReviewCandidate],
    worktrees: list[WorktreeRecord],
) -> set[int]:
    existing: set[int] = set()
    for candidate in candidates:
        ticket = extract_ticket_from_title(candidate.title)
        if find_existing_pr_worktree(worktrees, candidate.number, candidate.url, ticket) is not None:
            existing.add(candidate.number)
    return existing


def review_all(
    config: Config,
    control_dir: Path,
    *,
    prepare: bool = True,
    herdr: bool = False,
    force_herdr: bool = False,
    focus: bool = True,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], int]:
    candidates = load_review_candidates(config, control_dir)
    worktrees = list_worktrees(control_dir)
    existing_nums = existing_candidate_numbers(candidates, worktrees)

    to_create: list[ReviewCandidate] = []
    skipped: list[ReviewCandidate] = []
    for candidate in candidates:
        if candidate.number in existing_nums:
            skipped.append(candidate)
        else:
            to_create.append(candidate)

    created_items: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []

    for candidate in to_create:
        try:
            item = review_pr(
                candidate.url,
                config,
                control_dir,
                prepare=prepare,
                herdr=herdr,
                force_herdr=force_herdr,
                focus=focus,
                reuse=False,
                dry_run=dry_run,
                env=env,
            )
            created_items.append(item)
        except CliError as exc:
            failed_items.append(
                {
                    "pr_number": candidate.number,
                    "pr_url": candidate.url,
                    "title": candidate.title,
                    "error": {"code": exc.code, "message": exc.message, "fix": exc.fix},
                }
            )

    payload = {
        "action": "review-all",
        "requested_count": len(candidates),
        "skipped": [
            {"pr_number": c.number, "pr_url": c.url, "title": c.title} for c in skipped
        ],
        "created": created_items,
        "failed": failed_items,
        "dry_run": dry_run,
    }
    return payload, (1 if failed_items else 0)

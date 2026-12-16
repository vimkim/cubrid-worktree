"""Tests for PR review checkout naming, metadata safety guards, interactive/all modes."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from cubrid_worktree.cli import main
from cubrid_worktree.config import resolve_config
from cubrid_worktree.git_ops import set_branch_role
from cubrid_worktree.review import review_pr


class ReviewWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parent = self.root / "cb"
        self.control = self.parent / "develop"
        self.control.mkdir(parents=True)
        (self.control / ".git").mkdir()
        self.justfile = self.root / "personal.just"
        self.justfile.write_text("prepare-build:\n\t@true\n")

        self.pr_titles = {7887: "[cbrd-27325] Rediscover free heap pages"}
        self.registered_paths = [self.control]
        self.branches: dict[str, dict[str, str]] = {}
        self.candidates = [
            {
                "number": 7887,
                "title": self.pr_titles[7887],
                "url": "https://github.com/CUBRID/cubrid/pull/7887",
                "author_login": "reviewer1",
                "created_at": "2026-11-20T01:02:03Z",
                "is_draft": False,
                "approved_count": 0,
                "reviewer_pool_count": 3,
                "requested": True,
                "review_state": "not reviewed",
            }
        ]
        self.calls: list[tuple[list[str], Path]] = []
        self.fzf_returncode = 0
        self.fzf_selection = "https://github.com/CUBRID/cubrid/pull/7887"
        self.fzf_input = ""
        self.prepare_returncode = 0
        self.checkout_returncodes: dict[int, int] = {}

    def _env(self) -> dict[str, str]:
        return {
            "HOME": os.fspath(self.root),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CUBRID_WORKTREE_CONTROL_DIR": os.fspath(self.control),
            "CUBRID_WORKTREE_PARENT": os.fspath(self.parent),
            "CUBRID_WORKTREE_PREPARE_JUSTFILE": os.fspath(self.justfile),
            "HERDR_ENV": "0",
        }

    def _subprocess_run(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cwd = Path(os.fspath(kwargs.get("cwd") or self.control))
        self.calls.append((list(command), cwd))

        if command[:3] == ["git", "rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(command, 0, f"{self.control}\n", "")
        if command[:4] == ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]:
            return subprocess.CompletedProcess(command, 0, f"{self.control / '.git'}\n", "")
        if command[:3] == ["git", "worktree", "remove"]:
            target = Path(command[-1])
            shutil.rmtree(target, ignore_errors=True)
            resolved = target.resolve()
            self.registered_paths = [p for p in self.registered_paths if p.resolve() != resolved]
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["git", "branch", "-D"]:
            self.branches.pop(command[3], None)
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["git", "worktree", "list", "--porcelain"]:
            chunks = []
            for wt_path in self.registered_paths:
                branch = next(
                    (b for b, meta in self.branches.items() if meta.get("path") == os.fspath(wt_path)),
                    "develop" if wt_path == self.control else wt_path.name,
                )
                chunks.append(f"worktree {wt_path}\0HEAD deadbeef\0branch refs/heads/{branch}\0\0")
            return subprocess.CompletedProcess(command, 0, "".join(chunks), "")
        if command[:4] == ["git", "config", "--local", "--get-regexp"]:
            lines = []
            for branch, meta in self.branches.items():
                for key in ("pr-url", "cubrid-role"):
                    if key in meta:
                        lines.append(f"branch.{branch}.{key} {meta[key]}")
            return subprocess.CompletedProcess(command, 0 if lines else 1, "\n".join(lines), "")
        if command[:4] == ["git", "show-ref", "--verify", "--quiet"]:
            ref = command[4]
            branch = ref.removeprefix("refs/heads/")
            exists = branch in self.branches or any(p.name == branch for p in self.registered_paths if p != self.control)
            return subprocess.CompletedProcess(command, 0 if exists else 1, "", "")
        if command[:4] == ["git", "config", "--local", "--replace-all"]:
            key = command[4]
            val = command[5]
            rem = key.removeprefix("branch.")
            branch_name, attr = rem.rsplit(".", 1)
            self.branches.setdefault(branch_name, {})[attr] = val
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["git", "status"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["git", "ls-files", "--stage"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["git", "remote", "-v"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "origin\thttps://github.com/CUBRID/cubrid (fetch)\norigin\thttps://github.com/CUBRID/cubrid (push)\n",
                "",
            )
        if command[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["git", "rev-parse", "--verify", "--quiet"]:
            return subprocess.CompletedProcess(command, 0, "deadbeef\n", "")
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["git", "merge"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["git", "reset"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["git", "submodule", "update"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["gh", "pr", "view"]:
            number = int(command[3].rsplit("/", 1)[-1])
            repo = command[command.index("--repo") + 1] if "--repo" in command else "CUBRID/cubrid"
            metadata = {
                "number": number,
                "title": self.pr_titles[number],
                "url": f"https://github.com/{repo}/pull/{number}",
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(metadata), "")
        if command[:3] == ["gh", "pr", "checkout"]:
            number = int(command[3])
            rc = self.checkout_returncodes.get(number, 0)
            if rc == 0:
                target = Path(command[command.index("--worktree") + 1])
                branch = command[command.index("--branch") + 1]
                target.mkdir(parents=True, exist_ok=True)
                self.registered_paths.append(target)
                self.branches.setdefault(branch, {})["path"] = os.fspath(target)
            return subprocess.CompletedProcess(command, rc, "", "checkout failed" if rc else "")
        if command[0] == "cubrid-dev2-pr":
            return subprocess.CompletedProcess(command, 0, json.dumps(self.candidates), "")
        if command[0] == "fzf":
            self.fzf_input = str(kwargs.get("input", ""))
            return subprocess.CompletedProcess(command, self.fzf_returncode, self.fzf_selection, "")
        if command[0] == "just":
            return subprocess.CompletedProcess(
                command,
                self.prepare_returncode,
                "",
                "prepare failed" if self.prepare_returncode else "",
            )
        raise AssertionError(f"Unexpected command: {command}")

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=self._subprocess_run),
            mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name == "cubrid-dev2-pr" else None),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(list(argv), env=self._env())
        return code, stdout.getvalue(), stderr.getvalue()

    def test_first_review_uses_ticket_name_and_sets_review_role(self) -> None:
        code, stdout, stderr = self._run_cli("review", "7887", "--json")
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)["data"]
        self.assertEqual(data["name"], "CBRD-27325")
        self.assertEqual(data["space_label"], "CBRD-27325-pr-7887-review")
        self.assertEqual(data["branch"], "CBRD-27325")
        self.assertEqual(data["role"], "review")
        self.assertEqual(self.branches["CBRD-27325"]["cubrid-role"], "review")
        self.assertEqual(
            self.branches["CBRD-27325"]["pr-url"],
            "https://github.com/CUBRID/cubrid/pull/7887",
        )

    def test_occupied_ticket_falls_back_to_ticket_pr_number(self) -> None:
        occupied_path = self.parent / "CBRD-27325"
        occupied_path.mkdir()
        self.registered_paths.append(occupied_path)
        self.branches["CBRD-27325"] = {"path": os.fspath(occupied_path), "cubrid-role": "implement"}

        code, stdout, stderr = self._run_cli(
            "review", "https://github.com/CUBRID/cubrid/pull/7887", "--json"
        )
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)["data"]
        self.assertEqual(data["name"], "CBRD-27325-pr-7887")
        self.assertEqual(data["space_label"], "CBRD-27325-pr-7887-review")
        self.assertEqual(data["branch"], "CBRD-27325-pr-7887")
        self.assertEqual(data["role"], "review")

    def test_unticketed_pr_uses_pr_number(self) -> None:
        self.pr_titles[9001] = "Fix typo in docs"
        code, stdout, stderr = self._run_cli("review", "9001", "--no-prepare", "--json")
        self.assertEqual(code, 0, stderr)
        data = json.loads(stdout)["data"]
        self.assertEqual(data["name"], "PR-9001")
        self.assertEqual(data["space_label"], "PR-9001-review")
        self.assertIsNone(data["ticket"])

    def test_interactive_detects_legacy_existing_review_and_reuses_when_requested(self) -> None:
        legacy = self.parent / "review-CBRD-27325-pr-7887"
        legacy.mkdir()
        self.registered_paths.append(legacy)
        self.branches["review-CBRD-27325-pr-7887"] = {
            "path": os.fspath(legacy),
            "pr-url": "https://github.com/CUBRID/cubrid/pull/7887",
            "cubrid-role": "review",
        }
        code, _, stderr = self._run_cli("review", "--interactive")
        self.assertEqual(code, 1)
        self.assertIn("[existing] #7887", self.fzf_input)
        self.assertIn("ALREADY_EXISTS", stderr)

        code_reuse, stdout_reuse, err_reuse = self._run_cli("review", "7887", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code_reuse, 0, err_reuse)
        data_reuse = json.loads(stdout_reuse)["data"]
        self.assertTrue(data_reuse["reused"])
        self.assertEqual(data_reuse["name"], "review-CBRD-27325-pr-7887")
        self.assertEqual(data_reuse["space_label"], "CBRD-27325-pr-7887-review")

    def test_review_all_continues_on_failure_and_skips_existing(self) -> None:
        self.pr_titles[7888] = "[CBRD-28888] Another fix"
        self.candidates.append(
            {
                "number": 7888,
                "title": self.pr_titles[7888],
                "url": "https://github.com/CUBRID/cubrid/pull/7888",
                "author_login": "reviewer2",
                "created_at": "2026-11-21T01:02:03Z",
                "is_draft": False,
                "approved_count": 1,
                "reviewer_pool_count": 3,
                "requested": True,
                "review_state": "commented",
            }
        )
        self.checkout_returncodes[7887] = 5
        code, stdout, stderr = self._run_cli("review", "--all", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        err_payload = json.loads(stderr)
        self.assertFalse(err_payload["ok"])
        self.assertEqual(err_payload["error"]["code"], "PARTIAL_FAILURE")
        details = err_payload["error"]["details"]
        self.assertEqual([item["pr_number"] for item in details["created"]], [7888])
        self.assertEqual([item["pr_number"] for item in details["failed"]], [7887])
        # Verify 7888 was still processed even though 7887 failed.
        self.assertIn("CBRD-28888", self.branches)
        self.assertEqual(self.branches["CBRD-28888"]["cubrid-role"], "review")

    def test_prepare_failure_preserves_worktree_and_returns_retry_fix(self) -> None:
        self.prepare_returncode = 9
        code, stdout, stderr = self._run_cli("review", "7887", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        err = json.loads(stderr)["error"]
        self.assertEqual(err["code"], "PREPARE_FAILED")
        self.assertIn("Retry preparation with:", err["fix"])
        self.assertTrue((self.parent / "CBRD-27325").is_dir())

    def test_review_with_herdr_opens_ticket_pr_space_or_sub_tab(self) -> None:
        herdr_cmds: list[list[str]] = []
        workspaces_json = '{"result":{"workspaces":[]}}'

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["herdr", "workspace", "list"]:
                herdr_cmds.append(list(command))
                return subprocess.CompletedProcess(command, 0, workspaces_json, "")
            if command[:3] == ["herdr", "workspace", "create"]:
                herdr_cmds.append(list(command))
                return subprocess.CompletedProcess(
                    command,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w2"},"tab":{"tab_id":"w2:t1"},"root_pane":{"pane_id":"w2:p1"}}}',
                    "",
                )
            if command[:3] == ["herdr", "pane", "list"]:
                herdr_cmds.append(list(command))
                return subprocess.CompletedProcess(command, 0, '{"result":{"panes":[]}}', "")
            if command[:3] == ["herdr", "tab", "create"]:
                herdr_cmds.append(list(command))
                return subprocess.CompletedProcess(
                    command,
                    0,
                    '{"result":{"tab":{"tab_id":"w1:t2"},"root_pane":{"pane_id":"w1:p2"}}}',
                    "",
                )
            if command[:3] == ["herdr", "workspace", "focus"]:
                herdr_cmds.append(list(command))
                return subprocess.CompletedProcess(command, 0, "{}", "")
            return self._subprocess_run(command, **kwargs)

        env = dict(self._env())
        env["HERDR_ENV"] = "1"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["review", "7887", "--no-prepare", "--json"], env=env)
        self.assertEqual(code, 0, stderr.getvalue())
        data = json.loads(stdout.getvalue())["data"]
        self.assertEqual(data["space_label"], "CBRD-27325-pr-7887-review")
        self.assertEqual(data["herdr"]["space_label"], "CBRD-27325-pr-7887-review")
        self.assertIn(
            [
                "herdr",
                "workspace",
                "create",
                "--cwd",
                os.fspath(self.parent / "CBRD-27325"),
                "--label",
                "CBRD-27325-pr-7887-review",
                "--focus",
            ],
            herdr_cmds,
        )

        # When the ticket Space already exists, reuse it with a `review-pr-7887` sub-tab.
        herdr_cmds.clear()
        workspaces_json = '{"result":{"workspaces":[{"workspace_id":"w1","label":"CBRD-27325"}]}}'
        stdout2 = io.StringIO()
        stderr2 = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
            redirect_stdout(stdout2),
            redirect_stderr(stderr2),
        ):
            code2 = main(["review", "7887", "--reuse", "--no-prepare", "--json"], env=env)
        self.assertEqual(code2, 0, stderr2.getvalue())
        data2 = json.loads(stdout2.getvalue())["data"]
        self.assertEqual(data2["herdr"]["status"], "tab_created")
        self.assertEqual(data2["herdr"]["workspace_id"], "w1")
        self.assertEqual(data2["herdr"]["tab_label"], "review-pr-7887")

    def test_name_pr_is_read_only_and_handles_variants(self) -> None:
        code1, out1, err1 = self._run_cli("name", "--pr", "7887", "--json")
        self.assertEqual(code1, 0, err1)
        data1 = json.loads(out1)["data"]
        self.assertEqual(data1["action"], "name")
        self.assertEqual(data1["ticket"], "CBRD-27325")
        self.assertEqual(data1["name"], "CBRD-27325")
        self.assertEqual(data1["space_label"], "CBRD-27325-pr-7887-review")
        self.assertFalse(data1["existing"])
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "checkout"] for cmd, _ in self.calls))
        self.assertFalse(any(cmd[:3] == ["git", "config", "--local"] and "--replace-all" in cmd for cmd, _ in self.calls))

        # Occupied ticket dir -> name resolves CBRD-27325-pr-7887 for worktree and CBRD-27325-pr-7887-review for space_label.
        occupied = self.parent / "CBRD-27325"
        occupied.mkdir()
        self.registered_paths.append(occupied)
        self.branches["CBRD-27325"] = {"path": os.fspath(occupied), "cubrid-role": "implement"}
        code2, out2, err2 = self._run_cli("name", "--pr", "7887", "--json")
        self.assertEqual(code2, 0, err2)
        data2 = json.loads(out2)["data"]
        self.assertEqual(data2["name"], "CBRD-27325-pr-7887")
        self.assertEqual(data2["space_label"], "CBRD-27325-pr-7887-review")
        self.assertFalse(data2["existing"])

        # --plain output
        code_plain, out_plain, err_plain = self._run_cli("name", "--pr", "7887", "--plain")
        self.assertEqual(code_plain, 0, err_plain)
        self.assertEqual(out_plain.strip(), "CBRD-27325\tCBRD-27325-pr-7887\tCBRD-27325-pr-7887-review")

        # Unticketed PR -> PR-<N> worktree and PR-<N>-review Space
        self.pr_titles[9001] = "Fix typo in docs"
        code3, out3, err3 = self._run_cli("name", "--pr", "9001", "--json")
        self.assertEqual(code3, 0, err3)
        data3 = json.loads(out3)["data"]
        self.assertIsNone(data3["ticket"])
        self.assertEqual(data3["name"], "PR-9001")
        self.assertEqual(data3["space_label"], "PR-9001-review")

        # --title bypasses gh pr view
        self.calls.clear()
        code4, out4, err4 = self._run_cli(
            "name", "--pr", "8888", "--title", "[CBRD-29000] Offline title", "--json"
        )
        self.assertEqual(code4, 0, err4)
        data4 = json.loads(out4)["data"]
        self.assertEqual(data4["ticket"], "CBRD-29000")
        self.assertEqual(data4["space_label"], "CBRD-29000-pr-8888-review")
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "view"] for cmd, _ in self.calls))

        # Existing review worktree reports existing=True
        existing_rev = self.parent / "CBRD-27325-pr-7887"
        existing_rev.mkdir()
        self.registered_paths.append(existing_rev)
        self.branches["CBRD-27325-pr-7887"] = {
            "path": os.fspath(existing_rev),
            "pr-url": "https://github.com/CUBRID/cubrid/pull/7887",
            "cubrid-role": "review",
        }
        code5, out5, err5 = self._run_cli("name", "--pr", "7887", "--json")
        self.assertEqual(code5, 0, err5)
        data5 = json.loads(out5)["data"]
        self.assertTrue(data5["existing"])
        self.assertEqual(data5["name"], "CBRD-27325-pr-7887")
        self.assertEqual(data5["space_label"], "CBRD-27325-pr-7887-review")

    def test_open_review_worktree_uses_review_space_label(self) -> None:
        rev_path = self.parent / "CBRD-27325"
        rev_path.mkdir()
        self.registered_paths.append(rev_path)
        self.branches["CBRD-27325"] = {
            "path": os.fspath(rev_path),
            "pr-url": "https://github.com/CUBRID/cubrid/pull/7887",
            "cubrid-role": "review",
        }
        env = dict(self._env())
        env["HERDR_ENV"] = "1"
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=self._subprocess_run),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["open", "CBRD-27325", "--dry-run", "--json"], env=env)
        self.assertEqual(code, 0, stderr.getvalue())
        data = json.loads(stdout.getvalue())["data"]
        self.assertEqual(data["space_label"], "CBRD-27325-pr-7887-review")
        self.assertEqual(data["herdr"]["space_label"], "CBRD-27325-pr-7887-review")

    def test_review_retries_config_lock_error_after_cleaning_partial_worktree(self) -> None:
        checkout_attempts = 0

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal checkout_attempts
            if command[:3] == ["gh", "pr", "checkout"]:
                self.calls.append((list(command), Path(os.fspath(kwargs.get("cwd") or self.control))))
                checkout_attempts += 1
                target = Path(command[command.index("--worktree") + 1])
                branch = command[command.index("--branch") + 1]
                target.mkdir(parents=True, exist_ok=True)
                if target not in self.registered_paths:
                    self.registered_paths.append(target)
                self.branches.setdefault(branch, {})["path"] = os.fspath(target)
                if checkout_attempts == 1:
                    return subprocess.CompletedProcess(
                        command,
                        255,
                        "",
                        "error: could not lock config file /tmp/repo/.git/config: File exists",
                    )
                return subprocess.CompletedProcess(command, 0, "", "")
            return self._subprocess_run(command, **kwargs)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
            mock.patch("cubrid_worktree.review.time.sleep") as mock_sleep,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["review", "7887", "--no-prepare", "--json"], env=self._env())

        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(checkout_attempts, 2)
        mock_sleep.assert_called_once()
        data = json.loads(stdout.getvalue())["data"]
        self.assertEqual(data["name"], "CBRD-27325")
        self.assertEqual(data["branch"], "CBRD-27325")
        self.assertEqual(self.branches["CBRD-27325"]["cubrid-role"], "review")
        self.assertEqual(
            self.branches["CBRD-27325"]["pr-url"],
            "https://github.com/CUBRID/cubrid/pull/7887",
        )
        self.assertTrue(
            any(cmd[:4] == ["git", "worktree", "remove", "--force"] for cmd, _ in self.calls)
        )
        self.assertTrue(any(cmd[:4] == ["git", "branch", "-D", "CBRD-27325"] for cmd, _ in self.calls))

    def test_review_cleans_up_partial_worktree_when_config_lock_retries_exhausted(self) -> None:
        checkout_attempts = 0

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal checkout_attempts
            if command[:3] == ["gh", "pr", "checkout"]:
                self.calls.append((list(command), Path(os.fspath(kwargs.get("cwd") or self.control))))
                checkout_attempts += 1
                target = Path(command[command.index("--worktree") + 1])
                branch = command[command.index("--branch") + 1]
                target.mkdir(parents=True, exist_ok=True)
                if target not in self.registered_paths:
                    self.registered_paths.append(target)
                self.branches.setdefault(branch, {})["path"] = os.fspath(target)
                return subprocess.CompletedProcess(
                    command,
                    255,
                    "",
                    "error: could not lock config file /tmp/repo/.git/config: File exists",
                )
            return self._subprocess_run(command, **kwargs)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
            mock.patch("cubrid_worktree.review.time.sleep"),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(["review", "7887", "--no-prepare", "--json"], env=self._env())

        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        err = json.loads(stderr.getvalue())["error"]
        self.assertEqual(err["code"], "EXTERNAL_COMMAND_FAILED")
        self.assertEqual(checkout_attempts, 4)
        self.assertFalse((self.parent / "CBRD-27325").exists())
        self.assertNotIn("CBRD-27325", self.branches)

    def test_set_branch_metadata_retries_on_config_lock_error(self) -> None:
        config_attempts = 0

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal config_attempts
            if command[:4] == ["git", "config", "--local", "--replace-all"]:
                config_attempts += 1
                if config_attempts == 1:
                    return subprocess.CompletedProcess(
                        command,
                        255,
                        "",
                        "error: could not lock config file /tmp/repo/.git/config: File exists",
                    )
            return self._subprocess_run(command, **kwargs)

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("cubrid_worktree.git_ops.time.sleep") as mock_sleep,
        ):
            set_branch_role(self.control, "CBRD-27325", "review")

        self.assertEqual(config_attempts, 2)
        mock_sleep.assert_called_once()
        self.assertEqual(self.branches["CBRD-27325"]["cubrid-role"], "review")

    def test_concurrent_reviews_serialize_on_control_repo_lock(self) -> None:
        git = shutil.which("git")
        if not git:
            self.skipTest("git is required")

        import time

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            parent = root / "cb"
            parent.mkdir()
            remote = root / "origin.git"
            seed = root / "seed"
            control = parent / "develop"
            git_env = {
                "HOME": os.fspath(root / "home"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
                "CUBRID_WORKTREE_CONTROL_DIR": os.fspath(control),
                "CUBRID_WORKTREE_PARENT": os.fspath(parent),
                "HERDR_ENV": "0",
            }
            (root / "home").mkdir()

            def run_real_git(cwd: Path, *args: object) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [git, "-C", os.fspath(cwd), *map(str, args)],
                    env=git_env,
                    check=True,
                    capture_output=True,
                    text=True,
                )

            run_real_git(root, "init", "--bare", "--initial-branch=develop", remote)
            run_real_git(root, "clone", remote, seed)
            (seed / "README.md").write_text("base\n")
            run_real_git(seed, "add", ".")
            run_real_git(seed, "commit", "-m", "initial")
            run_real_git(seed, "push", "-u", "origin", "develop")
            run_real_git(root, "clone", remote, control)

            real_subprocess_run = subprocess.run
            titles = {
                8972: "[CBRD-27325] First PR",
                8973: "[CBRD-27326] Second PR",
            }
            state_lock = threading.Lock()
            active = 0
            max_active = 0

            def selective_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal active, max_active
                if command[:3] == ["gh", "pr", "view"]:
                    number = int(command[3].rsplit("/", 1)[-1])
                    payload = {
                        "number": number,
                        "title": titles[number],
                        "url": f"https://github.com/CUBRID/cubrid/pull/{number}",
                    }
                    return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
                if command[:3] == ["gh", "pr", "checkout"]:
                    with state_lock:
                        active += 1
                        max_active = max(max_active, active)
                    try:
                        time.sleep(0.1)
                        target = Path(command[command.index("--worktree") + 1])
                        branch = command[command.index("--branch") + 1]
                        run_real_git(control, "worktree", "add", "-b", branch, target, "HEAD")
                        run_real_git(control, "config", "--local", f"branch.{branch}.remote", "origin")
                        return subprocess.CompletedProcess(command, 0, "", "")
                    finally:
                        with state_lock:
                            active -= 1
                merged_kwargs = dict(kwargs)
                merged_kwargs.setdefault("env", git_env)
                return real_subprocess_run(command, **merged_kwargs)

            config = resolve_config(env=git_env)
            barrier = threading.Barrier(2)
            results: dict[int, dict[str, object]] = {}
            errors: list[BaseException] = []

            def worker(pr_number: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    results[pr_number] = review_pr(
                        str(pr_number),
                        config,
                        control,
                        prepare=False,
                        herdr=False,
                        env=git_env,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced by assertEqual
                    errors.append(exc)

            with mock.patch("subprocess.run", side_effect=selective_run):
                threads = [
                    threading.Thread(target=worker, args=(8972,)),
                    threading.Thread(target=worker, args=(8973,)),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=15)

            self.assertEqual(errors, [])
            self.assertEqual(max_active, 1)
            self.assertEqual(set(results), {8972, 8973})
            self.assertTrue((parent / "CBRD-27325").is_dir())
            self.assertTrue((parent / "CBRD-27326").is_dir())
            self.assertTrue((control / ".git" / "cubrid-worktree.lock").is_file())
            self.assertEqual(
                run_real_git(control, "config", "--local", "--get", "branch.CBRD-27325.cubrid-role").stdout.strip(),
                "review",
            )
            self.assertEqual(
                run_real_git(control, "config", "--local", "--get", "branch.CBRD-27326.pr-url").stdout.strip(),
                "https://github.com/CUBRID/cubrid/pull/8973",
            )

    def test_testcase_repo_review_skips_prepare_build_and_submodules(self) -> None:
        self.pr_titles[5314] = "[CBRD-28107] Add testcase for OOS"
        repo = "CUBRID/cubrid-testcases-private-ex"

        # 1. Dry-run skips prepare-build
        dry_code, dry_out, dry_err = self._run_cli("review", "5314", "--repo", repo, "--dry-run", "--json")
        self.assertEqual(dry_code, 0, dry_err)
        dry_data = json.loads(dry_out)["data"]
        self.assertEqual(
            dry_data["prepare"],
            {"status": "skipped", "reason": f"non-engine repository ({repo})"},
        )
        self.assertFalse(any(cmd[0] == "just" for cmd, _ in self.calls))

        # 2. Fresh checkout skips prepare-build
        self.calls.clear()
        code, out, err = self._run_cli("review", "5314", "--repo", repo, "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertEqual(
            data["prepare"],
            {"status": "skipped", "reason": f"non-engine repository ({repo})"},
        )
        self.assertFalse(any(cmd[0] == "just" for cmd, _ in self.calls))

        # 3. Reuse skips prepare-build and submodule update
        self.calls.clear()
        reuse_code, reuse_out, reuse_err = self._run_cli("review", "5314", "--repo", repo, "--reuse", "--json")
        self.assertEqual(reuse_code, 0, reuse_err)
        reuse_data = json.loads(reuse_out)["data"]
        self.assertEqual(
            reuse_data["prepare"],
            {"status": "skipped", "reason": f"non-engine repository ({repo})"},
        )
        self.assertEqual(reuse_data["sync"]["submodules_updated"], [])
        self.assertFalse(any(cmd[0] == "just" for cmd, _ in self.calls))
        self.assertFalse(any(cmd[:3] == ["git", "submodule", "update"] for cmd, _ in self.calls))

    def test_engine_repo_review_still_runs_prepare_build(self) -> None:
        self.calls.clear()
        code, out, err = self._run_cli("review", "7887", "--repo", "CUBRID/cubrid", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertEqual(data["prepare"]["status"], "prepared")
        self.assertTrue(any(cmd[0] == "just" for cmd, _ in self.calls))


class ReviewReuseSyncIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        git = shutil.which("git")
        if not git:
            self.skipTest("git is required")
        self.git = git
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parent = self.root / "cb"
        self.parent.mkdir()
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.control = self.parent / "develop"
        self.sub_remote = self.root / "cubrid-cci.git"
        self.sub_seed = self.root / "cubrid-cci-seed"
        self.env = {
            "HOME": os.fspath(self.root / "home"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "protocol.file.allow",
            "GIT_CONFIG_VALUE_0": "always",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "CUBRID_WORKTREE_CONTROL_DIR": os.fspath(self.control),
            "CUBRID_WORKTREE_PARENT": os.fspath(self.parent),
            "HERDR_ENV": "0",
        }
        (self.root / "home").mkdir()

        # Submodule bare remote + initial commit
        self._git(self.root, "init", "--bare", "--initial-branch=main", self.sub_remote)
        self._git(self.root, "clone", self.sub_remote, self.sub_seed)
        (self.sub_seed / "cci.txt").write_text("v1\n")
        self._git(self.sub_seed, "add", ".")
        self._git(self.sub_seed, "commit", "-m", "cci v1")
        self._git(self.sub_seed, "push", "-u", "origin", "main")

        # Main bare remote + initial commit + submodule
        self._git(self.root, "init", "--bare", "--initial-branch=develop", self.remote)
        self._git(self.root, "clone", self.remote, self.seed)
        (self.seed / "README.md").write_text("base\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "base")
        self._git(self.seed, "submodule", "add", os.fspath(self.sub_remote), "cubrid-cci")
        self._git(self.seed, "commit", "-m", "add cubrid-cci")
        self._git(self.seed, "push", "-u", "origin", "develop")

        # Control checkout
        self._git(self.root, "clone", self.remote, self.control)

        # PR 9014 initial commit
        self._git(self.seed, "checkout", "-b", "pr-9014")
        (self.seed / "feature.txt").write_text("pr v1\n")
        self._git(self.seed, "add", "feature.txt")
        self._git(self.seed, "commit", "-m", "pr v1")
        self.pr_v1_sha = self._git(self.seed, "rev-parse", "HEAD")
        self._git(self.seed, "push", "origin", f"{self.pr_v1_sha}:refs/pull/9014/head")
        self._git(self.seed, "checkout", "develop")

    def _git(self, cwd: Path, *args: object) -> str:
        return subprocess.run(
            [self.git, "-C", os.fspath(cwd), *map(str, args)],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _run_review(self, *argv: str, pr_title: str = "[CBRD-27761] Fix review reuse") -> tuple[int, str, str]:
        real_run = subprocess.run

        def selective_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["gh", "pr", "view"]:
                number = int(command[3].rsplit("/", 1)[-1])
                payload = {
                    "number": number,
                    "title": pr_title,
                    "url": f"https://github.com/CUBRID/cubrid/pull/{number}",
                }
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            if command[:3] == ["gh", "pr", "checkout"]:
                number = int(command[3])
                target = Path(command[command.index("--worktree") + 1])
                branch = command[command.index("--branch") + 1]
                self._git(self.control, "fetch", "origin", f"refs/pull/{number}/head")
                self._git(self.control, "worktree", "add", "-b", branch, target, "FETCH_HEAD")
                return subprocess.CompletedProcess(command, 0, "", "")
            merged_kwargs = dict(kwargs)
            merged_kwargs.setdefault("env", self.env)
            return real_run(command, **merged_kwargs)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=selective_run),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(list(argv), env=self.env)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_reuse_fast_forwards_review_worktree_and_syncs_populated_submodule(self) -> None:
        code1, _, err1 = self._run_review("review", "9014", "--no-prepare", "--json")
        self.assertEqual(code1, 0, err1)
        wt = self.parent / "CBRD-27761"
        self._git(wt, "submodule", "update", "--init", "cubrid-cci")
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), self.pr_v1_sha)
        self.assertEqual((wt / "cubrid-cci" / "cci.txt").read_text(), "v1\n")

        # Advance submodule and PR 9014 head on upstream.
        (self.sub_seed / "cci.txt").write_text("v2\n")
        self._git(self.sub_seed, "add", "cci.txt")
        self._git(self.sub_seed, "commit", "-m", "cci v2")
        self._git(self.sub_seed, "push", "origin", "main")
        sub_v2_sha = self._git(self.sub_seed, "rev-parse", "HEAD")

        self._git(self.seed, "checkout", "pr-9014")
        self._git(self.seed / "cubrid-cci", "fetch", "origin", "main")
        self._git(self.seed / "cubrid-cci", "checkout", sub_v2_sha)
        (self.seed / "feature.txt").write_text("pr v2\n")
        self._git(self.seed, "add", "feature.txt", "cubrid-cci")
        self._git(self.seed, "commit", "-m", "pr v2 with submodule bump")
        pr_v2_sha = self._git(self.seed, "rev-parse", "HEAD")
        self._git(self.seed, "push", "origin", f"{pr_v2_sha}:refs/pull/9014/head")

        # Dry run must not mutate HEAD or submodule.
        dry_code, dry_out, dry_err = self._run_review("review", "9014", "--reuse", "--dry-run", "--no-prepare", "--json")
        self.assertEqual(dry_code, 0, dry_err)
        dry_data = json.loads(dry_out)["data"]
        self.assertEqual(dry_data["sync"]["status"], "dry_run")
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), self.pr_v1_sha)

        # Actual --reuse fast-forwards branch and updates populated submodule.
        code2, out2, err2 = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code2, 0, err2)
        data2 = json.loads(out2)["data"]
        self.assertTrue(data2["reused"])
        self.assertEqual(data2["sync"]["status"], "fast_forwarded")
        self.assertEqual(data2["sync"]["before"], self.pr_v1_sha)
        self.assertEqual(data2["sync"]["after"], pr_v2_sha)
        self.assertEqual(data2["sync"]["submodules_updated"], ["cubrid-cci"])
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), pr_v2_sha)
        self.assertEqual((wt / "feature.txt").read_text(), "pr v2\n")
        self.assertEqual((wt / "cubrid-cci" / "cci.txt").read_text(), "v2\n")
        self.assertEqual(self._git(wt / "cubrid-cci", "rev-parse", "HEAD"), sub_v2_sha)

    def test_reuse_resets_force_pushed_review_branch(self) -> None:
        code1, _, err1 = self._run_review("review", "9014", "--no-prepare", "--json")
        self.assertEqual(code1, 0, err1)
        wt = self.parent / "CBRD-27761"

        # Force-push rewritten PR branch.
        self._git(self.seed, "checkout", "develop")
        self._git(self.seed, "checkout", "-b", "pr-9014-rewritten")
        (self.seed / "feature.txt").write_text("rewritten\n")
        self._git(self.seed, "add", "feature.txt")
        self._git(self.seed, "commit", "-m", "rewritten pr")
        rewritten_sha = self._git(self.seed, "rev-parse", "HEAD")
        self._git(self.seed, "push", "--force", "origin", f"{rewritten_sha}:refs/pull/9014/head")

        code2, out2, err2 = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code2, 0, err2)
        data2 = json.loads(out2)["data"]
        self.assertEqual(data2["sync"]["status"], "reset")
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), rewritten_sha)
        self.assertEqual((wt / "feature.txt").read_text(), "rewritten\n")

    def test_reuse_refuses_dirty_worktree_and_dirty_submodule(self) -> None:
        code1, _, err1 = self._run_review("review", "9014", "--no-prepare", "--json")
        self.assertEqual(code1, 0, err1)
        wt = self.parent / "CBRD-27761"
        self._git(wt, "submodule", "update", "--init", "cubrid-cci")

        (wt / "notes.tmp").write_text("dirty\n")
        fail_wt_code, _, fail_wt_err = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(fail_wt_code, 1)
        self.assertEqual(json.loads(fail_wt_err)["error"]["code"], "DIRTY_WORKTREE")
        (wt / "notes.tmp").unlink()

        (wt / "cubrid-cci" / "subdirty.tmp").write_text("dirty\n")
        fail_sub_code, _, fail_sub_err = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(fail_sub_code, 1)
        self.assertEqual(json.loads(fail_sub_err)["error"]["code"], "DIRTY_SUBMODULE")

    def test_reuse_refuses_diverged_non_review_worktree(self) -> None:
        # Simulate an implement worktree whose pr-url matches PR 9014, with a local diverged commit.
        wt = self.parent / "CBRD-27761"
        self._git(self.control, "worktree", "add", "-b", "CBRD-27761", wt, "develop")
        (wt / "local.txt").write_text("local impl commit\n")
        self._git(wt, "add", "local.txt")
        self._git(wt, "commit", "-m", "local impl commit")
        local_sha = self._git(wt, "rev-parse", "HEAD")
        self._git(self.control, "config", "--local", "branch.CBRD-27761.cubrid-role", "implement")
        self._git(
            self.control,
            "config",
            "--local",
            "branch.CBRD-27761.pr-url",
            "https://github.com/CUBRID/cubrid/pull/9014",
        )

        code, _, stderr = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stderr)["error"]["code"], "NON_FAST_FORWARD")
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), local_sha)

    def test_adopt_stale_orphan_review_branch_with_ticket_pr_suffix(self) -> None:
        # Occupy CBRD-27761 with an implement worktree so review falls back to CBRD-27761-pr-9014.
        impl_wt = self.parent / "CBRD-27761"
        self._git(self.control, "worktree", "add", "-b", "CBRD-27761", impl_wt, "develop")
        self._git(self.control, "config", "--local", "branch.CBRD-27761.cubrid-role", "implement")

        # Leave behind an orphan review branch CBRD-27761-pr-9014 at an old commit (no worktree).
        old_sha = self._git(self.control, "rev-parse", "develop")
        self._git(self.control, "branch", "CBRD-27761-pr-9014", old_sha)
        self._git(self.control, "config", "--local", "branch.CBRD-27761-pr-9014.cubrid-role", "review")
        self._git(
            self.control,
            "config",
            "--local",
            "branch.CBRD-27761-pr-9014.pr-url",
            "https://github.com/CUBRID/cubrid/pull/9014",
        )

        # Dry-run must preserve the orphan branch while reporting adoption.
        dry_code, dry_out, dry_err = self._run_review(
            "review", "9014", "--reuse", "--dry-run", "--no-prepare", "--json"
        )
        self.assertEqual(dry_code, 0, dry_err)
        dry_data = json.loads(dry_out)["data"]
        self.assertTrue(dry_data["adopted_stale_branch"])
        self.assertEqual(dry_data["name"], "CBRD-27761-pr-9014")
        self.assertEqual(self._git(self.control, "rev-parse", "CBRD-27761-pr-9014"), old_sha)
        self.assertFalse((self.parent / "CBRD-27761-pr-9014").exists())

        # Actual run adopts/replaces the stale branch and checks out PR 9014 head.
        code, out, err = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertTrue(data["created"])
        self.assertFalse(data["reused"])
        self.assertTrue(data["adopted_stale_branch"])
        self.assertEqual(data["name"], "CBRD-27761-pr-9014")
        wt = self.parent / "CBRD-27761-pr-9014"
        self.assertTrue(wt.is_dir())
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), self.pr_v1_sha)

    def test_adopt_stale_orphan_review_branch_on_ticket_name(self) -> None:
        old_sha = self._git(self.control, "rev-parse", "develop")
        self._git(self.control, "branch", "CBRD-27761", old_sha)
        self._git(self.control, "config", "--local", "branch.CBRD-27761.cubrid-role", "review")
        self._git(
            self.control,
            "config",
            "--local",
            "branch.CBRD-27761.pr-url",
            "https://github.com/CUBRID/cubrid/pull/9014",
        )

        code, out, err = self._run_review("review", "9014", "--no-prepare", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertTrue(data["adopted_stale_branch"])
        self.assertEqual(data["name"], "CBRD-27761")
        self.assertEqual(self._git(self.parent / "CBRD-27761", "rev-parse", "HEAD"), self.pr_v1_sha)

    def test_adopt_unlabeled_orphan_branch_merged_into_origin_develop(self) -> None:
        impl_wt = self.parent / "CBRD-27761"
        self._git(self.control, "worktree", "add", "-b", "CBRD-27761", impl_wt, "develop")
        self._git(self.control, "config", "--local", "branch.CBRD-27761.cubrid-role", "implement")

        # Unlabeled branch CBRD-27761-pr-9014 at origin/develop (0 unique commits).
        self._git(self.control, "branch", "CBRD-27761-pr-9014", "origin/develop")

        code, out, err = self._run_review("review", "9014", "--no-prepare", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertTrue(data["adopted_stale_branch"])
        self.assertEqual(data["name"], "CBRD-27761-pr-9014")
        self.assertEqual(self._git(self.parent / "CBRD-27761-pr-9014", "rev-parse", "HEAD"), self.pr_v1_sha)

    def test_refuses_orphan_implement_and_unmerged_unlabeled_branches(self) -> None:
        impl_wt = self.parent / "CBRD-27761"
        self._git(self.control, "worktree", "add", "-b", "CBRD-27761", impl_wt, "develop")
        self._git(self.control, "config", "--local", "branch.CBRD-27761.cubrid-role", "implement")

        # 1. Orphan implement branch CBRD-27761-pr-9014 must NEVER be adopted.
        old_sha = self._git(self.control, "rev-parse", "develop")
        self._git(self.control, "branch", "CBRD-27761-pr-9014", old_sha)
        self._git(self.control, "config", "--local", "branch.CBRD-27761-pr-9014.cubrid-role", "implement")

        fail1, _, err1 = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(fail1, 1)
        self.assertEqual(json.loads(err1)["error"]["code"], "ALREADY_EXISTS")
        self.assertEqual(self._git(self.control, "rev-parse", "CBRD-27761-pr-9014"), old_sha)

        # 2. Unlabeled orphan branch with an unmerged commit NOT matching PR head must be refused.
        tmp_wt = self.parent / ".tmp-unmerged"
        self._git(self.control, "worktree", "add", tmp_wt, "CBRD-27761-pr-9014")
        (tmp_wt / "unmerged.txt").write_text("unmerged\n")
        self._git(tmp_wt, "add", "unmerged.txt")
        self._git(tmp_wt, "commit", "-m", "unmerged local commit")
        unmerged_sha = self._git(tmp_wt, "rev-parse", "HEAD")
        self._git(self.control, "worktree", "remove", os.fspath(tmp_wt))
        self._git(self.control, "config", "--local", "--unset-all", "branch.CBRD-27761-pr-9014.cubrid-role")

        fail2, _, err2 = self._run_review("review", "9014", "--reuse", "--no-prepare", "--json")
        self.assertEqual(fail2, 1)
        self.assertEqual(json.loads(err2)["error"]["code"], "ALREADY_EXISTS")
        self.assertEqual(self._git(self.control, "rev-parse", "CBRD-27761-pr-9014"), unmerged_sha)


class RepoDefaultConfigResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_resolve_config_derives_control_and_parent_for_repos(self) -> None:
        base_env = {"HOME": os.fspath(self.home)}

        # 1. Default engine repo CUBRID/cubrid -> ~/gh/cb/develop, ~/gh/cb
        cfg_engine = resolve_config(env=base_env)
        self.assertEqual(cfg_engine.control_dir, self.home / "gh" / "cb" / "develop")
        self.assertEqual(cfg_engine.parent_dir, self.home / "gh" / "cb")

        # 2. Non-engine repo without explicit --control-dir/--parent-dir -> ~/gh/<repo>/develop
        tc_root = self.home / "gh" / "cubrid-testcases-private-ex"
        (tc_root / "develop" / ".git").mkdir(parents=True)
        cfg_tc = resolve_config(repository="CUBRID/cubrid-testcases-private-ex", env=base_env)
        self.assertEqual(cfg_tc.control_dir, tc_root / "develop")
        self.assertEqual(cfg_tc.parent_dir, tc_root)

        # 3. Container --control-dir ~/gh/<repo> normalizes to .../develop and parent ~/gh/<repo>
        cfg_container = resolve_config(
            control_dir=tc_root,
            repository="CUBRID/cubrid-testcases-private-ex",
            env=base_env,
        )
        self.assertEqual(cfg_container.control_dir, tc_root / "develop")
        self.assertEqual(cfg_container.parent_dir, tc_root)

        # 4. Non-engine repo with main/.git resolves .../main, and standalone .git resolves ~/gh/<repo>
        main_root = self.home / "gh" / "my-main-repo"
        (main_root / "main" / ".git").mkdir(parents=True)
        cfg_main = resolve_config(repository="CUBRID/my-main-repo", env=base_env)
        self.assertEqual(cfg_main.control_dir, main_root / "main")
        self.assertEqual(cfg_main.parent_dir, main_root)

        flat_root = self.home / "gh" / "flat-repo"
        (flat_root / ".git").mkdir(parents=True)
        cfg_flat = resolve_config(repository="CUBRID/flat-repo", env=base_env)
        self.assertEqual(cfg_flat.control_dir, flat_root)
        self.assertEqual(cfg_flat.parent_dir, self.home / "gh")

    def test_cli_review_repo_without_control_or_parent_flags_uses_derived_checkout(self) -> None:
        git = shutil.which("git")
        if not git:
            self.skipTest("git is required")

        tc_root = self.home / "gh" / "cubrid-testcases-private-ex"
        tc_root.mkdir(parents=True)
        remote = self.home / "tc-origin.git"
        seed = self.home / "tc-seed"
        tc_control = tc_root / "develop"
        git_env = {
            "HOME": os.fspath(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "HERDR_ENV": "0",
        }
        subprocess.run([git, "init", "--bare", "--initial-branch=develop", os.fspath(remote)], env=git_env, check=True, capture_output=True)
        subprocess.run([git, "clone", os.fspath(remote), os.fspath(seed)], env=git_env, check=True, capture_output=True)
        (seed / "README.md").write_text("tc\n")
        subprocess.run([git, "-C", os.fspath(seed), "add", "."], env=git_env, check=True, capture_output=True)
        subprocess.run([git, "-C", os.fspath(seed), "commit", "-m", "init"], env=git_env, check=True, capture_output=True)
        subprocess.run([git, "-C", os.fspath(seed), "push", "-u", "origin", "develop"], env=git_env, check=True, capture_output=True)
        subprocess.run([git, "clone", os.fspath(remote), os.fspath(tc_control)], env=git_env, check=True, capture_output=True)

        real_run = subprocess.run

        def selective_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[:3] == ["gh", "pr", "view"]:
                payload = {
                    "number": 4921,
                    "title": "[CBRD-28107] Testcase PR",
                    "url": "https://github.com/CUBRID/cubrid-testcases-private-ex/pull/4921",
                }
                return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
            merged_kwargs = dict(kwargs)
            merged_kwargs.setdefault("env", git_env)
            return real_run(command, **merged_kwargs)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=selective_run),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(
                [
                    "review",
                    "4921",
                    "--repo",
                    "CUBRID/cubrid-testcases-private-ex",
                    "--no-herdr",
                    "--reuse",
                    "-n",
                    "--json",
                ],
                env=git_env,
            )

        self.assertEqual(code, 0, stderr.getvalue())
        data = json.loads(stdout.getvalue())["data"]
        self.assertEqual(data["path"], os.fspath(tc_root / "CBRD-28107"))
        self.assertEqual(
            data["prepare"],
            {"status": "skipped", "reason": "non-engine repository (CUBRID/cubrid-testcases-private-ex)"},
        )


if __name__ == "__main__":
    unittest.main()

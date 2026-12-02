"""Tests for Herdr 1-Space-per-ticket and Tab-per-derived-worktree placement."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cubrid_worktree.errors import CliError
from cubrid_worktree.herdr import open_in_herdr, open_review_in_herdr


class HerdrPlacementTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.primary_path = self.root / "CBRD-28099"
        self.derived_path = self.root / "CBRD-28099-bench"
        self.primary_path.mkdir()
        self.derived_path.mkdir()
        self.commands: list[list[str]] = []

    def test_outside_herdr_skips_by_default_and_errors_when_forced(self) -> None:
        res = open_in_herdr(self.primary_path, "CBRD-28099", env={"HERDR_ENV": "0"})
        self.assertEqual(res["status"], "skipped")

        with self.assertRaises(CliError) as ctx:
            open_in_herdr(self.primary_path, "CBRD-28099", force=True, env={"HERDR_ENV": "0"})
        self.assertEqual(ctx.exception.code, "HERDR_UNAVAILABLE")

    def test_creates_new_space_when_ticket_space_absent_and_renames_initial_tab_for_summary(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspaces":[{"workspace_id":"w1","label":"develop"}]}}', ""
                )
            if cmd[:2] == ["herdr-next-to-current", "workspace"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"status":"complete","source_id":"w1","new_id":"w2","stage":"focused","code":0}', ""
                )
            if cmd[:3] == ["herdr", "workspace", "get"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspace":{"workspace_id":"w2","active_tab_id":"w2:t1"}}}', ""
                )
            if cmd[:3] == ["herdr", "tab", "rename"]:
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value="/usr/bin/herdr-next-to-current"),
        ):
            res = open_in_herdr(
                self.derived_path,
                "CBRD-28099",
                tab_label="bench",
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["workspace_id"], "w2")
        self.assertEqual(res["tab_id"], "w2:t1")
        self.assertEqual(self.commands[-1], ["herdr", "tab", "rename", "w2:t1", "bench"])

    def test_creates_tab_inside_existing_ticket_space_and_focuses(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspaces":[{"workspace_id":"w9","label":"CBRD-28099"}]}}', ""
                )
            if cmd[:3] == ["herdr", "tab", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"tab":{"tab_id":"w9:t2"},"root_pane":{"pane_id":"w9:p2"}}}',
                    "",
                )
            if cmd[:3] == ["herdr", "workspace", "focus"]:
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = open_in_herdr(
                self.derived_path,
                "CBRD-28099",
                tab_label="bench",
                focus=True,
                new_tab=True,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "tab_created")
        self.assertEqual(res["workspace_id"], "w9")
        self.assertEqual(res["tab_id"], "w9:t2")
        self.assertEqual(res["pane_id"], "w9:p2")
        self.assertIn(
            [
                "herdr",
                "tab",
                "create",
                "--workspace",
                "w9",
                "--cwd",
                os.fspath(self.derived_path),
                "--label",
                "bench",
                "--focus",
            ],
            self.commands,
        )
        self.assertEqual(self.commands[-1], ["herdr", "workspace", "focus", "w9"])

    def test_falls_back_to_herdr_workspace_create_and_focuses_existing_pane_on_open(self) -> None:
        def fake_run_fallback(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(cmd, 0, '{"result":{"workspaces":[]}}', "")
            if cmd[:3] == ["herdr", "workspace", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w15"},"tab":{"tab_id":"w15:t1"},"root_pane":{"pane_id":"w15:p1"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run_fallback),
            mock.patch("shutil.which", return_value=None),
        ):
            res = open_in_herdr(
                self.primary_path,
                "CBRD-28099",
                focus=False,
                env={"HERDR_ENV": "1"},
            )
        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["workspace_id"], "w15")
        self.assertEqual(res["pane_id"], "w15:p1")

        # Existing pane at matching cwd focuses without creating a duplicate tab when new_tab=False.
        self.commands.clear()

        def fake_run_existing(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspaces":[{"workspace_id":"w15","label":"CBRD-28099"}]}}', ""
                )
            if cmd[:3] == ["herdr", "pane", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    f'{{"result":{{"panes":[{{"pane_id":"w15:p1","tab_id":"w15:t1","cwd":{json_str(self.primary_path)}}}]}}}}',
                    "",
                )
            if cmd[:3] in (["herdr", "tab", "focus"], ["herdr", "workspace", "focus"]):
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run_existing):
            res_open = open_in_herdr(
                self.primary_path,
                "CBRD-28099",
                new_tab=False,
                focus=True,
                env={"HERDR_ENV": "1"},
            )
        self.assertEqual(res_open["status"], "focused_existing")
        self.assertEqual(res_open["tab_id"], "w15:t1")

    def test_reuses_pr_suffixed_ticket_space_for_new_tab(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspaces":[{"workspace_id":"w10","label":"CBRD-28099-pr-8843"}]}}',
                    "",
                )
            if cmd[:3] == ["herdr", "tab", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"tab":{"tab_id":"w10:t2"},"root_pane":{"pane_id":"w10:p2"}}}',
                    "",
                )
            if cmd[:3] == ["herdr", "workspace", "focus"]:
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = open_in_herdr(
                self.derived_path,
                "CBRD-28099",
                tab_label="bench",
                focus=True,
                new_tab=True,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "tab_created")
        self.assertEqual(res["workspace_id"], "w10")
        self.assertEqual(res["space_label"], "CBRD-28099-pr-8843")
        self.assertEqual(res["tab_id"], "w10:t2")

    def test_prefers_exact_ticket_space_over_pr_suffixed_space(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspaces":[{"workspace_id":"w10","label":"CBRD-28099-pr-8843"},{"workspace_id":"w11","label":"CBRD-28099"}]}}',
                    "",
                )
            if cmd[:3] == ["herdr", "tab", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"tab":{"tab_id":"w11:t2"},"root_pane":{"pane_id":"w11:p2"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = open_in_herdr(
                self.derived_path,
                "CBRD-28099",
                tab_label="bench",
                focus=False,
                new_tab=True,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "tab_created")
        self.assertEqual(res["workspace_id"], "w11")
        self.assertEqual(res["space_label"], "CBRD-28099")

    def test_does_not_reuse_unrelated_suffix_space(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspaces":[{"workspace_id":"w12","label":"CBRD-28099-review"}]}}',
                    "",
                )
            if cmd[:3] == ["herdr", "workspace", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w13"},"tab":{"tab_id":"w13:t1"},"root_pane":{"pane_id":"w13:p1"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
        ):
            res = open_in_herdr(
                self.primary_path,
                "CBRD-28099",
                focus=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["workspace_id"], "w13")
        self.assertEqual(res["space_label"], "CBRD-28099")

    def test_open_review_in_herdr_creates_isolated_ticket_pr_space(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspaces":[{"workspace_id":"w9","label":"CBRD-29999"}]}}', ""
                )
            if cmd[:3] == ["herdr", "workspace", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w14"},"tab":{"tab_id":"w14:t1"},"root_pane":{"pane_id":"w14:p1"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
        ):
            res = open_review_in_herdr(
                self.derived_path,
                7887,
                ticket="cbrd-28099",
                focus=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["workspace_id"], "w14")
        self.assertEqual(res["space_label"], "CBRD-28099-pr-7887-review")
        self.assertIn(
            [
                "herdr",
                "workspace",
                "create",
                "--cwd",
                os.fspath(self.derived_path),
                "--label",
                "CBRD-28099-pr-7887-review",
                "--no-focus",
            ],
            self.commands,
        )

    def test_open_review_in_herdr_uses_sub_tab_in_existing_ticket_space(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, '{"result":{"workspaces":[{"workspace_id":"w9","label":"CBRD-28099"}]}}', ""
                )
            if cmd[:3] == ["herdr", "tab", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"tab":{"tab_id":"w9:t2"},"root_pane":{"pane_id":"w9:p2"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = open_review_in_herdr(
                self.derived_path,
                7887,
                ticket="cbrd-28099",
                focus=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "tab_created")
        self.assertEqual(res["workspace_id"], "w9")
        self.assertEqual(res["tab_id"], "w9:t2")
        self.assertEqual(res["space_label"], "CBRD-28099")
        self.assertEqual(res["tab_label"], "review-pr-7887")

    def test_open_review_in_herdr_uses_pr_label_when_unticketed(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(cmd, 0, '{"result":{"workspaces":[]}}', "")
            if cmd[:3] == ["herdr", "workspace", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w16"},"tab":{"tab_id":"w16:t1"},"root_pane":{"pane_id":"w16:p1"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
        ):
            res = open_review_in_herdr(
                self.derived_path,
                9001,
                ticket=None,
                focus=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["space_label"], "PR-9001-review")

    def test_open_in_herdr_does_not_reuse_review_suffixed_space(self) -> None:
        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspaces":[{"workspace_id":"w17","label":"CBRD-28099-pr-8843-review"}]}}',
                    "",
                )
            if cmd[:3] == ["herdr", "workspace", "create"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspace":{"workspace_id":"w18"},"tab":{"tab_id":"w18:t1"},"root_pane":{"pane_id":"w18:p1"}}}',
                    "",
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            mock.patch("shutil.which", return_value=None),
        ):
            res = open_in_herdr(
                self.primary_path,
                "CBRD-28099",
                focus=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "workspace_created")
        self.assertEqual(res["workspace_id"], "w18")
        self.assertEqual(res["space_label"], "CBRD-28099")

    def test_open_review_reuses_and_renames_legacy_only_when_cwd_matches(self) -> None:
        review_path = self.root / "CBRD-28099-pr-7887"
        review_path.mkdir()

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            if cmd[:3] == ["herdr", "workspace", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    '{"result":{"workspaces":[{"workspace_id":"wImpl","label":"CBRD-28099-pr-7887"},{"workspace_id":"wRev","label":"CBRD-28099-pr-7887"}]}}',
                    "",
                )
            if cmd[:5] == ["herdr", "pane", "list", "--workspace", "wImpl"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    f'{{"result":{{"panes":[{{"pane_id":"wImpl:p1","tab_id":"wImpl:t1","cwd":{json_str(self.primary_path)}}}]}}}}',
                    "",
                )
            if cmd[:5] == ["herdr", "pane", "list", "--workspace", "wRev"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    f'{{"result":{{"panes":[{{"pane_id":"wRev:p1","tab_id":"wRev:t1","cwd":{json_str(review_path)}}}]}}}}',
                    "",
                )
            if cmd[:3] == ["herdr", "workspace", "rename"]:
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            if cmd[:3] in (["herdr", "tab", "focus"], ["herdr", "workspace", "focus"]):
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            raise AssertionError(f"Unexpected command: {cmd}")

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = open_review_in_herdr(
                review_path,
                7887,
                ticket="CBRD-28099",
                focus=True,
                new_tab=False,
                env={"HERDR_ENV": "1"},
            )

        self.assertEqual(res["status"], "focused_existing")
        self.assertEqual(res["workspace_id"], "wRev")
        self.assertEqual(res["space_label"], "CBRD-28099-pr-7887-review")
        self.assertIn(
            ["herdr", "workspace", "rename", "wRev", "CBRD-28099-pr-7887-review"],
            self.commands,
        )
        self.assertNotIn(
            ["herdr", "workspace", "rename", "wImpl", "CBRD-28099-pr-7887-review"],
            self.commands,
        )


def json_str(path: Path) -> str:
    import json

    return json.dumps(os.fspath(path))


if __name__ == "__main__":
    unittest.main()

"""Tests for hc-commander (`hcc`) terminal placement for CUBRID worktrees."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cubrid_worktree.errors import CliError
from cubrid_worktree.herdr import _sanitize_hc_name, open_in_herdr, open_review_in_herdr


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

    def _fake_hcc(self, *, reused: bool = False, address: str = "t7"):
        def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            self.commands.append(list(cmd))
            payload = {
                "ok": True,
                "schema_version": 1,
                "data": {
                    "reused": reused,
                    "terminal_key": f"core1:{address}",
                    "target": {"address": address, "terminal_key": f"core1:{address}"},
                },
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        return _run

    def test_sanitize_hc_name_lowercases_and_rejects_empty(self) -> None:
        self.assertEqual(_sanitize_hc_name("CBRD-28099 Bench"), "cbrd-28099-bench")
        self.assertEqual(_sanitize_hc_name("review-pr-7887"), "review-pr-7887")
        self.assertIsNone(_sanitize_hc_name("   "))

    def test_outside_orchestrator_skips_by_default_and_errors_when_forced(self) -> None:
        res = open_in_herdr(self.primary_path, "CBRD-28099", env={"HERDR_ENV": "0"})
        self.assertEqual(res["status"], "skipped")

        with self.assertRaises(CliError) as ctx:
            open_in_herdr(self.primary_path, "CBRD-28099", force=True, env={"HERDR_ENV": "0"})
        self.assertEqual(ctx.exception.code, "HERDR_UNAVAILABLE")

    def test_open_in_herdr_activates_with_hc_terminal_id_and_stamps_labels(self) -> None:
        with mock.patch("subprocess.run", side_effect=self._fake_hcc(reused=False, address="t3")):
            res = open_in_herdr(
                self.derived_path,
                "CBRD-28099",
                tab_label="bench",
                env={"HC_TERMINAL_ID": "t1"},
            )
        self.assertEqual(res["status"], "terminal_created")
        self.assertEqual(res["address"], "t3")
        self.assertEqual(res["workspace_id"], "t3")
        self.assertEqual(res["pane_id"], "t3")
        cmd = self.commands[0]
        self.assertEqual(cmd[:2], ["hcc", "spawn"])
        self.assertIn("cubrid.kind=impl", cmd)
        self.assertIn("cubrid.ticket=CBRD-28099", cmd)
        self.assertIn(f"cubrid.worktree={os.fspath(self.derived_path)}", cmd)
        self.assertIn("--name", cmd)
        self.assertIn("bench", cmd)
        self.assertIn("--on-existing", cmd)
        self.assertIn("new", cmd)

    def test_open_in_herdr_reuses_when_new_tab_false(self) -> None:
        with mock.patch("subprocess.run", side_effect=self._fake_hcc(reused=True, address="t4")):
            res = open_in_herdr(
                self.primary_path,
                "CBRD-28099",
                new_tab=False,
                env={"HERDR_ENV": "1"},
            )
        self.assertEqual(res["status"], "reused")
        self.assertEqual(res["address"], "t4")
        self.assertIn("reuse", self.commands[0])

    def test_open_review_in_herdr_stamps_pr_ticket_and_review_kind(self) -> None:
        with mock.patch("subprocess.run", side_effect=self._fake_hcc(reused=False, address="t9")):
            res = open_review_in_herdr(
                self.derived_path,
                7887,
                ticket="cbrd-28099",
                env={"HC_TERMINAL_ID": "t1"},
            )
        self.assertEqual(res["status"], "terminal_created")
        self.assertEqual(res["space_label"], "CBRD-28099-pr-7887-review")
        self.assertEqual(res["tab_label"], "review-pr-7887")
        cmd = self.commands[0]
        self.assertIn("cubrid.kind=review", cmd)
        self.assertIn("cubrid.pr=7887", cmd)
        self.assertIn("cubrid.ticket=CBRD-28099", cmd)
        self.assertIn("review-pr-7887", cmd)
        self.assertIn("worker", cmd)

    def test_dry_run_never_invokes_hcc(self) -> None:
        with mock.patch("subprocess.run") as run_mock:
            res = open_review_in_herdr(
                self.derived_path,
                7887,
                ticket="CBRD-28099",
                dry_run=True,
                env={"HC_TERMINAL_ID": "t1"},
            )
        self.assertEqual(res["status"], "dry_run")
        run_mock.assert_not_called()

    def test_hcc_failure_raises_cli_error(self) -> None:
        def _fail(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd,
                1,
                json.dumps({"ok": False, "error": {"code": "HC_UNAVAILABLE", "message": "down"}}),
                "",
            )

        with mock.patch("subprocess.run", side_effect=_fail):
            with self.assertRaises(CliError) as ctx:
                open_in_herdr(self.primary_path, "CBRD-28099", env={"HC_TERMINAL_ID": "t1"})
        self.assertEqual(ctx.exception.code, "HERDR_FAILED")

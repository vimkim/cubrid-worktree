"""Integration tests for worktree create, list, open, and reuse using temporary Git repos."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from cubrid_worktree.cli import main
from cubrid_worktree.git_ops import classify_branch_merged


GIT = shutil.which("git")


@unittest.skipUnless(GIT, "git is required")
class CreateAndListTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.parent = self.root / "cb"
        self.parent.mkdir()
        self.remote = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.control = self.parent / "develop"
        self.env = {
            "HOME": os.fspath(self.root / "home"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "CUBRID_WORKTREE_CONTROL_DIR": os.fspath(self.control),
            "CUBRID_WORKTREE_PARENT": os.fspath(self.parent),
            "HERDR_ENV": "0",
        }
        (self.root / "home").mkdir()

        self._git(self.root, "init", "--bare", "--initial-branch=develop", self.remote)
        self._git(self.root, "clone", self.remote, self.seed)
        (self.seed / "README.md").write_text("base\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "initial")
        self._git(self.seed, "push", "-u", "origin", "develop")
        self._git(self.seed, "checkout", "-b", "release/11.4")
        (self.seed / "VERSION").write_text("11.4\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "11.4")
        self._git(self.seed, "push", "-u", "origin", "release/11.4")
        self._git(self.seed, "checkout", "develop")

        self._git(self.root, "clone", self.remote, self.control)

    def _git(self, cwd: Path, *args: object) -> str:
        return subprocess.run(
            [GIT, "-C", os.fspath(cwd), *map(str, args)],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def _run_cli(self, *argv: str, extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
        merged_env = dict(self.env)
        if extra_env:
            merged_env.update(extra_env)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(argv), env=merged_env)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_create_primary_from_arbitrary_cwd_fetches_prepares_and_sets_role(self) -> None:
        (self.seed / "README.md").write_text("advanced upstream\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "advance develop")
        self._git(self.seed, "push", "origin", "develop")

        marker_cmd = f"{os.fspath(Path(shutil.which('python3')))} -c 'from pathlib import Path; Path(\".prepared\").write_text(\"ok\")'"
        code, stdout, stderr = self._run_cli(
            "create",
            "cbrd-28099",
            "--json",
            extra_env={"CUBRID_WORKTREE_PREPARE_CMD": marker_cmd},
        )
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        data = payload["data"]
        wt = self.parent / "CBRD-28099"
        self.assertEqual(data["name"], "CBRD-28099")
        self.assertEqual(data["branch"], "CBRD-28099")
        self.assertEqual(data["role"], "implement")
        self.assertEqual(data["prepare"]["status"], "prepared")
        self.assertTrue((wt / ".prepared").is_file())
        self.assertEqual((wt / "README.md").read_text(), "advanced upstream\n")
        self.assertEqual(
            self._git(self.control, "config", "--local", "--get", "branch.CBRD-28099.cubrid-role"),
            "implement",
        )

    def test_non_pr_summary_allowed_without_primary_and_allows_primary_later(self) -> None:
        code1, out1, err1 = self._run_cli("create", "CBRD-28099-bench", "--no-prepare", "--json")
        self.assertEqual(code1, 0, err1)
        data1 = json.loads(out1)["data"]
        self.assertEqual(data1["name"], "CBRD-28099-bench")
        self.assertEqual(data1["siblings"], [])
        self.assertTrue((self.parent / "CBRD-28099-bench").is_dir())

        # Similar ticket prefix CBRD-2809 must NOT appear as a sibling of CBRD-28099.
        code_other, _, err_other = self._run_cli("create", "CBRD-2809", "--no-prepare", "--json")
        self.assertEqual(code_other, 0, err_other)

        code2, out2, err2 = self._run_cli("create", "CBRD-28099", "--no-prepare", "--json")
        self.assertEqual(code2, 0, err2)
        data2 = json.loads(out2)["data"]
        sibling_names = [s["name"] for s in data2["siblings"]]
        self.assertEqual(sibling_names, ["CBRD-28099-bench"])

        code3, out3, err3 = self._run_cli(
            "create", "CBRD-28099", "--summary", "11.4", "--base", "origin/release/11.4", "--no-prepare", "--json"
        )
        self.assertEqual(code3, 0, err3)
        data3 = json.loads(out3)["data"]
        self.assertEqual(data3["name"], "CBRD-28099-11.4")
        self.assertEqual((self.parent / "CBRD-28099-11.4" / "VERSION").read_text(), "11.4\n")

    def test_exact_conflict_fails_without_reuse_and_succeeds_with_reuse(self) -> None:
        self._run_cli("create", "CBRD-28099", "--no-prepare")
        code, stdout, stderr = self._run_cli("create", "CBRD-28099", "--no-prepare", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        err_json = json.loads(stderr)
        self.assertFalse(err_json["ok"])
        self.assertEqual(err_json["error"]["code"], "ALREADY_EXISTS")

        code_reuse, out_reuse, err_reuse = self._run_cli("create", "CBRD-28099", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code_reuse, 0, err_reuse)
        data_reuse = json.loads(out_reuse)["data"]
        self.assertTrue(data_reuse["reused"])
        self.assertFalse(data_reuse["created"])

    def test_dry_run_performs_no_mutations(self) -> None:
        code, stdout, stderr = self._run_cli("create", "CBRD-99999-exp", "--dry-run", "--json")
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["data"]["dry_run"])
        self.assertFalse((self.parent / "CBRD-99999-exp").exists())

    def test_list_filters_tickets_with_word_boundary(self) -> None:
        self._run_cli("create", "CBRD-123", "--no-prepare")
        self._run_cli("create", "CBRD-123-bench", "--no-prepare")
        self._run_cli("create", "CBRD-1234", "--no-prepare")

        code, stdout, stderr = self._run_cli("list", "cbrd-123", "--json")
        self.assertEqual(code, 0, stderr)
        names = [row["name"] for row in json.loads(stdout)["data"]["worktrees"]]
        self.assertEqual(sorted(names), ["CBRD-123", "CBRD-123-bench"])

        code_plain, plain_out, _ = self._run_cli("list", "CBRD-123", "--plain")
        self.assertEqual(code_plain, 0)
        self.assertIn("CBRD-123\tCBRD-123\timplement\t", plain_out)

    def _create_orphan_branch(self, branch: str, filename: str = "LOCAL.txt", content: str = "existing\n") -> str:
        tmp_wt = self.parent / f".tmp-{branch}"
        self._git(self.control, "worktree", "add", "-b", branch, tmp_wt, "HEAD")
        (tmp_wt / filename).write_text(content)
        self._git(tmp_wt, "add", filename)
        self._git(tmp_wt, "commit", "-m", f"commit on {branch}")
        commit_sha = self._git(tmp_wt, "rev-parse", "HEAD")
        self._git(self.control, "worktree", "remove", os.fspath(tmp_wt))
        return commit_sha

    def test_orphan_local_branch_conflict_fix_and_reuse_mismatch(self) -> None:
        self._create_orphan_branch("CBRD-28271")

        code, stdout, stderr = self._run_cli("create", "CBRD-28271", "--no-prepare", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        err = json.loads(stderr)["error"]
        self.assertEqual(err["code"], "ALREADY_EXISTS")
        self.assertIn("--existing-branch", err["fix"])
        self.assertIn("git branch -D CBRD-28271", err["fix"])
        self.assertNotIn("--reuse", err["fix"])
        self.assertNotIn("cubrid-worktree open", err["fix"])

        code_reuse, _, stderr_reuse = self._run_cli("create", "CBRD-28271", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code_reuse, 1)
        err_reuse = json.loads(stderr_reuse)["error"]
        self.assertEqual(err_reuse["code"], "REUSE_MISMATCH")
        self.assertIn("--existing-branch", err_reuse["fix"])

    def test_existing_branch_validation_and_missing_branch(self) -> None:
        code_base, _, stderr_base = self._run_cli(
            "create", "CBRD-28271", "--existing-branch", "--base", "origin/develop", "--json"
        )
        self.assertEqual(code_base, 2)
        self.assertEqual(json.loads(stderr_base)["error"]["code"], "INVALID_USAGE")

        code_missing, _, stderr_missing = self._run_cli(
            "create", "CBRD-28271", "--existing-branch", "--no-prepare", "--json"
        )
        self.assertEqual(code_missing, 1)
        self.assertEqual(json.loads(stderr_missing)["error"]["code"], "BRANCH_NOT_FOUND")

    def test_existing_branch_dry_run_and_attach_preserves_commit_and_role(self) -> None:
        sha_impl = self._create_orphan_branch("CBRD-28271", content="kept-impl\n")

        code_dry, out_dry, err_dry = self._run_cli(
            "create", "CBRD-28271", "--existing-branch", "--dry-run", "--no-prepare", "--json"
        )
        self.assertEqual(code_dry, 0, err_dry)
        dry_data = json.loads(out_dry)["data"]
        self.assertTrue(dry_data["existing_branch"])
        self.assertIsNone(dry_data["base"])
        self.assertEqual(dry_data["fetch"], {"status": "skipped", "reason": "existing branch"})
        self.assertFalse((self.parent / "CBRD-28271").exists())

        code, out, err = self._run_cli(
            "create", "CBRD-28271", "--existing-branch", "--no-prepare", "--json"
        )
        self.assertEqual(code, 0, err)
        data = json.loads(out)["data"]
        self.assertTrue(data["created"])
        self.assertFalse(data["reused"])
        self.assertTrue(data["existing_branch"])
        self.assertIsNone(data["base"])
        self.assertEqual(data["role"], "implement")
        wt = self.parent / "CBRD-28271"
        self.assertEqual(self._git(wt, "rev-parse", "HEAD"), sha_impl)
        self.assertEqual((wt / "LOCAL.txt").read_text(), "kept-impl\n")
        self.assertEqual(
            self._git(self.control, "config", "--local", "--get", "branch.CBRD-28271.cubrid-role"),
            "implement",
        )

        # Preserve existing non-implement role such as 'review'.
        self._create_orphan_branch("CBRD-28272", content="kept-review\n")
        self._git(self.control, "config", "--local", "--replace-all", "branch.CBRD-28272.cubrid-role", "review")
        code_rev, out_rev, err_rev = self._run_cli(
            "create", "CBRD-28272", "--existing-branch", "--no-prepare", "--json"
        )
        self.assertEqual(code_rev, 0, err_rev)
        rev_data = json.loads(out_rev)["data"]
        self.assertEqual(rev_data["role"], "review")
        self.assertEqual(
            self._git(self.control, "config", "--local", "--get", "branch.CBRD-28272.cubrid-role"),
            "review",
        )

    def test_conflict_fix_guidance_by_kind(self) -> None:
        # 1. Unregistered directory at target path
        unreg = self.parent / "CBRD-30001"
        unreg.mkdir()
        code1, _, stderr1 = self._run_cli("create", "CBRD-30001", "--no-prepare", "--json")
        self.assertEqual(code1, 1)
        fix1 = json.loads(stderr1)["error"]["fix"]
        self.assertNotIn("--reuse", fix1)
        self.assertNotIn("open", fix1)

        # 2. Registered worktree on a different branch
        self._run_cli("create", "CBRD-30002", "--branch", "custom-branch", "--no-prepare")
        code2, _, stderr2 = self._run_cli("create", "CBRD-30002", "--no-prepare", "--json")
        self.assertEqual(code2, 1)
        fix2 = json.loads(stderr2)["error"]["fix"]
        self.assertIn("cubrid-worktree open CBRD-30002", fix2)
        self.assertIn("--branch custom-branch --reuse", fix2)
        self.assertIn("--summary", fix2)

        # 3. Local branch already checked out in another worktree
        self._run_cli("create", "CBRD-30003-a", "--branch", "shared-branch", "--no-prepare")
        code3, _, stderr3 = self._run_cli(
            "create", "CBRD-30003-b", "--branch", "shared-branch", "--no-prepare", "--json"
        )
        self.assertEqual(code3, 1)
        fix3 = json.loads(stderr3)["error"]["fix"]
        self.assertIn("cubrid-worktree open CBRD-30003-a", fix3)
        self.assertNotIn("--reuse", fix3)
        self.assertNotIn("--existing-branch", fix3)

        # 4. Prunable worktree (missing directory still registered in git)
        self._run_cli("create", "CBRD-30004", "--no-prepare")
        shutil.rmtree(self.parent / "CBRD-30004")
        code4, _, stderr4 = self._run_cli("create", "CBRD-30004", "--no-prepare", "--json")
        self.assertEqual(code4, 1)
        err4 = json.loads(stderr4)["error"]
        self.assertEqual(err4["code"], "ALREADY_EXISTS")
        self.assertIn("git worktree prune", err4["fix"])

        code4_reuse, _, stderr4_reuse = self._run_cli("create", "CBRD-30004", "--reuse", "--no-prepare", "--json")
        self.assertEqual(code4_reuse, 1)
        err4_reuse = json.loads(stderr4_reuse)["error"]
        self.assertEqual(err4_reuse["code"], "REUSE_MISMATCH")
        self.assertIn("git worktree prune", err4_reuse["fix"])

    def _advance_origin_develop(self, filename: str, content: str, message: str) -> str:
        (self.seed / filename).write_text(content)
        self._git(self.seed, "add", filename)
        self._git(self.seed, "commit", "-m", message)
        self._git(self.seed, "push", "origin", "develop")
        self._git(self.control, "fetch", "origin", "develop")
        return self._git(self.control, "rev-parse", "origin/develop")

    def test_classify_branch_merged_all_six_conditions_and_unmerged(self) -> None:
        # Prepare a base state in control/origin/develop.
        self._git(self.control, "fetch", "origin", "develop")

        # 1. same-commit
        self._run_cli("create", "CBRD-40001", "--no-prepare", "--no-fetch")
        res_same = classify_branch_merged(self.control, "CBRD-40001", "origin/develop")
        self.assertEqual(
            res_same,
            {"merged": True, "merge_kind": "same-commit", "target_ref": "origin/develop", "error": None},
        )

        # 2. trees-match (create branch with file X, replicate identical file X on origin/develop)
        self._run_cli("create", "CBRD-40004", "--no-prepare", "--no-fetch")
        wt_trees = self.parent / "CBRD-40004"
        (wt_trees / "tree_match.txt").write_text("identical\n")
        self._git(wt_trees, "add", "tree_match.txt")
        self._git(wt_trees, "commit", "-m", "add tree_match.txt")
        self._advance_origin_develop("tree_match.txt", "identical\n", "replicate tree_match.txt")
        res_trees = classify_branch_merged(self.control, "CBRD-40004", "origin/develop")
        self.assertEqual(res_trees["merged"], True)
        self.assertEqual(res_trees["merge_kind"], "trees-match")

        # 3. merge-adds-nothing (squash-merged branch, then origin/develop advances on another file)
        self._run_cli("create", "CBRD-40005", "--no-prepare", "--no-fetch")
        wt_squash = self.parent / "CBRD-40005"
        (wt_squash / "squash.txt").write_text("squashed\n")
        self._git(wt_squash, "add", "squash.txt")
        self._git(wt_squash, "commit", "-m", "commit for squash")
        self._advance_origin_develop("squash.txt", "squashed\n", "squash merge CBRD-40005")
        self._advance_origin_develop("other.txt", "extra\n", "advance other file")
        res_merge = classify_branch_merged(self.control, "CBRD-40005", "origin/develop")
        self.assertEqual(res_merge["merged"], True)
        self.assertEqual(res_merge["merge_kind"], "merge-adds-nothing")

        # 4. ancestor (merge commit --no-ff into origin/develop, then origin/develop moves ahead)
        self._run_cli("create", "CBRD-40002", "--no-prepare", "--no-fetch")
        wt_anc = self.parent / "CBRD-40002"
        (wt_anc / "anc.txt").write_text("anc\n")
        self._git(wt_anc, "add", "anc.txt")
        self._git(wt_anc, "commit", "-m", "anc work")
        anc_sha = self._git(wt_anc, "rev-parse", "HEAD")
        self._git(self.seed, "fetch", self.control, "CBRD-40002")
        self._git(self.seed, "merge", "--no-ff", "-m", "merge CBRD-40002", anc_sha)
        self._git(self.seed, "push", "origin", "develop")
        self._advance_origin_develop("post_anc.txt", "post\n", "post ancestor commit")
        res_anc = classify_branch_merged(self.control, "CBRD-40002", "origin/develop")
        self.assertEqual(res_anc["merged"], True)
        self.assertEqual(res_anc["merge_kind"], "ancestor")

        # 5. no-added-changes (commit + revert on branch while origin/develop is ahead)
        self._run_cli("create", "CBRD-40003", "--no-prepare", "--no-fetch")
        wt_empty = self.parent / "CBRD-40003"
        (wt_empty / "reverted.txt").write_text("temp\n")
        self._git(wt_empty, "add", "reverted.txt")
        self._git(wt_empty, "commit", "-m", "add temp")
        self._git(wt_empty, "rm", "reverted.txt")
        self._git(wt_empty, "commit", "-m", "revert temp")
        res_no_added = classify_branch_merged(self.control, "CBRD-40003", "origin/develop")
        self.assertEqual(res_no_added["merged"], True)
        self.assertEqual(res_no_added["merge_kind"], "no-added-changes")

        # 6. patch-id-match (cherry-picked onto advanced origin/develop, then origin/develop modifies same file so merge-tree conflicts)
        self._run_cli("create", "CBRD-40006", "--no-prepare", "--no-fetch")
        wt_patch = self.parent / "CBRD-40006"
        (wt_patch / "patch.txt").write_text("v1\n")
        self._git(wt_patch, "add", "patch.txt")
        self._git(wt_patch, "commit", "-m", "patch commit")
        patch_sha = self._git(wt_patch, "rev-parse", "HEAD")
        self._advance_origin_develop("pre_patch.txt", "pre\n", "advance develop before cherry-pick")
        self._git(self.seed, "fetch", self.control, "CBRD-40006")
        self._git(self.seed, "cherry-pick", patch_sha)
        self._git(self.seed, "push", "origin", "develop")
        self._advance_origin_develop("patch.txt", "v1\nv2\n", "follow-up edit on patch.txt")
        res_patch = classify_branch_merged(self.control, "CBRD-40006", "origin/develop")
        self.assertEqual(res_patch["merged"], True)
        self.assertEqual(res_patch["merge_kind"], "patch-id-match")

        # Respects max_patch_commits cutoff
        res_capped = classify_branch_merged(self.control, "CBRD-40006", "origin/develop", max_patch_commits=1)
        self.assertEqual(res_capped["merged"], False)
        self.assertIsNone(res_capped["merge_kind"])

        # Unmerged branch with real unmerged commit
        self._run_cli("create", "CBRD-40007", "--no-prepare", "--no-fetch")
        wt_unmerged = self.parent / "CBRD-40007"
        (wt_unmerged / "wip.txt").write_text("wip\n")
        self._git(wt_unmerged, "add", "wip.txt")
        self._git(wt_unmerged, "commit", "-m", "wip")
        res_unmerged = classify_branch_merged(self.control, "CBRD-40007", "origin/develop")
        self.assertEqual(
            res_unmerged,
            {"merged": False, "merge_kind": None, "target_ref": "origin/develop", "error": None},
        )

        # Missing ref returns structured error
        res_missing = classify_branch_merged(self.control, "does-not-exist", "origin/develop")
        self.assertFalse(res_missing["merged"])
        self.assertIsNotNone(res_missing["error"])

    def test_list_stale_only_stale_dirty_locked_and_plain_format(self) -> None:
        # Clean merged (same-commit) -> stale_candidate=True
        self._run_cli("create", "CBRD-50001", "--no-prepare", "--no-fetch")

        # Dirty merged -> stale_candidate=False
        self._run_cli("create", "CBRD-50002", "--no-prepare", "--no-fetch")
        (self.parent / "CBRD-50002" / "untracked.txt").write_text("dirty\n")

        # Locked merged -> stale_candidate=False
        self._run_cli("create", "CBRD-50003", "--no-prepare", "--no-fetch")
        self._git(self.control, "worktree", "lock", os.fspath(self.parent / "CBRD-50003"))

        # Unmerged clean -> stale_candidate=False
        self._run_cli("create", "CBRD-50004", "--no-prepare", "--no-fetch")
        (self.parent / "CBRD-50004" / "feature.txt").write_text("wip\n")
        self._git(self.parent / "CBRD-50004", "add", "feature.txt")
        self._git(self.parent / "CBRD-50004", "commit", "-m", "wip")

        # Plain list (without --stale) stays unchanged and has no "stale" field.
        code_plain_list, out_plain_list, err_plain_list = self._run_cli("list", "--json")
        self.assertEqual(code_plain_list, 0, err_plain_list)
        plain_rows = json.loads(out_plain_list)["data"]["worktrees"]
        self.assertTrue(all("stale" not in row for row in plain_rows))

        # --stale --json attaches stale object to every row.
        code_stale, out_stale, err_stale = self._run_cli("list", "--stale", "--json")
        self.assertEqual(code_stale, 0, err_stale)
        by_name = {row["name"]: row for row in json.loads(out_stale)["data"]["worktrees"]}
        self.assertFalse(by_name["develop"]["stale"]["stale_candidate"])
        self.assertTrue(by_name["CBRD-50001"]["stale"]["stale_candidate"])
        self.assertEqual(by_name["CBRD-50001"]["stale"]["merge_kind"], "same-commit")
        self.assertTrue(by_name["CBRD-50002"]["stale"]["merged"])
        self.assertFalse(by_name["CBRD-50002"]["stale"]["clean"])
        self.assertFalse(by_name["CBRD-50002"]["stale"]["stale_candidate"])
        self.assertTrue(by_name["CBRD-50003"]["stale"]["merged"])
        self.assertTrue(by_name["CBRD-50003"]["stale"]["clean"])
        self.assertFalse(by_name["CBRD-50003"]["stale"]["stale_candidate"])
        self.assertFalse(by_name["CBRD-50004"]["stale"]["merged"])
        self.assertFalse(by_name["CBRD-50004"]["stale"]["stale_candidate"])

        # Human output tags
        code_human, out_human, _ = self._run_cli("list", "--stale")
        self.assertEqual(code_human, 0)
        self.assertIn("[stale:same-commit]", out_human)
        self.assertIn("[merged-dirty:same-commit]", out_human)
        self.assertIn("[merged-locked:same-commit]", out_human)
        self.assertIn("[unmerged]", out_human)

        # --plain output has 7th column
        code_plain, out_plain, _ = self._run_cli("list", "--stale", "--plain")
        self.assertEqual(code_plain, 0)
        plain_cols = {line.split("\t")[0]: line.split("\t") for line in out_plain.splitlines()}
        self.assertEqual(len(plain_cols["CBRD-50001"]), 7)
        self.assertEqual(plain_cols["CBRD-50001"][6], "stale:same-commit")
        self.assertEqual(plain_cols["CBRD-50002"][6], "merged-dirty:same-commit")
        self.assertEqual(plain_cols["CBRD-50003"][6], "merged-locked:same-commit")
        self.assertEqual(plain_cols["CBRD-50004"][6], "unmerged")

        # --only-stale filters strictly to stale_candidate=True
        code_only, out_only, err_only = self._run_cli("list", "--only-stale", "--json")
        self.assertEqual(code_only, 0, err_only)
        only_rows = json.loads(out_only)["data"]["worktrees"]
        self.assertEqual([row["name"] for row in only_rows], ["CBRD-50001"])

        # --target explicit ref + ticket filter
        self._run_cli("create", "CBRD-50005", "--base", "origin/release/11.4", "--no-prepare", "--no-fetch")
        code_target, out_target, _ = self._run_cli(
            "list", "CBRD-50005", "--only-stale", "--target", "origin/release/11.4", "--json"
        )
        self.assertEqual(code_target, 0)
        target_rows = json.loads(out_target)["data"]["worktrees"]
        self.assertEqual([row["name"] for row in target_rows], ["CBRD-50005"])
        self.assertEqual(target_rows[0]["stale"]["target_ref"], "origin/release/11.4")

        # Fallback from origin/develop to local develop when origin/develop ref is absent
        self._git(self.control, "update-ref", "-d", "refs/remotes/origin/develop")
        code_fb, out_fb, err_fb = self._run_cli("list", "CBRD-50001", "--only-stale", "--json")
        self.assertEqual(code_fb, 0, err_fb)
        fb_data = json.loads(out_fb)["data"]
        self.assertEqual(fb_data["target_ref"], "develop")
        self.assertEqual([row["name"] for row in fb_data["worktrees"]], ["CBRD-50001"])


if __name__ == "__main__":
    unittest.main()

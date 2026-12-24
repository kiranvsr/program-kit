"""Stacked tasks (0.15.0, `stacked_tasks`): a task built on another task's handed-back, unmerged branch.

Every refusal is tried at the places that make it (the hand-back gate, a gate train, `pk merge`, the merge check and
`pk merge check`), and against the ways a branch could hide what it carries: deleting the files, editing checks.yaml, a
squash, a deleted parent branch, a branch cut or merged by hand. A whole stack runs through its gates in
`test_gate_train`.
"""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import contextlib
import io
import unittest
from unittest import mock

import gate
import land
import pk
import remote
import stack
import status
import worktree
from _slow import skip_unless_slow
from common import KitError, write_json, write_yaml
from test_gate import CALC, PLAN, REVIEW, GitBase, checks_data, commit, put, run_quiet, sh
from test_status import write_register
from test_tiers import status_record

A, B, C, D = (f"P1-M01-S01-T0{n}" for n in range(1, 5))


def dispatched(task_id, at, **over):
    return status_record(task_id, history=[{"status": "in_progress", "role": "controller", "at": at}], **over)


class ParseTests(unittest.TestCase):
    def test_off_unless_set_and_every_wrong_shape_is_refused(self):
        self.assertIsNone(stack.parse(None))
        self.assertIsNone(stack.parse(False))
        self.assertEqual(stack.parse(True), {"max_depth": 3})
        self.assertEqual(stack.parse({"max_depth": 2}), {"max_depth": 2})
        for bad in ("yes", 3, ["x"], {"depth": 2}, {"max_depth": 1}, {"max_depth": True}, {"max_depth": "3"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(KitError, "checks.yaml: stacked_tasks"):
                stack.parse(bad)


class StackBase(GitBase):
    SETTINGS = {"stacked_tasks": True}

    def setUp(self):
        super().setUp()
        put(self.root, ".gitignore", "__pycache__/\n.worktrees/\n")
        put(self.root, "calc.py", CALC)
        write_yaml(self.root / "program" / "checks.yaml", checks_data(
            build=[["gate-ran"]], test=[["gate-ran"]], scan=[["gate-ran"]], **self.SETTINGS))
        self.wrapper("gate-ran", 'echo ran >> "$PK_FAKE_LOG"')
        write_register(self.root, (A, B, C, D))
        for number, task_id in enumerate((A, B, C, D), 1):
            for name, text in (("SPEC.md", "# Spec\n"), ("PLAN.md", PLAN), ("review.md", REVIEW)):
                put(self.root, f"program/tasks/{task_id}/{name}", text)
            write_json(self.root / f"program/status/{task_id}.json",
                       dispatched(task_id, f"2026-12-0{number}T00:00:00Z"))
        self.base = commit(self.root, "dispatch")

    def wt(self, task_id):
        return self.root / ".worktrees" / task_id.lower()

    def head(self, ref):
        return sh(self.root, "git", "rev-parse", ref).strip()

    def cut(self, task_id, start="main"):
        """A branch cut by hand with git, from `start`."""
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{task_id}", str(self.wt(task_id)), start)
        return self.wt(task_id)

    def merge(self, task_id, ref="main"):
        sh(self.wt(task_id), "git", "merge", "-q", "--no-edit", ref)

    def work(self, task_id, name=None, text="one\n", message=None):
        put(self.wt(task_id), name or f"{task_id.lower()}.py", text)
        return commit(self.wt(task_id), message or f"{task_id} work")

    def hand_back(self, task_id, start="main"):
        """The task's branch as an implementer hands it back: its work, producer and report."""
        if not self.wt(task_id).is_dir():
            self.cut(task_id, start)
        self.work(task_id)
        put(self.wt(task_id), f"program/evidence/{task_id}/produce.py", "print()\n")
        put(self.wt(task_id), f"program/evidence/{task_id}/report.md", f"# Report: {task_id}\n")
        return commit(self.wt(task_id), f"{task_id} report")

    def evidence(self, task_id):
        """The commits a gate and QA add after the hand-back: only the task's own evidence and status files."""
        put(self.wt(task_id), f"program/evidence/{task_id}/latest.json", "{}\n")
        write_json(self.wt(task_id) / f"program/status/{task_id}.json", status_record(task_id, "review"))
        return commit(self.wt(task_id), "evidence")

    def land(self, task_id):
        """Main takes the branch in as `pk merge` does."""
        sh(self.root, "git", "merge", "-q", "--no-ff", "-m", f"Merge task/{task_id} (full tier)", f"task/{task_id}")

    def problem(self, task_id, before=()):
        return stack.problem(self.root, task_id, stack.setting(self.root), before=before)

    def pk(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(land, "find_root", return_value=self.root), \
                mock.patch.object(gate, "find_root", return_value=self.root), \
                mock.patch.object(remote, "find_root", return_value=self.root), \
                mock.patch.object(worktree, "find_root", return_value=self.root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pk.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def assert_refused_everywhere(self, task_id, *said):
        """The gate, a train without the parent, `pk merge`, the merge check and `pk merge check` all refuse, name
        what they should and ran no command of checks.yaml."""
        runs = {"gate": ("gate", "handback", task_id, "--branch", f"task/{task_id}"),
                "merge-check": ("gate", "merge-check", "--branch", f"task/{task_id}"),
                "merge": ("merge", task_id), "check": ("merge", "check", task_id),
                "train": ("gate", "train", D, task_id)}
        before = self.head("main")
        for name, argv in runs.items():
            with self.subTest(name):
                code, out, err = self.pk(*argv)
                self.assertEqual(code, 1, out + err)
                for text in said:
                    self.assertIn(text, out + err)
                self.assertNotIn("OK: ", out)
        self.assertFalse(self.fake_log.exists())
        self.assertEqual(self.head("main"), before)
        self.assertEqual(self.trial_dirs(), [])


class WorktreeOnTests(StackBase):
    def refused(self, *argv):
        code, out, err = self.pk("worktree", "new", *argv)
        self.assertEqual((code, out), (1, ""), err)
        self.assertFalse(self.wt(argv[0]).exists())
        self.assertNotIn(f"task/{argv[0]}", sh(self.root, "git", "branch", "--format=%(refname:short)").split())
        return err

    def test_cuts_from_the_handed_back_branch_with_main_merged_in(self):
        tip = self.hand_back(A)
        put(self.root, "later.txt", "main moved\n")
        commit(self.root, "main moves")
        code, out, err = self.pk("worktree", "new", B, "--on", A)
        self.assertEqual((code, err), (0, ""), err)
        self.assertEqual(out.splitlines()[0], str(self.wt(B)))
        self.assertIn(f"stacked on task/{A} at {tip[:12]} (task 2 of at most 3)", out)
        for name in (f"{A.lower()}.py", "later.txt", f"program/tasks/{B}/SPEC.md"):
            self.assertTrue((self.wt(B) / name).is_file(), name)
        self.assertEqual(sh(self.wt(B), "git", "status", "--porcelain"), "")
        self.assertIn(f"carries work of {A}", self.problem(B))  # already before B's first commit
        self.assertIsNone(self.problem(A))

    def test_a_task_in_review_is_handed_back_whatever_its_report(self):
        self.cut(A)
        self.work(A)
        self.evidence(A)
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)

    def test_refused_without_a_branch_or_an_id_or_on_itself(self):
        self.assertIn(f"branch task/{A} not found", self.refused(B, "--on", A))
        self.assertIn("is not a task id", self.refused(B, "--on", "main"))
        self.assertIn("cannot be stacked on itself", self.refused(C, "--on", C))

    def test_refused_while_the_task_is_not_handed_back(self):
        self.cut(A)
        self.work(A)
        self.assertIn(f"has not committed program/evidence/{A}/report.md", self.refused(B, "--on", A))
        write_json(self.wt(A) / f"program/status/{A}.json", status_record(A, "blocked", blocked_by=["x"]))
        commit(self.wt(A), "blocked")
        self.assertIn("is not handed back: its record says blocked", self.refused(B, "--on", A))

    @skip_unless_slow()
    def test_refused_after_a_rejection_until_the_report_changes(self):
        self.hand_back(A)
        write_json(self.wt(A) / f"program/status/{A}.json", dispatched(A, "2026-12-01T00:00:00Z", note="rejected"))
        back = commit(self.wt(A), "rejected")
        self.assertIn(f"it was returned at {back[:12]}", self.refused(B, "--on", A))
        self.work(A, text="fixed\n")
        self.assertIn(f"it was returned at {back[:12]}", self.refused(B, "--on", A))
        self.work(A, f"program/evidence/{A}/report.md", "# Report: fixed\n")
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)

    def test_refused_on_a_light_task_and_on_one_already_on_main(self):
        write_json(self.root / f"program/status/{D}.json", dispatched(D, "2026-12-04T00:00:00Z", tier="light"))
        commit(self.root, "light")
        self.cut(D)
        self.work(D)
        self.assertIn("a light-tier task commits no report", self.refused(B, "--on", D))
        self.hand_back(A)
        self.evidence(A)
        self.land(A)
        self.assertIn("has nothing main lacks", self.refused(B, "--on", A))

    @skip_unless_slow()
    def test_refused_deeper_than_the_limit(self):
        self.hand_back(A)
        for task_id, on in ((B, A), (C, B)):
            self.assertEqual(self.pk("worktree", "new", task_id, "--on", on)[0], 0)
            self.hand_back(task_id)
        err = self.refused(D, "--on", C)
        self.assertIn(f"{D} would be task 4 of a stack ({A}, {B}, {C}", err)
        self.assertIn(f"land {A} first", err)
        self.evidence(A)
        self.land(A)
        self.assertEqual(self.pk("worktree", "new", D, "--on", C)[0], 0)  # A is on main and counts no more

    def test_a_conflict_with_main_is_refused_and_leaves_nothing(self):
        self.hand_back(A)
        self.work(A, "calc.py", "theirs\n")
        put(self.root, "calc.py", "ours\n")
        commit(self.root, "main changes calc")
        self.assertIn("conflicts in calc.py", self.refused(B, "--on", A))


class RefusalTests(StackBase):
    def setUp(self):
        super().setUp()
        self.tip = self.hand_back(A)
        self.hand_back(D)  # an unrelated task, for a train

    def stacked(self):
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)
        self.hand_back(B)

    def test_refused_while_the_parent_is_not_on_main_and_passes_once_it_is(self):
        self.stacked()
        self.assert_refused_everywhere(B, f"carries work of {A} that is not on main", f"land {A} first (pk merge {A})")
        self.assertIsNone(self.problem(A))
        self.assertIsNone(self.problem(D))
        self.evidence(A)
        self.assertIn(f"carries work of {A}", self.problem(B))
        self.land(A)
        self.assertIsNone(self.problem(B))  # A added only its evidence: nothing to take in

    def test_a_branch_cut_by_hand_is_refused_the_same(self):
        self.hand_back(B, f"task/{A}")
        self.assert_refused_everywhere(B, f"carries work of {A}")

    @skip_unless_slow()
    def test_a_parent_merged_in_by_hand_is_refused(self):
        self.hand_back(B)
        self.assertIsNone(self.problem(B))
        self.merge(B, f"task/{A}")
        self.assert_refused_everywhere(B, f"carries work of {A}")

    @skip_unless_slow()
    def test_the_branch_cannot_hide_it_with_its_own_files(self):
        self.stacked()
        sh(self.wt(B), "git", "rm", "-rq", f"program/evidence/{A}")
        write_yaml(self.wt(B) / "program" / "checks.yaml", checks_data(stacked_tasks=False))
        write_json(self.wt(B) / f"program/status/{A}.json", status_record(A, "done"))
        commit(self.wt(B), "nothing to see")
        self.assert_refused_everywhere(B, f"carries work of {A}")

    def test_neither_a_deleted_parent_branch_nor_a_squash_hides_it(self):
        self.stacked()
        sh(self.root, "git", "worktree", "remove", "--force", str(self.wt(A)))
        sh(self.root, "git", "branch", "-D", f"task/{A}")
        self.assertIn(f"carries work of {A}", self.problem(B))
        self.cut(C)
        sh(self.wt(C), "git", "merge", "-q", "--squash", self.tip)
        commit(self.wt(C), "a squash")
        self.assertIn(f"carries work of {A}", self.problem(C))

    def test_a_merge_commit_that_adds_the_parents_folder_is_seen(self):
        self.hand_back(B)
        put(self.root, "x.txt", "x\n")
        commit(self.root, "main moves")
        sh(self.wt(B), "git", "merge", "-q", "--no-commit", "--no-ff", "main")
        put(self.wt(B), f"program/evidence/{A}/produce.py", "print()\n")
        commit(self.wt(B), "merge main, and more")
        self.assertIn(f"carries work of {A}", self.problem(B))

    def test_a_file_name_cannot_pass_for_a_commit(self):
        self.hand_back(B)
        put(self.wt(B), "\x01" + "0" * 40, "x\n")
        put(self.wt(B), f"program/evidence/{A}/a\tb.txt", "x\n")
        commit(self.wt(B), "odd names")
        self.assertIn(f"carries work of {A}", self.problem(B))
        self.assertIn(self.head(f"task/{B}")[:12], self.problem(B))

    @skip_unless_slow()
    def test_a_chain_names_every_task_oldest_first(self):
        self.stacked()
        self.assertEqual(self.pk("worktree", "new", C, "--on", B)[0], 0)
        self.assertIn(f"carries work of {A}, {B} that is not on main", self.problem(C))
        self.assertIn(f"land {A} first", self.problem(C))
        self.assertIsNone(self.problem(A))

    @skip_unless_slow()
    def test_the_lane_which_has_no_parent_branch_refuses_too(self):
        self.stacked()
        lane = self.root.parent / "lane"
        sh(self.root.parent, "git", "clone", "-q", "--single-branch", "-b", "main", str(self.root), str(lane))
        sh(lane, "git", "fetch", "-q", "origin", f"refs/heads/task/{B}:refs/heads/task/{B}")
        sh(lane, "git", "worktree", "add", "-q", str(lane / ".worktrees" / B.lower()), f"task/{B}")
        rc, out = run_quiet(gate.handback, lane, B, f"task/{B}")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAILED: stack task/{B} carries work of {A}", out)
        self.assertIn("gate outcome: fail, refused", out)

    @skip_unless_slow()
    def test_the_review_says_what_its_diff_also_holds(self):
        self.stacked()
        _, out, _ = self.pk("worktree", "review", B)
        self.assertIn(f"stacked: the diff also holds the unmerged work of {A}", out)
        _, out, _ = self.pk("worktree", "review", A)
        self.assertNotIn("stacked", out)


@skip_unless_slow()
class ChangedParentTests(StackBase):
    """The parent changes after the branch was cut from it."""

    def setUp(self):
        super().setUp()
        self.hand_back(A)
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)
        self.hand_back(B)
        self.hand_back(D)
        self.fix = self.work(A, text="fixed\n", message="the fix")

    def test_the_copy_is_refused_before_and_after_the_parent_lands_until_it_is_taken_in(self):
        self.assert_refused_everywhere(B, f"carries work of {A}")
        self.evidence(A)
        self.land(A)
        self.assert_refused_everywhere(B, f"holds an older copy of {A}", self.fix[:12], f"{A.lower()}.py",
                                       f"merge main into task/{B}")
        self.merge(B)
        self.assertIsNone(self.problem(B))

    def test_the_copy_is_seen_after_the_parents_branch_is_gone_and_main_moved(self):
        self.evidence(A)
        self.land(A)
        sh(self.root, "git", "worktree", "remove", "--force", str(self.wt(A)))
        sh(self.root, "git", "branch", "-d", f"task/{A}")
        self.land(D)
        self.assertIn(f"holds an older copy of {A}", self.problem(B))

    def test_a_parent_that_only_merged_main_since_did_not_change(self):
        self.merge(B, f"task/{A}")
        put(self.root, "x.txt", "x\n")
        commit(self.root, "main moves")
        self.merge(A)
        self.evidence(A)
        self.land(A)
        self.assertIsNone(self.problem(B))

    def test_a_copy_of_commits_the_parent_threw_away_stays_refused(self):
        sh(self.wt(A), "git", "reset", "-q", "--hard", self.base)
        self.assertIn(f"carries work of {A}", self.problem(B))

    def test_in_a_train_the_parent_goes_first_and_the_child_holds_its_tested_head(self):
        a, d = self.head(f"task/{A}"), self.head(f"task/{D}")
        self.assertIn(f"carries work of {A}", self.problem(B, [(D, d)]))
        self.assertIn(f"holds an older copy of {A}", self.problem(B, [(A, a)]))
        code, out, _ = self.pk("gate", "train", A, B)
        self.assertEqual(code, 1)
        self.assertIn(f"merge task/{A} into task/{B} first", out)
        self.merge(B, f"task/{A}")
        self.assertIsNone(self.problem(B, [(A, a)]))
        code, out, _ = self.pk("gate", "train", B, A)
        self.assertEqual(code, 1)
        self.assertIn(f"FAILED: stack task/{B} carries work of {A}", out)
        self.assertIn("nothing was built or tested", out)
        self.assertFalse(self.fake_log.exists())

    def test_in_a_train_of_three_a_member_that_took_only_the_parents_evidence_did_not_change(self):
        self.merge(B, f"task/{A}")
        self.assertEqual(self.pk("worktree", "new", C, "--on", B)[0], 0)
        self.hand_back(C)
        self.evidence(A)
        self.merge(B, f"task/{A}")
        a, b = self.head(f"task/{A}"), self.head(f"task/{B}")
        self.assertIsNone(self.problem(C, [(A, a), (B, b)]))
        self.work(B, text="changed\n")
        self.assertIn(f"holds an older copy of {B}", self.problem(C, [(A, a), (B, self.head(f"task/{B}"))]))


@skip_unless_slow()
class OwnChangesTests(StackBase):
    """Once the parent is on main the branch may meet main at two commits; only its own changes are judged and shown."""

    def setUp(self):
        super().setUp()
        self.hand_back(A)
        self.work(A, "pyproject.toml", "from the parent\n")
        put(self.root, "program/checks.yaml", (self.root / "program/checks.yaml").read_text() + "# main edits it\n")
        commit(self.root, "main edits a guarded file")
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)
        self.hand_back(B)
        self.evidence(A)
        self.land(A)

    def guarded(self):
        return gate._guarded_changes(self.root, B, f"task/{B}", "main", ["pyproject.toml", "program/checks.yaml"])

    def test_neither_mains_nor_the_parents_changes_count_as_the_branchs(self):
        self.assertEqual(len(sh(self.root, "git", "merge-base", "--all", "main", f"task/{B}").split()), 2)
        self.assertEqual(self.guarded(), [])
        self.assertEqual(self.pk("worktree", "review", B)[0], 0)
        diff = (self.root / ".worktrees" / f"{B.lower()}-review.diff").read_text()
        self.assertEqual([line for line in diff.splitlines() if line.startswith("diff --git")],
                         [f"diff --git a/{B.lower()}.py b/{B.lower()}.py"])

    def test_undoing_either_side_is_still_the_branchs_own_change(self):
        sh(self.wt(B), "git", "rm", "-q", "pyproject.toml")
        sh(self.wt(B), "git", "checkout", "-q", self.base, "--", "program/checks.yaml")
        commit(self.wt(B), "undo both")
        self.assertEqual(self.guarded(), ["program/checks.yaml", "pyproject.toml"])


@skip_unless_slow()
class ReopenTests(StackBase):
    """A late rejection of an accepted task whose parent landed."""

    def test_reopens_until_it_landed_itself(self):
        self.hand_back(A)
        self.evidence(A)
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)
        self.hand_back(B)
        put(self.wt(B), f"program/evidence/{B}/latest.json", "{}\n")
        for land_parent in (lambda: None, lambda: self.land(A)):
            land_parent()
            write_json(self.wt(B) / f"program/status/{B}.json", status_record(B, "done"))
            commit(self.wt(B), "done")
            record = status.reopen(self.wt(B), B, "a late finding", role="qa", reject=True)
            self.assertEqual(record["status"], "in_progress")
            commit(self.wt(B), "rejected")
        write_json(self.wt(B) / f"program/status/{B}.json", status_record(B, "done"))
        commit(self.wt(B), "done again")
        self.land(B)
        with self.assertRaisesRegex(KitError, f"task/{B} is merged into main: it has landed"):
            status.reopen(self.wt(B), B, "too late")
        self.work(B, "more.py")
        with self.assertRaisesRegex(KitError, f"task/{B} is merged into main: it has landed"):
            status.reopen(self.wt(B), B, "too late")

    def test_landed_early_by_hand_is_landed(self):
        """Merged before it had a results record, under its own name."""
        self.hand_back(B)
        self.land(B)
        self.work(B, "more.py")
        write_json(self.wt(B) / f"program/status/{B}.json", status_record(B, "done"))
        commit(self.wt(B), "done")
        with self.assertRaisesRegex(KitError, f"task/{B} is merged into main: it has landed"):
            status.reopen(self.wt(B), B, "too late")

    def test_landed_inside_another_task_is_landed(self):
        """The merge on main names A only; A had taken B's branch in."""
        for number, task_id in enumerate((B, C)):
            self.hand_back(task_id)
            if number:
                put(self.wt(task_id), f"program/evidence/{task_id}/latest.json", "{}\n")
            write_json(self.wt(task_id) / f"program/status/{task_id}.json", status_record(task_id, "done"))
            commit(self.wt(task_id), "done")
        self.hand_back(A)
        for task_id in (B, C):
            self.merge(A, f"task/{task_id}")
        self.land(A)
        put(self.root, f"program/status/{C}.json", (self.root / f"program/status/{D}.json").read_text().replace(D, C))
        commit(self.root, "a record put back by hand")
        self.work(C, "more.py")
        for task_id in (B, C):
            with self.subTest(task_id), self.assertRaisesRegex(KitError, "it has landed"):
                status.reopen(self.wt(task_id), task_id, "too late")


@skip_unless_slow()
class SharedCommitTests(StackBase):
    """Branches that share commits main lacks and no evidence folder names. A was dispatched first."""

    def early(self, task_id):
        """A task in progress: a commit, no evidence folder yet."""
        self.cut(task_id)
        return self.work(task_id)

    def test_what_a_merge_brought_in_is_the_other_tasks_whoever_was_dispatched_first(self):
        self.hand_back(D)  # for the train
        self.early(B)
        for mine in (A, C):
            self.hand_back(mine)
            self.merge(mine, f"task/{B}")
            self.assert_refused_everywhere(mine, f"carries work of {B}")
            self.assertIsNone(self.problem(B))
            self.work(B, f"more-{mine}.py")
            self.assertIsNone(self.problem(B))

    def test_a_merge_that_fast_forwards_or_a_cut_by_hand_lets_neither_through_unsaid(self):
        """git keeps no trace of which branch the commits came from, so both wait and the message says what to do."""
        self.early(B)
        self.cut(A)
        self.merge(A, f"task/{B}")
        self.assertEqual(self.head(f"task/{A}"), self.head(f"task/{B}"))
        put(self.wt(A), f"program/evidence/{A}/report.md", "# Report\n")
        commit(self.wt(A), "report")
        for mine, other in ((A, B), (B, A)):
            self.assertIn(f"task/{mine} and task/{other} hold the same commits", self.problem(mine))
        # the step it gives when the commits are the other's: their owner reports, and the taker merges it
        put(self.wt(B), f"program/evidence/{B}/report.md", "# Report\n")
        commit(self.wt(B), "report")
        self.merge(A, f"task/{B}")
        self.assertIsNone(self.problem(B))
        self.assertIn(f"carries work of {B}", self.problem(A))
        self.evidence(B)
        self.land(B)
        self.assertIsNone(self.problem(A))

    def test_commits_after_the_owners_report_are_judged_apart_from_those_before(self):
        self.hand_back(A)
        self.cut(B, f"task/{A}")
        self.work(B)
        self.merge(A, f"task/{B}")  # a fast-forward: A now holds B's work after its own report
        self.assertIn(f"task/{A} and task/{B} hold the same commits", self.problem(A))

    def test_taking_the_taker_back_does_not_hand_over_the_work(self):
        """A merges B's work and reports; then B merges A. That report is not B's."""
        for ahead in (False, True):  # B fast-forwards, or has a commit of its own by then
            with self.subTest(ahead=ahead):
                mine, other = (C, D) if ahead else (A, B)
                self.early(other)
                self.cut(mine)
                self.work(mine, "first.py")
                self.merge(mine, f"task/{other}")
                self.hand_back(mine)
                if ahead:
                    self.work(other, "more.py")
                self.merge(other, f"task/{mine}")
                self.assertIsNotNone(self.problem(mine))
                self.assertIn(f"carries work of {mine}", self.problem(other))

    def test_a_branch_that_is_no_tasks_is_no_owner(self):
        self.early(A)
        sh(self.root, "git", "branch", f"task/{A}-backup", f"task/{A}")
        self.assertIsNone(self.problem(A))

    def test_the_evidence_folder_says_whose_they_are(self):
        self.hand_back(B)
        self.cut(A, f"task/{B}")
        self.assertIn(f"carries work of {B}", self.problem(A))
        self.assertIsNone(self.problem(B))

    def test_a_parent_with_children_is_never_held_up_by_them(self):
        self.hand_back(A)
        self.work(A, "late.py")  # after its report
        for child in (B, C):
            self.assertEqual(self.pk("worktree", "new", child, "--on", A)[0], 0)
            self.hand_back(child)
        self.assertIsNone(self.problem(A))
        self.work(A, "later.py")
        self.merge(B, f"task/{A}")
        self.assertIsNone(self.problem(A))


@skip_unless_slow()
class RewrittenParentTests(StackBase):
    """The parent's branch is rewritten after the cut: what it threw away never lands under the child."""

    def setUp(self):
        super().setUp()
        self.cut(A)
        self.work(A, "backdoor.py", "import os\n")
        self.hand_back(A)
        self.hand_back(D)

    def stacked(self):
        self.assertEqual(self.pk("worktree", "new", B, "--on", A)[0], 0)
        self.hand_back(B)

    def rewrite(self, start=None):
        """task/A again from `start`, without backdoor.py, landed."""
        sh(self.wt(A), "git", "reset", "-q", "--hard", start or self.base)
        self.hand_back(A)
        self.evidence(A)
        self.land(A)

    def assert_stuck_until_cut_again(self, task_id, *said):
        self.assert_refused_everywhere(task_id, *said, f"cut task/{task_id} again from main")
        self.merge(task_id)  # merging main does not take the old commits out
        self.assertIn(f"cut task/{task_id} again from main", self.problem(task_id))
        # the step it gives
        mine = self.head(f"task/{task_id}^1~1")  # its work, below its report and that merge
        report = self.head(f"task/{task_id}^1")
        sh(self.root, "git", "worktree", "remove", "--force", str(self.wt(task_id)))
        sh(self.root, "git", "branch", "-m", f"task/{task_id}", f"old-{task_id}")
        self.assertEqual(self.pk("worktree", "new", task_id)[0], 0)
        sh(self.wt(task_id), "git", "cherry-pick", mine, report)
        self.assertIsNone(self.problem(task_id))
        self.assertFalse((self.wt(task_id) / "backdoor.py").exists())

    def test_a_stack_on_a_parent_rewritten_before_it_landed_is_refused(self):
        self.stacked()
        self.rewrite()
        self.assert_stuck_until_cut_again(B, f"holds commits of {A} that are not on main")

    def test_a_branch_cut_by_hand_from_it_is_refused_the_same(self):
        self.cut(B, f"task/{A}")
        self.work(B)
        put(self.wt(B), f"program/evidence/{B}/report.md", "# Report\n")
        commit(self.wt(B), "report")
        self.rewrite()
        self.assert_stuck_until_cut_again(B, f"holds commits of {A} that are not on main")

    def test_a_rebased_or_amended_parent_is_refused(self):
        self.stacked()
        put(self.root, "x.txt", "x\n")
        commit(self.root, "main moves")
        sh(self.wt(A), "git", "rebase", "-q", "main")
        self.evidence(A)
        self.land(A)
        self.assertIn(f"holds commits of {A} that are not on main", self.problem(B))

    def test_a_squash_of_it_inside_another_task_is_refused_after_the_rewrite_lands(self):
        self.cut(C)
        sh(self.wt(C), "git", "merge", "-q", "--squash", f"task/{A}")
        commit(self.wt(C), "a squash")
        self.rewrite()
        self.assertIn(f"holds commits of {A} that are not on main", self.problem(C))

    def test_commits_dropped_after_the_report_are_seen_by_the_stacks_own_commit(self):
        """No dropped commit writes A's folder here; `--on` committed which commit of A the branch stands on."""
        report = self.head(f"task/{A}")
        self.work(A, "late.py", "dropped later\n")
        self.stacked()
        sh(self.wt(A), "git", "reset", "-q", "--hard", report)
        self.evidence(A)
        self.land(A)
        self.assert_refused_everywhere(B, f"holds commits of {A} that are not on main")

    def test_a_parent_main_took_as_a_squash_asks_for_a_new_cut_whether_or_not_it_was_gated(self):
        self.stacked()
        for evidence in (False, True):
            if evidence:
                self.evidence(A)
            sh(self.root, "git", "merge", "-q", "--squash", f"task/{A}")
            commit(self.root, "A by hand")
            self.assertIn(f"cut task/{B} again from main", self.problem(B))
        self.assert_stuck_until_cut_again_after_squash()

    def assert_stuck_until_cut_again_after_squash(self):
        work, report = self.head(f"task/{B}~1"), self.head(f"task/{B}")
        sh(self.root, "git", "worktree", "remove", "--force", str(self.wt(B)))
        sh(self.root, "git", "branch", "-m", f"task/{B}", "old-b")
        self.assertEqual(self.pk("worktree", "new", B)[0], 0)
        sh(self.wt(B), "git", "cherry-pick", work, report)
        self.assertIsNone(self.problem(B))


class NormalBranchTests(StackBase):
    def test_branches_cut_from_main_pass_whatever_landed_since(self):
        self.hand_back(A)
        self.hand_back(B)
        self.assertEqual([self.problem(A), self.problem(B)], [None, None])
        self.evidence(A)
        self.land(A)
        self.assertIsNone(self.problem(B))  # behind main
        self.merge(B)
        self.assertIsNone(self.problem(B))  # holds A's folder, from main
        self.hand_back(C)
        self.work(C, f"program/evidence/{A}/notes.md", "a landed task's folder\n")
        self.assertIsNone(self.problem(C))

    @skip_unless_slow()
    def test_a_task_that_reverts_a_revert_or_edits_what_main_holds_of_another_passes(self):
        put(self.root, f"program/evidence/{D}/notes.md", "notes the controller keeps for a task not landed\n")
        commit(self.root, "notes")
        self.hand_back(A)
        self.evidence(A)
        self.land(A)
        landing = self.head("main")
        sh(self.root, "git", "revert", "--no-edit", "-m", "1", landing)
        self.hand_back(B)
        self.assertFalse((self.wt(B) / f"program/evidence/{A}").exists())
        sh(self.wt(B), "git", "revert", "--no-edit", "main")
        self.assertTrue((self.wt(B) / f"program/evidence/{A}/latest.json").exists())
        self.assertIsNone(self.problem(B))
        self.hand_back(C)
        self.work(C, f"program/evidence/{D}/notes.md", "a typo less\n")
        self.assertIsNone(self.problem(C))

    def test_one_query_finds_the_branches_that_share_a_commit(self):
        """However many task branches wait: the rest of the check never reads the ones that share nothing."""
        self.hand_back(A)
        for number in range(20, 40):
            sh(self.root, "git", "branch", f"task/P1-M01-S01-T{number}", "main")
        self.hand_back(B)
        with mock.patch.object(stack, "_lines", side_effect=stack._lines) as lines:
            self.assertIsNone(self.problem(A))
        self.assertLessEqual(lines.call_count, 2)

    def test_main_fast_forwarded_over_a_merge_of_main_is_no_stale_copy(self):
        """A landing by fast-forward leaves main's older commits beside its first-parent line."""
        self.hand_back(A)
        put(self.root, "x.txt", "x\n")
        commit(self.root, "main moves")
        self.hand_back(B)
        put(self.root, "y.txt", "y\n")
        commit(self.root, "main moves again")
        self.merge(A)
        sh(self.root, "git", "merge", "-q", "--ff-only", f"task/{A}")
        self.assertIsNone(self.problem(B))


class OffTests(StackBase):
    """Without the setting everything is 0.14.0's."""

    SETTINGS = {}

    def test_new_takes_no_stack_and_the_plain_form_is_unchanged(self):
        self.hand_back(A)
        code, out, err = self.pk("worktree", "new", B, "--on", A)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("stacked tasks are off: set stacked_tasks: true in program/checks.yaml on main", err)
        self.assertFalse(self.wt(B).exists())
        self.assertEqual(self.pk("worktree", "new", B), (0, f"{self.wt(B)}\n", ""))
        self.assertEqual(self.head(f"task/{B}"), self.base)

    def test_no_gate_merge_or_check_looks_at_a_stack(self):
        self.hand_back(A)
        self.hand_back(B, f"task/{A}")
        with mock.patch.object(stack, "carried", side_effect=AssertionError("read while off")), \
                mock.patch.object(stack, "_stale", side_effect=AssertionError("read while off")):
            code, out, err = self.pk("merge", "check", B)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out, f"OK: task/{B} merges into main at {self.head('main')} without conflicts\n")
            for argv in (("gate", "handback", B, "--branch", f"task/{B}"),
                         ("gate", "merge-check", "--branch", f"task/{B}"), ("merge", B)):
                _, out, err = self.pk(*argv)
                self.assertNotIn("stack", out + err)
            code, out, err = self.pk("worktree", "review", B)
            self.assertEqual((code, len(out.splitlines())), (0, 6))
        self.assertIn("ran", self.fake_log.read_text())  # the gate went on to its steps

    def test_a_checks_file_that_does_not_set_it_is_never_a_new_refusal(self):
        put(self.root, "program/checks.yaml", "# stacked_tasks: true\nbuild: {not yaml\n")
        commit(self.root, "broken")
        self.assertIsNone(stack.setting(self.root))
        put(self.root, "program/checks.yaml", "stacked_tasks: true\nbuild: {not yaml\n")
        commit(self.root, "broken, and set")
        with self.assertRaises(KitError):
            stack.setting(self.root)


if __name__ == "__main__":
    unittest.main()

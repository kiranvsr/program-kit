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
class SharedCommitTests(StackBase):
    """Branches that share early commits no evidence folder names: exactly one waits, the one dispatched later."""

    def test_the_task_dispatched_first_owns_them(self):
        self.cut(A)
        self.work(A)
        self.cut(B, f"task/{A}")
        for change in (lambda: None, lambda: self.work(A, "more.py"), lambda: self.work(B)):
            change()
            self.assertIsNone(self.problem(A))
            self.assertIn(f"carries work of {A}", self.problem(B))

    def test_the_evidence_folder_outranks_the_dispatch_order(self):
        self.hand_back(B)
        self.cut(A, f"task/{B}")
        self.assertIn(f"carries work of {B}", self.problem(A))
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

"""Gate trains (0.9.0): `pk gate train ID1 ID2 ...` and the merge order its records bind.

A train builds main with every member merged in order, runs the shared steps on that tree once, then each member's
producer; each member's record names the train. A shared failure gives no member a record; a member merges only
after the members before it, as they were tested; a member whose branch moved is gated again alone.
"""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
from _slow import skip_unless_slow
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import evidence
import gate
import land
import status
import store
import trains
from common import KitError, read_json, write_json, write_yaml
from test_gate import PLAN, PRODUCE, PY, REVIEW, TASK, checks_data, commit, put, run_quiet, sh
from test_land import STANDARD_SPEC, T2, LandBase
from test_tiers import FULL_PATHS, status_record

HEX = "0123456789abcdef" * 2 + "01234567"
COUNTED = 'echo "counted-test $(pwd)" >> "$PK_FAKE_LOG"\nexec python3 -m unittest -q'


def train_record(task_id, head, position=2, members=None):
    members = members or [{"task_id": TASK, "head": "a" * 40}, {"task_id": T2, "head": head}]
    return {"task_id": task_id, "head": head,
            "gate_run": {"kind": "train", "train": {"id": "T-" + "c" * 12, "members": members,
                                                     "position": position, "main": "d" * 40, "tree": "e" * 40}}}


class GateRunShapeTests(unittest.TestCase):
    """A results record's `gate_run` is checked; a record without one (every record before 0.9.0) still validates."""

    def test_good_and_bad_gate_runs(self):
        good = train_record(T2, "b" * 40)["gate_run"]
        self.assertEqual(evidence.gate_run_problems(good), [])
        self.assertEqual(evidence.gate_run_problems({"kind": "handback", "test_scope": {
            "mode": "affected", "reason": "x", "filter": [["pnpm", "test"]], "base": "a" * 40}}), [])
        for bad in ({"kind": "other"}, {"kind": "train"}, {"kind": "handback", "train": good["train"]},
                    {"kind": "handback", "test_scope": {"mode": "some", "reason": "", "filter": None, "base": None}},
                    {"kind": "train", "train": dict(good["train"], position=3)},
                    {"kind": "train", "train": dict(good["train"], id="train-1")},
                    {"kind": "train", "train": dict(good["train"], members=good["train"]["members"][:1])},
                    {"kind": "handback", "extra": 1}):
            self.assertTrue(evidence.gate_run_problems(bad), bad)

    def test_the_context_is_read_only_for_its_own_task_and_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test-step.json"
            context = train_record(T2, "b" * 40)["gate_run"]
            write_json(path, {"root": tmp, "head": "f" * 40, "commands": [], "gate_run": context,
                              "task_id": T2, "task_head": "b" * 40})
            with mock.patch.dict(os.environ, {evidence.GATE_TEST_ENV: str(path)}):
                self.assertEqual(evidence.gate_run_context(T2, "b" * 40), context)
                self.assertIsNone(evidence.gate_run_context(TASK, "b" * 40))
                self.assertIsNone(evidence.gate_run_context(T2, "a" * 40))
            self.assertIsNone(evidence.gate_run_context(T2, "b" * 40))  # no variable: a run outside the gate

    def test_the_train_id_is_stable_and_names_the_members(self):
        one = trains.train_id("d" * 40, [(TASK, "a" * 40), (T2, "b" * 40)])
        self.assertRegex(one, r"\AT-[0-9a-f]{12}\Z")
        self.assertEqual(one, trains.train_id("d" * 40, [(TASK, "a" * 40), (T2, "b" * 40)]))
        self.assertNotEqual(one, trains.train_id("d" * 40, [(T2, "b" * 40), (TASK, "a" * 40)]))


@skip_unless_slow()
class TrainTests(LandBase):
    """Two standard-tier tasks, TASK (changes calc.py) and T2 (adds second.py), each dispatched with a worktree."""

    def setUp(self):
        super().setUp()
        self.wrapper("counted-test", COUNTED)
        self.write_checks(tiers=FULL_PATHS, test=[["counted-test"]])
        put(self.root, f"program/tasks/{TASK}/SPEC.md", STANDARD_SPEC)
        write_json(self.root / "program" / "status" / f"{TASK}.json", status_record(TASK, tier="standard"))
        for name, text in (("SPEC.md", STANDARD_SPEC), ("PLAN.md", PLAN), ("review.md", REVIEW)):
            put(self.root, f"program/tasks/{T2}/{name}", text)
        write_json(self.root / "program" / "status" / f"{T2}.json", status_record(T2, tier="standard"))
        commit(self.root, "dispatch both")
        sh(self.wt, "git", "merge", "-q", "main")
        self.sha = sh(self.wt, "git", "rev-parse", "HEAD").strip()
        self.wt2 = self.root / ".worktrees" / T2.lower()
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{T2}", str(self.wt2))
        put(self.wt2, "second.py", "VALUE = 2\n")
        put(self.wt2, f"program/evidence/{T2}/produce.py", PRODUCE.replace(TASK, T2))
        self.sha2 = commit(self.wt2, "T2 work")

    def train(self, *ids, **kwargs):
        rc, out = run_quiet(gate.train, self.root, list(ids or (TASK, T2)), **kwargs)
        return rc, out

    def counted(self):
        return [ln for ln in self.fake_log.read_text().splitlines() if ln.startswith("counted-test")] \
            if self.fake_log.exists() else []

    def records(self, wt, task_id):
        return sorted(p.name for p in (wt / "program" / "evidence" / task_id / "results").glob("*.json")) \
            if (wt / "program" / "evidence" / task_id / "results").is_dir() else []

    def commit_evidence(self):
        for wt, task_id in ((self.wt, TASK), (self.wt2, T2)):
            status.transition(wt, task_id, "review", "implementer")
            commit(wt, "evidence")

    def test_the_shared_steps_run_once_and_each_member_gets_its_own_train_record(self):
        main = sh(self.root, "git", "rev-parse", "main").strip()
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.counted()), 1, out)  # one test step for both members
        self.assertNotIn(str(self.wt), self.counted()[0])  # on the train's own tree, not a member's worktree
        oks = [ln for ln in out.splitlines() if ln.startswith("OK: ")]
        self.assertEqual(oks, [f"OK: task/{TASK} passes the hand-back gate at {self.sha}",
                               f"OK: task/{T2} passes the hand-back gate at {self.sha2}"])
        self.assertEqual(out.splitlines()[-2:], oks)
        first, second = store.load_latest(self.wt, TASK, "results")[1], store.load_latest(self.wt2, T2, "results")[1]
        members = [{"task_id": TASK, "head": self.sha}, {"task_id": T2, "head": self.sha2}]
        for position, record in ((1, first), (2, second)):
            run = record["gate_run"]
            self.assertEqual(run["kind"], "train")
            self.assertEqual(run["train"]["members"], members)
            self.assertEqual((run["train"]["position"], run["train"]["main"]), (position, main))
            self.assertEqual(evidence.validate_results(record), [])
        tree = first["gate_run"]["train"]["tree"]
        self.assertEqual(tree, second["gate_run"]["train"]["tree"])
        listed = sh(self.root, "git", "ls-tree", "-r", "--name-only", tree).split()
        self.assertIn("second.py", listed)  # main + TASK + T2
        self.assertIn("mul", sh(self.root, "git", "show", f"{tree}:calc.py"))
        self.assertIn(f"train: {first['gate_run']['train']['id']}", out)
        self.assert_no_trial_left()

    def test_a_member_that_does_not_merge_in_order_refuses_the_train_before_anything_runs(self):
        put(self.wt, "notes.txt", "one\nfrom T1\n")
        self.sha = commit(self.wt, "T1 notes")
        put(self.wt2, "notes.txt", "one\nfrom T2\n")
        self.sha2 = commit(self.wt2, "T2 notes")
        rc, out = self.train()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED: merge the members do not merge in order", out)
        self.assertIn("notes.txt", out)
        self.assertEqual(self.counted(), [])
        self.assertEqual((self.records(self.wt, TASK), self.records(self.wt2, T2)), ([], []))
        for task_id in (TASK, T2):
            self.assertIn(f"train: re-gate {task_id} alone: pk gate handback {task_id} --branch task/{task_id}", out)
        self.assert_no_trial_left()

    def test_a_member_that_conflicts_with_main_alone_refuses_the_train(self):
        put(self.wt2, "notes.txt", "from T2\n")
        commit(self.wt2, "T2 notes")
        put(self.root, "notes.txt", "from main\n")
        commit(self.root, "main notes")
        rc, out = self.train()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAILED: merge task/{T2} does not pass pk merge check alone", out)
        self.assertEqual(self.counted(), [])

    def test_a_shared_failure_fails_the_train_and_no_member_gets_a_record(self):
        put(self.wt2, "test_second.py", "import unittest\n\n\nclass T(unittest.TestCase):\n"
                                        "    def test_x(self):\n        self.fail('no')\n")
        commit(self.wt2, "a failing test")
        rc, out = self.train()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED: train a shared step failed, so no member gets a record", out)
        self.assertEqual((self.records(self.wt, TASK), self.records(self.wt2, T2)), ([], []))
        for task_id in (TASK, T2):
            self.assertIn(f"train: re-gate {task_id} alone", out)
            self.assertIn(f"{task_id}: gate outcome: fail, test", out)
        self.assertNotIn("OK: ", out)

    def test_a_failing_member_stops_the_train_and_the_members_before_it_keep_their_records(self):
        failing = PLAN.replace('$ python3 -c "import sys; sys.exit(3)" # expect 3', '$ python3 -c "raise SystemExit(2)"')
        put(self.root, f"program/tasks/{T2}/PLAN.md", failing)
        commit(self.root, "T2 plan")
        for wt in (self.wt, self.wt2):
            sh(wt, "git", "merge", "-q", "main")
        rc, out = self.train()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.records(self.wt, TASK)), 1, out)
        self.assertEqual(self.records(self.wt2, T2), [])
        self.assertIn(f"train: re-gate {T2} alone", out)
        self.assertNotIn(f"train: re-gate {TASK} alone", out)
        self.assertNotIn("OK: ", out)

    def test_members_merge_in_train_order_and_a_moved_or_reordered_member_is_refused(self):
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.commit_evidence()
        self.qa_accepts(self.wt2, T2)  # accepted while TASK is still to merge: a note, not a refusal
        self.qa_accepts(self.wt, TASK)
        code, said, _ = self.pk("merge", "check", T2)
        self.assertEqual(code, 0, said)
        self.assertIn(f"merge {TASK} at {self.sha[:12]} first", said)
        with self.assertRaisesRegex(KitError, f"merge {TASK} at {self.sha[:12]} first"):
            land.merge(self.root, T2)
        land.merge(self.root, TASK)
        lines = land.merge(self.root, T2)
        self.assertTrue(any(line.startswith(f"merged: task/{T2}") for line in lines), lines)

    def stack_on(self):
        """`stacked_tasks` on, and T2 rebuilt on TASK's handed-back branch with `pk worktree new --on`."""
        self.write_checks(tiers=FULL_PATHS, test=[["counted-test"]], stacked_tasks=True)
        commit(self.root, "stacked tasks on")
        put(self.wt, f"program/evidence/{TASK}/report.md", "# Report\n")
        self.sha = commit(self.wt, "handed back")
        sh(self.root, "git", "worktree", "remove", "--force", str(self.wt2))
        sh(self.root, "git", "branch", "-D", f"task/{T2}")
        code, out, err = self.pk("worktree", "new", T2, "--on", TASK)
        self.assertEqual(code, 0, out + err)
        put(self.wt2, "second.py", "VALUE = 2\n")
        put(self.wt2, f"program/evidence/{T2}/produce.py", PRODUCE.replace(TASK, T2))
        self.sha2 = commit(self.wt2, "T2 work")

    def test_a_stack_trains_in_order_and_lands_in_order(self):
        """0.15.0: the one way a stacked task is gated before its parent is on main."""
        self.stack_on()
        rc, out = run_quiet(gate.handback, self.root, T2, f"task/{T2}")
        self.assertEqual(rc, 1, out)
        self.assertIn(f"FAILED: stack task/{T2} carries work of {TASK}", out)
        self.assertEqual(self.counted(), [])
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.commit_evidence()
        self.qa_accepts(self.wt2, T2)
        self.qa_accepts(self.wt, TASK)
        code, said, _ = self.pk("merge", "check", T2)
        self.assertEqual(code, 1, said)
        self.assertIn(f"land {TASK} first", said)
        with self.assertRaisesRegex(KitError, f"carries work of {TASK} that is not on main"):
            land.merge(self.root, T2)
        land.merge(self.root, TASK)
        self.assertEqual(self.pk("merge", "check", T2)[0], 0)
        lines = land.merge(self.root, T2)
        self.assertTrue(any(line.startswith(f"merged: task/{T2}") for line in lines), lines)

    def test_a_stacked_member_is_refused_when_its_parent_changed_after_the_train(self):
        self.stack_on()
        self.assertEqual(self.train()[0], 0)
        self.commit_evidence()
        self.qa_accepts(self.wt2, T2)
        put(self.wt, "calc.py", (self.wt / "calc.py").read_text() + "\n\ndef div(a, b):\n    return a / b\n")
        commit(self.wt, "fix after the train")
        self.assertEqual(run_quiet(gate.handback, self.root, TASK, f"task/{TASK}")[0], 0)
        commit(self.wt, "evidence alone")
        self.qa_accepts(self.wt, TASK)
        land.merge(self.root, TASK)
        with self.assertRaisesRegex(KitError, f"holds an older copy of {TASK}"):
            land.merge(self.root, T2)
        sh(self.wt2, "git", "merge", "-q", "--no-edit", "main")
        with self.assertRaisesRegex(KitError, f"{TASK} was tested at"):  # the train's own rule: gate it again
            land.merge(self.root, T2)
        self.assertEqual(run_quiet(gate.handback, self.root, T2, f"task/{T2}")[0], 0)

    def test_a_member_merged_at_another_head_breaks_the_order(self):
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.commit_evidence()
        put(self.wt, "calc.py", (self.wt / "calc.py").read_text() + "\n\ndef div(a, b):\n    return a / b\n")
        commit(self.wt, "fix after the train")
        rc, out = run_quiet(gate.handback, self.root, TASK, f"task/{TASK}")
        self.assertEqual(rc, 0, out)
        commit(self.wt, "evidence alone")
        self.qa_accepts(self.wt, TASK)
        land.merge(self.root, TASK)
        record = store.load_latest(self.wt2, T2, "results")[1]
        refusals, _ = trains.problems(self.root, T2, record, sh(self.wt2, "git", "rev-parse", "HEAD").strip(),
                                      strict=False)
        self.assertTrue(any(f"{TASK} was tested at {self.sha[:12]}" in line for line in refusals), refusals)
        with self.assertRaisesRegex(KitError, f"{TASK} was tested at {self.sha[:12]}"):
            self.qa_accepts(self.wt2, T2)

    def test_a_member_whose_branch_moved_after_the_train_is_refused(self):
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.commit_evidence()
        put(self.root, "other.txt", "main moved\n")
        commit(self.root, "main moves")
        sh(self.wt2, "git", "merge", "-q", "--no-edit", "main")
        record = store.load_latest(self.wt2, T2, "results")[1]
        refusals, _ = trains.problems(self.root, T2, record, sh(self.wt2, "git", "rev-parse", "HEAD").strip(),
                                      strict=False)
        self.assertTrue(any("moved after its train record's head" in line for line in refusals), refusals)
        code, said, _ = self.pk("merge", "check", T2)
        self.assertEqual(code, 1, said)
        self.assertIn("moved after its train record's head", said)


if __name__ == "__main__":
    unittest.main()

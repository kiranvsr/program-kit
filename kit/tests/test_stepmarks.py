"""Resuming gate steps that passed earlier on the same tree (0.8.0, KF-80)."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
from _slow import skip_unless_slow
import json
import sys
import shlex
import unittest
from pathlib import Path
from unittest import mock

import evidence
import gate
import keptlogs
import stepmarks
from test_gate import BRANCH, PRODUCE, PY, TASK, HandbackBase, commit, put, run_quiet, sh

TEST_CMD = [PY, "-m", "unittest", "-q"]
RESUMED = "passed earlier on this tree"


class MarkFileTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.common = Path(tmp.name)
        self.key = stepmarks.key("test", [(["go", "test"], 0)], {"head": "a"})

    def test_key_changes_with_step_commands_or_tree(self):
        base = stepmarks.key("test", [(["go", "test"], 0)], {"head": "a"})
        self.assertRegex(base, r"\A[0-9a-f]{64}\Z")
        self.assertNotEqual(base, stepmarks.key("scan", [(["go", "test"], 0)], {"head": "a"}))
        self.assertNotEqual(base, stepmarks.key("test", [(["go", "vet"], 0)], {"head": "a"}))
        self.assertNotEqual(base, stepmarks.key("test", [(["go", "test"], 0)], {"head": "b"}))

    def test_save_then_load_round_trips_and_leaves_no_temp_file(self):
        entries = [{"argv": ["x"], "exit": 0, "output": "ok\n"}]
        path = stepmarks.save(self.common, TASK, self.key, "test", entries, "local")
        self.assertEqual(path, keptlogs.folder(self.common, TASK) / "steps" / f"{self.key}.json")
        got = stepmarks.load(self.common, TASK, self.key)
        self.assertEqual((got["key"], got["step"], got["where"], got["entries"]), (self.key, "test", "local", entries))
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name])

    def test_load_refuses_a_missing_foreign_or_malformed_mark(self):
        self.assertIsNone(stepmarks.load(self.common, TASK, self.key))
        path = stepmarks.save(self.common, TASK, self.key, "test", [], "local")
        other = stepmarks.key("scan", [], {})
        path.rename(path.with_name(f"{other}.json"))  # a mark under another key's name
        self.assertIsNone(stepmarks.load(self.common, TASK, other))
        path.with_name(f"{self.key}.json").write_text("[1]")
        self.assertIsNone(stepmarks.load(self.common, TASK, self.key))
        path.with_name(f"{self.key}.json").write_text(json.dumps(
            {"key": self.key, "step": "test", "at": "t", "where": "w", "entries": [{"argv": "x"}]}))
        self.assertIsNone(stepmarks.load(self.common, TASK, self.key))
        self.assertIsNone(stepmarks.load(self.common, TASK, "../x"))


@skip_unless_slow()
class ResumeGateTests(HandbackBase):
    def setUp(self):
        super().setUp()
        self.counter = self.root.parent / "count.log"
        self.flag = self.root.parent / "plan-ok"
        self.set_main(resume=True)
        self.plan_flag()

    def set_main(self, resume=True, **over):
        data = {"test": [[PY, "-c", f"open({str(self.counter)!r}, 'a').write('x\\n')"]]}
        data.update(over)
        self.write_checks(**data)
        if resume:
            path = self.root / "program" / "checks.yaml"
            path.write_text(path.read_text() + "gate_runs:\n  resume_passed_steps: true\n")
        commit(self.root, "checks")
        sh(self.wt, "git", "merge", "-q", "main")

    def plan_flag(self):
        """A plan command that fails until the flag file exists: the gate fails after build, test and scan."""
        gate_plan = f'# Plan\n\n## Exact Commands\n\n$ {PY} -c "import os, sys; sys.exit(0 if os.path.exists({str(self.flag)!r}) else 9)"\n'
        self.set_plan(gate_plan)

    def runs(self):
        return len(self.counter.read_text().splitlines()) if self.counter.exists() else 0

    def steps_dir(self):
        return self.root / ".git" / "pk-logs" / TASK / "steps"

    def first_failing_gate(self):
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED: plan", out)
        self.assertEqual(self.runs(), 1)
        return out

    def test_second_gate_skips_passed_build_and_test_after_late_failure(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        for step in ("build", "test", "scan"):
            self.assertRegex(out, rf"step {step}: {RESUMED} \(local, \d{{4}}-\d\d-\d\dT[\d:]+Z\); not run again")
        self.assertEqual(self.runs(), 1)

    def test_new_commit_runs_everything_again(self):
        self.first_failing_gate()
        put(self.wt, "notes.txt", "two\n")
        commit(self.wt, "more work")
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)

    def test_changed_checks_yaml_on_main_runs_everything_again(self):
        self.first_failing_gate()
        self.set_main(resume=True, extra_gate=[[PY, "-c", "pass"]])
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)

    def test_no_resume_flag_runs_everything(self):
        self.first_failing_gate()
        rc, out, _ = self.run_cli("handback", TASK, "--branch", BRANCH, "--no-resume")
        self.assertEqual(rc, 1, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)
        self.flag.write_text("ok")
        rc, out = self.handback(no_resume=True)
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 3)

    def test_resume_off_by_default_writes_no_marks(self):
        self.set_main(resume=False)
        self.first_failing_gate()
        self.assertFalse(self.steps_dir().exists())
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertFalse(self.steps_dir().exists())
        self.assertEqual(self.runs(), 2)

    def test_dirty_worktree_does_not_read_marks(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        with mock.patch.object(stepmarks, "is_clean", return_value=False):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)

    def test_dirty_worktree_does_not_write_marks(self):
        dirtying = f"open({str(self.counter)!r}, 'a').write('x\\n'); open('junk.txt', 'w').write('left behind')"
        self.set_main(test=[[PY, "-c", dirtying]])
        rc, out = self.handback()  # the test step leaves an untracked file in the task worktree
        self.assertEqual(rc, 1, out)
        self.assertEqual([json.loads(p.read_text())["step"] for p in self.steps_dir().glob("*.json")], ["build"])

    def test_corrupt_mark_is_ignored(self):
        self.first_failing_gate()
        marks = sorted(self.steps_dir().glob("*.json"))
        self.assertTrue(marks)
        for mark in marks:
            mark.write_text(mark.read_text()[:20])  # truncated
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)
        self.assertTrue(all(stepmarks.load(self.root / ".git", TASK, mark.stem) for mark in marks))

    def test_failed_step_writes_no_mark(self):
        self.set_main(test=[[PY, "-c", "raise SystemExit(4)"]])
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        names = [json.loads(p.read_text())["step"] for p in self.steps_dir().glob("*.json")]
        self.assertEqual(names, ["build"])

    def test_merge_check_never_resumes(self):
        self.first_failing_gate()
        rc, out = self.merge_check()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)
        self.assertEqual(self.runs(), 2)

    def test_a_resumed_step_does_not_touch_the_recorded_failure(self):
        self.first_failing_gate()
        rc, out = self.handback()  # still failing at plan: the failure is the plan's, not a resumed step's
        self.assertEqual((rc, gate._FAILURE is None), (1, False))
        self.assertEqual(gate._FAILURE["step"], "plan")
        self.assertIn(RESUMED, out)

    def test_resumed_test_row_carries_gate_step_resumed_at(self):
        produce = PRODUCE.replace('ev.run_command("unit", [sys.executable, "-m", "unittest", "-q"])',
                                  f'ev.reuse_gate_test("unit", {TEST_CMD!r})')
        self.assertNotEqual(produce, PRODUCE)
        put(self.wt, f"program/evidence/{TASK}/produce.py", produce)
        commit(self.wt, "producer reuses the test step")
        self.set_main(test=[TEST_CMD])
        self.first_failing_gate_without_count()
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"step test: {RESUMED}", out)
        _, record = self.latest()
        row = next(c for c in record["commands"] if c["label"] == "unit")
        self.assertEqual(row["from_gate_step"], "test")
        self.assertRegex(row["gate_step_resumed_at"], r"\A\d{4}-\d\d-\d\dT[\d:]+Z\Z")
        self.assertEqual(evidence.validate_results(record), [])

    def first_failing_gate_without_count(self):
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)

    def move_main_during_the_gate(self):
        """Patch the first prepare_tree_step so that it commits to main, between the trial merge and the steps."""
        real, moved = gate.prepare_tree_step, []

        def prepare(*args, **kwargs):
            if not moved:
                moved.append(True)
                put(self.root, "elsewhere.txt", "main moved\n")
                commit(self.root, "main moves while the gate runs")
            return real(*args, **kwargs)

        patcher = mock.patch.object(gate, "prepare_tree_step", prepare)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher

    def test_main_moving_during_the_gate_leaves_no_mark_for_the_new_main(self):
        patcher = self.move_main_during_the_gate()
        self.first_failing_gate()  # its build ran on the trial of the OLD main
        patcher.stop()
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("step build: " + RESUMED, out)  # the build never ran on this main
        self.assertIn("step build: ok", out)

    def test_an_unstaged_edit_in_the_trial_blocks_a_build_resume(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        real = gate.trial_merge

        def dirty_trial(*args, **kwargs):
            trial = real(*args, **kwargs)
            put(trial, "calc.py", (trial / "calc.py").read_text() + "\n# edited\n")  # unstaged edit
            return trial

        with mock.patch.object(gate, "trial_merge", dirty_trial):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step build: ok", out)
        self.assertNotIn("step build: " + RESUMED, out)

    def test_an_untracked_file_in_the_trial_blocks_a_build_resume(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        real = gate.trial_merge

        def dirty_trial(*args, **kwargs):
            trial = real(*args, **kwargs)
            put(trial, "stray.txt", "left behind\n")  # untracked file
            return trial

        with mock.patch.object(gate, "trial_merge", dirty_trial):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step build: ok", out)
        self.assertNotIn("step build: " + RESUMED, out)

    def test_a_mark_is_not_read_when_the_worktree_head_is_not_the_keyed_head(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        real = stepmarks.head

        def moved(path):  # the identity is read from the real head; the step's own check sees the branch moved
            return "f" * 40 if sys._getframe(1).f_code.co_name == "_marked_step" else real(path)

        with mock.patch.object(stepmarks, "head", moved):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertNotIn(RESUMED, out)

    def test_no_trial_tree_turns_the_build_resume_off(self):
        with mock.patch.object(stepmarks, "trial_tree", return_value=""):
            self.first_failing_gate()
            self.flag.write_text("ok")
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step build: ok", out)
        self.assertNotIn("step build: " + RESUMED, out)
        steps = [json.loads(p.read_text())["step"] for p in self.steps_dir().glob("*.json")]
        self.assertNotIn("build", steps)
        self.assertIn("test", steps)

    def test_a_staged_only_trial_does_resume_the_build(self):
        self.first_failing_gate()
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertIn("step build: " + RESUMED, out)

    def test_the_plan_line_says_when_it_reused_a_resumed_test(self):
        test_cmd = [PY, "-c", f"open({str(self.counter)!r}, 'a').write('x\\n')"]
        self.set_main(test=[test_cmd], evidence={"plan_reuse_test": True})
        flag = f"import os, sys; sys.exit(0 if os.path.exists({str(self.flag)!r}) else 9)"
        self.set_plan(f"# Plan\n\n## Exact Commands\n\n$ {shlex.join(test_cmd)}\n$ {PY} -c \"{flag}\"\n")
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("reused from the test step (exit 0)", out)
        self.flag.write_text("ok")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"reused from the test step \(exit 0, resumed from the run of \d{4}-\d\d-\d\dT[\d:]+Z\)")

    def test_pk_merge_removes_marks(self):
        self.first_failing_gate()
        self.assertTrue(self.steps_dir().exists())
        removed = keptlogs.remove(self.root / ".git", TASK)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(self.steps_dir().exists())
        self.assertFalse((self.root / ".git" / "pk-logs" / TASK).exists())


if __name__ == "__main__":
    unittest.main()

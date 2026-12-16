"""`gate_runs.fail_fast` (0.14.0): a task's quick checks before the build and the test step.

Off by default, the gates run as before. On, the PLAN's `## Exact Commands` lines that are not whole-suite commands,
the project's `gate_runs.fail_fast.commands` and the producer with `gate_runs.fail_fast.producer`'s arguments run in
the task worktree first, and the first failure stops the gate with the outcome and log a later step failure has.
"""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
from _slow import skip_unless_slow
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gate
import outcome
from common import KitError, write_json
from test_gate import (BRANCH, PLAN, PRODUCE, PY, REVIEW, TASK, HandbackBase, checks_data, commit, put, run_quiet,
                       sh)
from test_land import STANDARD_SPEC, T2, LandBase
from test_tiers import FULL_PATHS, status_record

COUNTED = 'echo "counted-test $(pwd)" >> "$PK_FAKE_LOG"\nexec python3 -m unittest -q'


def parsed(**gate_runs):
    return gate._parse_checks(checks_data(gate_runs=gate_runs), ())


class ParseTests(unittest.TestCase):
    def test_absent_or_false_is_off(self):
        self.assertIsNone(gate._parse_checks(checks_data(), ())["gate_runs"]["fail_fast"])
        self.assertIsNone(parsed(fail_fast=False)["gate_runs"]["fail_fast"])

    def test_true_runs_the_plan_lines_only(self):
        self.assertEqual(parsed(fail_fast=True)["gate_runs"]["fail_fast"],
                         {"plan": True, "producer": None, "commands": []})

    def test_a_mapping_names_the_producer_check_and_project_commands(self):
        got = parsed(fail_fast={"plan": False, "producer": ["--check-table"], "commands": [["lint", "."]]})
        self.assertEqual(got["gate_runs"]["fail_fast"],
                         {"plan": False, "producer": ["--check-table"], "commands": [["lint", "."]]})

    def test_bad_shapes_are_refused(self):
        for value, words in (("yes", "true, false or a mapping"), ({"plans": True}, "unknown key plans"),
                             ({"plan": "no"}, "plan must be true or false"), ({"producer": "--check-table"}, "argv"),
                             ({"producer": []}, "argv"), ({"commands": ["lint"]}, "argv"),
                             ({"commands": "lint"}, "list of argv lists"), ({"plan": False}, "turns nothing on")):
            with self.subTest(value=value), self.assertRaisesRegex(KitError, words):
                outcome.parse({"fail_fast": value})


PARTS_PLAN = ("# Plan\n\n## Exact Commands\n\n"
              "$ python3 -m unittest -q\n"
              "$ run-part api --ci\n"
              "$ lint calc.py\n"
              "$ python3 -c \"raise SystemExit(3)\" # expect 3\n")


class CommandTests(unittest.TestCase):
    def checks(self, **fail_fast):
        data = checks_data(test=[["python3", "-m", "unittest", "-q"]],
                           test_scope={"parts": {"list": ["list-parts"], "run": ["run-part", "{part}", "--ci"]}},
                           gate_runs={"fail_fast": fail_fast or True})
        return gate._parse_checks(data, ())

    def test_whole_suite_lines_are_left_to_the_test_step(self):
        commands, said = gate.fail_fast_commands(self.checks(), TASK, PARTS_PLAN.encode())
        self.assertEqual(commands, [(["lint", "calc.py"], 0), (["python3", "-c", "raise SystemExit(3)"], 3)])
        self.assertEqual(said, ["fail fast: 2 PLAN line(s) early; 2 whole-suite line(s) left to the test and plan "
                                "steps"])

    def test_project_commands_then_the_producer_check_follow(self):
        commands, _ = gate.fail_fast_commands(
            self.checks(plan=True, commands=[["tsc", "--noEmit"]], producer=["--check-table"]), TASK,
            PARTS_PLAN.encode())
        self.assertEqual(commands[2:], [(["tsc", "--noEmit"], 0),
                                        (["python3", f"program/evidence/{TASK}/produce.py", "--check-table"], 0)])

    def test_off_gives_nothing(self):
        checks = gate._parse_checks(checks_data(), ())
        self.assertEqual(gate.fail_fast_commands(checks, TASK, PARTS_PLAN.encode()), ([], []))


class StepTests(unittest.TestCase):
    """`fail_fast_step` in a real (tiny) worktree, outside any gate."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wt = Path(tmp.name).resolve()
        sh(self.wt, "git", "init", "-q", "-b", "main")
        put(self.wt, ".gitignore", "__pycache__/\n")
        put(self.wt, "a", "a\n")
        sh(self.wt, "git", "add", "-A")
        sh(self.wt, "git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init")
        self.marker = self.wt.parent / f"{self.wt.name}-suite-ran"
        self.addCleanup(lambda: self.marker.unlink(missing_ok=True))
        gate._FAILURE = None
        self.addCleanup(setattr, gate, "_FAILURE", None)

    def plan(self, *lines):
        return ("# Plan\n\n## Exact Commands\n\n" + "".join(f"$ {line}\n" for line in lines)).encode()

    def checks(self, fail_fast=True):
        suite = [PY, "-c", f"open({str(self.marker)!r}, 'w').write('x')"]
        return gate._parse_checks(checks_data(test=[suite], gate_runs={"fail_fast": fail_fast} if fail_fast else {}),
                                  ())

    def suite_line(self):
        return f"{PY} -c \"open({str(self.marker)!r}, 'w').write('x')\""

    def test_off_runs_and_prints_nothing(self):
        with mock.patch.object(gate, "run_argv", side_effect=AssertionError("ran")):
            rc, out = run_quiet(gate.fail_fast_step, self.checks(fail_fast=None), TASK, self.wt,
                                self.plan(f"{PY} -c \"raise SystemExit(1)\""))
        self.assertEqual((rc, out), (True, ""))

    def test_a_failing_quick_line_fails_the_step_and_is_recorded_as_its_failure(self):
        rc, out = run_quiet(gate.fail_fast_step, self.checks(), TASK, self.wt,
                            self.plan(f"{PY} -c \"print('fine')\"",
                                      f"{PY} -c \"print('type error'); raise SystemExit(2)\""))
        self.assertFalse(rc)
        self.assertIn("FAILED: fail_fast", out)
        self.assertIn("(exit 2)", out)
        self.assertIn("    | type error", out)
        self.assertEqual((gate._FAILURE["step"], gate._FAILURE["cls"]), ("fail_fast", "test"))

    def test_the_whole_suite_line_is_not_run_early(self):
        rc, out = run_quiet(gate.fail_fast_step, self.checks(), TASK, self.wt,
                            self.plan(self.suite_line(), f"{PY} -c \"print('quick')\""))
        self.assertTrue(rc, out)
        self.assertFalse(self.marker.exists())
        self.assertIn("1 whole-suite line(s) left", out)
        self.assertIn("step fail_fast: ok", out)

    def test_a_plan_that_does_not_parse_fails_early(self):
        rc, out = run_quiet(gate.fail_fast_step, self.checks(), TASK, self.wt, self.plan("echo 'unclosed"))
        self.assertFalse(rc)
        self.assertIn("FAILED: plan cannot parse PLAN command", out)
        self.assertIn(gate.EARLY, out)

    def test_a_quick_check_that_leaves_a_file_fails(self):
        rc, out = run_quiet(gate.fail_fast_step, self.checks(), TASK, self.wt,
                            self.plan(f"{PY} -c \"open('left.txt', 'w').write('x')\""))
        self.assertFalse(rc)
        self.assertIn("FAILED: fail_fast the quick checks changed the task worktree: left.txt", out)


CHECK_TABLE = ('import os, sys\nif "--check-table" in sys.argv:\n'
               '    raise SystemExit(0 if os.path.exists(os.environ.get("PK_TABLE_OK", "/nonexistent")) else 4)\n')


@skip_unless_slow()
class HandbackFailFastTests(HandbackBase):
    def setUp(self):
        super().setUp()
        self.counter = self.root.parent / "count.log"
        self.flag = self.root.parent / "quick-ok"

    def counting(self):
        return [PY, "-c", f"open({str(self.counter)!r}, 'a').write('x\\n')"]

    def set_main(self, fail_fast=None, resume=False, test=None, plan_lines=()):
        gate_runs = {}
        if fail_fast is not None:
            gate_runs["fail_fast"] = fail_fast
        if resume:
            gate_runs["resume_passed_steps"] = True
        over = {"test": [test or self.counting()]}
        if gate_runs:
            over["gate_runs"] = gate_runs
        self.write_checks(**over)
        put(self.root, f"program/tasks/{TASK}/PLAN.md",
            "# Plan\n\n## Exact Commands\n\n" + "".join(f"$ {line}\n" for line in plan_lines))
        commit(self.root, "checks and plan")
        sh(self.wt, "git", "merge", "-q", "main")

    def quick_line(self):
        return f"{PY} -c \"import os, sys; sys.exit(0 if os.path.exists({str(self.flag)!r}) else 9)\""

    def runs(self):
        return len(self.counter.read_text().splitlines()) if self.counter.exists() else 0

    def raw_handback(self, **kwargs):
        rc, out = run_quiet(gate.handback, self.root, TASK, BRANCH, **kwargs)
        self.check_ok_lines(rc, out)
        return rc, out

    def last_outcome(self):
        common = Path(sh(self.root, "git", "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        return outcome.latest(common, TASK)

    def test_off_by_default_the_gate_is_unchanged(self):
        self.set_main(plan_lines=[self.quick_line()])
        rc, out = self.raw_handback()
        self.assertEqual(rc, 1, out)
        self.assertNotIn("fail fast", out)
        self.assertNotIn("fail_fast", out)
        self.assertEqual(self.runs(), 1)  # the test step ran before the plan step failed
        self.assertIn("gate outcome: fail, test (exit 9) at plan", out)

    def test_on_a_failing_quick_line_stops_the_gate_before_the_build_and_test_step(self):
        self.set_main(fail_fast=True, plan_lines=[self.quick_line()])
        rc, out = self.raw_handback()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.runs(), 0)
        self.assertNotIn("step build", out)
        self.assertIn("FAILED: fail_fast", out)
        self.assertIn("kept log: ", out)
        self.assertIn("gate outcome: fail, test (exit 9) at fail_fast", out)
        self.assertEqual(self.last_outcome()["step"], "fail_fast")
        self.assert_no_trial_left()

    def test_on_whole_suite_lines_run_in_the_test_and_plan_steps_only(self):
        self.flag.write_text("ok")
        suite = self.counting()
        self.set_main(fail_fast=True, plan_lines=[f"{PY} -c \"open({str(self.counter)!r}, 'a').write('x\\n')\"",
                                                  self.quick_line()])
        self.assertEqual(gate.load_checks(self.root)["test"], [suite])
        rc, out = self.raw_handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("fail fast: 1 PLAN line(s) early; 1 whole-suite line(s) left", out)
        self.assertLess(out.index("step fail_fast: ok"), out.index("step build: ok"))
        self.assertEqual(self.runs(), 2)  # the test step and the plan step; never early

    def test_a_failing_producer_check_stops_the_gate_early(self):
        self.flag.write_text("ok")
        put(self.wt, f"program/evidence/{TASK}/produce.py", CHECK_TABLE + PRODUCE)
        commit(self.wt, "producer check")
        self.set_main(fail_fast={"producer": ["--check-table"]}, plan_lines=[self.quick_line()])
        rc, out = self.raw_handback()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.runs(), 0)
        self.assertIn(f"FAILED: fail_fast python3 program/evidence/{TASK}/produce.py --check-table (exit 4)", out)
        self.assertIn("gate outcome: fail, test (exit 4) at fail_fast", out)
        with mock.patch.dict(os.environ, {"PK_TABLE_OK": str(self.flag)}):
            rc, out = self.raw_handback()
        self.assertEqual(rc, 0, out)

    def test_with_resume_a_passed_early_step_is_not_run_again_on_the_same_tree(self):
        self.flag.write_text("ok")
        late = self.root.parent / "suite-ok"
        suite = [PY, "-c", f"import os, sys; sys.exit(0 if os.path.exists({str(late)!r}) else 5)"]
        self.set_main(fail_fast=True, resume=True, test=suite, plan_lines=[self.quick_line()])
        rc, out = self.raw_handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("step fail_fast: ok", out)
        self.assertIn("at test", out)
        late.write_text("ok")
        rc, out = self.raw_handback()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"step fail_fast: passed earlier on this tree \(local, [\dT:Z-]+\); not run again")


@skip_unless_slow()
class TrainFailFastTests(LandBase):
    """Two standard-tier members; the second one's quick PLAN line fails."""

    def setUp(self):
        super().setUp()
        self.wrapper("counted-test", COUNTED)
        self.write_checks(tiers=FULL_PATHS, test=[["counted-test"]], gate_runs={"fail_fast": True})
        put(self.root, f"program/tasks/{TASK}/SPEC.md", STANDARD_SPEC)
        write_json(self.root / "program" / "status" / f"{TASK}.json", status_record(TASK, tier="standard"))
        failing = PLAN.replace("## Notes", f"$ {PY} -c \"raise SystemExit(6)\"\n\n## Notes")
        for name, text in (("SPEC.md", STANDARD_SPEC), ("PLAN.md", failing), ("review.md", REVIEW)):
            put(self.root, f"program/tasks/{T2}/{name}", text)
        write_json(self.root / "program" / "status" / f"{T2}.json", status_record(T2, tier="standard"))
        commit(self.root, "dispatch both")
        sh(self.wt, "git", "merge", "-q", "main")
        self.wt2 = self.root / ".worktrees" / T2.lower()
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{T2}", str(self.wt2))
        put(self.wt2, "second.py", "VALUE = 2\n")
        put(self.wt2, f"program/evidence/{T2}/produce.py", PRODUCE.replace(TASK, T2))
        commit(self.wt2, "T2 work")

    def test_a_member_failing_its_quick_checks_stops_the_train_before_the_shared_steps(self):
        rc, out = run_quiet(gate.train, self.root, [TASK, T2])
        self.assertEqual(rc, 1, out)
        counted = [ln for ln in self.fake_log.read_text().splitlines() if ln.startswith("counted-test")] \
            if self.fake_log.exists() else []
        self.assertEqual(counted, [], out)  # the shared test step never ran
        self.assertNotIn("step build", out)
        self.assertIn(f"stopped at {T2}'s quick checks (gate_runs.fail_fast)", out)
        self.assertIn(f"{T2}: gate outcome: fail, test (exit 6) at fail_fast", out)
        self.assertIn(f"{TASK}: gate outcome: fail, refused ({T2} failed its quick checks before the shared steps)",
                      out)
        self.assertIn(f"pk gate handback {TASK} --branch task/{TASK}", out)
        self.assertEqual([p for p in (self.wt / "program" / "evidence" / TASK).glob("results/*.json")], [])


if __name__ == "__main__":
    unittest.main()

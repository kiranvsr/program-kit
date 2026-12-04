"""Shorter gates (0.10.0): the test step part by part (`test_scope.parts`), the producer's own commands served by the
test step (`evidence.producer_reuse_test`) and the planted bugs judged beside the test step (`evidence.early_plants`).
Each check stays as strict: the same commands run, a failure in any branch fails the gate."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import os
import time
import unittest

import gate
from common import KitError
from unittest import mock

from test_gate import PY, TASK, HandbackBase, commit, put, sh

LIST_PARTS = [PY, "-c", "print('test_calc')\nprint('')\nprint('test_more')\nprint('test_calc')"]
MORE_TEST = ("import unittest\n\n\nclass M(unittest.TestCase):\n    def test_more(self):\n"
             "        self.assertTrue(True)\n")
# The producer of these tests: its suite command is the test step's part `unit test_calc`.
PRODUCE_PARTS = '''import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["PK_SCRIPTS"])
import evidence

ev = evidence.Evidence(Path.cwd(), "P0-M01-S01-T01")
ev.hash_inputs(["calc.py", "test_calc.py"])
row = ev.run_command("calc suite", ["unit", "test_calc"], parse=lambda out: {"ok": "OK" in out})
if not row["as_expected"]:
    sys.exit("the suite failed")
ev.planted_bugs([{"id": "add-minus", "path": "calc.py", "find": "return a + b", "replace": "return a - b",
                  "test_args": ["test_calc"]},
                 {"id": "sub-plus", "path": "calc.py", "find": "return a - b", "replace": "return a + b",
                  "test_args": ["test_calc"]}],
                build=[sys.executable, "-m", "compileall", "-q", "."], test=[sys.executable, "-m", "unittest", "-q"])
ev.write()
'''
CALC_TEST_BOTH = ("import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n"
                  "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n\n"
                  "    def test_sub(self):\n        self.assertEqual(calc.sub(5, 3), 2)\n")


class SpeedBase(HandbackBase):
    def setUp(self):
        super().setUp()
        self.wrapper("unit", f'echo unit "$@" >> "$PK_FAKE_LOG"\nexec "{PY}" -m unittest -q "$@"')
        put(self.root, "test_more.py", MORE_TEST)
        put(self.root, "test_calc.py", CALC_TEST_BOTH)
        commit(self.root, "a second test file")
        sh(self.wt, "git", "merge", "-q", "--no-edit", "main")
        put(self.wt, f"program/evidence/{TASK}/produce.py", PRODUCE_PARTS)
        commit(self.wt, "the producer runs a part of the suite")

    def opt_in(self, plan="## Exact Commands\n$ unit test_calc\n", **evidence):
        self.write_checks(test=[["unit"]], test_scope={"parts": {"list": LIST_PARTS, "run": ["unit", "{part}"],
                                                                 "workers": 2}},
                          evidence={"plan_reuse_test": True, **evidence})
        commit(self.root, "opt in")
        self.set_plan(plan)

    def units(self):
        return sorted(ln for ln in self.fake_log.read_text().splitlines() if ln.startswith("unit")) \
            if self.fake_log.exists() else []


class PartsParse(unittest.TestCase):
    def test_absent_is_none_and_every_bad_value_is_refused_by_name(self):
        self.assertIsNone(gate._parse_test_scope(None)["parts"])
        good = {"list": ["ls"], "run": ["t", "{part}"]}
        self.assertEqual(gate._parse_test_scope({"parts": good})["parts"], {**good, "workers": 1})
        for bad, words in (({"list": "ls", "run": ["t", "{part}"]}, "parts.list"),
                           ({"list": ["ls"], "run": ["t"]}, "{part}"), ({**good, "workers": 0}, "parts.workers"),
                           ({**good, "every": 1}, "unknown key every"), ([], "must be a mapping")):
            with self.assertRaises(KitError, msg=bad) as ctx:
                gate._parse_test_scope({"parts": bad})
            self.assertIn(words, str(ctx.exception))


class Parts(SpeedBase):
    def test_the_test_step_runs_each_part_and_the_plan_and_the_producer_take_its_result(self):
        self.opt_in(producer_reuse_test=True)
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertIn("test parts: 2 part(s), 2 at once (test_scope.parts): test_calc, test_more", lines)
        self.assertIn("step plan: unit test_calc reused from the test step (exit 0)", lines)
        self.assertEqual(self.units(), ["unit test_calc", "unit test_more"])  # each part once, nothing again
        _, data = self.latest()
        row = data["commands"][0]
        self.assertEqual((row["from_gate_step"], row["derived"], row["as_expected"]), ("test", {"ok": True}, True))

    def test_without_producer_reuse_the_producer_runs_its_command_itself(self):
        self.opt_in()
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.units(), ["unit test_calc", "unit test_calc", "unit test_more"])
        self.assertNotIn("from_gate_step", self.latest()[1]["commands"][0])

    def test_a_failing_part_fails_the_step_and_is_the_one_named(self):
        put(self.wt, "test_more.py", MORE_TEST.replace("assertTrue(True)", "assertTrue(False)"))
        commit(self.wt, "break the second part")
        self.opt_in()
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED: test unit test_more (exit 1)", out.splitlines())
        self.assertNotIn("step plan:", out)

    def test_a_list_command_that_fails_runs_test_as_one_command(self):
        self.write_checks(test=[["unit"]], test_scope={"parts": {"list": [PY, "-c", "raise SystemExit(4)"],
                                                                 "run": ["unit", "{part}"]}})
        commit(self.root, "opt in")
        self.set_plan("## Exact Commands\n$ unit test_calc\n")
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("gave none (exit 4); the step runs test as one command", out)
        self.assertIn("unit", self.units())  # the whole suite, as before


SLOW_WRAP = f'exec "{PY}" -c "import os, sys, time; time.sleep(float(os.environ.get(\'SLOW\', \'0\'))); ' \
            'os.execvp(sys.argv[1], sys.argv[1:])" "$@"'


class EarlyPlants(SpeedBase):
    def setUp(self):
        super().setUp()
        self.wrapper("slowwrap", SLOW_WRAP)

    def test_plants_judged_beside_the_test_step_are_taken_by_the_evidence_step(self):
        self.opt_in(producer_reuse_test=True, early_plants=True)
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        started = next(i for i, ln in enumerate(lines) if ln.startswith("step plants-early: started beside"))
        self.assertLess(started, lines.index("step test: ok"))
        self.assertTrue(any(ln.startswith("step plants-early: 3 row(s) judged beside the test step") for ln in lines),
                        out)
        _, data = self.latest()
        self.assertEqual([(r["id"], r["killed"], r.get("judged_early")) for r in data["planted_bugs"]],
                         [("add-minus", True, True), ("sub-plus", True, True),
                          ("self-test-noncompiling", False, True)])
        self.assertTrue(data["planted_bugs"][0]["test_argv"][0].endswith("python3") or data["planted_bugs"][0]
                        ["test_argv"][0] == PY)
        self.assertEqual(self.units(), ["unit test_calc", "unit test_more"])  # the early run ran no command
        self.assertEqual([p.name for p in self.tmpdir.iterdir()], [])  # its worktree and files are gone
        self.assertNotIn("early-tree", "".join(gate.git(self.root, "worktree", "list")))

    def test_a_failing_test_step_stops_the_plants_and_fails_the_gate(self):
        put(self.wt, "test_more.py", MORE_TEST.replace("assertTrue(True)", "assertTrue(False)"))
        commit(self.wt, "break the second part")
        self.opt_in(early_plants=True)
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"PK_PLANTS_WRAP": "slowwrap", "SLOW": "60"}):
            rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertLess(time.monotonic() - started, 50)
        self.assertRegex(out, r"step plants-early: stopped after \d+ s \(a step beside it failed\)")
        self.assertEqual([p.name for p in self.tmpdir.iterdir()], [])

    def test_plants_that_had_not_started_judging_are_stopped_and_the_evidence_step_judges_every_row(self):
        self.opt_in(early_plants=True)
        with mock.patch.dict(os.environ, {"PK_PLANTS_WRAP": "slowwrap", "SLOW": "60"}), \
                mock.patch.object(gate, "EARLY_START_GRACE", 1):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step plants-early: started beside the test step, under slowwrap", out)
        self.assertIn("it had not started judging when the evidence step began", out)
        self.assertNotIn("judged_early", str(self.latest()[1]["planted_bugs"]))

    def test_a_row_not_killed_beside_the_test_step_is_judged_again_and_fails_the_gate(self):
        put(self.root, "test_calc.py", CALC_TEST_BOTH.replace("calc.sub(5, 3), 2", "2, 2"))
        commit(self.root, "a test that does not guard sub")
        self.opt_in(early_plants=True)
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("1 killed; the evidence step takes the killed rows and judges the rest", out)
        self.assertIn("FAILED: evidence", out)
        self.assertIn("planted_bugs_all_killed: is not true (a planted bug survived)", out)


if __name__ == "__main__":
    unittest.main()

"""Outcome classes of a gate run (0.8.0, KF-79): classify, the checks.yaml section, the stored records, and the
`gate outcome:` line and exit code 75 of the hand-back gate and the merge check."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gate
import keptlogs
import outcome
from common import KitError
from test_gate import BRANCH, TASK, HandbackBase, commit, put, run_quiet

H, M = "a" * 40, "b" * 40


class Classify(unittest.TestCase):
    def test_missing_tool_is_infra(self):
        self.assertEqual(outcome.classify("test", ["vitest"], 127, "", []), ("infra", "missing tool: vitest"))

    def test_sigkill_is_infra(self):
        self.assertEqual(outcome.classify("test", ["go"], 137, "", [])[0], "infra")

    def test_sigsegv_is_test(self):
        self.assertEqual(outcome.classify("test", ["go"], 139, "", [])[0], "test")

    def test_disk_full_marker_is_infra(self):
        self.assertEqual(outcome.classify("build", ["go"], 1, "write: no space left on device\n", []),
                         ("infra", "No space left on device"))

    def test_step_limit_is_timeout(self):
        self.assertEqual(outcome.classify("test", ["go"], 124, "", []), ("timeout", "step limit reached"))

    def test_project_pattern_is_timeout(self):
        p = [re.compile(r"panic: test timed out after")]
        self.assertEqual(outcome.classify("test", ["go"], 1, "panic: test timed out after 10m0s\n", p)[0], "timeout")

    def test_plain_failure_is_test(self):
        self.assertEqual(outcome.classify("test", ["go"], 1, "--- FAIL: TestX\n", []), ("test", "exit 1"))


class Parse(unittest.TestCase):
    def test_absent_gives_defaults(self):
        self.assertEqual(outcome.parse(None), {"timeout_patterns": [], "resume_passed_steps": False,
                                                 "fail_fast": None})

    def test_bad_regex_is_refused(self):
        with self.assertRaisesRegex(KitError, "gate_runs.timeout_patterns"):
            outcome.parse({"timeout_patterns": ["("]})

    def test_unknown_key_is_refused(self):
        with self.assertRaisesRegex(KitError, "unknown key"):
            outcome.parse({"retry": True})

    def test_a_non_list_is_refused(self):
        with self.assertRaisesRegex(KitError, "gate_runs.timeout_patterns"):
            outcome.parse({"timeout_patterns": "x"})

    def test_patterns_compile(self):
        got = outcome.parse({"timeout_patterns": ["timed out"], "resume_passed_steps": True})
        self.assertEqual(([p.pattern for p in got["timeout_patterns"]], got["resume_passed_steps"]),
                         (["timed out"], True))


def rec(cls="timeout", head=H, main=M, step="test", result="fail", at=None):
    made = outcome.record(task_id=TASK, kind="handback", result=result, cls=cls, step=step, reason="r", head=head,
                          main=main, where="local")
    if at:
        made["at"] = at
    return made


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.common = Path(tmp.name)

    def test_write_then_latest_round_trips(self):
        made = rec()
        path = outcome.write(self.common, TASK, made)
        self.assertRegex(path.name, r"\A[0-9]{8}T[0-9]{6}Z-outcome\.json\Z")
        self.assertEqual(outcome.latest(self.common, TASK), made)

    def test_a_name_taken_gets_a_number(self):
        first, second = (outcome.write(self.common, TASK, rec()) for _ in range(2))
        self.assertEqual(second.name, first.name.replace(".json", "-2.json"))

    def test_latest_is_the_newest_by_at(self):
        outcome.write(self.common, TASK, rec(at="2026-01-02T00:00:00Z", cls="infra"))
        outcome.write(self.common, TASK, rec(at="2026-01-01T00:00:00Z", cls="test"))
        self.assertEqual(outcome.latest(self.common, TASK)["class"], "infra")

    def test_nothing_gives_none(self):
        self.assertIsNone(outcome.latest(self.common, TASK))

    def test_two_writes_in_one_second_keep_both_and_leave_no_temp_file(self):
        with mock.patch.dict("os.environ", {keptlogs.STAMP_ENV: "20261130T101010Z"}):
            first = outcome.write(self.common, TASK, rec(cls="infra"))
            second = outcome.write(self.common, TASK, rec(cls="test"))
        self.assertNotEqual(first, second)
        self.assertEqual(json.loads(first.read_text())["class"], "infra")
        self.assertEqual(json.loads(second.read_text())["class"], "test")
        self.assertEqual(sorted(p.name for p in first.parent.iterdir()),
                         ["20261130T101010Z-outcome-2.json", "20261130T101010Z-outcome.json"])

    def test_a_failed_write_leaves_neither_a_temp_file_nor_a_half_file(self):
        with mock.patch("outcome.os.replace", side_effect=OSError("boom")), self.assertRaises(OSError):
            outcome.write(self.common, TASK, rec())
        self.assertEqual(list(keptlogs.folder(self.common, TASK).iterdir()), [])

    def test_corrupt_outcome_file_is_skipped(self):
        good = rec()
        outcome.write(self.common, TASK, good)
        (keptlogs.folder(self.common, TASK) / "99990101T000000Z-outcome.json").write_text("{")
        self.assertEqual(outcome.latest(self.common, TASK), good)

    def test_repeated_timeout_becomes_test(self):
        outcome.write(self.common, TASK, rec())
        rec2 = outcome.demote_repeat(self.common, TASK, rec())
        self.assertEqual(rec2["class"], "test")
        self.assertIn("repeated timeout at this head", rec2["reason"])

    def test_other_head_is_not_demoted(self):
        outcome.write(self.common, TASK, rec())
        self.assertEqual(outcome.demote_repeat(self.common, TASK, rec(head="c" * 40))["class"], "timeout")

    def test_other_step_or_a_test_class_is_not_demoted(self):
        outcome.write(self.common, TASK, rec())
        self.assertEqual(outcome.demote_repeat(self.common, TASK, rec(step="build"))["class"], "timeout")
        self.assertEqual(outcome.demote_repeat(self.common, TASK, rec(cls="test"))["class"], "test")

    def test_line_and_exit_code(self):
        self.assertEqual(outcome.line(rec(cls="timeout")), "gate outcome: fail, timeout (r) at test")
        self.assertEqual(outcome.line(rec(cls="none", result="pass")), "gate outcome: pass")
        self.assertEqual([outcome.exit_code(rec(cls=c)) for c in ("infra", "timeout", "test", "refused")],
                         [75, 75, 1, 1])
        self.assertEqual(outcome.exit_code(rec(cls="none", result="pass")), 0)


class HandbackOutcome(HandbackBase):
    def common(self):
        return Path(gate.git(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir"))

    def handback(self, **kwargs):  # the whole output, outcome line included
        rc, out = run_quiet(gate.handback, self.root, TASK, BRANCH, **kwargs)
        self.check_ok_lines(rc, out)
        return rc, out

    def merge_check(self, **kwargs):
        rc, out = run_quiet(gate.merge_check, self.root, BRANCH, **kwargs)
        self.check_ok_lines(rc, out)
        return rc, out

    def latest(self, kind="results", where=None):
        if kind == "outcome":
            return outcome.latest(self.common(), TASK)
        return super().latest(kind, where)

    def test_passing_gate_prints_pass_line_and_writes_pass(self):
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertEqual(lines[-2], "gate outcome: pass")
        self.assertTrue(lines[-1].startswith("OK: "))
        got = self.latest("outcome")
        self.assertEqual((got["result"], got["class"], got["kind"], got["head"]), ("pass", "none", "handback", self.sha))

    def test_missing_tool_exits_75_with_infra_line(self):
        self.write_checks(test=[["no-such-tool-xyz"]])
        commit(self.root, "checks")
        rc, out = self.handback()
        self.assertEqual(rc, 75, out)
        self.assertEqual(out.splitlines()[-1], "gate outcome: fail, infra (missing tool: no-such-tool-xyz) at test")
        self.assertEqual(self.latest("outcome")["class"], "infra")

    def test_failing_test_exits_1_with_test_line(self):
        put(self.wt, "test_calc.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_x(self):\n"
                                     "        self.fail('no')\n")
        commit(self.wt, "break the test")
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertEqual(out.splitlines()[-1], "gate outcome: fail, test (exit 1) at test")

    def test_guarded_change_is_refused_class(self):
        put(self.wt, "pyproject.toml", "[project]\nname = 'x'\n")
        commit(self.wt, "touch guarded")
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        got = self.latest("outcome")
        self.assertEqual((got["class"], got["step"]), ("refused", "guarded_files"))
        self.assertEqual(out.splitlines()[-1], "gate outcome: fail, refused (the gate refused the run) at guarded_files")

    def test_a_repeated_infra_failure_at_the_same_head_is_a_test_failure(self):
        self.write_checks(test=[["no-such-tool-xyz"]])
        commit(self.root, "checks")
        self.assertEqual(self.handback()[0], 75)
        rc, out = self.handback()
        self.assertEqual(rc, 1, out)
        self.assertIn("repeated infra at this head", out.splitlines()[-1])

    def test_merge_check_writes_outcome_kind_merge(self):
        rc, out = self.merge_check()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertEqual(lines[-2], "gate outcome: pass")
        self.assertTrue(lines[-1].startswith("OK: "))
        self.assertEqual(self.latest("outcome")["kind"], "merge")

    def test_merge_check_exits_75_on_a_missing_tool(self):
        self.write_checks(test=[["no-such-tool-xyz"]])
        commit(self.root, "checks")
        rc, out = self.merge_check()
        self.assertEqual(rc, 75, out)
        self.assertEqual(self.latest("outcome")["kind"], "merge")

    def test_a_trial_merge_conflict_raises_and_is_recorded_as_refused(self):
        put(self.wt, "notes.txt", "branch\n")
        commit(self.wt, "branch edit")
        put(self.root, "notes.txt", "main\n")
        commit(self.root, "main edit")
        with self.assertRaisesRegex(KitError, "conflict"):
            self.handback()
        got = self.latest("outcome")
        self.assertEqual((got["result"], got["class"], got["step"]), ("fail", "refused", "trial_merge"))
        self.assertIn("conflict", got["reason"])

    def test_a_trial_merge_conflict_prints_the_refused_line_before_raising(self):
        put(self.wt, "notes.txt", "branch\n")
        commit(self.wt, "branch edit")
        put(self.root, "notes.txt", "main\n")
        commit(self.root, "main edit")
        out = []
        with mock.patch.object(gate, "_out", side_effect=out.append), self.assertRaises(KitError):
            gate.handback(self.root, TASK, BRANCH)
        self.assertRegex(out[-1], r"\Agate outcome: fail, refused \(.*conflict.*\) at trial_merge\Z")

    def test_an_unwritable_outcome_is_said_before_the_outcome_line(self):
        with mock.patch.object(outcome, "write", side_effect=OSError("read-only folder")):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        lines = out.splitlines()
        self.assertEqual(lines[-3:-1], ["gate outcome file: none (read-only folder)", "gate outcome: pass"])

    def test_the_outcome_file_is_json_beside_the_kept_logs(self):
        self.handback()
        files = list((self.common() / keptlogs.DIR / TASK).glob("*-outcome.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["task"], TASK)


class GateOutcomeCommand(HandbackBase):
    def common(self):
        return Path(gate.git(self.root, "rev-parse", "--path-format=absolute", "--git-common-dir"))

    def run_outcome(self, *extra):
        import io
        import contextlib
        import pk
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("gate.find_root", return_value=self.root):
            code = pk.main(["gate", "outcome", TASK, *extra])
        return code, out.getvalue()

    def test_gate_outcome_command_prints_latest(self):
        outcome.write(self.common(), TASK, outcome.record(task_id=TASK, kind="remote", result="fail", cls="infra",
                                                          step="test", reason="killed by SIGKILL", head=H, main=M,
                                                          where="PK_A:big"))
        code, out = self.run_outcome()
        self.assertEqual(code, 0)
        self.assertRegex(out, r"^gate outcome: fail, infra \(killed by SIGKILL\) at test \(PK_A:big, "
                              r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z\)\n$")
        code, out = self.run_outcome("--json")
        self.assertEqual((code, json.loads(out)["where"]), (0, "PK_A:big"))

    def test_gate_outcome_without_any_prints_none(self):
        self.assertEqual(self.run_outcome(), (0, f"no gate outcome for {TASK}\n"))
        self.assertEqual(self.run_outcome("--json"), (0, "null\n"))


if __name__ == "__main__":
    unittest.main()

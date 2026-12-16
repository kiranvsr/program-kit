"""A gate train's test-step results serve a member (0.13.0, `test_scope.parts.changed`).

The train tests main with every member merged; a member's own steps run at the member's head. A part's result serves
the member only when `test_scope.parts.changed`, run in the train's tree with `{base}` the member's head, does not name
that part, no differing path is under `full_when`, and the test step ran the full suite by parts. Anything the kit
cannot judge serves nothing, and without the setting nothing serves a member, as before. A served row names the train.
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
from common import KitError, read_json, write_json
from test_evidence import Base as EvidenceBase
from test_gate import PY, REVIEW, TASK, commit, put, run_quiet, sh
from test_land import STANDARD_SPEC, T2, LandBase
from test_tiers import FULL_PATHS, status_record

TRAIN = "T-0123456789ab"
RUN = ["pnpm", "--filter", "{part}", "test"]


def scope(**parts):
    return gate._parse_test_scope({"full_when": ["pnpm-lock.yaml"], "package_paths": ["packages/"],
                                   "parts": {"list": ["ls"], "run": RUN, "changed": ["affected", "{base}"],
                                             **parts}})


def entry(part, code=0, **over):
    return {"argv": [x.replace("{part}", part) for x in RUN], "exit": code, "output": f"{part} ok\n", **over}


class ParseTests(unittest.TestCase):
    def test_changed_is_absent_by_default_and_checked_when_given(self):
        self.assertNotIn("changed", gate._parse_test_scope({"parts": {"list": ["ls"], "run": RUN}})["parts"])
        self.assertEqual(scope()["parts"]["changed"], ["affected", "{base}"])
        for bad, words in ((["affected"], "{base}"), ("affected {base}", "one argv list"), ([], "one argv list")):
            with self.assertRaises(KitError, msg=bad) as ctx:
                gate._parse_test_scope({"parts": {"list": ["ls"], "run": RUN, "changed": bad}})
            self.assertIn(words, str(ctx.exception))

    def test_part_of_inverts_the_run_template_and_nothing_else(self):
        self.assertEqual(gate.part_of(RUN, ["pnpm", "--filter", "@a/core", "test"]), "@a/core")
        self.assertEqual(gate.part_of(["t", "--p={part}:{part}"], ["t", "--p=x:x"]), "x")
        for argv in (["pnpm", "--filter", "a", "lint"], ["pnpm", "test"], ["t", "--p=x:y"]):
            run = ["t", "--p={part}:{part}"] if argv[0] == "t" else RUN
            self.assertIsNone(gate.part_of(run, argv), argv)


class JudgementTests(unittest.TestCase):
    """`train_reuse_judgement`: which test-step entries serve a member."""

    def judge(self, differing, changed, sink=None, checks=None, why=""):
        checks = checks or {"test_scope": scope()}
        sink = [entry("a"), entry("b")] if sink is None else sink
        return gate.train_reuse_judgement(checks, sink, differing, changed, why)

    def test_a_part_the_differences_cannot_change_serves_the_member(self):
        taken, said = self.judge(["packages/b/src/x.ts", "docs/notes.md"], {"b"})
        self.assertEqual(taken, [entry("a")])
        self.assertIn("parts that may change: b", said)

    def test_a_part_another_member_or_main_changed_never_serves(self):
        taken, _ = self.judge(["packages/a/src/x.ts", "packages/b/y.ts"], {"a", "b"})
        self.assertEqual(taken, [])

    def test_the_same_tree_serves_every_full_entry(self):
        self.assertEqual(self.judge([], None)[0], [entry("a"), entry("b")])

    def test_what_the_kit_cannot_judge_serves_nothing(self):
        cases = {
            "full_when": (["pnpm-lock.yaml", "packages/b/x"], {"b"}, None),
            "kit path": (["program/checks.yaml"], set(), None),
            "command failed": (["packages/b/x"], None, None),
            "no parts": (["packages/b/x"], {"b"}, [{"argv": ["pnpm", "-r", "test"], "exit": 0, "output": ""}]),
            "package path, no part named": (["packages/b/x"], set(), None),
            "affected run": (["packages/b/x"], {"b"}, [entry("a", partial=True)]),
        }
        for name, (differing, changed, sink) in cases.items():
            self.assertEqual(self.judge(differing, changed, sink, why="it failed")[0], [], name)
        self.assertEqual(self.judge(["packages/b/x"], None, why="exit 3")[1], "exit 3")


class MemberReuseTests(unittest.TestCase):
    """`train_member_reuse` in a real repository: the train's tip is main + member + another member."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        for argv in (["init", "-q", "-b", "main"], ["config", "user.name", "T"], ["config", "user.email", "t@e.x"]):
            sh(root, "git", *argv)
        put(root, "packages/a/a.txt", "a\n")
        put(root, "packages/b/b.txt", "b\n")
        commit(root, "init")
        sh(root, "git", "checkout", "-q", "-b", "one")
        put(root, "packages/a/a.txt", "a2\n")
        self.head = commit(root, "member one")
        sh(root, "git", "checkout", "-q", "-b", "two", "main")
        put(root, "packages/b/b.txt", "b2\n")
        commit(root, "member two")
        sh(root, "git", "checkout", "-q", "--detach", "main")
        sh(root, "git", "merge", "-q", "--no-ff", "--no-edit", "one")
        sh(root, "git", "merge", "-q", "--no-ff", "--no-edit", "two")
        self.tip = sh(root, "git", "rev-parse", "HEAD").strip()
        self.log = root.parent / f"{root.name}-changed.log"
        self.addCleanup(lambda: self.log.unlink(missing_ok=True))

    def changed(self, code=0):
        """A `changed` command naming the package of each path that differs since {base}; it logs its base."""
        script = ("import subprocess, sys\nopen(sys.argv[2], 'a').write(sys.argv[1] + '\\n')\n"
                  "out = subprocess.run(['git', 'diff', '--name-only', sys.argv[1], 'HEAD'], capture_output=True, "
                  "text=True, check=True).stdout.split()\n"
                  "print('\\n'.join(sorted({p.split('/')[1] for p in out if p.startswith('packages/')})))\n"
                  f"sys.exit({code})\n")
        return {"test_scope": scope(changed=[PY, "-c", script, "{base}", str(self.log)]), "test_run": {"mode": "full"}}

    def test_not_configured_is_exactly_as_before(self):
        checks = {"test_scope": gate._parse_test_scope({"parts": {"list": ["ls"], "run": RUN}})}
        self.assertEqual(gate.train_member_reuse(checks, self.root, self.tip, self.head, [entry("a")]), (None, ""))

    def test_the_other_members_part_is_named_and_the_own_part_serves(self):
        taken, said = gate.train_member_reuse(self.changed(), self.root, self.tip, self.head,
                                              [entry("a"), entry("b")])
        self.assertEqual(taken, [entry("a")])
        self.assertTrue(said.startswith("train reuse: 1 test-step result(s) serve this member"), said)
        self.assertEqual(self.log.read_text().split(), [self.head])  # run with {base} the member's head

    def test_a_failing_command_or_a_head_outside_the_tree_serves_nothing(self):
        taken, said = gate.train_member_reuse(self.changed(code=3), self.root, self.tip, self.head,
                                              [entry("a"), entry("b")])
        self.assertEqual(taken, [])
        self.assertIn("gave exit 3", said)
        sh(self.root, "git", "checkout", "-q", "-b", "elsewhere", "main")
        stray = commit_file(self.root, "stray.txt")
        taken, said = gate.train_member_reuse(self.changed(), self.root, self.tip, stray, [entry("a")])
        self.assertEqual(taken, [])
        self.assertIn("is not in the train's tree", said)


def commit_file(root, name):
    put(root, name, "x\n")
    return commit(root, name)


class ProducerTests(EvidenceBase):
    """The producer takes a member block's entry for its own root and head; the row names the train and validates."""

    def step(self, **member):
        path = self.root.parent / f"{self.root.name}-test-step.json"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        argv = [PY, "-m", "unittest", "-q", "test_calc"]
        block = {"root": str(self.root), "head": sh(self.root, "git", "rev-parse", "HEAD").strip(), "train": TRAIN,
                 "commands": [{"argv": argv, "exit": 0, "output": "Ran 1 test\nOK\n"}], **member}
        write_json(path, {"root": "/elsewhere/train-tree", "head": "f" * 40, "commands": [], "producer_reuse": True,
                          "scope": {"mode": "full"}, "member": block})
        return path, argv

    def test_the_row_names_the_train_and_the_record_validates(self):
        path, argv = self.step()
        with mock.patch.dict(os.environ, {evidence.GATE_TEST_ENV: str(path)}):
            ev = evidence.Evidence(self.root, "T-1")
            ev.hash_inputs(["calc.py", "test_calc.py"])
            with mock.patch.object(evidence, "run_argv") as runner:
                row = ev.run_command("tests", argv)
            runner.assert_not_called()
            self.assertEqual((row["from_gate_step"], row["gate_step_train"], row["exit"]), ("test", TRAIN, 0))
            self.assertEqual(evidence.gate_test_output(self.root, ev.head, argv), (0, "Ran 1 test\nOK\n"))
        ev.planted_bugs([{"id": "flip", "path": "calc.py", "find": "a + b", "replace": "a - b",
                          "test_args": ["test_calc"]}], [PY, "-m", "compileall", "-q", "."], [PY, "-m", "unittest"])
        data = read_json(ev.write()["file"])
        self.assertEqual(evidence.validate_results(data), [])
        for bad in ({"gate_step_train": "train-1"}, {"gate_step_train": 7}):
            broken = json.loads(json.dumps(data))
            broken["commands"][0].update(bad)
            self.assertTrue(any("gate_step_train" in p for p in evidence.validate_results(broken)), bad)
        broken = json.loads(json.dumps(data))
        broken["commands"][0].pop("from_gate_step")
        self.assertTrue(any("gate_step_train" in p for p in evidence.validate_results(broken)))

    def test_another_root_or_head_or_a_bad_train_runs_the_command(self):
        for over in ({"root": str(self.root / "elsewhere")}, {"head": "0" * 40}, {"train": "train-1"}):
            path, argv = self.step(**over)
            with mock.patch.dict(os.environ, {evidence.GATE_TEST_ENV: str(path)}), \
                    mock.patch.object(evidence, "run_argv", return_value=(0, "ran\n")) as runner:
                row = evidence.Evidence(self.root, "T-1").run_command("tests", argv)
            runner.assert_called_once()
            self.assertNotIn("from_gate_step", row, over)


# --- end to end: two members, `unit <part>` parts, a `changed` command that maps files to parts ---------------

MORE_TEST = "import unittest\n\n\nclass M(unittest.TestCase):\n    def test_more(self):\n        self.assertTrue(True)\n"
LIST = [PY, "-c", "print('test_calc')\nprint('test_more')"]
CHANGED = [PY, "-c", "import subprocess, sys\n"
           "out = subprocess.run(['git', 'diff', '--name-only', sys.argv[1], 'HEAD'], capture_output=True, text=True, "
           "check=True).stdout.split()\n"
           "owner = {'calc.py': 'test_calc', 'test_calc.py': 'test_calc', 'second.py': 'test_more', "
           "'test_more.py': 'test_more'}\n"
           "print('\\n'.join(sorted({owner[p] for p in out if p in owner})))", "{base}"]
UNIT_PLAN = "# Plan\n\n## Exact Commands\n\n$ unit test_calc\n"
PRODUCE_UNIT = '''import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["PK_SCRIPTS"])
import evidence

ev = evidence.Evidence(Path.cwd(), "%s")
ev.hash_inputs(["calc.py", "test_calc.py"])
if not ev.run_command("calc suite", ["unit", "test_calc"])["as_expected"]:
    sys.exit("the suite failed")
ev.planted_bugs([{"id": "add-minus", "path": "calc.py", "find": "return a + b", "replace": "return a - b",
                  "test_args": ["test_calc"]}],
                build=[sys.executable, "-m", "compileall", "-q", "."], test=[sys.executable, "-m", "unittest", "-q"])
ev.write()
'''


@skip_unless_slow()
class TrainReuseTests(LandBase):
    """TASK changes calc.py (part test_calc); T2 adds second.py (part test_more). Both run `unit test_calc`."""

    def setUp(self):
        super().setUp()
        self.wrapper("unit", f'echo unit "$@" >> "$PK_FAKE_LOG"\nexec "{PY}" -m unittest -q "$@"')

    def dispatch(self, changed=True):
        parts = {"list": LIST, "run": ["unit", "{part}"], **({"changed": CHANGED} if changed else {})}
        self.write_checks(tiers=FULL_PATHS, test=[["unit"]], test_scope={"parts": parts},
                          evidence={"plan_reuse_test": True, "producer_reuse_test": True})
        put(self.root, "test_more.py", MORE_TEST)
        put(self.root, f"program/tasks/{TASK}/SPEC.md", STANDARD_SPEC)
        put(self.root, f"program/tasks/{TASK}/PLAN.md", UNIT_PLAN)
        write_json(self.root / "program" / "status" / f"{TASK}.json", status_record(TASK, tier="standard"))
        for name, text in (("SPEC.md", STANDARD_SPEC), ("PLAN.md", UNIT_PLAN), ("review.md", REVIEW)):
            put(self.root, f"program/tasks/{T2}/{name}", text)
        write_json(self.root / "program" / "status" / f"{T2}.json", status_record(T2, tier="standard"))
        commit(self.root, "dispatch both")
        sh(self.wt, "git", "merge", "-q", "--no-edit", "main")
        put(self.wt, f"program/evidence/{TASK}/produce.py", PRODUCE_UNIT % TASK)
        self.sha = commit(self.wt, "TASK producer")
        self.wt2 = self.root / ".worktrees" / T2.lower()
        sh(self.root, "git", "worktree", "add", "-q", "-b", f"task/{T2}", str(self.wt2))
        put(self.wt2, "second.py", "VALUE = 2\n")
        put(self.wt2, f"program/evidence/{T2}/produce.py", PRODUCE_UNIT % T2)
        self.sha2 = commit(self.wt2, "T2 work")

    def train(self):
        return run_quiet(gate.train, self.root, [TASK, T2])

    def units(self):
        return sorted(ln for ln in self.fake_log.read_text().splitlines() if ln.startswith("unit")) \
            if self.fake_log.exists() else []

    def rows(self, wt, task_id):
        return store.load_latest(wt, task_id, "results")[1]

    def test_a_member_takes_the_parts_no_other_change_touches_and_accept_bind_and_merge_take_its_record(self):
        self.dispatch()
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        first, second = self.rows(self.wt, TASK), self.rows(self.wt2, T2)
        ident = first["gate_run"]["train"]["id"]
        self.assertIn(f"step plan: unit test_calc reused from train {ident}'s test step (exit 0)", out)
        self.assertIn("train reuse: 1 test-step result(s) serve this member", out)  # TASK: test_calc
        # the test step once per part; T2 (whose tree lacks TASK's calc.py) runs test_calc in its plan and producer
        self.assertEqual(self.units(), ["unit test_calc"] * 3 + ["unit test_more"])
        row = first["commands"][0]
        self.assertEqual((row["from_gate_step"], row["gate_step_train"], row["as_expected"]), ("test", ident, True))
        self.assertNotIn("from_gate_step", second["commands"][0])
        for record in (first, second):
            self.assertEqual(evidence.validate_results(record), [])
        for wt, task_id in ((self.wt, TASK), (self.wt2, T2)):
            status.transition(wt, task_id, "review", "implementer")
            commit(wt, "evidence")
        entry, _ = store.load_latest(self.wt, TASK, "results")
        bound = evidence.bind(self.root, TASK, {
            "task_id": TASK, "decision": "accepted_development", "evidence_sha256": "0" * 64,
            "source_commit": self.sha, "accepted_at": "2026-10-13T00:00:00Z", "role": "qa", "commands": [],
            "planted_bugs": [], "findings": [], "blocked_by": []})
        self.assertEqual(bound["evidence_sha256"], entry["digest"])
        self.qa_accepts(self.wt, TASK)
        self.qa_accepts(self.wt2, T2)
        land.merge(self.root, TASK)
        lines = land.merge(self.root, T2)
        self.assertTrue(any(line.startswith(f"merged: task/{T2}") for line in lines), lines)

    def test_main_changing_an_input_of_the_part_serves_no_member(self):
        self.dispatch()
        put(self.root, "test_calc.py", (self.root / "test_calc.py").read_text() + "\n# main moved\n")
        commit(self.root, "main changes the part's test")
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.units(), ["unit test_calc"] * 5 + ["unit test_more"])
        self.assertNotIn("reused from train", out)
        for wt, task_id in ((self.wt, TASK), (self.wt2, T2)):
            self.assertNotIn("from_gate_step", self.rows(wt, task_id)["commands"][0])

    def test_without_the_setting_no_member_takes_the_train_result(self):
        self.dispatch(changed=False)
        rc, out = self.train()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("train reuse", out)
        self.assertEqual(self.units(), ["unit test_calc"] * 5 + ["unit test_more"])


if __name__ == "__main__":
    unittest.main()

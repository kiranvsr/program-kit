"""Early review (0.15.0, `early_review`): QA reads a branch at its hand-back, while the gate runs.

Whatever the order of review and gate, an accepting record needs a passing gate record, committed on the branch, at the
code QA read. Each test tries one way round that; the last class shows that without the setting nothing changed.
"""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import json
import unittest

import evidence
import gate
import latework
import status
import store
import worktree
from common import KitError, read_json, write_json, write_yaml
from test_bind import BRANCH, TASK, BindBase, results
from test_gate import checks_data


def checks_on_main(case, **over):
    """Commit a checks.yaml on main and merge it into the branch, whose tip is then the work QA reads."""
    case.git("checkout", "-q", "main")
    write_yaml(case.root / "program" / "checks.yaml", checks_data(**over))
    case.commit("checks")
    case.git("checkout", "-q", BRANCH)
    case.git("merge", "-q", "--no-edit", "main")
    case.reviewed = case.git("rev-parse", "HEAD")


class EarlyBase(BindBase):
    SETTINGS = {"early_review": True}

    def setUp(self):
        super().setUp()
        checks_on_main(self, **self.SETTINGS)

    def acceptance(self, **over):
        return {**read_json(self.file), "source_commit": self.reviewed, "blocked_by": [], **over}

    def write_acceptance(self, **over):
        self.file.write_text(json.dumps(self.acceptance(**over)))

    def set_status(self, state):
        write_json(self.root / "program" / "status" / f"{TASK}.json", {
            "task_id": TASK, "status": state, "role": "controller", "updated_at": "", "note": "", "evidence": [],
            "blocked_by": [], "history": [{"status": state, "role": "controller", "at": "", "tier": "standard"}],
            "tier": "standard", "fast": False, "ruling": ""})
        return self.commit(f"status {state}")

    def start(self, state):
        """The status the branch has when QA reads it."""
        self.reviewed = self.set_status(state)

    def accept(self, **over):
        entry = store.read_pointer(self.root, TASK).get("results") or {"digest": "0" * 64}
        return evidence.accept(self.root, TASK, self.acceptance(evidence_sha256=entry["digest"], **over))

    def accepted(self):
        return "acceptance" in store.read_pointer(self.root, TASK)


class NoAcceptanceBeforeTheGateTests(EarlyBase):
    def refuse_accept(self, words, **over):
        with self.assertRaisesRegex(KitError, words):
            self.accept(**over)
        self.assertFalse(self.accepted())

    def test_the_setting_is_a_boolean_read_from_main(self):
        self.assertTrue(latework.early_review(self.root))
        write_yaml(self.root / "program" / "checks.yaml", checks_data())
        self.commit("the branch turns it off for itself")
        self.assertTrue(latework.early_review(self.root))
        with self.assertRaisesRegex(KitError, "early_review must be true or false"):
            gate._parse_checks(checks_data(early_review="yes"), ())

    def test_no_record_no_acceptance(self):
        self.start("review")
        self.refuse_accept("has no results record")
        self.write_acceptance()
        code, _, stderr = self.bind()
        self.assertEqual(code, 1)
        self.assertIn("has no results record", stderr)

    def test_a_record_a_running_gate_left_uncommitted_is_refused(self):
        """The hole: the gate's evidence step writes the record before its later steps ran, and accept reads the
        worktree."""
        self.start("review")
        store.record(self.root, TASK, "results", results(self.reviewed, self.git("rev-parse", "main")))
        self.refuse_accept("is not committed on the branch.*until the gate has passed")
        self.commit("gate record")
        self.accept()
        self.assertTrue(self.accepted())

    def test_a_committed_record_is_not_enough_before_the_task_is_in_review(self):
        self.start("in_progress")
        self.record()
        self.refuse_accept(f"{TASK} is in_progress, not in review")

    def test_a_failing_record_is_refused(self):
        self.start("review")
        self.record(passing=False)
        self.refuse_accept("is not a passing record: all_commands_as_expected")

    def test_a_rejecting_record_needs_no_gate(self):
        self.start("in_progress")
        self.record(passing=False)
        self.accept(decision="rejected")
        self.assertTrue(self.accepted())

    def test_a_fix_after_the_read_is_refused_by_bind_and_by_accept(self):
        self.start("review")
        self.write("src/a.py", "a3\n")
        fix = self.commit("a fix, after the gate failed")
        head, _ = self.record()
        self.assertNotEqual(head, self.reviewed)
        self.write_acceptance()
        code, _, stderr = self.bind()
        self.assertEqual(code, 1)
        self.assertIn(fix[:12], stderr)
        self.git("checkout", "-q", BRANCH)
        self.refuse_accept("source_commit .* is not")

    def test_bind_cannot_replace_the_commit_qa_read(self):
        """The hole: `--reviewed` used to override the acceptance's own source_commit, so naming the fixed commit
        there bound a review of the code before the fix."""
        self.write("src/a.py", "a3\n")
        fix = self.commit("a fix QA never read")
        self.record()
        self.write_acceptance()
        code, _, stderr = self.bind("--reviewed", fix)
        self.assertEqual(code, 1)
        self.assertIn(f"the reviewed commit {self.reviewed[:12]} does not stand", stderr)
        self.write_acceptance(source_commit="")
        code, _, stderr = self.bind("--reviewed", fix)
        self.assertEqual(code, 1)
        self.assertIn("QA writes the commit it read", stderr)

    def test_a_record_of_an_earlier_round_does_not_stand_for_the_fix(self):
        self.start("review")
        read = self.reviewed
        self.record()
        self.write("src/a.py", "a3\n")
        self.reviewed = self.commit("a fix, its gate still running")
        self.refuse_accept("changes src/a.py")
        self.refuse_accept("changes src/a.py", source_commit=read)

    def test_the_whole_early_path_ends_accepted(self):
        self.start("in_progress")
        self.write_acceptance()  # QA read the branch while the gate ran
        self.record()
        self.set_status("review")
        code, _, stderr = self.bind()
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.git("checkout", "-q", BRANCH)
        evidence.accept(self.root, TASK, read_json(self.file))
        self.assertIsNone(status._acceptance_problem(self.root, TASK, full=False))


class ReviewLineTests(EarlyBase):
    def test_the_review_says_whether_a_gate_record_stands_for_the_commit(self):
        lines = worktree._optional_lines(self.root, TASK, self.reviewed)
        self.assertEqual(len(lines), 1)
        self.assertIn("early review: no passing gate record stands for this commit yet", lines[0])
        self.assertIn("do not accept", lines[0])
        _, digest = self.record()
        lines = worktree._optional_lines(self.root, TASK, self.git("rev-parse", "HEAD"))
        self.assertEqual(lines, [f"early review: the gate's record {digest[:12]} stands for this commit"])
        self.write("src/a.py", "a3\n")
        lines = worktree._optional_lines(self.root, TASK, self.commit("a fix"))
        self.assertIn("no passing gate record", lines[0])


class OffTests(EarlyBase):
    """Without the setting `pk evidence accept` and `bind` do what 0.14.0 did."""

    SETTINGS = {}

    def test_accept_and_bind_are_unchanged(self):
        self.assertFalse(latework.early_review(self.root))
        store.record(self.root, TASK, "results", results(self.reviewed, self.git("rev-parse", "main")))
        self.accept()  # uncommitted, and no status record: 0.14.0 took it here; done and the merge judge it
        self.assertTrue(self.accepted())
        self.commit("evidence")
        self.assertEqual(worktree._optional_lines(self.root, TASK, self.reviewed), [])
        self.write_acceptance(source_commit="")
        self.assertEqual(self.bind("--reviewed", self.reviewed)[0], 0)


if __name__ == "__main__":
    unittest.main()

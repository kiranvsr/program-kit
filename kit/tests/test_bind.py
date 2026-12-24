"""`pk evidence bind` (0.11.0): an acceptance written before the gate's record landed, bound to it afterwards.

Each test builds a small repository whose task branch carries a results record the store wrote, then binds QA's
acceptance file (outside the repository) to the branch's latest record, from the main checkout on main.
"""
import _paths  # noqa: F401  (must come first: puts kit/scripts on sys.path)
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import evidence
import pk
import store
from common import KitError, read_json, sha256_bytes

TASK = "T-7"
BRANCH = f"task/{TASK}"
# what each planted-bug row records: the edit and the commands that judged it
PLANTED = {"path": "src/a.py", "find": "a", "replace": "b", "build_argv": ["true"], "test_argv": ["true"]}


def results(head: str, main: str, passing: bool = True, deferred: bool = False) -> dict:
    """A results record of TASK at `head` that validates; it passes the gate unless `passing` is false."""
    command = {"label": "tests", "argv": ["true"], "exit": 0 if passing else 1, "expected_exit": 0,
               "as_expected": passing, "derived": {}, "output_sha256": "0" * 64, "output_tail": ""}
    rows = [{"id": evidence.SELF_TEST_ID, "builds": False, "killed": False, "kill_reason": "build failed",
             "test_output_sha256": "", **PLANTED},
            {"id": "flip", "builds": True, "killed": True, "kill_reason": "test failed",
             "test_output_sha256": "1" * 64, **PLANTED}]
    if deferred:
        later = {"id": "later", "deferred": True, **PLANTED, "serial": False}
        later["definition_sha256"] = evidence.definition_digest(later)
        rows.append(later)
    return {"task_id": TASK, "head": head, "main": main, "merge_base": main, "produced_at": "2026-12-04T00:00:00Z",
            "inputs": [{"path": "src/a.py", "sha256": "2" * 64}], "commands": [command], "planted_bugs": rows,
            "planted_bugs_all_killed": True, "all_commands_as_expected": passing, "tree_unchanged_by_run": True,
            "blocked_by": [], "deviations": []}


class BindBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.write("src/a.py", "a1\n")
        self.write("src/b.py", "b1\nx\ny\nz\nend\n")
        self.commit("base")
        self.git("checkout", "-q", "-b", BRANCH)
        self.write("src/a.py", "a2\n")
        self.reviewed = self.commit("the reviewed work")
        self.file = Path(tmp.name).resolve() / "acceptance.json"
        self.file.write_text(json.dumps({
            "task_id": TASK, "decision": "accepted_development", "evidence_sha256": "", "source_commit": "",
            "accepted_at": "2026-12-04T00:00:00Z", "role": "qa", "commands": [], "planted_bugs": [],
            "findings": [], "blocked_by": ["finding 1"]}))

    def git(self, *argv: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), *argv], check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def record(self, **kw) -> tuple[str, str]:
        """The store appends a results record of the branch's HEAD; committed. (head, digest)."""
        head = self.git("rev-parse", "HEAD")
        appended = store.record(self.root, TASK, "results", results(head, self.git("rev-parse", "main"), **kw))
        self.commit("gate record")
        return head, appended["digest"]

    def main_moves(self, b_text: str) -> None:
        self.git("checkout", "-q", "main")
        self.write("src/b.py", b_text)
        self.write("docs/notes.md", "main's notes\n")
        self.commit("main moves")
        self.git("checkout", "-q", BRANCH)

    def merge_main(self, resolve: str | None = None) -> str:
        if resolve is None:
            self.git("merge", "-q", "--no-edit", "main")
        else:
            subprocess.run(["git", "-C", str(self.root), "merge", "-q", "--no-commit", "main"], capture_output=True)
            self.write("src/b.py", resolve)
            self.git("add", "-A")
            self.git("commit", "-q", "--no-edit")
        return self.git("rev-parse", "HEAD")

    def branch_edits_b(self) -> None:
        """The reviewed work also changes b's last line, so a later merge of main changes a file both sides changed."""
        self.write("src/b.py", "b1\nx\ny\nz\nbranch-end\n")
        self.reviewed = self.commit("the reviewed work, b too")

    def bind(self, *extra: str) -> tuple[int, str, str]:
        """`pk evidence bind` run from the main checkout, on main."""
        self.git("checkout", "-q", "main")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(evidence, "find_root", return_value=self.root), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pk.main(["evidence", "bind", TASK, str(self.file), *extra])
        return code, out.getvalue(), err.getvalue()

    def bound(self) -> dict:
        return read_json(self.file)

    def assert_refused(self, done: tuple[int, str, str], *said: str) -> None:
        code, _, stderr = done
        self.assertEqual(code, 1, stderr)
        for text in said:
            self.assertIn(text, " ".join(stderr.split()))
        self.assertEqual(self.bound()["source_commit"], "")  # the file is untouched


class BindTests(BindBase):
    def test_binds_a_record_at_the_reviewed_commit(self):
        head, digest = self.record()
        code, stdout, stderr = self.bind("--reviewed", self.reviewed)
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.assertEqual((self.bound()["evidence_sha256"], self.bound()["source_commit"]), (digest, head))
        self.assertEqual(self.bound()["blocked_by"], ["finding 1"])
        self.assertIn(f"{self.file} sha256 {sha256_bytes(self.file.read_bytes())}", stdout)

    def test_binds_through_a_clean_merge_of_main_and_accept_takes_the_result(self):
        self.main_moves("b2\nx\ny\nz\nend\n")
        merged = self.merge_main()
        head, digest = self.record()
        self.assertEqual(head, merged)
        code, _, stderr = self.bind("--reviewed", self.reviewed)
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.assertEqual((self.bound()["evidence_sha256"], self.bound()["source_commit"]), (digest, merged))
        self.git("checkout", "-q", BRANCH)
        appended = evidence.accept(self.root, TASK, self.bound())
        self.assertEqual(store.read_pointer(self.root, TASK)["acceptance"]["digest"], appended["digest"])

    def test_binds_a_clean_merge_of_a_file_both_sides_changed(self):
        self.branch_edits_b()
        self.main_moves("main-start\nx\ny\nz\nend\n")
        merged = self.merge_main()
        self.assertEqual(self.git("show", f"{merged}:src/b.py"), "main-start\nx\ny\nz\nbranch-end")
        self.record()
        code, _, stderr = self.bind("--reviewed", self.reviewed)
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.assertEqual(self.bound()["source_commit"], merged)

    def test_refuses_a_hand_edited_merge_resolution(self):
        self.branch_edits_b()
        self.main_moves("main-start\nx\ny\nz\nend\n")
        merged = self.merge_main(resolve="main-start\nx\nSNEAK\nz\nbranch-end\n")
        self.record()
        self.assert_refused(self.bind("--reviewed", self.reviewed), merged[:12], "src/b.py",
                            f"the reviewed commit {self.reviewed[:12]}")

    def test_refuses_a_hand_resolved_conflict(self):
        self.main_moves("b2\nx\ny\nz\nend\n")
        self.git("checkout", "-q", BRANCH)
        self.write("src/b.py", "b3\nx\ny\nz\nend\n")
        self.reviewed = self.commit("the reviewed work, b's first line")
        merged = self.merge_main(resolve="b2-and-b3\nx\ny\nz\nend\n")
        self.record()
        self.assert_refused(self.bind("--reviewed", self.reviewed), merged[:12], "src/b.py")

    def test_refuses_a_fix_commit_after_the_reviewed_one(self):
        self.write("src/a.py", "a3\n")
        fix = self.commit("a fix nobody reviewed")
        self.record()
        self.assert_refused(self.bind("--reviewed", self.reviewed), fix[:12], "src/a.py", "to the record's head")

    def test_refuses_a_fix_commit_after_the_record(self):
        self.record()
        self.write("src/a.py", "a4\n")
        late = self.commit("late work")
        self.assert_refused(self.bind("--reviewed", self.reviewed), late[:12], "src/a.py", "to the branch tip")

    def test_refuses_a_failing_record(self):
        self.record(passing=False)
        self.assert_refused(self.bind("--reviewed", self.reviewed), "is not a passing record",
                            "all_commands_as_expected: is not true")

    def test_refuses_a_rewritten_record(self):
        _, digest = self.record()
        path = self.root / store.read_pointer(self.root, TASK)["results"]["path"]
        path.chmod(0o644)
        path.write_text(path.read_text().replace('"flip"', '"flop"'))
        self.commit("the record rewritten")
        self.assert_refused(self.bind("--reviewed", self.reviewed), "immutable record altered")

    def test_refuses_with_no_record(self):
        self.assert_refused(self.bind("--reviewed", self.reviewed), f"{TASK} has no results record")

    def test_refuses_deferred_rows_no_plants_record_killed(self):
        self.record(deferred=True)  # accept's own rule: every deferred row needs a killed verdict
        self.assert_refused(self.bind("--reviewed", self.reviewed), "have no killed verdict", "later")

    def test_refuses_a_file_inside_the_repository(self):
        self.record()
        self.file = self.root / "acceptance.json"
        self.file.write_text((self.root.parent / "acceptance.json").read_text())
        self.assert_refused(self.bind("--reviewed", self.reviewed), "a checkout of this repository")

    def test_clear_blocked_empties_blocked_by(self):
        self.record()
        code, _, stderr = self.bind("--reviewed", self.reviewed, "--clear-blocked")
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.assertEqual(self.bound()["blocked_by"], [])
        self.assertEqual(evidence.validate_acceptance(self.bound()), [])

    def test_reviewed_defaults_to_the_files_source_commit_and_is_required_without_one(self):
        head, _ = self.record()
        self.assert_refused(self.bind(), "--reviewed")
        data = self.bound()
        data["source_commit"] = self.reviewed
        self.file.write_text(json.dumps(data))
        code, _, stderr = self.bind()
        self.assertEqual((code, stderr), (0, ""), stderr)
        self.assertEqual(self.bound()["source_commit"], head)

    def test_refuses_an_acceptance_that_does_not_validate_or_names_another_task(self):
        self.record()
        data = self.bound()
        del data["accepted_at"]
        self.file.write_text(json.dumps(data))
        self.assert_refused(self.bind("--reviewed", self.reviewed), "missing key: accepted_at")
        data.update(accepted_at="2026-12-04T00:00:00Z", task_id="T-8")
        self.file.write_text(json.dumps(data))
        with self.assertRaisesRegex(KitError, "names task 'T-8'"):
            evidence.bind(self.root, TASK, data, reviewed=self.reviewed)


if __name__ == "__main__":
    unittest.main()

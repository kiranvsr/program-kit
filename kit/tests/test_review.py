import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import contextlib
import io
import os
import unittest
from pathlib import Path
from unittest import mock

import pk
import review
from common import KitError
from test_gate import GitBase, sh

TASK = "P0-M01-S01-T01"
LENS = "# Lens report: tenancy\n\nrow 1\n"
CHALLENGE = "# Challenger report: P0-M01-S01-T01\n\npoint 1\n"


class ReviewBase(GitBase):
    def setUp(self):
        super().setUp()
        sh(self.root, "git", "config", "commit.gpgsign", "false")
        (self.root / ".gitignore").write_text(".worktrees/\n")
        folder = self.root / "program" / "tasks" / TASK
        folder.mkdir(parents=True)
        (folder / "SPEC.md").write_text("# Spec\n")
        (folder / "PLAN.md").write_text("# Plan\n")
        (folder / "lens-tenancy.md").write_text(LENS)
        (folder / "challenge.md").write_text(CHALLENGE)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "-m", "init")
        self.tree = self.root / ".worktrees" / f"{TASK.lower()}-blind"

    def commit_notes(self, text):
        (self.root / "program" / "notes.md").write_text(text)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "-m", "notes")

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("review.find_root", return_value=self.root):
            code = pk.main(["review", *argv])
        return code, out.getvalue(), err.getvalue()


class BlindTests(ReviewBase):
    def test_blind_tree_drops_lens_and_challenge_files(self):
        path = review.blind(self.root, TASK)
        self.assertEqual(path, self.tree)
        folder = path / "program" / "tasks" / TASK
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["PLAN.md", "SPEC.md"])
        self.assertTrue((self.root / "program" / "tasks" / TASK / "lens-tenancy.md").exists())
        self.assertEqual(sh(self.root, "git", "log", "--oneline").count("\n"), 1)  # nothing was committed

    def test_cli_prints_the_tree_and_remove_takes_it_away(self):
        code, out, _ = self.cli("blind", TASK)
        self.assertEqual((code, out.strip()), (0, f"blind tree: {self.tree}"))
        code, _, _ = self.cli("blind", TASK, "--remove")
        self.assertEqual(code, 0)
        self.assertFalse(self.tree.exists())

    def test_tripwire_refuses_copied_lens_report_elsewhere_and_removes_tree(self):
        self.commit_notes("intro\n" + LENS)
        with self.assertRaises(KitError) as raised:
            review.blind(self.root, TASK)
        self.assertIn("verdict text in the blind tree: program/notes.md", str(raised.exception))
        self.assertIn("rather than widening the markers", str(raised.exception))
        self.assertFalse(self.tree.exists())
        self.assertNotIn(self.tree.name, sh(self.root, "git", "worktree", "list"))

    def test_tripwire_skips_binary_large_and_symlink(self):
        base = self.root / "program"
        (base / "binary.bin").write_bytes(b"\xff\xfe\n" + LENS.encode())
        (base / "big.md").write_text(LENS + "x" * review.MAX_BYTES)
        (base / "link.md").symlink_to(base / "tasks" / TASK / "lens-tenancy.md")
        self.assertEqual(review.tripwire(self.root), [f"program/tasks/{TASK}/challenge.md",
                                                      f"program/tasks/{TASK}/lens-tenancy.md"])
        self.assertEqual(review.tripwire(self.root, markers=("# Spec",)), [f"program/tasks/{TASK}/SPEC.md"])

    def test_marker_must_start_a_line(self):
        self.commit_notes("see the line # Lens report: here\n")
        self.assertTrue(review.blind(self.root, TASK).exists())

    def test_existing_blind_tree_is_refused(self):
        review.blind(self.root, TASK)
        with self.assertRaises(KitError) as raised:
            review.blind(self.root, TASK)
        self.assertIn("already exists", str(raised.exception))
        self.assertTrue(self.tree.exists())

    def test_remove_refuses_tree_with_changes(self):
        review.blind(self.root, TASK)
        (self.tree / "program" / "tasks" / TASK / "review.md").write_text("findings\n")
        with self.assertRaises(KitError) as raised:
            review.remove_blind(self.root, TASK)
        self.assertIn("review.md", str(raised.exception))
        self.assertTrue(self.tree.exists())

    def test_remove_refuses_tree_with_an_extra_deletion(self):
        review.blind(self.root, TASK)
        sh(self.tree, "git", "rm", "-q", f"program/tasks/{TASK}/SPEC.md")
        with self.assertRaises(KitError):
            review.remove_blind(self.root, TASK)
        self.assertTrue(self.tree.exists())

    def test_remove_without_a_tree_is_refused(self):
        with self.assertRaises(KitError):
            review.remove_blind(self.root, TASK)

    def test_cli_refusal_is_the_failed_line_on_stdout_with_exit_1(self):
        self.commit_notes("intro\n" + LENS)
        code, out, err = self.cli("blind", TASK)
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "FAILED: verdict text in the blind tree: program/notes.md; find how it got "
                         "there (a copy into the docs, a committed scratch report) rather than widening the markers")
        self.assertEqual(err, "")
        self.assertFalse(self.tree.exists())

    def test_cli_other_refusals_keep_the_error_path(self):
        code, out, err = self.cli("blind", "nope")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("error:", err)

    def test_remove_checks_the_task_id(self):
        with self.assertRaises(KitError):
            review.remove_blind(self.root, "x/../../foo")

    def test_non_ascii_verdict_file_name_is_dropped(self):
        folder = self.root / "program" / "tasks" / TASK
        (folder / "lens-\u00e9.md").write_text(LENS)
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-q", "-m", "accent")
        path = review.blind(self.root, TASK)
        self.assertFalse(any(p.name.startswith("lens-") for p in (path / "program" / "tasks" / TASK).iterdir()))
        review.remove_blind(self.root, TASK)
        self.assertFalse(self.tree.exists())

    def test_mid_way_failure_leaves_no_tree_and_no_record(self):
        with mock.patch("review.tripwire", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                review.blind(self.root, TASK)
        self.assertFalse(self.tree.exists())
        self.assertNotIn(self.tree.name, sh(self.root, "git", "worktree", "list"))
        self.assertFalse(review._record(self.root, TASK).exists())

    def test_tripwire_refusal_leaves_no_record(self):
        self.commit_notes(LENS)
        with self.assertRaises(KitError):
            review.blind(self.root, TASK)
        self.assertFalse(review._record(self.root, TASK).exists())

    def test_tripwire_does_not_follow_a_symlinked_directory(self):
        (self.root / "program" / "linked").symlink_to(self.root / "program" / "tasks")
        hits = review.tripwire(self.root)
        self.assertFalse([h for h in hits if h.startswith("program/linked/")])
        self.assertTrue(hits)

    def test_remove_refuses_a_modified_tracked_file(self):
        review.blind(self.root, TASK)
        (self.tree / "program" / "tasks" / TASK / "SPEC.md").write_text("# edited\n")
        with self.assertRaises(KitError) as raised:
            review.remove_blind(self.root, TASK)
        self.assertIn("SPEC.md", str(raised.exception))
        self.assertTrue(self.tree.exists())

    def test_not_a_task_id(self):
        with self.assertRaises(KitError):
            review.blind(self.root, "nope")


class Options(ReviewBase):
    AUTHOR = "## Storage\n- keep rows\n- drop rows\n\n## Naming\n- short\n"
    CHALLENGER = "## Storage\n- drop rows\n- archive rows\n\n## Extra\n- maybe\n"

    def files(self, author, challenger):
        a, c = self.root / "author.md", self.root / "challenger.md"
        a.write_text(author)
        c.write_text(challenger)
        return str(a), str(c)

    def labels(self, key, point):
        return dict(key[point])

    def test_labels_do_not_follow_source_order(self):
        one = review.merge(TASK, review.parse_options("## P\n- x\n- y\n- z\n"), review.parse_options("## P\n- w\n"))
        two = review.merge(TASK, review.parse_options("## P\n- w\n"), review.parse_options("## P\n- z\n- y\n- x\n"))
        by_text = lambda md: sorted(line for line in md[0].splitlines() if line.startswith("- "))
        self.assertEqual(by_text(one), by_text(two))
        self.assertEqual(list(one[1]["P"].values()).count("both"), 0)

    def test_identical_text_is_merged_as_both(self):
        md, key = review.merge(TASK, review.parse_options(self.AUTHOR), review.parse_options(self.CHALLENGER))
        self.assertEqual(sorted(key["Storage"].values()), ["author", "both", "challenger"])
        self.assertEqual(md.count("drop rows"), 1)

    def test_duplicate_within_one_file_is_not_both(self):
        md, key = review.merge(TASK, review.parse_options("## P\n- x\n- x\n- y\n"),
                               review.parse_options("## P\n- z\n- z\n"))
        self.assertEqual(sorted(key["P"].values()), ["author", "author", "challenger"])
        md, key = review.merge(TASK, review.parse_options("## P\n- x\n- x\n"), review.parse_options("## P\n- x\n"))
        self.assertEqual(list(key["P"].values()), ["both"])
        self.assertEqual(md.count("- "), 1)

    def test_point_only_in_challenger_is_appended(self):
        md, key = review.merge(TASK, review.parse_options(self.AUTHOR), review.parse_options(self.CHALLENGER))
        self.assertEqual(list(key), ["Storage", "Naming", "Extra"])
        self.assertEqual(list(key["Extra"].values()), ["challenger"])

    def test_reveal_prints_key(self):
        a, c = self.files(self.AUTHOR, self.CHALLENGER)
        code, out, _ = self.cli("options", TASK, "--author", a, "--challenger", c)
        self.assertEqual(code, 0)
        self.assertIn("## Storage", out)
        self.assertNotIn("author", out)
        code, out, _ = self.cli("options", TASK, "--reveal")
        self.assertEqual(code, 0)
        self.assertIn('"Extra"', out)
        self.assertIn('"challenger"', out)

    def test_reveal_without_key(self):
        code, out, _ = self.cli("options", TASK, "--reveal")
        self.assertEqual((code, out.strip()), (0, f"no options key for {TASK}"))

    def test_malformed_file_is_refused_with_line_number(self):
        a, c = self.files("## P\n- ok\nstray text\n", self.CHALLENGER)
        code, _, err = self.cli("options", TASK, "--author", a, "--challenger", c)
        self.assertNotEqual(code, 0)
        self.assertIn("line 3", err)

    def test_duplicate_point_is_refused(self):
        with self.assertRaises(KitError):
            review.parse_options("## P\n- a\n## P\n- b\n")


if __name__ == "__main__":
    unittest.main()

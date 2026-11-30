"""The lessons register: evidence-backed lessons, retirement, matching and the dispatch line (0.8.0, KF-81)."""
import _paths  # noqa: F401  (must come first: puts kit/scripts on sys.path)
import json

import handoff
import lessons
from common import KitError
from test_tracker import TID, TrackerBase
from test_worktree import sh

SPEC = "## Scope In\n\n- `kit/scripts/gate.py` and `docs/x.md`\n\n## Scope Out\n\n- `kit/other/y.py`\n\n" \
       "## Module Placement\n\n- `kit/tests/test_gate.py`\n"
BRIEF = "## Scope\n\n- `kit/scripts/land.py`\n\n## Decided\n\n- `kit/other/y.py`\n"


class LessonBase(TrackerBase):
    def setUp(self):
        super().setUp()
        self.cli("tracker", "record", "--ruling", "Seed a ruling.")  # R1
        self.commit = sh(self.root, "git", "rev-parse", "--short", "HEAD").strip()

    def add(self, **over):
        args = dict(areas=["kit/scripts/"], roles=["implementer"], cue="cue", lesson="do it", evidence=["R1"])
        args.update(over)
        return lessons.add(self.root, **args)

    def spec(self, text, name="SPEC.md"):
        folder = self.root / "program" / "tasks" / TID
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)

    def lines(self):
        return (self.root / lessons.LESSON_FILE).read_text().splitlines()


class AddTests(LessonBase):
    def test_add_assigns_sequential_ids_and_appends_one_line(self):
        first, second = self.add(), self.add(evidence=[self.commit])
        self.assertEqual((first["id"], second["id"]), ("L-0001", "L-0002"))
        self.assertEqual(len(self.lines()), 2)
        self.assertEqual(json.loads(self.lines()[0])["confidence"], "medium")
        code, out, _ = self.cli("lessons", "lesson", "add", "--area", "a/,b/", "--role", "qa,spec-qa", "--cue", "c",
                                "--lesson", "l", "--evidence", "R1")
        self.assertEqual((code, out), (0, "L-0003 added\n"))
        self.assertEqual(json.loads(self.lines()[2])["roles"], ["qa", "spec_qa"])

    def test_followup_is_evidence(self):
        self.cli("tracker", "followups", "add", "--area", "ci", "--item", "pin")
        self.assertEqual(self.add(evidence=["F-0001"])["evidence"], ["F-0001"])
        with self.assertRaises(KitError):
            self.add(evidence=["F-0009"])

    def test_unknown_ruling_is_refused(self):
        with self.assertRaisesRegex(KitError, "evidence R99: not a ruling, follow-up or commit of this repository"):
            self.add(evidence=["R99"])
        self.assertFalse((self.root / lessons.LESSON_FILE).exists())

    def test_unknown_commit_is_refused(self):
        with self.assertRaisesRegex(KitError, "evidence deadbee: not a ruling"):
            self.add(evidence=["deadbee"])

    def test_unknown_role_is_refused(self):
        with self.assertRaisesRegex(KitError, "role 'wizard'"):
            self.add(roles=["wizard"])

    def test_cue_over_120_or_multiline_is_refused(self):
        with self.assertRaisesRegex(KitError, "at most 120"):
            self.add(cue="x" * 121)
        with self.assertRaisesRegex(KitError, "one non-empty line"):
            self.add(cue="a\nb")
        self.assertEqual(self.add(cue="x" * 120)["id"], "L-0001")

    def test_lesson_text_over_400_is_refused(self):
        with self.assertRaisesRegex(KitError, "at most 400"):
            self.add(lesson="x" * 401)
        self.assertEqual(self.add(lesson="x" * 400)["id"], "L-0001")

    def test_retired_lesson_is_not_active_and_needs_an_existing_ruling(self):
        self.add()
        self.add()
        with self.assertRaisesRegex(KitError, "not a ruling"):
            lessons.retire(self.root, "L-0001", "R99")
        with self.assertRaisesRegex(KitError, "not a lesson"):
            lessons.retire(self.root, "L-0009", "R1")
        self.assertEqual(self.cli("lessons", "lesson", "retire", "L-0001", "--ruling", "R1")[0], 0)
        self.assertEqual([item["id"] for item in lessons.active(self.root)], ["L-0002"])
        with self.assertRaisesRegex(KitError, "already retired"):
            lessons.retire(self.root, "L-0001", "R1")
        out = self.cli("lessons", "lesson", "list", "--all")[1]
        self.assertIn("L-0001", out)
        self.assertNotIn("L-0001", self.cli("lessons", "lesson", "list")[1])


class RefusalTests(LessonBase):
    def test_for_refuses_an_unknown_role(self):
        self.add(areas=["*"])
        code, out, err = self.cli("lessons", "lesson", "for", TID, "--role", "wizard")
        self.assertEqual(code, 1)
        self.assertIn("role 'wizard'", err)

    def test_malformed_record_names_its_line(self):
        self.add()
        with open(self.root / lessons.LESSON_FILE, "a") as handle:
            handle.write(json.dumps({"id": "L-0002", "cue": "x"}) + "\n")
        with self.assertRaisesRegex(KitError, r"lessons.jsonl line 2: .*areas"):
            lessons.active(self.root)

    def test_lens_role_is_refused(self):
        with self.assertRaisesRegex(KitError, "lens"):
            self.add(roles=["lens"])

    def test_invalid_confidence_is_refused(self):
        with self.assertRaisesRegex(KitError, "confidence 'certain'"):
            self.add(confidence="certain")
        self.assertFalse((self.root / lessons.LESSON_FILE).exists())


class ForTests(LessonBase):
    def test_directory_area_matches_only_at_a_slash_boundary(self):
        item = self.add(areas=["kit/scripts"])
        self.assertEqual(lessons.matching([item], ["kit/scripts/x.py"], "implementer"), [item])
        self.assertEqual(lessons.matching([item], ["kit/scripts"], "implementer"), [item])
        self.assertEqual(lessons.matching([item], ["kit/scriptsx/y.py"], "implementer"), [])
        exact = self.add(areas=["kit/scripts/gate.py"])
        self.assertEqual(lessons.matching([exact], ["kit/scripts/gate.py"], "implementer"), [exact])

    def test_for_matches_area_prefix_from_spec_scope_in(self):
        self.spec(SPEC)
        self.assertEqual(lessons.task_paths(self.root, TID),
                         ["kit/scripts/gate.py", "docs/x.md", "kit/tests/test_gate.py"])
        self.add(cue="hit")
        self.add(areas=["kit/other/"], cue="miss")
        self.add(areas=["kit/tests/"], cue="placed")
        code, out, _ = self.cli("lessons", "lesson", "for", TID, "--role", "implementer")
        self.assertEqual(code, 0)
        self.assertIn("L-0001 [medium] hit: do it (evidence: R1)", out)
        self.assertIn("placed", out)
        self.assertNotIn("miss", out)

    def test_for_uses_fast_brief_scope(self):
        self.spec(BRIEF, "BRIEF.md")
        self.add(areas=["kit/scripts/land.py"], cue="hit")
        self.add(areas=["kit/other/"], cue="miss")
        out = self.cli("lessons", "lesson", "for", TID, "--role", "implementer")[1]
        self.assertIn("hit", out)
        self.assertNotIn("miss", out)

    def test_task_without_paths_gets_only_star_lessons(self):
        self.add(cue="path")
        self.add(areas=["*"], cue="every")
        out = self.cli("lessons", "lesson", "for", TID, "--role", "implementer")[1]
        self.assertIn("every", out)
        self.assertNotIn("path", out)
        self.assertIn("path", self.cli("lessons", "lesson", "for", TID, "--role", "implementer", "--paths",
                                       "kit/scripts/x.py")[1])

    def test_for_filters_by_role(self):
        self.add(roles=["qa"], cue="for-qa")
        self.add(roles=["*"], areas=["*"], cue="for-all")
        out = self.cli("lessons", "lesson", "for", TID, "--role", "implementer", "--paths", "kit/scripts/x")[1]
        self.assertNotIn("for-qa", out)
        self.assertIn("for-all", out)
        self.assertIn("for-qa", self.cli("lessons", "lesson", "for", TID, "--role", "qa", "--paths", "kit/scripts/x")[1])

    def test_for_caps_at_12_with_more_line(self):
        for number in range(14):
            self.add(areas=["*"], cue=f"cue{number}")
        out = self.cli("lessons", "lesson", "for", TID, "--role", "implementer")[1].splitlines()
        self.assertEqual(len(out), 13)
        self.assertTrue(out[0].startswith("L-0014"))
        self.assertEqual(out[-1], "(+2 more: pk lesson list)")


class BookkeepingTests(LessonBase):
    def test_record_commits_lessons_file(self):
        self.add()
        self.assertIn(lessons.LESSON_FILE, self.dirty())
        code, out, err = self.cli("tracker", "record", "--ruling", "Another ruling.")
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(lessons.LESSON_FILE, self.dirty())
        self.assertIn(lessons.LESSON_FILE, sh(self.root, "git", "show", "--stat", "--format=", "HEAD"))

    def test_handoff_shows_active_count(self):
        self.assertNotIn("Lessons:", handoff.render(self.root))
        self.add()
        self.add()
        self.assertIn("Lessons: 2 active", handoff.render(self.root))
        lessons.retire(self.root, "L-0001", "R1")
        self.assertIn("Lessons: 1 active", handoff.render(self.root))

    def test_a_malformed_lessons_file_does_not_block_the_handoff_or_record(self):
        self.add()
        with open(self.root / lessons.LESSON_FILE, "a") as handle:
            handle.write("not json\n")
        self.assertNotIn("Lessons:", handoff.render(self.root))
        code, out, err = self.cli("tracker", "record", "--ruling", "Another ruling.")
        self.assertEqual(code, 0, err)

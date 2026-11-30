"""0.8.0 (KF-82): expected cost rows per tier, opt-in by `cost.check_since`; reported, never written."""
import _paths  # noqa: F401  (must come first: puts kit/scripts on sys.path)
import unittest
from pathlib import Path

import cost
import handoff
from common import KitError, write_json, write_yaml
from test_tracker import TID, TrackerBase

T2 = "P1-M01-S01-T02"


class ExpectedRowsBase(TrackerBase):
    def status(self, task, state="done", tier="full", fast=False, at="2026-11-20T10:00:00Z", **extra):
        record = {"task_id": task, "status": state, "role": "qa" if state == "done" else "controller",
                  "updated_at": at, "note": "", "evidence": [], "blocked_by": [],
                  "history": [{"status": state, "role": "qa" if state == "done" else "controller", "at": at}]}
        if tier != "full":
            record["tier"] = tier
        if fast:
            record["fast"] = True
        record.update(extra)
        write_json(self.root / "program" / "status" / f"{task}.json", record)

    def checks(self, **section):
        write_yaml(self.root / "program" / "checks.yaml", {"cost": {"check_since": "2026-11-01", **section}})

    def rows(self, task, *roles):
        for role in roles:
            cost.add(self.root, task, role, "m", 10)

    def cost_check(self, *argv):
        return self.cli("cost", "cost", "check", *argv)


class CostExpectedTests(ExpectedRowsBase):
    def test_canonical_role_maps_dash_and_aliases(self):
        self.assertEqual(cost.canonical_role("spec-qa"), "spec_qa")
        self.assertEqual(cost.canonical_role("spec"), "spec_author")
        self.assertEqual(cost.canonical_role("Spec_Fixer"), "fixer")

    def test_check_off_without_check_since(self):
        self.status(TID)
        write_yaml(self.root / "program" / "checks.yaml", {"cost": {}})
        self.assertEqual(self.cost_check(), (0, "", ""))
        (self.root / "program" / "checks.yaml").unlink()
        self.assertEqual(self.cost_check(), (0, "", ""))
        _, report, _ = self.cli("cost", "cost", "report")
        self.assertEqual(report, "")

    def test_full_task_missing_one_lens_and_qa(self):
        self.status(TID)
        self.checks()
        self.rows(TID, "spec", "lens", "spec-qa", "implementer")  # aliases and dash forms count
        code, out, err = self.cost_check()
        self.assertEqual((code, out), (1, f"{TID} (full): lens 1 of 2, qa 0 of 1\n"))
        self.assertTrue((self.root / cost.COST_FILE).read_text().count("\n") == 4)  # nothing was written
        self.assertEqual(self.cost_check(TID)[1], out)
        _, report, _ = self.cli("cost", "cost", "report")
        self.assertIn("missing cost rows:\n" + out, report)

    def test_fast_standard_needs_implementer_and_qa_only(self):
        self.status(TID, tier="standard", fast=True)
        self.status(T2, tier="standard")
        self.checks()
        self.rows(TID, "implementer", "qa")
        self.rows(T2, "implementer", "qa")
        out = self.cost_check()[1]
        self.assertEqual(out, f"{T2} (standard): spec_author 0 of 1, spec_qa 0 of 1\n")

    def test_light_needs_an_implementer(self):
        self.status(TID, state="merged", tier="light", fast=True)
        self.checks()
        self.assertEqual(self.cost_check()[1], f"{TID} (light): implementer 0 of 1\n")

    def test_task_closed_before_check_since_is_ignored(self):
        self.status(TID, at="2026-10-31T23:59:59Z")
        self.status(T2, state="in_progress", at="2026-11-20T10:00:00Z")
        self.checks()
        self.assertEqual(self.cost_check(), (0, "", ""))

    def test_task_done_before_check_since_and_merged_after_is_ignored(self):
        self.status(TID, state="merged", tier="light", history=[
            {"status": "in_progress", "role": "controller", "at": "2026-10-20T10:00:00Z"},
            {"status": "done", "role": "qa", "at": "2026-10-31T10:00:00Z"},
            {"status": "merged", "role": "controller", "at": "2026-11-02T10:00:00Z"}])
        self.status(T2, state="merged", tier="light", history=[
            {"status": "done", "role": "qa", "at": "2026-11-01T00:00:00Z"},
            {"status": "merged", "role": "controller", "at": "2026-11-02T10:00:00Z"}])
        self.checks()
        self.assertEqual(self.cost_check(), (1, f"{T2} (light): implementer 0 of 1\n", ""))

    def test_report_with_unreadable_checks_yaml_is_check_off_with_a_note(self):
        self.status(TID)
        self.rows(TID, "implementer")
        for text in ("cost: [unclosed\n", "cost:\n  check_since: 11/01\n"):
            with self.subTest(text=text):
                (self.root / "program" / "checks.yaml").write_text(text)
                code, out, err = self.cli("cost", "cost", "report")
                self.assertEqual(code, 0)
                self.assertIn(TID, out)
                self.assertNotIn("missing cost rows", out)
                self.assertEqual(len(err.splitlines()), 1, err)
                self.assertTrue(err.startswith("note: "), err)
                self.assertIn("checks.yaml", err)

    def test_adopted_task_and_imported_lines_are_ignored(self):
        self.status(TID, state="adopted", legacy_status="done", references=[],
                    history=[{"status": "adopted", "role": "controller", "at": "2026-11-20T10:00:00Z"}])
        self.status(T2, tier="light")
        self.checks()
        cost.add(self.root, T2, "implementer", "m", 10)
        path = self.root / cost.COST_FILE
        # an imported implementer line must not count: take it from a second task's line
        text = path.read_text().replace('"role": "implementer"', '"role": "implementer", "imported": true')
        path.write_text(text)
        self.assertEqual(self.cost_check()[1], f"{T2} (light): implementer 0 of 1\n")
        self.assertNotIn(TID, self.cost_check()[1])

    def test_expected_override_from_checks_yaml(self):
        self.status(TID, tier="light")
        self.checks(expected={"light": {"implementer": 1, "qa": 2}})
        self.rows(TID, "implementer", "qa")
        self.assertEqual(self.cost_check()[1], f"{TID} (light): qa 1 of 2\n")

    def test_unknown_role_in_expected_is_refused(self):
        for section in ({"expected": {"full": {"wizard": 1}}}, {"expected": {"full": {"qa": 0}}},
                        {"check_since": "yesterday"}, {"expected": {"huge": {"qa": 1}}}):
            with self.subTest(section=section):
                with self.assertRaises(KitError) as ctx:
                    cost.parse_config({"check_since": "2026-11-01", **section})
                self.assertIn("cost.", str(ctx.exception))
        self.assertEqual(cost.parse_config(None)["check_since"], None)
        self.status(TID)
        write_yaml(self.root / "program" / "checks.yaml", {"cost": {"check_since": "11/01"}})
        code, _, err = self.cost_check()
        self.assertEqual(code, 1)
        self.assertIn("cost.check_since", err)

    def test_cost_add_with_odd_role_writes_and_notes(self):
        self.status(TID)
        code, out, err = self.cli("cost", "cost", "add", "--task", TID, "--role", "researcher", "--model", "m",
                                  "--tokens", "5")
        self.assertEqual(code, 0)
        self.assertIn("note: role researcher is not one of " + ", ".join(cost.ROLES), err)
        self.assertIn("checks count it as nothing", err)
        code, out, err = self.cli("cost", "cost", "add", "--task", TID, "--role", "spec", "--model", "m",
                                  "--tokens", "5")
        self.assertEqual((code, err), (0, ""))  # an alias counts as spec_author: no note
        code, out, err = self.cli("cost", "cost", "add", "--task", TID, "--role", "Spec-QA", "--model", "m",
                                  "--tokens", "5")
        self.assertEqual((code, err), (0, ""))
        code, out, err = self.cli("cost", "cost", "add", "--task", TID, "--role", "qa", "--model", "m",
                                  "--tokens", "5")
        self.assertEqual(err, "")
        self.assertEqual(len(cost.read(self.root)), 4)

    def test_handoff_line_when_gaps(self):
        self.status(TID)
        self.status(T2)
        self.assertNotIn("Cost rows missing", handoff.render(self.root))
        self.checks()
        self.assertIn("Cost rows missing: 2 task(s) (pk cost check)", handoff.render(self.root))


if __name__ == "__main__":
    unittest.main()

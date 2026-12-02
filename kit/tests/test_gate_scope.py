"""The affected-only test step (0.9.0): checks.yaml `test_scope`.

A gate whose task changes only some packages runs the project's affected command (its `{base}` the main commit the
gate merged onto) instead of the whole suite; a change that matches `full_when`, a tier of `full_tiers` or no
`test_scope` runs the full `test` command; a change to no package runs nothing and says so. An affected run is never
handed to a producer or a PLAN command as the full suite, and its step time is measured apart from the full suite's.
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
from common import KitError, read_json, write_json, write_yaml
from test_gate import PY, TASK, checks_data, commit, put, sh
from test_tiers import FULL_PATHS, TierGateBase, status_record

BASE = "ab" * 20
SCOPE = {"mode": "affected", "affected": [["scoped-test", "--filter", "...[{base}]", "{always}", "run"]],
         "always": ["--also", "infra"], "package_paths": ["pkg/", "calc.py"],
         "full_when": ["lock.yaml", "config/**/*.json"]}


def parsed(**over):
    return gate._parse_checks(checks_data(test_scope={**SCOPE, **over}), ())


class ParseTests(unittest.TestCase):
    def test_absent_means_full_and_the_defaults_are_conservative(self):
        scope = gate._parse_checks(checks_data(), ())["test_scope"]
        self.assertEqual(scope["mode"], "full")
        self.assertEqual(scope["full_tiers"], ["full"])
        self.assertEqual(scope["merge_check"], "full")
        self.assertEqual(parsed()["test_scope"]["full_tiers"], ["full"])

    def test_bad_sections_are_refused_by_name(self):
        for over, words in (({"mode": "some"}, "test_scope.mode"),
                            ({"colour": "x"}, "unknown key colour"),
                            ({"affected": None}, "test_scope.affected must list"),
                            ({"affected": [["pnpm", "-r", "test"]]}, "{base}"),
                            ({"affected": [["pnpm", "--filter", "...[{base}]", "test"]]}, "{always}"),
                            ({"always": "--also"}, "test_scope.always"),
                            ({"package_paths": []}, "test_scope.package_paths"),
                            ({"full_when": "x"}, "test_scope.full_when"),
                            ({"full_tiers": ["huge"]}, "test_scope.full_tiers"),
                            ({"merge_check": "maybe"}, "test_scope.merge_check")):
            with self.assertRaises(KitError, msg=over) as ctx:
                parsed(**over)
            self.assertIn(words, str(ctx.exception), over)

    def test_a_full_mode_section_needs_no_affected_command(self):
        self.assertEqual(gate._parse_checks(checks_data(test_scope={"mode": "full"}), ())["test_scope"]["mode"], "full")


class PlanTests(unittest.TestCase):
    def plan(self, changed, tiers=("standard",), scope=None, base=BASE):
        checks = parsed() if scope is None else gate._parse_checks(checks_data(test_scope=scope), ())
        return gate.test_plan(checks, base, changed, list(tiers))

    def test_no_section_runs_the_full_test_command(self):
        checks = gate._parse_checks(checks_data(), ())
        plan = gate.test_plan(checks, BASE, ["calc.py"], ["standard"])
        self.assertEqual((plan["mode"], plan["partial"]), ("full", False))
        self.assertEqual(plan["commands"], [(argv, 0) for argv in checks["test"]])
        self.assertIn("test_scope", plan["reason"])

    def test_an_affected_change_renders_the_base_and_the_always_filters(self):
        plan = self.plan(["pkg/a/x.py", "docs/readme.md"])
        self.assertEqual((plan["mode"], plan["partial"], plan["base"]), ("affected", True, BASE))
        argv = ["scoped-test", "--filter", f"...[{BASE}]", "--also", "infra", "run"]
        self.assertEqual(plan["commands"], [(argv, 0)])
        self.assertEqual(plan["filter"], [argv])
        self.assertIn("affected", plan["reason"])

    def test_a_full_tier_task_runs_the_full_suite(self):
        plan = self.plan(["pkg/a/x.py"], tiers=("standard", "full"))
        self.assertEqual(plan["mode"], "full")
        self.assertIn("tier full", plan["reason"])
        self.assertIsNone(plan["filter"])

    def test_a_full_when_match_runs_the_full_suite_and_names_the_path(self):
        for changed, entry in ((["pkg/a.py", "lock.yaml"], "lock.yaml"), (["config/x/y.json"], "config/**/*.json"),
                               (["kit/scripts/gate.py"], "kit/"), (["program/checks.yaml"], "program/checks.yaml")):
            plan = self.plan(changed)
            self.assertEqual(plan["mode"], "full", changed)
            self.assertIn(entry, plan["reason"], changed)

    def test_a_change_to_no_package_runs_nothing(self):
        plan = self.plan(["docs/readme.md", "program/tasks/X/notes.md"])
        self.assertEqual((plan["mode"], plan["commands"], plan["partial"]), ("none", [], True))
        self.assertIn("no package changed", plan["reason"])

    def test_an_unknown_base_runs_the_full_suite(self):
        self.assertEqual(self.plan(["pkg/a.py"], base=None)["mode"], "full")

    def test_full_mode_and_the_full_tiers_list_are_honoured(self):
        self.assertEqual(self.plan(["pkg/a.py"], scope={"mode": "full"})["mode"], "full")
        plan = self.plan(["pkg/a.py"], scope={**SCOPE, "full_tiers": ["full", "standard"]})
        self.assertEqual(plan["mode"], "full")


class GateTestOutputTests(unittest.TestCase):
    """`reuse_gate_test` never takes a partial run for the command it asks for."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def output(self, data, argv):
        path = self.dir / "test-step.json"
        write_json(path, {"root": str(self.dir), "head": BASE, **data})
        with mock.patch.dict(os.environ, {evidence.GATE_TEST_ENV: str(path)}):
            return evidence.gate_test_output(self.dir, BASE, argv)

    def test_a_full_run_is_reused_and_an_affected_one_never_is(self):
        entry = {"argv": ["pnpm", "-r", "test"], "exit": 0, "output": "all\n"}
        self.assertEqual(self.output({"commands": [entry]}, ["pnpm", "-r", "test"]), (0, "all\n"))
        self.assertEqual(self.output({"commands": [entry], "scope": {"mode": "full"}}, ["pnpm", "-r", "test"]),
                         (0, "all\n"))
        self.assertIsNone(self.output({"commands": [entry], "scope": {"mode": "affected"}}, ["pnpm", "-r", "test"]))
        self.assertIsNone(self.output({"commands": [dict(entry, partial=True)]}, ["pnpm", "-r", "test"]))
        self.assertIsNone(self.output({"commands": [], "scope": {"mode": "none"}}, ["pnpm", "-r", "test"]))

    def test_the_plan_step_does_not_take_a_partial_entry(self):
        recorded = [{"argv": [PY, "-c", "raise SystemExit(4)"], "exit": 0, "output": "", "partial": True}]
        passed, lines = gate._step_lines("plan", [([PY, "-c", "raise SystemExit(4)"], 0)], self.dir,
                                         recorded=gate._full_entries(recorded))
        self.assertFalse(passed)  # it ran, and failed, instead of taking the partial entry's exit 0
        self.assertNotIn("reused from the test step", "\n".join(lines))


class StepLimitTests(unittest.TestCase):
    """The test step's measured time is kept per mode: an affected run never lowers the full suite's limit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        sh(self.root, "git", "init", "-q", "-b", "main")
        self.times = self.root / ".git" / gate.TIMES_FILE

    def checks(self, mode):
        checks = gate._parse_checks(checks_data(step_timeout={"default": 3600, "scale": {"floor": 100, "cap": 9000}},
                                                test_scope=SCOPE), ())
        checks["test_run"] = {"mode": mode}
        return checks

    def test_an_affected_run_is_measured_apart(self):
        self.times.write_text(json.dumps({"test": {"seconds": 4000}, "test@affected": {"seconds": 200}}))
        full, affected = self.checks("full"), self.checks("affected")
        gate.prepare_limits(self.root, full)
        gate.prepare_limits(self.root, affected)
        self.assertEqual(full["step_limits"]["test"], 6000)
        self.assertEqual(affected["step_limits"]["test"], 300)
        gate._note_time("test", 50.0, False)
        gate.save_times(self.root, affected)
        data = json.loads(self.times.read_text())
        self.assertEqual(data["test"]["seconds"], 4000)  # the full suite's measurement stands
        self.assertEqual(data["test@affected"]["seconds"], 50.0)
        gate.prepare_limits(self.root, full)
        gate._note_time("test", 5000.0, False)
        gate.save_times(self.root, full)
        self.assertEqual(json.loads(self.times.read_text())["test"]["seconds"], 5000.0)


@skip_unless_slow()
class ScopedGateTests(TierGateBase):
    """The hand-back gate and the merge check with a `test_scope` section, on a standard-tier task."""

    def setUp(self):
        super().setUp()
        self.wrapper("scoped-test", 'echo "$0 $@" >> "$PK_FAKE_LOG"\nexit 0')

    def scope_on_main(self, tier="standard", **over):
        data = checks_data(tiers=FULL_PATHS, test_scope={**SCOPE, "affected": [["scoped-test", "--filter",
                                                                                 "...[{base}]", "{always}", "run"]],
                                                         **over})
        write_yaml(self.root / "program" / "checks.yaml", data)
        self.on_main(status_record(TASK, tier=tier), files={f"program/tasks/{TASK}/SPEC.md": f"# Spec\n\nTier: {tier}\n"})
        return sh(self.root, "git", "rev-parse", "main").strip()

    def logged(self):
        return [line for line in self.fake_log.read_text().splitlines() if "scoped-test" in line] \
            if self.fake_log.exists() else []

    def gate_run(self):
        return self.latest()[1].get("gate_run")

    def test_an_affected_task_runs_the_affected_command_on_the_base_it_merged_onto(self):
        main = self.scope_on_main()
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"test scope: affected", out)
        self.assertEqual(len(self.logged()), 1, out)
        self.assertTrue(self.logged()[0].endswith(f"scoped-test --filter ...[{main}] --also infra run"), self.logged())
        scope = self.gate_run()["test_scope"]
        self.assertEqual((scope["mode"], scope["base"]), ("affected", main))
        self.assertEqual(scope["filter"], [["scoped-test", "--filter", f"...[{main}]", "--also", "infra", "run"]])
        self.assertIn("affected", scope["reason"])

    def test_a_change_to_no_package_runs_no_test_and_says_so(self):
        self.scope_on_main(package_paths=["pkg/"])
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step test: no package changed; nothing run", out)
        self.assertEqual(self.logged(), [])
        self.assertEqual(self.gate_run()["test_scope"]["mode"], "none")

    def test_a_full_when_match_and_a_full_tier_run_the_whole_suite(self):
        self.scope_on_main(full_when=["calc.py"])
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertIn("step test: ok", out)
        self.assertEqual(self.logged(), [])
        scope = self.gate_run()["test_scope"]
        self.assertEqual((scope["mode"], scope["filter"]), ("full", None))
        self.assertIn("calc.py", scope["reason"])

    def test_the_merge_check_runs_the_full_suite_unless_told_otherwise(self):
        self.scope_on_main()
        rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        commit(self.wt, "evidence")
        before = len(self.logged())
        rc, out = self.merge_check()
        self.assertEqual(rc, 0, out)
        self.assertIn("test scope: full (test_scope.merge_check is full", out)
        self.assertEqual(len(self.logged()), before)
        self.scope_on_main(merge_check="scoped")
        rc, out = self.merge_check()
        self.assertEqual(rc, 0, out)
        self.assertIn("test scope: affected", out)
        self.assertEqual(len(self.logged()), before + 1)

    def test_the_test_step_file_marks_an_affected_run_partial(self):
        self.scope_on_main()
        seen = {}
        real = gate._evidence_step

        def spy(wt, task_id, env=None, **kwargs):
            seen.update(read_json(Path(env[evidence.GATE_TEST_ENV])))
            return real(wt, task_id, env=env, **kwargs)

        with mock.patch.object(gate, "_evidence_step", spy):
            rc, out = self.handback()
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen["scope"]["mode"], "affected")
        self.assertTrue(seen["commands"] and all(entry["partial"] for entry in seen["commands"]), seen)


if __name__ == "__main__":
    unittest.main()

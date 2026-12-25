"""0.16.0: one controller at a time (`pk takeover`), the list of agents and checkpoints (`pk agent`), stale notes."""
import _paths  # noqa: F401  (must come first: puts kit/scripts/ on sys.path)
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import agents
import control
import ctlstate
import handoff
import hook
import land
import pk
import progress
import takeover
import tracker
from common import KitError, write_json
from test_progress import T1, T2, T4, ProgressBase, status_record
from test_worktree import commit_all, sh
import worktree

SESSION = next(iter(hook.SESSION_ENV.values()))
PK = Path(pk.__file__).resolve()
OLD, NEW = "11111111-aaaa", "22222222-bbbb"


class Base(ProgressBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.be(OLD)

    def be(self, session="", name=""):
        for key, value in ((SESSION, session), (control.NAME_ENV, name)):
            os.environ.pop(key, None)  # ProgressBase restores the environment
            if value:
                os.environ[key] = value

    def pk(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pk.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        code, out, err = self.pk(*argv)
        self.assertEqual(code, 0, err)
        return out

    def refused(self, *argv):
        code, out, err = self.pk(*argv)
        self.assertEqual(code, 1, out)
        return err

    def section(self, text, title):
        part = text.split(f"## {title}", 1)[1].split("\n## ", 1)[0]
        return part.split("\n", 1)[1].strip()


class ControlTests(Base):
    def test_without_a_claim_every_caller_works_as_before(self):
        self.be()
        self.ok("followups", "add", "--area", "a", "--item", "b")
        self.assertIsNone(control.read(self.root))

    def test_a_second_controller_is_refused_and_changes_nothing(self):
        self.ok("takeover")
        self.be(NEW)
        before = (self.root / ctlstate.STATE_FILE).read_bytes()
        err = self.refused("followups", "add", "--area", "a", "--item", "b")
        self.assertIn(OLD[:8], err)
        self.assertIn("pk takeover --from 11111111", err)
        self.assertEqual((self.root / ctlstate.STATE_FILE).read_bytes(), before)

    def test_a_caller_nothing_identifies_is_refused_and_told_the_name_to_set(self):
        self.be(name="desk")
        self.ok("takeover")
        self.be()
        self.assertIn("PK_CONTROLLER=desk", self.refused("followups", "add", "--area", "a", "--item", "b"))
        self.be(name="desk")
        self.ok("followups", "add", "--area", "a", "--item", "b")

    def test_takeover_needs_the_holders_name_and_the_old_controller_is_told_to_stop(self):
        self.ok("takeover")
        self.be(NEW)
        self.assertIn("--from 11111111", self.refused("takeover"))
        self.assertIn("held by 11111111", self.refused("takeover", "--from", "somebody"))
        self.assertIn("taken over from 11111111", self.ok("takeover", "--from", "11111111"))
        self.ok("followups", "add", "--area", "a", "--item", "b")
        self.be(OLD)
        self.assertIn("control passed from you to 22222222", self.refused("followups", "add", "--area", "a", "--item",
                                                                         "c"))

    def test_the_claim_is_shared_by_every_worktree(self):
        self.ok("takeover")
        path = worktree.new(self.root, T1)
        self.be(NEW)
        os.chdir(path)
        self.assertIn("controls this program", self.refused("adhoc", "add", "--title", "x"))

    def test_release_leaves_control_free(self):
        self.ok("takeover")
        self.be(NEW)
        self.assertIn("only the holder", self.refused("takeover", "--release"))
        self.be(OLD)
        self.ok("takeover", "--release")
        self.be(NEW)
        self.ok("takeover")

    def test_a_name_given_once_stays_and_either_mark_is_enough(self):
        self.ok("takeover", "--as", "first")
        self.ok("takeover")
        self.assertEqual((control.read(self.root)["name"], control.read(self.root)["session"]), ("first", OLD))
        self.be(name="first")
        self.ok("followups", "add", "--area", "a", "--item", "b")
        self.be(OLD, "second")  # two names are two controllers, even in one session
        self.refused("followups", "add", "--area", "a", "--item", "b")

    def test_a_caller_without_a_session_must_name_itself(self):
        self.be()
        self.assertIn("--as NAME", self.refused("takeover"))
        self.assertIn("Set PK_CONTROLLER=desk", self.ok("takeover", "--as", "desk"))
        self.assertIn("up to 64", self.refused("takeover", "--as", "a b"))

    def test_show_claims_nothing(self):
        self.assertIn("Control: nobody", self.ok("takeover", "--show"))
        self.assertIsNone(control.read(self.root))
        self.assertFalse(agents.folder(self.root).exists())

    def test_only_one_of_many_wins_a_free_claim(self):
        def one(number):
            env = {**os.environ, SESSION: f"{number}-session"}
            return subprocess.run([sys.executable, "-B", str(PK), "takeover"], cwd=self.root, env=env,
                                  capture_output=True).returncode
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sorted(pool.map(one, range(6))), [0, 1, 1, 1, 1, 1])

    def test_a_guarded_command_refreshes_the_last_activity(self):
        self.ok("takeover")
        path = control.common_dir(self.root) / control.CLAIM
        write_json(path, {**control.read(self.root), "seen_at": "2026-01-01T00:00:00Z"})
        self.ok("followups", "list")
        self.assertEqual(control.read(self.root)["seen_at"], "2026-01-01T00:00:00Z")
        self.ok("followups", "add", "--area", "a", "--item", "b")
        self.assertNotEqual(control.read(self.root)["seen_at"], "2026-01-01T00:00:00Z")

    def test_which_commands_are_the_controllers(self):
        parser = pk.build_parser()
        for wanted, lines in (
                (True, ("record --ruling x", "progress", f"merge {T1}", "integrate start r A", "integrate close r",
                        f"status set {T1} in_progress --role controller", f"status reopen {T1} --reason x",
                        "rulings add --role controller --question q --decision d", f"worktree new {T1}",
                        f"worktree finish {T1}", "handoff update", "adhoc add --title x", "followups close F-0001 "
                        "--reason x")),
                (False, (f"merge check {T1}", "integrate check r", f"status set {T1} done --role qa",
                         f"status show {T1}", "status list", "handoff check", "followups list", "adhoc list",
                         f"worktree review {T1}", "worktree list", f"agent start {T1} --role qa", "takeover",
                         f"gate handback {T1} --branch task/{T1}", "drift"))):
            for line in lines:
                self.assertEqual(control.guarded(parser.parse_args(line.split())), wanted, line)
        for name, (attribute, actions) in control.GUARDED.items():  # a renamed action must not slip past the guard
            sub = next(a for a in parser._actions if a.dest == "command").choices[name]
            if attribute:
                action = next(a for a in sub._actions if a.dest == attribute)
                self.assertLessEqual(set(actions), set(action.choices), name)

    def test_the_stop_hook_leaves_another_session_alone(self):
        self.state_commit(T1, "in_progress")  # the progress docs are now behind
        adapter = hook.ADAPTERS[0]

        def stop(session):
            out = io.StringIO()
            with mock.patch.object(hook, "_payload", return_value={"session_id": session}), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(hook.stop_check(adapter), 0)
            return out.getvalue()
        self.be()
        self.assertIn('"block"', stop(NEW))  # no claim: as before
        self.be(OLD)
        self.ok("takeover")
        self.be()
        self.assertIn('"block"', stop(OLD))
        self.assertEqual(stop(NEW), "")

    def test_a_damaged_claim_is_refused_not_ignored(self):
        (control.common_dir(self.root) / control.CLAIM).write_text("[]")
        self.assertIn("not a controller claim", self.refused("followups", "add", "--area", "a", "--item", "b"))


class AgentTests(Base):
    def start(self, *more, task=T1, role="implementer"):
        return self.ok("agent", "start", task, "--role", role, *more).splitlines()[0]

    def test_start_finds_the_worktree_and_keeps_the_dispatch(self):
        path = worktree.new(self.root, T1)
        brief = self.write("scratch.md", "build the thing\n")
        out = self.ok("agent", "start", T1, "--role", "implementer", "--brief", str(brief), "--agent", "a1")
        name = f"{T1}-implementer-1"
        self.assertEqual(out.splitlines()[0], name)
        self.assertIn(f"agent checkpoint {name}", out)
        brief.unlink()
        entry = agents.open_entries(self.root)[0]
        self.assertEqual((entry["worktree"], entry["agent"], entry["session"]), (str(path.resolve()), "a1", OLD))
        self.assertEqual(agents.brief_path(self.root, entry).read_text(), "build the thing\n")
        self.assertEqual(sh(self.root, "git", "status", "--porcelain"), "")

    def test_a_checkpoint_from_the_worktree_says_what_changed_since(self):
        path = worktree.new(self.root, T1)
        name = self.start()
        os.chdir(path)
        (path / "half.txt").write_text("half\n")
        self.ok("agent", "checkpoint", name, "--done", "tests written", "--next", "write the parser", "--failed",
                "regex approach", "--output", "run.log")
        sh(path, "git", "add", "half.txt")
        sh(path, "git", "commit", "-q", "-m", "half")
        (path / "more.txt").write_text("more\n")
        shown = self.ok("agent", "show", name)
        for text in ("done: tests written", "next: write the parser", "failed: regex approach", "with 1 uncommitted",
                     "1 commit(s) since the last checkpoint", "1 uncommitted file(s)", str(path / "run.log"),
                     "this session started it"):
            self.assertIn(text, shown)

    def test_two_agents_never_share_a_worktree(self):
        worktree.new(self.root, T1)
        first = self.start()
        err = self.refused("agent", "start", T1, "--role", "fixer")
        self.assertIn(f"--replaces {first}", err)
        other = self.start(task=T2, role="qa")
        self.assertIn("never share", self.refused("agent", "set", other, "--worktree", str(self.root / ".worktrees" /
                                                                                         T1.lower())))
        self.assertEqual(len(agents.open_entries(self.root)), 2)

    def test_a_replacement_inherits_and_the_old_agent_is_told_to_stop(self):
        path = worktree.new(self.root, T1)
        first = self.start("--brief", str(self.write("b.md", "the dispatch\n")), "--output", "old.log")
        self.be(NEW)
        out = self.ok("agent", "start", T1, "--role", "implementer", "--replaces", first)
        second = out.splitlines()[0]
        self.assertEqual(second, f"{T1}-implementer-2")
        self.assertIn(f"agent show {first}", out)
        entry = agents.open_entries(self.root)[0]
        self.assertEqual((entry["name"], entry["worktree"]), (second, str(path.resolve())))
        self.assertTrue(entry["outputs"][0].endswith("old.log"))
        self.assertEqual(agents.brief_path(self.root, entry).read_text(), "the dispatch\n")
        self.assertIn(f"replaced by {second}: stop now",
                      self.refused("agent", "checkpoint", first, "--done", "x", "--next", "y"))
        self.assertIn("the dispatch", agents.brief_path(self.root, agents._find(self.root, first)[1]).read_text())
        self.assertIn("already", self.refused("agent", "start", T1, "--role", "implementer", "--replaces", first))

    def test_a_replacement_works_after_the_old_entry_ended_and_its_worktree_went(self):
        path = worktree.new(self.root, T1)
        first = self.start()
        self.ok("agent", "end", first, "--result", "failed", "--note", "usage limit")
        self.assertIn("has ended (failed)", self.refused("agent", "checkpoint", first, "--done", "x", "--next", "y"))
        sh(self.root, "git", "worktree", "remove", str(path))
        self.ok("agent", "start", T1, "--role", "implementer", "--replaces", first)
        self.assertEqual(agents.open_entries(self.root)[0]["worktree"], "")

    def test_names_are_never_reused(self):
        first = self.start(role="qa")
        self.ok("agent", "end", first, "--result", "done")
        self.assertEqual(self.start(role="qa"), f"{T1}-qa-2")

    def test_wrong_input_is_refused_before_anything_is_written(self):
        for argv, text in ((("start", "../x", "--role", "qa"), "task"),
                           (("start", T1, "--role", "Q A"), "role"),
                           (("start", T1, "--role", "qa", "--worktree", "/"), "not a worktree"),
                           (("start", T1, "--role", "qa", "--replaces", "nope-1"), "no agent"),
                           (("start", T1, "--role", "qa", "--brief", "gone.md"), "cannot read"),
                           (("show", "../../config"), "no agent")):
            self.assertIn(text, self.refused("agent", *argv).lower().replace("task id", "task"))
        self.assertEqual(agents.open_entries(self.root), [])
        name = self.start(role="qa")
        self.assertIn("--done needs text", self.refused("agent", "checkpoint", name, "--done", " ", "--next", "y"))
        self.assertIn("under 600", self.refused("agent", "checkpoint", name, "--done", "x" * 601, "--next", "y"))

    def test_agents_write_while_another_controller_holds_control(self):
        name = self.start(role="qa")
        self.be(NEW)
        self.ok("takeover")
        self.be(OLD)
        self.ok("agent", "checkpoint", name, "--done", "x", "--next", "y")

    def test_checkpoints_written_at_once_are_all_kept(self):
        name = self.start(role="qa")

        def one(number):
            return subprocess.run([sys.executable, "-B", str(PK), "agent", "checkpoint", name, "--done", str(number),
                                   "--next", "n"], cwd=self.root, capture_output=True).returncode
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(set(pool.map(one, range(8))), {0})
        kept = agents.open_entries(self.root)[0]["checkpoints"]
        self.assertEqual(sorted(item["done"] for item in kept), [str(n) for n in range(8)])

    def test_a_read_and_its_write_are_one_step(self):
        name = self.start(role="qa")
        real = agents.write_json

        def slowly(path, data):
            time.sleep(0.03)  # wide enough that writers without the lock lose each other's checkpoints
            real(path, data)
        with mock.patch.object(agents, "write_json", slowly), ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda n: agents.checkpoint(self.root, name, str(n), "n"), range(6)))
        self.assertEqual(len(agents.open_entries(self.root)[0]["checkpoints"]), 6)

    def test_the_status_note_and_the_lists(self):
        self.assertIn("status of " + T1 + " is not_started", self.ok("agent", "start", T1, "--role", "qa"))
        self.state_commit(T1, "in_progress")
        self.assertNotIn("note:", self.ok("agent", "start", T1, "--role", "qa"))
        self.ok("agent", "end", f"{T1}-qa-1", "--result", "stopped")
        self.assertEqual(self.ok("agent", "list").splitlines()[0], "1 open agent(s)")
        self.assertIn("stopped", self.ok("agent", "list", "--all"))
        self.assertEqual(len(json.loads(self.ok("agent", "list", "--all", "--json"))), 2)

    def test_a_merge_ends_the_agents_of_its_task_only(self):
        self.start(role="qa")
        other = self.start(task=T2, role="qa")
        self.assertEqual(land.agents.end_task(self.root, T1), [f"{T1}-qa-1"])
        self.assertEqual([entry["name"] for entry in agents.open_entries(self.root)], [other])
        self.assertEqual(agents.end_task(self.root, T4), [])


class ReportTests(Base):
    def test_a_session_dies_and_another_goes_on(self):
        path = worktree.new(self.root, T1)
        self.state_commit(T1, "in_progress")
        self.ok("takeover")
        name = self.ok("agent", "start", T1, "--role", "implementer", "--agent", "a1").splitlines()[0]
        self.ok("agent", "checkpoint", name, "--done", "schema", "--next", "the reader")
        (path / "half.txt").write_text("half\n")
        self.assertIn("resume: this session started it (a1)", self.ok("takeover"))
        self.be(NEW)
        out = self.ok("takeover", "--from", "11111111")
        part = self.section(out, "Open agents (1)")
        self.assertIn("next: the reader", part)
        self.assertIn("1 uncommitted file(s)", part)
        self.assertIn(f"replace: pk agent start {T1} --role implementer --replaces {name}", part)
        self.assertEqual(self.section(out, "In flight, no agent listed"), "none")
        self.assertEqual(self.section(out, "Worktrees to look at"), "none")
        self.ok("agent", "start", T1, "--role", "implementer", "--replaces", name)
        self.assertIn("resume", self.ok("takeover"))

    def test_work_without_an_agent_is_named(self):
        path = worktree.new(self.root, T1)
        (path / "half.txt").write_text("half\n")
        self.state_commit(T1, "in_progress")
        self.state_commit(T2, "done")
        out = self.ok("takeover", "--show")
        self.assertEqual(self.section(out, "In flight, no agent listed"), f"{T1} (in_progress)")
        self.assertIn("uncommitted changes", self.section(out, "Worktrees to look at"))

    def test_an_agent_of_a_finished_task_is_to_be_ended(self):
        name = self.ok("agent", "start", T1, "--role", "qa").splitlines()[0]
        self.state_commit(T1, "done")
        self.assertIn(f"pk agent end {name}", self.ok("takeover", "--show"))

    def test_a_running_command_is_listed_and_a_dead_one_is_not(self):
        import sweep
        live = sweep.record_child(self.root, os.getpid(), "gate step test", ["run", "suite"])
        self.addCleanup(sweep.drop_child, live)
        done = subprocess.Popen([sys.executable, "-c", ""])
        done.wait()
        self.addCleanup(sweep.drop_child, sweep.record_child(self.root, done.pid, "gone", ["x"]))
        part = self.section(self.ok("takeover", "--show"), "Still running here")
        self.assertIn("gate step test", part)
        self.assertNotIn("gone", part)

    def test_it_runs_only_in_the_main_checkout_and_changes_no_project_file(self):
        path = worktree.new(self.root, T1)
        self.ok("takeover")
        self.assertEqual(sh(self.root, "git", "status", "--porcelain"), "")
        os.chdir(path)
        self.assertIn("main checkout", self.refused("takeover"))


class StaleNoteTests(Base):
    def now(self, text):
        state = ctlstate.load(self.root)
        state["now"] = text
        ctlstate.save(self.root, state)

    def test_a_now_line_naming_only_finished_work_is_stale(self):
        write_json(self.root / "program/status" / f"{T1}.json", status_record(T1, "done"))
        self.now(f"{T1} implementer; suites")
        self.assertTrue(any("only finished work" in note and T1 in note for note in takeover.stale_notes(self.root)))
        self.now(f"{T1} merged, next {T2}")
        write_json(self.root / "program/status" / f"{T2}.json", status_record(T2, "in_progress"))
        self.assertFalse(any("Now line" in note for note in takeover.stale_notes(self.root)))
        self.now("")
        self.assertTrue(any("Now line is empty" in note for note in takeover.stale_notes(self.root)))

    def test_a_closed_ad_hoc_task_counts_as_finished(self):
        state = ctlstate.load(self.root)
        task = tracker.add_adhoc(state, "x")
        state["adhoc"][0]["state"] = "closed"
        state["now"] = f"{task} implementer"
        ctlstate.save(self.root, state)
        self.assertTrue(any(task in note for note in takeover.stale_notes(self.root)))

    def test_the_next_follow_up_number_is_checked_and_corrected(self):
        self.write("program/DASHBOARD.md", "# d\n\n- 2026-01-01: next follow-up F-0009\n\nnext follow-up F-0473.\n")
        commit_all(self.root, "docs")
        self.ok("followups", "add", "--area", "a", "--item", "b")
        notes = [note for note in takeover.stale_notes(self.root) if "F-0473" in note]
        self.assertEqual(len(notes), 1)
        self.assertIn("program/DASHBOARD.md:5", notes[0])
        self.ok("progress")
        text = (self.root / "program/DASHBOARD.md").read_text()
        self.assertIn("\nnext follow-up F-0002.", text)
        self.assertIn("- 2026-01-01: next follow-up F-0009", text)  # history keeps what it said
        self.assertFalse(any("next follow-up" in note for note in takeover.stale_notes(self.root)))

    def test_a_stale_hand_off_and_docs_behind_state_are_named(self):
        self.now(f"{T1} next")
        handoff.update(self.root)
        self.docs_commit()
        self.assertEqual(takeover.stale_notes(self.root), [])
        self.state_commit(T1, "in_progress")
        notes = "\n".join(takeover.stale_notes(self.root))
        self.assertIn("hand-off: program/HANDOFF.md is stale", notes)
        self.assertIn("progress docs behind state", notes)


if __name__ == "__main__":
    unittest.main()

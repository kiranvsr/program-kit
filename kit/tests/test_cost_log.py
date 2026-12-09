"""0.12.0: the structured cost log. Schema 2 lines, exact numbers from an agent transcript, resumes and the merge-time
queue handled by the kit, the budget meter, the schema 2 report and the one-time migration. Every line written by
0.4 to 0.11 still reads and reports as before. Transcripts here are small and synthetic."""
import _paths  # noqa: F401  (must come first: puts kit/scripts on sys.path)
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

import cost
import dashboard
import lock
import transcript
from common import KitError, write_yaml
from test_cost_expected import ExpectedRowsBase
from test_tracker import TID

T2 = "P1-M01-S01-T02"
KIT = Path(__file__).resolve().parent.parent
OLD = {"at": "2026-10-01T00:00:00Z", "task": TID, "role": "qa", "agent": "qa", "model": "large", "tokens": 100,
       "tool_calls": 2, "seconds": 3, "resume": False}
MODELS = [{"id": "vendor-large-5", "class": "A", "aliases": ["large", "Large 5"]},
          {"id": "vendor-small-5", "class": "C", "aliases": ["small"]}]
PRICES = {"as_of": "2026-12-01", "models": {"vendor-large-5": {"input": 10, "cache_read": 1, "cache_write": 12,
                                                               "output": 50}}}


def usage(inp, write, read, out):
    return {"input_tokens": inp, "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
            "output_tokens": out, "service_tier": "standard"}


def assistant(request, message, when, parts, blocks=("text",)):
    content = [{"type": kind, "id": f"{message}-{n}"} if kind == "tool_use" else {"type": kind, "text": "secret words"}
               for n, kind in enumerate(blocks)]
    return {"type": "assistant", "requestId": request, "timestamp": when,
            "message": {"id": message, "role": "assistant", "content": content, "usage": usage(*parts)}}


def lines_of(*entries) -> str:
    return "".join(json.dumps(entry) + "\n" for entry in entries)


# Two responses; the first is written on three lines (one per content block) with the same usage, as the harness does.
FIRST_RUN = [
    {"type": "user", "timestamp": "2026-12-09T10:00:00.000Z", "message": {"role": "user", "content": "do it"}},
    assistant("req_1", "msg_1", "2026-12-09T10:00:05.000Z", (3, 1000, 0, 50), ("text",)),
    assistant("req_1", "msg_1", "2026-12-09T10:00:05.100Z", (3, 1000, 0, 50), ("tool_use",)),
    assistant("req_1", "msg_1", "2026-12-09T10:00:05.200Z", (3, 1000, 0, 50), ("tool_use",)),
    {"type": "user", "timestamp": "2026-12-09T10:00:09.000Z", "message": {"role": "user", "content": [
        {"type": "tool_result", "content": "secret output"}]}},
    assistant("req_2", "msg_2", "2026-12-09T10:01:40.000Z", (2, 200, 1000, 80), ("text",)),
]
# 1282 = 2 + 200 + 1000 + 80 (the last response); parts sum each response once: 5, 1000, 1200, 130.
SECOND_RUN = [
    {"type": "user", "timestamp": "2026-12-09T11:00:00.000Z", "message": {"role": "user", "content": "fix it"}},
    assistant(None, "msg_3", "2026-12-09T11:00:30.000Z", (1, 300, 1280, 40), ("tool_use",)),
]


class CostLogBase(ExpectedRowsBase):
    def config(self, **section):
        write_yaml(self.root / "program" / "checks.yaml", {"cost": section})

    def add(self, *argv):
        return self.cli("cost", "cost", "add", *argv)

    def last(self):
        return cost.read(self.root)[-1]

    def transcript(self, *entries, name="agent-a1.jsonl"):
        path = self.root.parent / name
        path.write_text(lines_of(*entries), encoding="utf-8")
        return path


class SchemaTwoTests(CostLogBase):
    """Item 1: `pk cost add` writes schema 2 lines."""

    def test_a_line_carries_tier_canonical_model_class_executor_parts_and_cost(self):
        self.status(TID, state="in_progress", tier="standard")
        self.config(models=MODELS, prices=PRICES, executor="agent-cli")
        code, out, err = self.add("--task", TID, "--role", "implementer", "--model", "Large  5", "--tokens", "1000",
                                  "--token-parts", "10,600,300,90", "--phase", "build", "--result", "handback",
                                  "--stop", "done")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"cost: {TID} implementer (vendor-large-5) 1000 tokens\n")
        row = self.last()
        self.assertEqual({k: row[k] for k in ("schema", "tier", "model", "model_given", "class", "executor",
                                              "token_parts", "phase", "round", "result", "stop_reason")},
                         {"schema": 2, "tier": "standard", "model": "vendor-large-5", "model_given": "Large 5",
                          "class": "A", "executor": "agent-cli", "phase": "build", "round": 1, "result": "handback",
                          "stop_reason": "done",
                          "token_parts": {"input": 10, "cache_read": 600, "cache_write": 300, "output": 90}})
        # (10*10 + 600*1 + 300*12 + 90*50) / 1e6
        self.assertEqual((row["cost_usd"], row["price_table"], row["cost_basis"]), (0.0088, "prices-2026-12-01",
                                                                                   "parts"))
        self.assertEqual(row["tokens"], 1000)  # the total stays an integer, so old readers work

    def test_total_only_cost_no_price_no_cost_and_items_carry_no_tier(self):
        self.status(TID, tier="full")
        self.config(models=MODELS, prices=PRICES)
        self.add("--task", TID, "--role", "qa", "--model", "large", "--tokens", "2000")
        row = self.last()
        self.assertEqual((row["cost_usd"], row["cost_basis"], row["tier"]), (0.02, "total_only", "full"))
        self.assertEqual((row["model"], row["model_given"]), ("vendor-large-5", "large"))
        self.assertEqual(row["executor"], cost.DEFAULT_EXECUTOR)
        self.add("--task", TID, "--role", "qa", "--model", "small", "--tokens", "5")
        self.assertFalse({"cost_usd", "price_table", "cost_basis"} & set(self.last()))
        self.add("--item", "RI-07", "--category", "research", "--role", "researcher", "--model", "small",
                 "--tokens", "5", "--executor", "other-tool")
        self.assertNotIn("tier", self.last())
        self.assertEqual(self.last()["executor"], "other-tool")

    def test_an_unknown_model_is_refused_unless_allowed_and_any_name_goes_without_a_table(self):
        self.config(models=MODELS)
        code, _, err = self.add("--task", TID, "--role", "qa", "--model", "mystery", "--tokens", "1")
        self.assertEqual(code, 1)
        self.assertIn("model 'mystery' is not in cost.models", err)
        self.assertFalse((self.root / cost.COST_FILE).exists())
        self.assertEqual(self.add("--task", TID, "--role", "qa", "--model", "mystery", "--tokens", "1",
                                  "--allow-unknown-model")[0], 0)
        self.assertEqual((self.last()["model"], "class" in self.last()), ("mystery", False))
        (self.root / "program" / "checks.yaml").unlink()
        self.assertEqual(self.add("--task", TID, "--role", "qa", "--model", "anything", "--tokens", "1")[0], 0)

    def test_round_counts_earlier_lines_of_the_same_task_role_and_phase(self):
        for phase in ("qa", "qa", "recheck", "qa"):
            self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "1", "--phase", phase)
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--tokens", "1", "--phase", "qa")
        self.assertEqual([r["round"] for r in cost.read(self.root)], [1, 2, 1, 3, 1])

    def test_budget_from_the_flag_or_the_brief_line_and_the_brief_reference(self):
        brief = self.root / "program" / "tasks" / TID / "brief.md"
        brief.parent.mkdir(parents=True)
        brief.write_text("# Brief\n\n- Budget: about 1,200k tokens. Past it, stop.\n", encoding="utf-8")
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--tokens", "1300000", "--brief", str(brief))
        row = self.last()
        self.assertEqual((row["budget"], row["over_budget"]), (1_200_000, True))
        self.assertEqual(row["brief"]["path"], f"program/tasks/{TID}/brief.md")
        self.assertRegex(row["brief"]["sha256"], r"\A[0-9a-f]{64}\Z")
        outside = self.root.parent / "outside-brief.md"
        outside.write_text("Budget: 50k tokens\n", encoding="utf-8")
        code, out, _ = self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "10", "--brief",
                                str(outside), "--budget", "5")
        self.assertIn("over budget: 10 tokens of 5", out)
        self.assertEqual((self.last()["brief"]["path"], self.last()["budget"]), ("outside-brief.md", 5))
        self.assertEqual(cost.brief_budget(outside), 50_000)

    def test_bad_values_are_refused_by_name(self):
        for argv, needle in ((("--result", "maybe"), "--result 'maybe'"), (("--stop", "tired"), "--stop 'tired'"),
                             (("--phase", "two words"), "--phase"), (("--token-parts", "1,2"), "--token-parts")):
            with self.subTest(argv=argv):
                code, _, err = self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "1", *argv)
                self.assertEqual(code, 1)
                self.assertIn(needle, err)
        self.assertFalse((self.root / cost.COST_FILE).exists())
        for section, needle in (({"models": [{"id": "x", "class": "E"}]}, "class must be one of"),
                                ({"models": [{"id": "x", "class": "A", "aliases": ["y"]},
                                             {"id": "z", "class": "B", "aliases": ["y"]}]}, "already names x"),
                                ({"prices": {"as_of": "soon", "models": {}}}, "as_of"),
                                ({"models": MODELS, "prices": dict(PRICES, models={"other": PRICES["models"][
                                    "vendor-large-5"]})}, "not an id of cost.models"),
                                ({"prices": {"as_of": "2026-12-01", "models": {"x": {"input": 1}}}}, "must give")):
            with self.subTest(section=section), self.assertRaisesRegex(KitError, needle):
                cost.parse_config(section)

    def test_old_lines_still_read_and_report_as_before(self):
        (self.root / cost.COST_FILE).write_text(json.dumps(OLD) + "\n" + json.dumps(dict(OLD, tools=1)) + "\n")
        _, before, _ = self.cli("cost", "cost", "report")
        self.assertEqual(before, f"{TID}\t200 tokens\t4 tool calls\t6 s\t2 run(s)\n")
        self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "1")
        self.assertEqual(cost.read(self.root)[:2], [OLD, dict(OLD, tools=1)])
        _, after, _ = self.cli("cost", "cost", "report")
        self.assertEqual(after, f"{TID}\t201 tokens\t4 tool calls\t6 s\t3 run(s)\n")


class TranscriptTests(CostLogBase):
    """Item 2: exact numbers from the transcript, each response counted once."""

    def test_the_tally_counts_each_response_once_and_takes_the_last_response_as_the_total(self):
        tally = transcript.read(self.transcript(*FIRST_RUN))
        self.assertEqual(tally.tokens, 1282)
        self.assertEqual(tally.parts, {"input": 5, "cache_read": 1000, "cache_write": 1200, "output": 130})
        self.assertEqual((tally.tool_calls, tally.seconds), (2, 100))

    def test_add_from_a_transcript_writes_the_numbers_and_never_prints_its_text(self):
        path = self.transcript(*FIRST_RUN)
        code, out, err = self.add("--task", TID, "--role", "implementer", "--model", "m", "--from-transcript",
                                  str(path))
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("secret", out)
        row = self.last()
        self.assertEqual((row["tokens"], row["tool_calls"], row["seconds"], row["resume"]), (1282, 2, 100, False))
        self.assertEqual((row["tokens_basis"], row["transcript"]), ("last_response", "agent-a1.jsonl"))
        self.assertEqual(row["token_parts"]["cache_write"], 1200)
        self.assertNotIn("secret", (self.root / cost.COST_FILE).read_text())

    def test_a_file_without_usage_and_a_second_source_are_refused(self):
        empty = self.transcript({"type": "user", "message": {"content": "x"}}, name="empty.jsonl")
        code, _, err = self.add("--task", TID, "--role", "qa", "--model", "m", "--from-transcript", str(empty))
        self.assertEqual(code, 1)
        self.assertIn("no assistant line with usage", err)
        path = self.transcript(*FIRST_RUN)
        code, _, err = self.add("--task", TID, "--role", "qa", "--model", "m", "--from-transcript", str(path),
                                "--tokens", "5")
        self.assertIn("not --tokens and --from-transcript", err)
        self.assertFalse((self.root / cost.COST_FILE).exists())


class ResumeTests(CostLogBase):
    """Item 3: a cumulative count, or a resumed agent's transcript, becomes this run's difference."""

    def test_cumulative_counts_subtract_the_agents_earlier_lines(self):
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--tokens", "1000",
                 "--token-parts", "1,600,300,99")
        code, out, _ = self.add("--task", TID, "--role", "implementer", "--model", "m", "--cumulative", "1500",
                                "--token-parts", "2,900,450,148")
        self.assertEqual(code, 0)
        self.assertIn("resume: logged the difference, 500 tokens", out)
        row = self.last()
        self.assertEqual((row["tokens"], row["resume"], row["token_parts"]),
                         (500, True, {"input": 1, "cache_read": 300, "cache_write": 150, "output": 49}))
        self.add("--task", T2, "--role", "implementer", "--model", "m", "--cumulative", "40", "--allow-unknown")
        self.assertEqual((self.last()["tokens"], self.last()["resume"]), (40, False))  # another task: no subtraction

    def test_a_count_below_what_is_logged_is_refused(self):
        self.add("--task", TID, "--role", "qa", "--agent", "qa-1", "--model", "m", "--tokens", "1000")
        code, _, err = self.add("--task", TID, "--role", "qa", "--agent", "qa-1", "--model", "m", "--cumulative",
                                "900")
        self.assertEqual(code, 1)
        self.assertIn("below the 1000 tokens already logged", err)
        self.assertEqual(len(cost.read(self.root)), 1)

    def test_a_resumed_transcript_logs_the_difference_and_another_transcript_is_another_session(self):
        first = self.transcript(*FIRST_RUN)
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--from-transcript", str(first))
        logged = cost.read(self.root)[0]
        lines = cost.read(self.root)
        lines[0]["at"] = "2026-12-09T10:30:00Z"  # logged after the first run ended
        (self.root / cost.COST_FILE).write_text(json.dumps(lines[0], sort_keys=True) + "\n")
        resumed = self.transcript(*FIRST_RUN, *SECOND_RUN)
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--from-transcript", str(resumed))
        row = self.last()
        self.assertEqual(row["tokens"], 1621 - logged["tokens"])
        self.assertEqual(row["token_parts"], {"input": 1, "cache_read": 1280, "cache_write": 300, "output": 40})
        self.assertEqual((row["tool_calls"], row["seconds"], row["resume"]), (1, 30, True))
        other = self.transcript(*SECOND_RUN, name="agent-b2.jsonl")
        self.add("--task", TID, "--role", "implementer", "--model", "m", "--from-transcript", str(other))
        self.assertEqual((self.last()["tokens"], self.last()["resume"]), (1621, False))


class QueueTests(CostLogBase):
    """Item 4: lines logged while a merge runs wait in the queue; `pk cost flush` moves them after it."""

    def test_queue_then_flush_in_order(self):
        self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "1")
        before = (self.root / cost.COST_FILE).read_bytes()
        code, out, _ = self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "2", "--queue")
        self.assertEqual(out, f"cost (queued): {TID} qa (m) 2 tokens\n")
        self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "3", "--queue", "--phase", "x")
        self.assertEqual((self.root / cost.COST_FILE).read_bytes(), before)
        self.assertEqual([r["tokens"] for r in cost.read_queue(self.root)], [2, 3])
        self.assertEqual(self.cli("cost", "cost", "flush"), (0, f"flushed: 2 queued line(s) appended to "
                                                                f"{cost.COST_FILE}\n", ""))
        self.assertEqual([r["tokens"] for r in cost.read(self.root)], [1, 2, 3])
        self.assertEqual(cost.read_queue(self.root), [])
        self.assertEqual(self.cli("cost", "cost", "flush")[1], "the cost queue is empty\n")

    def test_flush_is_refused_while_a_merge_holds_its_lock(self):
        self.add("--task", TID, "--role", "qa", "--model", "m", "--tokens", "2", "--queue")
        with lock.held("pk merge X", name=cost.MERGE_LOCK, cwd=self.root, signals=False):
            code, _, err = self.cli("cost", "cost", "flush")
        self.assertEqual(code, 1)
        self.assertIn("a merge is running", err)
        self.assertEqual(len(cost.read_queue(self.root)), 1)
        self.assertEqual(self.cli("cost", "cost", "flush")[0], 0)

    def test_the_queue_file_is_one_of_the_kits_ignore_lines(self):
        import common
        self.assertIn(cost.QUEUE_FILE, common.GITIGNORE_LINES)
        self.assertIn(cost.QUEUE_FILE, (KIT.parent / "install.sh").read_text())

    def test_pk_merge_holds_the_merge_lock(self):
        import land
        seen = []

        def fake(root, *args):
            seen.append(cost.merge_running(root))
            return ["merged"]

        from unittest import mock
        with mock.patch.object(land, "_merge", fake):
            self.assertEqual(land.merge(self.root, TID), ["merged"])
        self.assertIn("pk merge " + TID, seen[0])
        self.assertIsNone(cost.merge_running(self.root))


class WatchTests(CostLogBase):
    """Item 5: `pk cost watch` prints at 80% and 100% of the budget and the final total, then stops."""

    def test_lines_at_80_and_100_percent_and_the_final_total_when_the_process_ends(self):
        path = self.transcript(*FIRST_RUN)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        said = []
        self.assertEqual(transcript.watch(path, 1500, every=1, until_exit=dead.pid, out=said.append,
                                          sleep=lambda s: self.fail("slept")), 0)
        self.assertEqual(said, ["watch: 1282 tokens, past 80% of the budget of 1500",
                                "watch: final 1282 tokens (85% of the budget of 1500; process "
                                f"{dead.pid} ended)"])

    def test_it_follows_a_growing_file_and_stops_when_it_stops_growing(self):
        path = self.transcript(*FIRST_RUN[:4])
        later = lines_of(*FIRST_RUN[4:], *SECOND_RUN)
        now = [0.0]
        said, slept = [], []

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds
            if len(slept) == 1:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(later[:-20])  # a partial last line waits for the rest
            elif len(slept) == 2:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(later[-20:])

        transcript.watch(path, 1200, every=2, idle=4, out=said.append, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(said[0], "watch: 1053 tokens, past 80% of the budget of 1200")  # the first response
        self.assertEqual(said[1], "watch: 1282 tokens, past 100% of the budget of 1200")
        self.assertEqual(said[2], "watch: final 1621 tokens (135% of the budget of 1200; no growth for 4 s)")
        self.assertTrue(all(s >= 1 for s in slept))

    def test_no_busy_loop_and_the_command_runs_without_a_programme(self):
        with self.assertRaisesRegex(KitError, "1 second or more"):
            transcript.watch(Path("x"), 10, every=0.2)
        path = self.transcript(*FIRST_RUN)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        code, out, _ = self.cli("cost", "cost", "watch", str(path), "--budget", "100000", "--every", "1",
                                "--until-exit", str(dead.pid))
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("watch: final 1282 tokens (1% of the budget of 100000"), out)


class ReportTests(CostLogBase):
    """Item 6: the report adds the schema 2 figures, as text and as JSON, and the dashboard shows them."""

    def fill(self):
        self.status(TID, tier="standard")  # done
        self.status(T2, state="in_progress", tier="standard")
        self.config(models=MODELS, prices=PRICES)
        for task, role, tokens, phase, extra in (
                (TID, "implementer", 1000, "build", ("--budget", "900")),
                (TID, "qa", 200, "qa", ("--result", "reject")),
                (TID, "implementer", 300, "fix_round", ("--budget", "900", "--stop", "usage_limit")),
                (TID, "qa", 100, "recheck", ("--result", "accept")),
                (T2, "implementer", 500, "build", ()),
                (T2, "qa", 100, "qa", ("--result", "accept"))):
            self.add("--task", task, "--role", role, "--model", "large", "--tokens", str(tokens), "--phase", phase,
                     *extra)

    def test_text_report_keeps_the_task_lines_first_and_adds_the_figures(self):
        self.fill()
        _, out, _ = self.cli("cost", "cost", "report")
        lines = out.splitlines()
        self.assertEqual(lines[:2], [f"{TID}\t1600 tokens\t0 tool calls\t0 s\t4 run(s)",
                                     f"{T2}\t600 tokens\t0 tool calls\t0 s\t2 run(s)"])
        self.assertEqual(lines[3:], [
            "standard/A\t2 task(s)\t1 merged\t1600 tokens per merged task\t$0.02 per merged task\t18% rework\t0 s",
            "over budget: 1 of 2 line(s) with a budget (50%)",
            "usage-limit stops: 1",
            "first-try QA accept: 1 of 2 task(s) (50%)"])
        self.assertTrue(lines[2].startswith("schema 2: 6 line(s)"))

    def test_json_report(self):
        self.fill()
        code, out, _ = self.cli("cost", "cost", "report", "--json")
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(data["tasks"][TID]["tokens"], 1600)
        group = data["summary"]["groups"][0]
        self.assertEqual((group["tier"], group["class"], group["merged_tasks"], group["rework_share"]),
                         ("standard", "A", 1, round(400 / 2200, 4)))
        self.assertEqual(data["summary"]["qa_first_try"], {"tasks": 2, "accepted": 1, "rate": 0.5})

    def test_dashboard_shows_the_table(self):
        self.fill()
        page, _ = dashboard.render(self.root)
        self.assertIn("Tier / class", page)
        self.assertIn("standard / A", page)


class MigrateTests(CostLogBase):
    """Item 7: `pk cost migrate` brings every line to schema 2 once, dry run first."""

    def setUp(self):
        super().setUp()
        self.status(TID, tier="light")
        self.config(models=MODELS)
        old = [OLD, dict(OLD, model="vendor-small-5", resume=True, agent="qa"), dict(OLD, model="odd-one"),
               dict(OLD, task="RI-1", item="RI-1", category="research", model="small"),
               dict(OLD, task="P0-OLD", legacy_task=True, imported=True)]
        self.text = "".join(json.dumps(line) + "\n" for line in old)  # unsorted keys, as an adopted log may be
        (self.root / cost.COST_FILE).write_text(self.text)

    def test_dry_run_counts_and_writes_nothing(self):
        code, out, _ = self.cli("cost", "cost", "migrate")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "migrate: 5 line(s); 0 already schema 2; 5 to migrate",
            "models mapped: 4; unknown models: 1 line(s) (odd-one 1)",
            "tier filled: 3; resume lines marked resume_basis unknown: 1",
            "dry run: nothing written (pass --write to migrate)"])
        self.assertEqual((self.root / cost.COST_FILE).read_text(), self.text)

    def test_write_keeps_a_backup_the_order_and_every_key_and_is_idempotent(self):
        code, out, _ = self.cli("cost", "cost", "migrate", "--write")
        self.assertEqual(code, 0)
        self.assertIn("written: program/costs.jsonl", out)
        self.assertEqual((self.root / (cost.COST_FILE + ".bak")).read_text(), self.text)
        rows = cost.read(self.root)
        old = [json.loads(line) for line in self.text.splitlines()]
        self.assertEqual(len(rows), 5)
        for before, after in zip(old, rows):
            self.assertEqual({k: after[k] for k in before if k != "model"}, {k: v for k, v in before.items()
                                                                            if k != "model"})
            self.assertEqual((after["schema"], after["migrated"]), (2, True))
        self.assertEqual([(r["model"], r.get("model_given"), r.get("class")) for r in rows],
                         [("vendor-large-5", "large", "A"), ("vendor-small-5", None, "C"), ("odd-one", None, None),
                          ("vendor-small-5", "small", "C"), ("vendor-large-5", "large", "A")])
        self.assertEqual([r.get("tier") for r in rows], ["light", "light", "light", None, None])
        self.assertEqual([r.get("resume_basis") for r in rows], [None, "unknown", None, None, None])
        after = (self.root / cost.COST_FILE).read_bytes()
        code, out, _ = self.cli("cost", "cost", "migrate", "--write")
        self.assertIn("5 already schema 2; 0 to migrate", out)
        self.assertIn("nothing to write", out)
        self.assertEqual((self.root / cost.COST_FILE).read_bytes(), after)
        _, report, _ = self.cli("cost", "cost", "report")
        self.assertTrue(report.startswith(f"{TID}\t300 tokens\t6 tool calls\t9 s\t3 run(s)\n"), report)

    def test_an_existing_backup_is_never_overwritten(self):
        (self.root / (cost.COST_FILE + ".bak")).write_text("mine\n")
        code, _, err = self.cli("cost", "cost", "migrate", "--write")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual((self.root / cost.COST_FILE).read_text(), self.text)


class DocsTests(unittest.TestCase):
    maxDiff = 200

    """Item 8: the controller is told how to log costs with the new flags."""

    def test_controller_brief_and_execute_playbook_describe_the_new_logging(self):
        text = (KIT / "briefs" / "controller.md").read_text() + (KIT / "playbooks" / "08_execute.md").read_text()
        for needle in ("--from-transcript", "--queue", "pk cost flush", "Budget:", "--phase", "--result", "--stop",
                       "pk cost migrate"):
            self.assertIn(needle, text, msg=needle)  # never the whole text
        self.assertRegex(text, r"(?s)queue.{0,80}merge.{0,120}flush")


if __name__ == "__main__":
    unittest.main()

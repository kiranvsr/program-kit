#!/usr/bin/env python3
"""The gate runner: hand-back gate, merge check and gate claim documents (standard library only).

`handback` is the gate an implementer passes before independent QA; `merge_check` is the
controller's independent run before every merge: the guarded-file check, the SPEC, PLAN and review.md
identity check, then the build, the tests and the scans on the trial merge, so a branch whose implementer
skipped the hand-back gate still cannot reach main. `claims` and `validate_claims` keep
`program/claims/<GATE>/*.json` equal to a recomputation from `gates.yaml`, the latest results and acceptance
record of each task the gate names (read through each task's pointer `program/evidence/<ID>/latest.json`) and
`environments.yaml`.

Run it from the main checkout: the task worktree defaults to `<root>/.worktrees/<id lowercased>`.
`checks.yaml` (with its guarded files), the `Guarded edit:` lines in the task's SPEC and the PLAN commands
are all read from the primary branch, which is always `main` (`git show main:...`): no option names
another branch, so a task branch or a dirty main checkout cannot change the rules it is judged by. The
task's SPEC.md and PLAN.md, and the spec-QA record review.md, must be byte-identical to main's, and a task's
branch is `task/<ID>`. All three must be on main: a task dispatched without its review.md fails both gates.
The trial merge happens in a temporary worktree of main and never commits or touches the main checkout.
`binding` is QA's check that the task's latest results record is a true record of its `head`, read from git
objects only: the record is committed on the branch tip with the digest its pointer names, validates and passes the
lint, its `head` is an ancestor of the tip, every recorded input hash is the hash of the blob at `head`, and no
commit since the branch left main modified or deleted a record. Drift between `head` and the tip is reported,
never a failure: the record says what was verified at `head`, and that stays true.

Verification tiers. The tier of a task, whether it is on the fast path and the ruling that allowed it are read
from the task's status record on main (`git show main:program/status/<ID>.json`; none, or a record written
before tiers existed, means `full`), never from the branch. `full` and `standard` run every step above. A task
that is not `full` fails when its branch changes a full-tier path: the built-in ones (`kit/`, `program/checks.yaml`,
`program/gates.yaml`) or any path under `tiers.full_paths` of main's `checks.yaml`. A `light` task runs only the
build, the compile check and the scans, on paths under `tiers.light_paths`, and its merge check needs the
controller's `--inspected <sha>`; it produces no evidence and can never be `done`. A fast-path task is judged
by `program/tasks/<ID>/BRIEF.md` on main in place of SPEC, PLAN and review.md, and its ruling must be in main's
`program/rulings.md`. The fast path is refused for the full tier. A branch whose status record changes the
tier recorded on main fails the merge check.

Limits:
- A produce.py that hand-writes a well-formed record is not detectable by the gate; QA re-runs the
  evidence independently and uses `pk gate binding`.
- `binding` refuses an edited `head` or an edited input hash, but not a record rewritten consistently,
  appended under its new digest and pointed at; the merge check runs the tests and scans again whatever the record
  says.
- Files written to git-ignored paths are invisible to the clean-tree checks.
- Projects must git-ignore the bytecode and build output their commands write: the evidence step
  needs a clean tree, and a leftover untracked file fails it.
- Evidence is bound to the commit it was produced at. The gate leaves the new record and the updated
  task pointer `program/evidence/<ID>/latest.json` uncommitted in the task worktree (the only changes it allows).
  Commit both (the evidence commit) or remove the record and restore the pointer by exact path before a re-run.
- A task whose own inputs did not change since its latest record needs no new record: produce.py may append one,
  or leave the fresh record in place. Other tasks' records are never refreshed because a shared input changed.
- A failing step prints only the last TAIL_LINES lines of its output. From 0.7.6 (KF-77) its full output is kept on
  the machine that ran it, at `<git common dir>/pk-logs/<ID>/<stamp>-<step>.log` with a digest of its failure lines
  beside it, and one `kept log:` line after the tail names both (`keptlogs`). `pk merge` removes a task's kept logs;
  each keep removes those of tasks main says are done and those older than keptlogs.KEEP_DAYS (14) days.
- With `evidence.reuse_unchanged_code` (0.5.2, `reuse.py`) a record whose head has byte-identical code is copied
  for the new head instead of running the test step and produce.py; `reused_from` names it, so its commands are
  known to have run at that earlier head. `--no-reuse` runs everything.
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

import conflicts
import evidence as evidence_module
import ext
import keptlogs
import latework
import reuse as reuse_module
import rulings as rulings_module
import stack
import stale as stale_module
import stepmarks
import status as status_module
import store
import miniyaml
import outcome
from common import (KitError, drop_bom, find_root, git, read_json, read_text, read_yaml, run_argv, tracking,
                    utc_now, write_json)
from register import GATE_ID, GATE_SHAPE

MAIN = "main"  # the primary branch; fixed, so no caller can choose where the rules are read from
MAIN_REF = f"refs/heads/{MAIN}"  # where the rules are read: the branch, never a tag that is also named main


def _branch_ref(ref: str) -> str:
    """`ref`, with the bare primary branch name spelled as the branch (git resolves a tag named main first)."""
    return MAIN_REF if ref == MAIN else ref
CHECK_KEYS = ("build", "test", "scan", "compile_check", "extra_gate")
ALL_KEYS = CHECK_KEYS + ("parallel_steps", "guarded_files", "tiers", "drift", "evidence", "progress", "merge",
                         "research", "remote",  # drift, progress: `pk drift` only; research, remote: their commands (0.6.0)
                         "step_timeout", "lock", "e2e", "secret_scan",  # 0.6.1: KF-50, KF-52, KF-53, KF-21 and KF-55
                         "processes",  # 0.6.2, KF-60: pk sweep and pk drift's D9 only
                         "gate_runs",  # 0.8.0, KF-79: the outcome classes (timeout_patterns)
                         "cost",  # 0.8.0, KF-82: pk cost check only (check_since, expected)
                         "test_scope",  # 0.9.0: the affected-only test step
                         "early_review", "stacked_tasks")  # 0.15.0: `latework` and `stack`
TIMED_STEPS = ("build", "compile_check", "test", "scan", "extra_gate", "plan", "e2e")  # step_timeout's steps (0.6.1)
STEP_TIMEOUT_KEYS = ("default", *TIMED_STEPS, "scale")
SCALE_KEYS = ("steps", "margin", "floor", "cap")
E2E_KEYS = ("command", "paths", "specs", "timeout")
TIMES_FILE = "pk-step-seconds.json"  # in the git common dir: this machine's last measured step times (0.6.1)
MERGE_KEYS = ("union_files",)  # the `merge` section (0.6.0)
TIER_KEYS = ("full_paths", "light_paths", "light_ruling")
SCOPE_KEYS = ("mode", "affected", "always", "package_paths", "full_when", "full_tiers", "merge_check",  # 0.9.0
              "parts")  # 0.10.0
PARTS_KEYS = ("list", "run", "workers", "changed")  # test_scope.parts (0.10.0; changed 0.13.0)
PART_MARK = "{part}"
PARTS_LIST_SECONDS = 600  # the limit of test_scope.parts.list
SCOPE_MODES = ("full", "affected")
SCOPE_TIERS = ("full", "standard", "light")
BASE_MARK, ALWAYS_MARK = "{base}", "{always}"  # test_scope.affected's placeholders (0.9.0)
AFFECTED_TIMES = "test@affected"  # the step-times key of an affected test step, measured apart from the full suite
# The kit's own gates and the programme's extensions (0.7.0): always full-tier.
BUILTIN_FULL = ("kit/", "program/checks.yaml", "program/gates.yaml", *ext.PATHS)
# Guarded whatever checks.yaml says (0.7.0): the extension declaration and code. A `Guarded edit:` line allows them.
EXT_GUARDED = ext.PATHS
# Guarded whatever checks.yaml says (0.7.0): an adopted programme's record of adoption and its frozen history.
ALWAYS_GUARDED = ("program/adoption.yaml", "program/legacy/")
LIGHT_STEPS = ("build", "compile_check", "scan")
FAST_BRIEF_HEADINGS = ("## Scope", "## Assumptions checked", "## Decided (do not reopen)", "## Stop and report when")
STEP_TIMEOUT = evidence_module.STEP_TIMEOUT_FLOOR  # seconds per command; the evidence step's may be longer (0.5.5)
TAIL_LINES = 20
TAIL_PREFIX = "    | "
PLAN_SECTION = "## Exact Commands"
NOT_EVALUATED, EVIDENCED, BLOCKED = "not_evaluated", "evidenced", "blocked"
FIX_ON_MAIN = ("(task files stay on main: never edit program/tasks/<ID>/ on the task branch; a needed change goes in "
               "the hand-back, and the controller makes it on main and merges main into the branch)")

_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*\Z")
_EXPECT = re.compile(r"\s+#\s+expect\s+(\d+)\s*\Z")
_GUARDED = re.compile(r"Guarded edit:\s*(\S.*?)\s*\Z")
_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")  # every line break and terminal control character
_MISSING = object()


def _escape(match) -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def _show(value) -> str:
    """`value` as text with every control character (any line break included) rendered as a visible escape.

    Every value the gate interpolates into output or an error message passes through here, so nothing a branch,
    a file name or a command controls can start a new line.
    """
    return _CONTROL.sub(_escape, str(value))


def _out(text, stream=None) -> None:
    """The only way the gate writes a line: control characters are escaped and a line that would read
    as an `OK:` line is prefixed with `| `. The two real `OK:` lines come from `_print_ok` alone."""
    line = _show(text)
    if line.startswith("OK: "):
        line = "| " + line
    print(line, file=stream if stream is not None else sys.stdout)


def _print_ok(kind: str, branch, sha) -> None:
    """Print the final `OK:` line: nothing but a validated branch name and a 40-hex sha."""
    ending = {"handback": "passes the hand-back gate", "merge": "merges into main",
              "round": "passes the combined check"}[kind]
    if not (isinstance(branch, str) and _REF.match(branch) and isinstance(sha, str) and _HEX40.match(sha)):
        raise KitError("refusing to print an OK line for an unvalidated branch or sha")
    print(f"OK: {branch} {ending} at {sha}")


# --- checks.yaml -------------------------------------------------------------------

def _argv_lists(value, key: str) -> list[list[str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise KitError(f"checks.yaml: {_show(key)} must be a list of argv lists")
    commands = []
    for item in value:
        if not isinstance(item, list) or not item or not all(isinstance(part, str) and part for part in item):
            raise KitError(f"checks.yaml: every {_show(key)} command must be a non-empty argv list of strings, "
                           "not a shell string")
        commands.append(list(item))
    return commands


def _parse_tiers(value) -> dict:
    """`tiers` of checks.yaml as {full_paths: [str], light_paths: [str], light_ruling: str}; absent means none.

    An empty `full_paths` leaves every task on the full tier: the lower tiers are switched on by saying which
    paths are always full. `light_ruling` names the ruling that switched the light tier on.
    """
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: tiers must be a mapping of full_paths, light_paths and light_ruling")
    unknown = sorted(str(key) for key in value if key not in TIER_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: tiers: unknown key {_show(', '.join(unknown))} "
                       f"(expected {', '.join(TIER_KEYS)})")
    tiers: dict = {}
    for key in ("full_paths", "light_paths"):
        paths = value.get(key)
        if paths is None:
            paths = []
        if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
            raise KitError(f"checks.yaml: tiers.{key} must be a list of paths")
        tiers[key] = [_norm_guard(path) for path in paths]
    ruling = value.get("light_ruling")
    if ruling is None:
        ruling = ""
    if not isinstance(ruling, str) or (ruling and not re.match(r"R\d+\Z", ruling)):
        raise KitError("checks.yaml: tiers.light_ruling must name a ruling, R<n>")
    tiers["light_ruling"] = ruling
    return tiers


def _parse_merge(value) -> dict:
    """The `merge` section of checks.yaml (0.6.0) as {union_files: [str]}; absent means no file merges as a union.

    `union_files` lists paths, directories and globs (`_under` rules): a conflict in such a file is merged as the
    union of both sides' lines wherever the kit merges a task (`conflicts`), KF-38.
    """
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: merge must be a mapping of " + ", ".join(MERGE_KEYS))
    unknown = sorted(str(key) for key in value if key not in MERGE_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: merge: unknown key {_show(', '.join(unknown))} (expected {', '.join(MERGE_KEYS)})")
    union = value.get("union_files")
    if union is None:
        union = []
    if not isinstance(union, list) or not all(isinstance(path, str) and path for path in union):
        raise KitError("checks.yaml: merge.union_files must be a list of paths")
    return {"union_files": [_norm_guard(path) for path in union]}


def _seconds(value, what: str, least: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise KitError(f"checks.yaml: {what} must be a whole number of seconds, at least {least}")
    return value


def _parse_step_timeout(value) -> dict:
    """`step_timeout` (0.6.1, KF-50) as {limits: {step or default: seconds}, scale: {...} or None}.

    A number sets every step's limit (TIMED_STEPS: build, compile_check, test, scan, extra_gate, the PLAN commands and
    e2e; never the evidence step, which has `evidence.step_timeout`); a mapping sets `default` and single steps.
    `scale: {steps, margin, floor, cap}` takes a listed step's limit (default: test) from the last time it was
    measured on this machine: margin (1.5) times it, never below `floor` (the step's own limit) or above `cap`
    (twice the floor). Absent, every step keeps the fixed STEP_TIMEOUT.
    """
    if value is None:
        return {"limits": {}, "scale": None}
    if not isinstance(value, dict):
        return {"limits": {"default": _seconds(value, "step_timeout")}, "scale": None}
    unknown = sorted(str(key) for key in value if key not in STEP_TIMEOUT_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: step_timeout: unknown key {_show(', '.join(unknown))} "
                       f"(expected {', '.join(STEP_TIMEOUT_KEYS)})")
    limits = {key: _seconds(value[key], f"step_timeout.{key}") for key in value if key != "scale"}
    scale = value.get("scale")
    if scale is not None:
        if not isinstance(scale, dict):
            raise KitError("checks.yaml: step_timeout.scale must be a mapping of " + ", ".join(SCALE_KEYS))
        unknown = sorted(str(key) for key in scale if key not in SCALE_KEYS)
        if unknown:
            raise KitError(f"checks.yaml: step_timeout.scale: unknown key {_show(', '.join(unknown))} "
                           f"(expected {', '.join(SCALE_KEYS)})")
        steps = scale.get("steps", ["test"])
        if not isinstance(steps, list) or not steps or not all(step in TIMED_STEPS for step in steps):
            raise KitError(f"checks.yaml: step_timeout.scale.steps must list steps of {', '.join(TIMED_STEPS)}")
        margin = scale.get("margin", 1.5)
        if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not 1 <= margin <= 10:
            raise KitError("checks.yaml: step_timeout.scale.margin must be a number from 1 to 10")
        floor = _seconds(scale["floor"], "step_timeout.scale.floor") if "floor" in scale else None
        cap = _seconds(scale["cap"], "step_timeout.scale.cap") if "cap" in scale else None
        if floor is not None and cap is not None and cap < floor:
            raise KitError("checks.yaml: step_timeout.scale.cap must not be below its floor")
        scale = {"steps": list(steps), "margin": margin, "floor": floor, "cap": cap}
    return {"limits": limits, "scale": scale}


def _paths_list(value, what: str, empty: bool = True) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, list) or not all(isinstance(path, str) and path for path in value) or (
            not empty and not value):
        raise KitError(f"checks.yaml: {what} must be a{'' if empty else ' non-empty'} list of paths")
    return [_norm_guard(path) for path in value]


def _parse_test_scope(value) -> dict:
    """`test_scope` (0.9.0) as {mode, affected, always, package_paths, full_when, full_tiers, merge_check}.

    Absent (or `mode: full`, the default) the test step runs `test` as before. `mode: affected` runs `affected` (argv
    lists, each with `{base}` in an element, which becomes the main commit the gate merged onto; an element that is
    exactly `{always}` becomes the `always` items) when the change touches a path under `package_paths`, and nothing
    when it touches none; a changed path under `full_when` (or the kit's own always-full paths), a task of a tier in
    `full_tiers` (default: full) or an unknown base runs `test`. `merge_check: scoped` lets the merge check take the
    same decision; by default (`full`) it runs `test`, as before.
    """
    configured = value is not None
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: test_scope must be a mapping of " + ", ".join(SCOPE_KEYS))
    unknown = sorted(str(key) for key in value if key not in SCOPE_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: test_scope: unknown key {_show(', '.join(unknown))} "
                       f"(expected {', '.join(SCOPE_KEYS)})")
    mode = value.get("mode", "full")
    if mode not in SCOPE_MODES:
        raise KitError("checks.yaml: test_scope.mode must be full or affected")
    always = value.get("always")
    if always is None:
        always = []
    if not isinstance(always, list) or not all(isinstance(item, str) and item for item in always):
        raise KitError("checks.yaml: test_scope.always must be a list of strings (the arguments `{always}` becomes)")
    affected = _argv_lists(value.get("affected"), "test_scope.affected")
    if mode == "affected" and not affected:
        raise KitError("checks.yaml: test_scope.affected must list at least one argv list when mode is affected")
    for argv in affected:
        if not any(BASE_MARK in part for part in argv):
            raise KitError(f"checks.yaml: every test_scope.affected command names {BASE_MARK}, the main commit "
                           f"merged onto: {_show(' '.join(argv))}")
        if always and ALWAYS_MARK not in argv:
            raise KitError(f"checks.yaml: test_scope.always is set, so every test_scope.affected command has an "
                           f"element {ALWAYS_MARK}: {_show(' '.join(argv))}")
    tiers = value.get("full_tiers", ["full"])
    if not isinstance(tiers, list) or not all(tier in SCOPE_TIERS for tier in tiers):
        raise KitError("checks.yaml: test_scope.full_tiers must list tiers of " + ", ".join(SCOPE_TIERS))
    merge = value.get("merge_check", "full")
    if merge not in ("full", "scoped"):
        raise KitError("checks.yaml: test_scope.merge_check must be full or scoped")
    parts = _parse_parts(value.get("parts"))
    return {"mode": mode, "affected": affected, "always": list(always), "parts": parts,
            "package_paths": _paths_list(value.get("package_paths"), "test_scope.package_paths",
                                         empty=mode != "affected"),
            "full_when": _paths_list(value.get("full_when"), "test_scope.full_when"),
            "full_tiers": list(tiers), "merge_check": merge, "configured": configured}


def _parse_parts(value) -> dict | None:
    """`test_scope.parts` (0.10.0) as {list, run, workers}, or None when absent.

    `list` is one argv printing the suite's parts, one per line (a workspace's packages that have tests); `run` is the
    argv that tests one part, with an element holding `{part}`; `workers` (1 to 64, default 1) how many parts run at
    once. When the test step runs the full suite it runs `run` once per listed part instead of `test`, so each part's
    exit and output are kept on their own and a PLAN command or a producer that runs the same argv takes them.
    `changed` (0.13.0, optional, absent by default) is one argv with `{base}` in an element: run in a gate train's
    tree with `{base}` a member's head, every word it prints names a part whose result may differ between the two
    trees; the other parts' results serve that member as they serve a solo gate (`train_member_reuse`)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise KitError("checks.yaml: test_scope.parts must be a mapping of " + ", ".join(PARTS_KEYS))
    unknown = sorted(str(key) for key in value if key not in PARTS_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: test_scope.parts: unknown key {_show(', '.join(unknown))} "
                       f"(expected {', '.join(PARTS_KEYS)})")
    listing, run = value.get("list"), value.get("run")
    for key, argv in (("list", listing), ("run", run)):
        if not (isinstance(argv, list) and argv and all(isinstance(part, str) and part for part in argv)):
            raise KitError(f"checks.yaml: test_scope.parts.{key} must be one argv list of non-empty strings")
    if not any(PART_MARK in part for part in run):
        raise KitError(f"checks.yaml: test_scope.parts.run must hold {PART_MARK} in an element, the part it tests")
    workers = value.get("workers", 1)
    if not (isinstance(workers, int) and not isinstance(workers, bool) and 1 <= workers <= evidence_module.MAX_WORKERS):
        raise KitError(f"checks.yaml: test_scope.parts.workers must be a whole number from 1 to "
                       f"{evidence_module.MAX_WORKERS}")
    found = {"list": list(listing), "run": list(run), "workers": workers}
    changed = value.get("changed")
    if changed is not None:
        if not (isinstance(changed, list) and changed and all(isinstance(part, str) and part for part in changed)):
            raise KitError("checks.yaml: test_scope.parts.changed must be one argv list of non-empty strings")
        if not any(BASE_MARK in part for part in changed):
            raise KitError(f"checks.yaml: test_scope.parts.changed must hold {BASE_MARK} in an element, the train "
                           "member's head the parts changed since")
        found["changed"] = list(changed)
    return found


def part_commands(checks: dict, cwd: Path) -> tuple[list[tuple[list[str], int]] | None, list[str],
                                                   list[tuple[int, ...]] | None]:
    """(the test step's commands, the lines saying so, each command's dependencies) when it runs the full suite by
    `test_scope.parts` (0.10.0): `run` once per part `list` prints, in that order, duplicates and blank lines dropped.
    None (and a line) when the list command fails or lists nothing: the step then runs `test`, so the whole suite
    still runs.

    0.10.1: a line is `<part> <dep> <dep>...` (whitespace-separated), the parts that must have ended before this one
    starts, as `pnpm -r` waits for a package's workspace dependencies. The dependencies are the indexes of those
    parts in the commands, or None when no line names one (exactly 0.10.0). A dependency that is not a listed part,
    or a cycle, makes every part start in list order as in 0.10.0, with one line saying so; never a failure."""
    parts = (checks.get("test_scope") or {}).get("parts")
    plan = checks.get("test_run")
    if parts is None or (plan is not None and plan["mode"] != "full"):
        return None, [], None
    code, output = run_argv(parts["list"], cwd, timeout=PARTS_LIST_SECONDS)
    rows = [line.split() for line in output.splitlines() if line.strip()] if code == 0 else []
    needs: dict[str, list[str]] = {}
    for name, *deps in rows:  # a part listed twice keeps its first place and the dependencies of both lines
        mine = needs.setdefault(name, [])
        mine.extend(dep for dep in dict.fromkeys(deps) if dep not in mine)
    names = list(needs)
    if not names:
        why = f"{exit_text(code)}" if code != 0 else "it listed no part"
        return None, [f"test parts: {_show(' '.join(parts['list']))} gave none ({why}); the step runs test as one "
                      "command"], None
    commands = [([part.replace(PART_MARK, name) for part in parts["run"]], 0) for name in names]
    after, said = None, []
    if any(needs.values()):
        after, why = part_order(names, needs)
        if after is None:
            said = [f"test parts: dependencies not followed ({why}); the parts start in list order"]
    order = ", in dependency order" if after is not None else ""
    return commands, [f"test parts: {len(names)} part(s), {min(parts['workers'], len(names))} at once{order} "
                      f"(test_scope.parts): {_listed(names, 6)}", *said], after


def part_order(names: list[str], needs: dict[str, list[str]]) -> tuple[list[tuple[int, ...]] | None, str]:
    """(each part's dependencies as indexes into `names`, "") or (None, why) when a dependency is not a listed part
    or the dependencies form a cycle (0.10.1)."""
    index = {name: at for at, name in enumerate(names)}
    unknown = [f"{dep} (named by {name})" for name in names for dep in needs[name] if dep not in index]
    if unknown:
        return None, f"not a listed part: {_listed(unknown, 3)}"
    after = [tuple(sorted({index[dep] for dep in needs[name]})) for name in names]
    ended: set[int] = set()
    while len(ended) < len(names):  # a part whose dependencies all end can end; none left means a cycle
        ready = [at for at in range(len(names)) if at not in ended and set(after[at]) <= ended]
        if not ready:
            return None, ("a cycle: these parts could never start: "
                         + _listed([n for at, n in enumerate(names) if at not in ended], 6))
        ended.update(ready)
    return after, ""


def _render(argv: list[str], base: str, always: list[str]) -> list[str]:
    out = []
    for part in argv:
        if part == ALWAYS_MARK:
            out.extend(always)
        else:
            out.append(part.replace(BASE_MARK, base))
    return out


def test_plan(checks: dict, base: str | None, changed: list[str], tiers: list[str]) -> dict:
    """What the test step runs (0.9.0): {mode, reason, filter, base, commands, partial}.

    `mode` is `full` (checks.yaml's `test`), `affected` (test_scope.affected with `base`, the main commit merged onto,
    and the `always` items) or `none` (no package changed: nothing runs). `changed` lists the paths the change makes
    to main; `tiers` the tiers of the task, or of every train member. `filter` is the affected argv lists, None for
    a full run; `partial` says the run is not the full suite, so no producer or PLAN command takes it for that.
    """
    scope = checks.get("test_scope") or _parse_test_scope(None)
    full = {"mode": "full", "filter": None, "base": base, "commands": _commands(checks["test"]), "partial": False}
    if scope["mode"] != "affected":
        return {**full, "reason": "test_scope.mode is full" if scope["configured"]
                else "no test_scope in program/checks.yaml"}
    heavy = sorted({tier for tier in tiers if tier in scope["full_tiers"]})
    if heavy:
        return {**full, "reason": f"tier {', '.join(heavy)} is in test_scope.full_tiers"}
    if not (isinstance(base, str) and _HEX40.match(base)):
        return {**full, "reason": "the main commit merged onto is not known"}
    for path in changed:
        entry = _under(path, scope["full_when"]) or _under(path, BUILTIN_FULL)
        if entry:
            return {**full, "reason": f"{path} matches full_when {entry}"}
    touched = [path for path in changed if _under(path, scope["package_paths"])]
    if not touched:
        return {"mode": "none", "filter": None, "base": base, "commands": [], "partial": True,
                "reason": f"no package changed: none of {len(changed)} changed path(s) is under "
                          "test_scope.package_paths"}
    argvs = [_render(argv, base, scope["always"]) for argv in scope["affected"]]
    return {"mode": "affected", "filter": argvs, "base": base, "commands": _commands(argvs), "partial": True,
            "reason": f"affected: {len(touched)} changed path(s) under test_scope.package_paths "
                      f"({_listed(touched, 3)}), none under full_when"}


def scope_record(plan: dict | None) -> dict | None:
    """The part of a test plan the gate records: {mode, reason, filter, base}."""
    if plan is None:
        return None
    return {key: plan[key] for key in ("mode", "reason", "filter", "base")}


def scope_lines(plan: dict) -> list[str]:
    lines = [f"test scope: {plan['mode']} ({plan['reason']})"]
    for argv in plan["filter"] or []:
        lines.append(f"test scope: filter {' '.join(argv)}")
    return lines


def gate_run(checks: dict, train: dict | None = None) -> dict | None:
    """What a results record says of the gate run that wrote it (0.9.0): {kind, test_scope, train}; None when the
    project has no test_scope section and this is no train, so such a project's records stay as before."""
    plan = checks.get("test_run")
    configured = (checks.get("test_scope") or {}).get("configured")
    if train is None and not configured:
        return None
    found = {"kind": "train" if train is not None else "handback"}
    if plan is not None and (configured or train is not None):
        found["test_scope"] = scope_record(plan)
    if train is not None:
        found["train"] = dict(train)
    return found


def test_step_file(checks: dict, root: Path, head: str, sink: list, task_id: str, task_head: str,
                   context: dict | None, member: dict | None = None) -> dict:
    """The file PK_GATE_TEST_RESULTS names (0.5.2): the test step's commands in `root` at `head`. From 0.9.0 an
    affected or empty run's entries are `partial` and `scope` says the mode, so no producer takes them for the full
    suite; `gate_run` (with the task and head it is for) is what the producer's record says of this gate run.
    `member` (0.13.0, a gate train's member): {root, head, train, commands}, the test-step entries that serve the
    member's own worktree at its own head (`train_member_reuse`)."""
    plan = checks.get("test_run")
    partial = bool(plan and plan["partial"])
    data = {"root": str(root), "head": head,
            "commands": [dict(entry, partial=True) if partial else entry for entry in sink]}
    if plan is not None and (context is not None or partial):
        data["scope"] = scope_record(plan)
    if context is not None:
        data.update(gate_run=context, task_id=task_id, task_head=task_head)
    if (checks.get("evidence") or {}).get("producer_reuse_test"):  # 0.10.0: the producer's run_command takes them
        data["producer_reuse"] = True
    if member is not None:
        data["member"] = member
    return data


def _full_entries(entries: list | None) -> list | None:
    """The test-step entries that are the full suite's: an affected run's are partial and never stand for it."""
    return None if entries is None else [entry for entry in entries if not entry.get("partial")]


def part_of(run: list[str], argv: list[str]) -> str | None:
    """The part `argv` tests when it is `test_scope.parts.run` with `{part}` filled in, else None (0.13.0)."""
    if len(run) != len(argv):
        return None
    name = None
    for template, value in zip(run, argv):
        if PART_MARK not in template:
            if template != value:
                return None
            continue
        pieces = [re.escape(piece) for piece in template.split(PART_MARK)]
        match = re.fullmatch(pieces[0] + "(?P<part>.+)" + pieces[1] + "".join(
            "(?P=part)" + piece for piece in pieces[2:]), value, re.DOTALL)
        if match is None or (name is not None and match["part"] != name):
            return None
        name = match["part"]
    if name is None or [template.replace(PART_MARK, name) for template in run] != list(argv):
        return None
    return name


def train_reuse_judgement(checks: dict, sink: list, differing: list[str],
                          changed: set[str] | None, why: str = "") -> tuple[list, str]:
    """(the test-step entries a gate train's member may take as its own, the reason) (0.13.0).

    `differing` lists the paths that differ between the member's head and the tree the train tested; `changed` the
    parts `test_scope.parts.changed` named for them, or None when it did not run or failed (`why`). An entry serves
    the member only when its result could not differ between the two trees: the trees are the same, or the entry
    is a part's (`test_scope.parts.run`) that `changed` did not name, no differing path is under `full_when` (or
    the kit's own always-full paths), and a differing path under `package_paths` made `changed` name some part.
    The same trust `test_scope.mode: affected` puts in `test_scope.affected`; anything else serves nothing."""
    full = _full_entries(sink) or []
    if not full:
        return [], "the train's test step did not run the full suite"
    if not differing:
        return full, "the member's tree is the tree the train tested"
    scope = checks["test_scope"]
    for path in differing:
        entry = _under(path, scope["full_when"]) or _under(path, BUILTIN_FULL)
        if entry:
            return [], f"{path} differs and matches full_when {entry}"
    if changed is None:
        return [], why or "test_scope.parts.changed did not run"
    named = [(entry, part_of(scope["parts"]["run"], entry["argv"])) for entry in full]
    if not any(name for _, name in named):
        return [], "the train's test step did not run by parts"
    packaged = [path for path in differing if _under(path, scope["package_paths"])]
    if packaged and not changed:
        return [], f"{packaged[0]} differs under package_paths but test_scope.parts.changed named no part"
    taken = [entry for entry, name in named if name is not None and name not in changed]
    said = _listed(sorted(changed), 6) if changed else "none"
    return taken, (f"{len(differing)} path(s) differ from the train's tree; parts that may change: {said}")


def train_member_reuse(checks: dict, tree_dir: Path, tip: str, head: str, sink: list) -> tuple[list | None, str]:
    """(the test-step entries of a gate train that serve the member at `head`, a line saying so), or (None, "")
    when `test_scope.parts.changed` is not set: then nothing serves a member, as before 0.13.0 (`train_reuse_judgement`
    decides; the command runs in the train's tree `tree_dir`, whose commit `tip` has `head` as an ancestor)."""
    scope = checks.get("test_scope") or {}
    parts = scope.get("parts") or {}
    if not parts.get("changed"):
        return None, ""
    changed, why = None, ""
    try:
        if subprocess.run(["git", "-C", str(tree_dir), "merge-base", "--is-ancestor", head, tip],
                          capture_output=True).returncode != 0:
            raise KitError(f"{head[:12]} is not in the train's tree")
        differing = changed_paths(tree_dir, head, tip)
    except KitError as exc:
        return [], f"train reuse: none ({_show(exc)})"
    if differing:
        argv = _render(parts["changed"], head, scope.get("always") or [])
        code, output = run_argv(argv, tree_dir, timeout=PARTS_LIST_SECONDS)
        if code == 0:
            changed = set(output.split())
        else:
            why = f"test_scope.parts.changed {_show(' '.join(argv))} gave {exit_text(code)}"
    taken, reason = train_reuse_judgement(checks, sink, differing, changed, why)
    if not taken:
        return [], f"train reuse: none ({reason})"
    return taken, f"train reuse: {len(taken)} test-step result(s) serve this member ({reason})"


def changed_paths(root: Path, base: str, tip: str) -> list[str]:
    """The paths that differ between `base` and `tip`."""
    return sorted(_git_fields(root, "diff", "--name-only", "--no-renames", "-z", base, tip))


def trial_plan(root: Path, checks: dict, trial: Path, tiers: list[str]) -> dict:
    """The test plan for a trial merge: base is the merge's first parent (the main merged onto), the change what the
    merge makes to it. A trial that is not a merge (the branch already in main) has no known base: the full suite."""
    parents = (stepmarks._git(trial, "rev-parse", "HEAD^1", "HEAD^2") or "").split()
    tip = git(trial, "rev-parse", "HEAD")
    if len(parents) != 2:
        return test_plan(checks, None, [], tiers)
    return test_plan(checks, parents[0], changed_paths(trial, parents[0], tip), tiers)


def _step_commands(checks: dict, step: str) -> list[tuple[list[str], int]]:
    """A step's (argv, expected exit) pairs: the test step's from this run's test plan when there is one."""
    plan = checks.get("test_run")
    if step == "test" and plan is not None:
        return list(plan["commands"])
    return _commands(checks[step])


def _parse_lock(value) -> dict | None:
    """`lock` (0.6.1, KF-52): the heavy lock the gates take, as {name}; a bare name is short for {name: NAME}."""
    if value is None:
        return None
    if isinstance(value, str):
        value = {"name": value}
    if not isinstance(value, dict) or sorted(value) != ["name"] or not isinstance(value["name"], str):
        raise KitError("checks.yaml: lock must be a mapping with name: the heavy lock's name, as pk lock run --name "
                       "takes it")
    import lock as lock_module  # late: only a project that names a lock needs it

    return {"name": lock_module.lock_name(value["name"])}


def _parse_e2e(value) -> dict | None:
    """`e2e` (0.6.1, KF-53, F-0630) as {command, paths, specs, timeout}; absent means no e2e step (the default).

    `command` lists argv lists; `paths` (paths, directories and globs, `_under` rules) are what a branch must change
    for the hand-back gate to run it; `specs` (default: `paths`) are the spec files whose change on main since the
    branch left it makes the merge check run it too; `timeout` its limit (default: step_timeout's e2e or default).
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise KitError("checks.yaml: e2e must be a mapping of " + ", ".join(E2E_KEYS))
    unknown = sorted(str(key) for key in value if key not in E2E_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: e2e: unknown key {_show(', '.join(unknown))} (expected {', '.join(E2E_KEYS)})")
    if value.get("command") is None:
        raise KitError("checks.yaml: e2e.command must list at least one argv list")
    command = _argv_lists(value["command"], "e2e.command")
    if not command:
        raise KitError("checks.yaml: e2e.command must list at least one argv list")
    found = {"command": command}
    for key in ("paths", "specs"):
        paths = value.get(key)
        if paths is None and key == "specs":
            found[key] = list(found["paths"])
            continue
        if not isinstance(paths, list) or not paths or not all(isinstance(path, str) and path for path in paths):
            raise KitError(f"checks.yaml: e2e.{key} must be a non-empty list of paths")
        found[key] = [_norm_guard(path) for path in paths]
    found["timeout"] = _seconds(value["timeout"], "e2e.timeout") if value.get("timeout") is not None else None
    return found


def _parse_secret_scan(value) -> list[list[str]]:
    """`secret_scan` (0.6.1, KF-21, KF-55): argv lists run over copies of files, as `progress.scan`; [] when absent."""
    import progress  # late: the copy-and-scan rules are pk progress's

    try:
        return progress._scan(value)
    except KitError as exc:
        raise KitError(str(exc).replace("progress.scan", "secret_scan")) from None


def _parse_checks(data, require: tuple[str, ...]) -> dict:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise KitError("checks.yaml: expected a mapping")
    unknown = sorted(str(key) for key in data if key not in ALL_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: unknown key {_show(', '.join(unknown))} (expected {', '.join(ALL_KEYS)})")
    checks: dict = {key: _argv_lists(data.get(key), key) for key in CHECK_KEYS}
    guarded = data.get("guarded_files")
    if guarded is None:
        guarded = []
    if not isinstance(guarded, list) or not all(isinstance(path, str) and path for path in guarded):
        raise KitError("checks.yaml: guarded_files must be a list of paths")
    checks["guarded_files"] = list(guarded)
    parallel = data.get("parallel_steps")
    if parallel is None:
        parallel = False
    if not isinstance(parallel, bool):
        raise KitError("checks.yaml: parallel_steps must be true or false")
    checks["parallel_steps"] = parallel
    checks["tiers"] = _parse_tiers(data.get("tiers"))
    import drift  # late: the drift section is pk drift's; the gate only refuses one of the wrong shape

    checks["drift"] = drift.parse(data.get("drift"))
    import progress  # late, like drift: read by pk drift alone

    checks["progress"] = progress.parse(data.get("progress"))
    checks["evidence"] = evidence_module.parse_config(data.get("evidence"))
    checks["merge"] = _parse_merge(data.get("merge"))
    import research  # late, like drift: read by `pk research` alone (0.6.0)

    checks["research"] = research.parse(data.get("research"))
    import remote  # late, like drift: read by `pk remote` alone (0.6.0)

    checks["remote"] = remote.parse(data.get("remote"))
    checks["step_timeout"] = _parse_step_timeout(data.get("step_timeout"))
    checks["lock"] = _parse_lock(data.get("lock"))
    checks["e2e"] = _parse_e2e(data.get("e2e"))
    checks["secret_scan"] = _parse_secret_scan(data.get("secret_scan"))
    import sweep  # late, like drift: read by pk sweep and pk drift alone (0.6.2)

    checks["processes"] = sweep.parse(data.get("processes"))
    checks["gate_runs"] = outcome.parse(data.get("gate_runs"))
    import cost  # late: read by pk cost alone (0.8.0)

    checks["cost"] = cost.parse_config(data.get("cost"))
    checks["test_scope"] = _parse_test_scope(data.get("test_scope"))
    checks["early_review"] = latework.parse_early_review(data.get("early_review"))
    checks["stacked_tasks"] = stack.parse(data.get("stacked_tasks"))
    for key in require:
        if not checks[key]:
            raise KitError(f"checks.yaml: {key} must list at least one command")
    return checks


def load_checks(root, require: tuple[str, ...] = ()) -> dict:
    """`program/checks.yaml` from the working tree as {build, test, scan, compile_check, extra_gate: argv lists;
    guarded_files: [str]}.

    Keys named in `require` must list at least one command: a gate that runs nothing proves nothing.
    """
    return _parse_checks(read_yaml(Path(root) / "program" / "checks.yaml"), require)


def load_checks_at(root, ref: str, require: tuple[str, ...] = ()) -> dict:
    """`program/checks.yaml` as committed at `ref`; the gates use this so the working tree cannot change the rules."""
    try:
        text = drop_bom(_git_bytes(Path(root), "show", f"{_branch_ref(ref)}:program/checks.yaml").decode("utf-8"))
    except (KitError, UnicodeDecodeError) as exc:
        raise KitError(f"program/checks.yaml cannot be read on {_show(ref)}: {_show(exc)}") from exc
    try:
        data = miniyaml.loads(text)
    except miniyaml.YAMLError as exc:
        raise miniyaml.YAMLError(f"program/checks.yaml on {ref}: {exc}") from exc
    return _parse_checks(data, require)


# --- PLAN commands -----------------------------------------------------------------

def parse_plan(text: str) -> list[tuple[list[str], int]]:
    """(argv, expected exit) for each `$ ` line under `## Exact Commands`, in order.

    A trailing ` # expect N` sets the expected exit (default 0). No such section gives [].
    """
    found: list[tuple[list[str], int]] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == PLAN_SECTION
            continue
        if not inside or not line.startswith("$ "):
            continue
        body, expect = line[2:].rstrip(), 0
        match = _EXPECT.search(body)
        if match:
            body, expect = body[:match.start()], int(match.group(1))
        try:
            argv = shlex.split(body)
        except ValueError as exc:
            raise KitError(f"cannot parse PLAN command {_show(repr(line))}: {_show(exc)}") from exc
        if not argv:
            raise KitError(f"empty PLAN command: {_show(repr(line))}")
        found.append((argv, expect))
    return found


def _git_bytes(root: Path, *args: str) -> bytes:
    """Raw stdout of git in `root` (never stripped, so leading spaces of status lines survive)."""
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    except OSError as exc:
        raise KitError(f"cannot run git: {_show(exc.strerror or exc)}") from exc
    if proc.returncode != 0:
        lines = [ln.strip() for ln in proc.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
        raise KitError(f"git {_show(' '.join(args))} failed: "
                       f"{_show(lines[0]) if lines else f'exit {proc.returncode}'}")
    return proc.stdout


def _git_fields(root: Path, *args: str) -> list[str]:
    """The NUL-terminated fields of a `-z` git command, unstripped."""
    return [f for f in _git_bytes(root, *args).decode("utf-8", "replace").split("\0") if f]


# --- trial merge -------------------------------------------------------------------

def _check_ref(name, what: str) -> str:
    if not isinstance(name, str) or not _REF.match(name):
        raise KitError(f"not a usable {what} name: {_show(name)}")
    return name


def _branch_head(root: Path, branch: str) -> str:
    _check_ref(branch, "branch")
    return git(root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")


def _remove_trial(root: Path, trial: Path) -> str | None:
    """Remove the trial worktree git created at exactly `trial`; return a problem description or None."""
    if not trial.name.startswith("pk-trial-"):
        return f"refusing to remove {trial}: not a trial worktree"
    try:
        git(root, "worktree", "remove", "--force", str(trial))
    except KitError as exc:
        return f"cannot remove trial worktree {trial}: {exc}"
    return None


def _commit_trial(trial: Path, branch: str) -> Path:
    """Commit the merge in progress in `trial` (none when the branch was already in main) and return `trial`.

    A fixed identity, no signing and no hooks: the commit must not depend on the user's or the lane's git settings,
    and it never leaves the temporary worktree."""
    said = run_argv(["git", "-C", str(trial), "rev-parse", "-q", "--verify", "MERGE_HEAD"], trial)
    if said[0] != 0:
        return trial
    code, output = run_argv(["git", "-C", str(trial), "-c", "user.name=program-kit",
                             "-c", "user.email=program-kit@localhost", "-c", "commit.gpgsign=false",
                             "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "-q",
                             "-m", f"trial merge of {branch} (temporary)"], trial)
    if code != 0:
        lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
        raise KitError(f"cannot commit the trial merge of {_show(branch)}: "
                       f"{_show(lines[-1]) if lines else f'exit {code}'}")
    return trial


def _merge_into(trial: Path, branch: str, main: str, onto: str, resolved: list | None) -> Path:
    """Merge `branch` into the trial worktree's HEAD and commit it (`trial_merge`); `main` is where the kit's merge
    rules are read, `onto` names what is merged into in a refusal. KitError on a conflict the kit leaves."""
    code, output = run_argv(["git", "-C", str(trial), "merge", "--no-commit", "--no-ff",
                             f"refs/heads/{branch}"], trial)
    if code == 0:
        return _commit_trial(trial, branch)
    lines, conflicted = conflicts.resolve_index(trial, branch, conflicts.task_of(branch), ref=main)
    if lines and not conflicted:
        if resolved is None:
            for line in lines:
                _out(line)
        else:
            resolved.extend(lines)
        return _commit_trial(trial, branch)
    if not conflicted:
        try:
            conflicted = _git_fields(trial, "diff", "--name-only", "-z", "--diff-filter=U")
        except KitError:
            conflicted = []
    run_argv(["git", "-C", str(trial), "merge", "--abort"], trial)
    if conflicted:
        raise KitError(f"merge of {_show(branch)} into {_show(onto)} conflicts in: "
                       f"{_show(', '.join(conflicted))}")
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    raise KitError(f"merge of {_show(branch)} into {_show(onto)} failed: "
                   f"{_show(lines[-1]) if lines else f'exit {code}'}")


def train_merge(root, branches: list[str], main: str) -> Path:
    """A temporary detached worktree of the commit `main` with every branch of `branches` merged and committed in
    order (0.9.0, gate trains), as `trial_merge` merges one; the caller removes it. A branch that does not merge
    onto main and the branches before it aborts, removes the worktree and raises KitError naming them."""
    root = Path(root).resolve()
    for branch in branches:
        _branch_head(root, branch)
    trial = Path(tempfile.mkdtemp(prefix="pk-trial-"))
    try:
        git(root, "worktree", "add", "--detach", str(trial), main)
    except KitError:
        shutil.rmtree(trial, ignore_errors=True)
        raise
    try:
        for index, branch in enumerate(branches):
            onto = " + ".join([MAIN, *branches[:index]])
            _merge_into(trial, branch, main, onto, None)
        return trial
    except BaseException as exc:
        problem = _remove_trial(root, trial)
        if problem and isinstance(exc, KitError):
            raise KitError(f"{_show(exc)} ({_show(problem)})") from None
        if problem:
            _out(f"warning: {problem}", sys.stderr)
        raise


def trial_merge(root, branch: str, main: str = MAIN, resolved: list | None = None) -> Path:
    """Merge `branch` into a temporary detached worktree of `main` and commit the merge there; return its path.

    The merge is committed (0.8.1) so the trial is what the merged main will be: HEAD is the merge, with main and the
    branch as its parents, and the tree is clean. A check that reads git (is the task's commit in HEAD, do the files
    match HEAD) then sees in the merge check what it saw in the task worktree at the hand-back gate. The commit lives
    only in the temporary worktree; no branch or ref points at it. The caller removes the worktree. A conflict the kit resolves itself (`conflicts`, 0.6.0: the task's own status
    file takes the branch's record, KF-37; a file of `merge.union_files` merges as a line union, KF-38) is resolved
    as `pk merge` resolves it, so the gates judge the tree the merge makes; each is said in a line, appended to `resolved` or else printed. Any other conflict aborts the
    merge, removes the worktree and raises KitError listing the conflicted paths. The main checkout is never touched.
    """
    root = Path(root).resolve()
    _check_ref(main, "main branch")
    _branch_head(root, branch)
    git(root, "rev-parse", "--verify", main + "^{commit}")
    trial = Path(tempfile.mkdtemp(prefix="pk-trial-"))
    try:
        git(root, "worktree", "add", "--detach", str(trial), main)
    except KitError:
        shutil.rmtree(trial, ignore_errors=True)  # git never registered it: this is the empty mkdtemp dir
        raise
    try:
        return _merge_into(trial, branch, main, main, resolved)
    except BaseException as exc:  # nothing may leave the trial worktree behind
        problem = _remove_trial(root, trial)
        if problem and isinstance(exc, KitError):
            raise KitError(f"{_show(exc)} ({_show(problem)})") from None
        if problem:
            _out(f"warning: {problem}", sys.stderr)
        raise


# --- step limits (0.6.1, KF-50) ------------------------------------------------------

_TIMES: dict = {}  # step: (longest command's seconds in this run, whether it timed out)
_TIMES_LOCK = threading.Lock()


def _note_time(step: str, seconds: float, timed_out: bool) -> None:
    with _TIMES_LOCK:
        if step not in _TIMES or seconds > _TIMES[step][0]:
            _TIMES[step] = (seconds, timed_out)


def step_limit(checks: dict, step: str) -> int:
    """The limit in seconds of each command of `step`: what `prepare_limits` computed for this run, else checks.yaml's
    `step_timeout` (e2e: `e2e.timeout` first), else STEP_TIMEOUT."""
    computed = checks.get("step_limits") or {}
    if step in computed:
        return computed[step]
    if step == "e2e" and (checks.get("e2e") or {}).get("timeout") is not None:
        return checks["e2e"]["timeout"]
    limits = (checks.get("step_timeout") or {}).get("limits", {})
    return limits.get(step, limits.get("default", STEP_TIMEOUT))


def _times_path(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")) / TIMES_FILE


def _read_times(root: Path) -> dict:
    try:
        data = json.loads(read_text(_times_path(root)))
    except (OSError, ValueError, KitError):
        return {}
    return data if isinstance(data, dict) else {}


def _measured(times: dict, step: str) -> float | None:
    entry = times.get(step)
    seconds = entry.get("seconds") if isinstance(entry, dict) else None
    return float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0 \
        else None


def _times_key(checks: dict, step: str) -> str:
    """Where a step's measured time is kept (0.9.0): an affected test step's apart from the full suite's, so a short
    affected run never lowers the full suite's limit."""
    if step == "test" and (checks.get("test_run") or {}).get("mode") == "affected":
        return AFFECTED_TIMES
    return step


def prepare_limits(root: Path, checks: dict) -> list[str]:
    """Set `checks["step_limits"]` for this run and return one line per step whose limit is not STEP_TIMEOUT.

    A step listed under `step_timeout.scale` takes margin x the time its longest command took in the last gate run on
    this machine (`<git common dir>/pk-step-seconds.json`, written only when `scale` is set; a run that timed out
    counts its limit), never below the floor or above the cap; with no measured run it has the floor.
    """
    with _TIMES_LOCK:
        _TIMES.clear()
    config = checks.get("step_timeout") or {"limits": {}, "scale": None}
    scale = config["scale"]
    times = _read_times(root) if scale else {}
    computed, lines = {}, []
    checks.pop("step_limits", None)
    for step in TIMED_STEPS:
        limit = step_limit(checks, step)
        how = ("e2e.timeout" if step == "e2e" and (checks.get("e2e") or {}).get("timeout") is not None
               else "step_timeout") + " in program/checks.yaml"
        if scale and step in scale["steps"]:
            floor = scale["floor"] or limit
            cap = scale["cap"] or 2 * floor
            last = _measured(times, _times_key(checks, step))
            kind = " affected" if _times_key(checks, step) != step else ""
            if last is None:
                limit, how = floor, (f"scaled, no{kind} run measured on this machine yet: the floor {floor}, "
                                     f"cap {cap}")
            else:
                limit = min(cap, max(floor, math.ceil(scale["margin"] * last)))
                how = (f"scaled: {scale['margin']:g} x {last:.0f} s measured on this machine by the last{kind} "
                       f"run, floor {floor}, cap {cap}")
        computed[step] = limit
        runs = checks.get("e2e") is not None if step == "e2e" else step == "plan" or bool(checks.get(step))
        if limit != STEP_TIMEOUT and runs:
            lines.append(f"step limit: {step} {limit} s ({how})")
    checks["step_limits"] = computed
    return lines


def save_times(root: Path, checks: dict) -> None:
    """Record this run's measured times of the `step_timeout.scale` steps for the next run (nothing without scale)."""
    scale = (checks.get("step_timeout") or {}).get("scale")
    with _TIMES_LOCK:
        taken = dict(_TIMES)
    if not scale or not any(step in taken for step in scale["steps"]):
        return
    try:
        path = _times_path(Path(root))
        data = _read_times(Path(root))
        for step in scale["steps"]:
            if step in taken:
                seconds, timed_out = taken[step]
                data[_times_key(checks, step)] = {"seconds": round(seconds, 1), "at": utc_now(),
                                                  "timed_out": timed_out}
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, KitError) as exc:
        _out(f"warning: the step times were not recorded: {exc}", sys.stderr)


@contextlib.contextmanager
def heavy(root: Path, checks: dict, owner: str):
    """Hold checks.yaml's `lock` for the body (0.6.1, KF-52); no `lock` setting, no lock. Re-entrant: a gate run under
    the lock's own holder (`pk lock run`, a program's wrapper of it) does not wait for itself."""
    if not checks.get("lock"):
        yield
        return
    import lock as lock_module  # late: only a project that names a lock needs it

    main_thread = threading.current_thread() is threading.main_thread()
    with lock_module.held(owner, name=checks["lock"]["name"], cwd=root, signals=main_thread):
        yield


def _limited(root: Path, checks: dict, body):
    """`body()` with this run's step limits said first and the measured times recorded after, whatever happened."""
    for line in prepare_limits(root, checks):
        _out(line)
    try:
        return body()
    finally:
        save_times(root, checks)


# --- e2e (0.6.1, KF-53, F-0630) ----------------------------------------------------------

def _listed(paths: list[str], shown: int = 5) -> str:
    return ", ".join(paths[:shown]) + (f" (and {len(paths) - shown} more)" if len(paths) > shown else "")


def _own_changes(root: Path, branch: str, main: str = MAIN) -> list[str]:
    """The paths the task branch changed since it left main (`stack.base` says from where)."""
    ref = f"refs/heads/{branch}"
    return _git_fields(root, "diff", "--name-only", "--no-renames", "-z", stack.base(root, main, ref), ref)


def e2e_reasons(root: Path, branch: str, checks: dict, merge: bool) -> list[str]:
    """Why the e2e step runs for `branch`: it changes a path under `e2e.paths`; for the merge check also main's
    changes under `e2e.specs` since the branch's merge base. [] when neither (or no e2e section)."""
    e2e = checks.get("e2e")
    if e2e is None:
        return []
    base = git(root, "merge-base", MAIN, f"refs/heads/{branch}")
    changed = _own_changes(root, branch)
    reasons = []
    touched = sorted(path for path in changed if _under(path, e2e["paths"]))
    if touched:
        reasons.append(f"the branch changes {_listed(touched)}")
    if merge:
        moved = _git_fields(root, "diff", "--name-only", "--no-renames", "-z", f"{base}..{MAIN}")
        specs = sorted(path for path in moved if _under(path, e2e["specs"]))
        if specs:
            reasons.append(f"main's e2e specs changed since the branch left it: {_listed(specs)}")
    return reasons


def _e2e_step(checks: dict, where: Path, reasons: list[str], merge: bool) -> bool:
    """Run `e2e.command` in `where` when there is a reason; a line says why, or why not."""
    if checks.get("e2e") is None:
        return True
    if not reasons:
        _out("e2e: skipped (the branch changes nothing under e2e.paths" +
             (", and main's e2e specs did not change since the branch left it)" if merge else ")"))
        return True
    for reason in reasons:
        _out(f"e2e: {reason}")
    return _run_commands("e2e", _commands(checks["e2e"]["command"]), where, timeout=step_limit(checks, "e2e"))


# --- kept logs of failed steps (0.7.6, KF-77) -----------------------------------------

_KEEPING: dict | None = None  # {root, common, task}: where a failing step of this gate run keeps its full output


@contextlib.contextmanager
def keeping(root: Path, task_id: str):
    """Within the block, a failing step keeps its full output under `<git common dir>/pk-logs/<task_id>/`
    (`keptlogs`). Module-wide, so the parallel steps' threads see it; one gate runs per process."""
    global _KEEPING
    before = _KEEPING
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    _KEEPING = {"root": Path(root), "common": common, "task": task_id}
    try:
        yield
    finally:
        _KEEPING = before


def _failure_tail(step: str, header: str, output: str, shown: list[str] | None = None) -> list[str]:
    """The tail lines of a failed step's `output` (the last TAIL_LINES, prefixed), then, inside `keeping`, one
    `kept log:` line naming the file that holds all of it and the digest of its failure lines. Keeping it also
    removes the kept logs of tasks main says are done and of any older than keptlogs.KEEP_DAYS days. `shown` (an
    extension's lines) is tailed in place of `output`'s lines, as before 0.7.6."""
    lines = [TAIL_PREFIX + line for line in (output.splitlines() if shown is None else shown)[-TAIL_LINES:]]
    keep = _KEEPING
    if keep is None:
        return lines
    try:
        log, report, count, failures = keptlogs.keep(keep["common"], keep["task"], step, header, output)
        keptlogs.prune(keep["common"], keep["root"], MAIN_REF)
    except (OSError, ValueError) as exc:
        return [*lines, f"kept log: none ({_show(exc)})"]
    if not log.exists():  # the clean-up never removes the run's own task unless main says it is done
        return [*lines, "kept log: none (the task is done on main, so its kept logs were removed)"]
    return [*lines, f"kept log: {log} (the full output, {count} line(s); {failures} failure line(s) in {report})"]


# --- running steps -----------------------------------------------------------------

_FAILURE: dict | None = None  # 0.8.0, KF-79: {step, argv, code, cls, reason} of the first failed command of this run
_PATTERNS: list = []  # checks.yaml gate_runs.timeout_patterns, set at the start of each gate
_REFUSED_AT = "gate"  # the check that refused this run when no step failed (0.8.0)
_PASSED: tuple | None = None  # (kind, branch, sha): a gate body that passed; its wrapper prints the OK line last
_LOCAL = threading.local()  # the failure the current thread's last step recorded (the parallel steps' threads)


def _fail(step: str, argv: list[str], code: int, output: str) -> None:
    """Record the class of a failed command (0.8.0, KF-79); the first failure of a run is the one kept."""
    global _FAILURE
    cls, reason = outcome.classify(step, argv, code, output, _PATTERNS)
    failure = {"step": step, "argv": list(argv), "code": code, "cls": cls, "reason": reason}
    _LOCAL.failure = failure
    if _FAILURE is None:
        _FAILURE = failure

def _step_lines(step: str, commands: list[tuple[list[str], int]], cwd: Path, env: dict | None = None,
                sink: list | None = None, timeout: int = STEP_TIMEOUT,
                recorded: list | None = None, workers: int = 1,
                after: list[tuple[int, ...]] | None = None) -> tuple[bool, list[str]]:
    """Run (argv, expected exit) pairs in order; return (passed, the lines to print) without printing.

    Output tail lines are indented with `    | ` so a command can never print a line that looks like
    the gate's own `OK:` line. An empty list runs nothing and yields no lines. `sink`, when given, receives
    `{argv, exit, output}` of every command run (the test step's, for `Evidence.reuse_gate_test`). `recorded`
    (0.6.0, KF-33: the plan step with `evidence.plan_reuse_test`) is such a list from the test step of this gate
    run, in the same `cwd`: a command whose argv equals one there is not run again; its recorded exit and output
    are judged against this command's own expected exit, and a line says so. `after` (0.10.1, `part_commands`):
    each command's dependencies, the indexes of the commands that must have ended before it starts.
    """
    if not commands:
        return True, []
    if (workers > 1 and len(commands) > 1 or after) and not recorded:
        return _concurrent_lines(step, commands, cwd, env, sink, timeout, workers, after)
    lines = []
    for argv, expect in commands:
        found = next((item for item in recorded or () if item["argv"] == list(argv)), None)
        if found is not None:
            code, output = found["exit"], found["output"]
            said = f", resumed from the run of {found['resumed_at']}" if found.get("resumed_at") else ""  # 0.8.0, KF-80
            source = f"train {found['train']}'s test step" if found.get("train") else "the test step"  # 0.13.0
            lines.append(f"step {step}: {' '.join(argv)} reused from {source} ({exit_text(code)}{said})")
        else:
            started = time.monotonic()
            with tracking(f"gate step {step}"):  # 0.6.2, KF-60: pk sweep finds a step a killed gate left
                code, output = run_argv(argv, cwd, env=env, timeout=timeout)
            _note_time(step, time.monotonic() - started, code == 124)
        if sink is not None:
            sink.append({"argv": list(argv), "exit": code, "output": output})
        if code == expect:
            continue
        _fail(step, argv, code, output)
        if code == 127:
            return False, [*lines, f"FAILED: {step} missing tool: {argv[0]}"]
        lines.append(f"FAILED: {step} {' '.join(argv)} ({exit_text(code)})")
        lines.extend(_failure_tail(step, f"step {step}: {' '.join(argv)} ({exit_text(code)})", output))
        return False, lines
    return True, [*lines, f"step {step}: ok"]


def _concurrent_lines(step: str, commands: list[tuple[list[str], int]], cwd: Path, env: dict | None,
                      sink: list | None, timeout: int, workers: int,
                      after: list[tuple[int, ...]] | None = None) -> tuple[bool, list[str]]:
    """`_step_lines` with up to `workers` commands at once (0.10.0, test_scope.parts). Judged in list order, as the
    serial run judges them: the first command in that order that did not exit as expected fails the step and is the
    one printed. Once one fails, the commands not started yet are not started (the serial run would not run them);
    `sink` gets the entries of those that ran, in list order.

    0.10.1: with `after`, a command starts only once every command it depends on has ended, as `pnpm -r` starts a
    package once its workspace dependencies are done; among the commands ready, the first in list order starts
    first. Without it every command is ready from the start (0.10.0). `part_order` has refused a cycle."""
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    stop = threading.Event()
    results: list = [None] * len(commands)
    needs = [set(deps) for deps in after] if after else [set() for _ in commands]

    def work(index: int) -> None:
        argv, expect = commands[index]
        if stop.is_set():
            return
        started = time.monotonic()
        code, output = run_argv(argv, cwd, env=env, timeout=timeout, track=f"gate step {step}")
        _note_time(step, time.monotonic() - started, code == 124)
        results[index] = (code, output)
        if code != expect:
            stop.set()

    waiting, running, ended = list(range(len(commands))), {}, set()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"pk-gate-{step}") as pool:
        while True:
            ready = [at for at in waiting if needs[at] <= ended] if not stop.is_set() else []
            for index in ready[:workers - len(running)]:
                waiting.remove(index)
                running[pool.submit(work, index)] = index
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                ended.add(running.pop(future))
                future.result()
    for (argv, expect), result in zip(commands, results):
        if result is None:
            continue
        if sink is not None:
            sink.append({"argv": list(argv), "exit": result[0], "output": result[1]})
    for (argv, expect), result in zip(commands, results):
        if result is None or result[0] == expect:
            continue
        code, output = result
        _fail(step, argv, code, output)
        if code == 127:
            return False, [f"FAILED: {step} missing tool: {argv[0]}"]
        return False, [f"FAILED: {step} {' '.join(argv)} ({exit_text(code)})",
                       *_failure_tail(step, f"step {step}: {' '.join(argv)} ({exit_text(code)})", output)]
    if any(result is None for result in results):  # cannot happen without a failure; never a silent pass
        return False, [f"FAILED: {step} not every command ran"]
    return True, [f"step {step}: ok"]


_RESUME: dict | None = None  # 0.8.0, KF-80: {task, tree, common, wt} while a hand-back gate resumes passed steps


def _marked_step(step: str, commands: list[tuple[list[str], int]], cwd: Path, *, task_id: str, tree: dict,
                 sink: list | None = None, timeout: int = STEP_TIMEOUT, where: str = "local",
                 workers: int = 1, after: list[tuple[int, ...]] | None = None,
                 read: bool = True) -> tuple[bool, list[str]]:
    """`_step_lines`, except that a step with a mark (`stepmarks`) is not run again (0.8.0, KF-80); with `read`
    false (0.14.0) the step runs whatever marks say, and a pass still leaves its mark.

    Used only with `gate_runs.resume_passed_steps`, for a step in `stepmarks.RESUMABLE`, when `cwd` and the task
    worktree are both clean: a mark under the key of the step, its commands and `tree` gives the line `step <s>:
    passed earlier on this tree (<where>, <at>); not run again` (for `test`, its entries go to `sink` with
    `resumed_at`). Otherwise the step runs, and a pass on clean trees leaves a mark. Failures are recorded by
    `_step_lines` alone; a resumed step records none.
    """
    state = _RESUME
    if state is None or step not in stepmarks.RESUMABLE or not commands:
        return _step_lines(step, commands, cwd, sink=sink, timeout=timeout, workers=workers, after=after)

    def clean() -> bool:  # the trial merge is the staged result of a merge: only its working files must be clean
        return stepmarks.is_clean(cwd, staged_ok=Path(cwd) != Path(state["wt"])) and stepmarks.is_clean(state["wt"])

    before = clean()
    label = stepmarks.key(step, commands, tree)
    if read and before and stepmarks.head(state["wt"]) == tree["head"]:  # a moved branch is not the mark's tree
        mark = stepmarks.load(state["common"], task_id, label)
        if mark is not None and mark["step"] == step:
            if step == "test" and sink is not None:
                sink.extend({**entry, "resumed_at": mark["at"]} for entry in mark["entries"])
            return True, [f"step {step}: passed earlier on this tree ({mark['where']}, {mark['at']}); not run again"]
    mine: list = []
    passed, lines = _step_lines(step, commands, cwd, sink=mine, timeout=timeout, workers=workers, after=after)
    if sink is not None:
        sink.extend(mine)
    if passed and before and clean() and stepmarks.head(state["wt"]) == tree["head"]:  # not after the branch moved
        try:
            stepmarks.save(state["common"], task_id, label, step, mine if step == "test" else [], where)
        except (OSError, ValueError):
            pass  # a mark that cannot be written only costs the next run its saving
    return passed, lines


KILL_SIGNALS = ("SIGKILL", "SIGTERM", "SIGSEGV", "SIGBUS", "SIGABRT")  # what the machine, not the code, usually sends


def signal_name(code: int) -> str | None:
    """The signal that ended a command with exit `code`, or None (0.5.5, KF-29).

    A negative code is Python's report of a direct child killed by that signal; 128+n is the shell's (a wrapper
    such as a package manager's script runner exits 137 when its child got SIGKILL). Only the signals in
    KILL_SIGNALS count from 128+n, so a program's own exit code in that range is not taken for one.
    """
    import signal

    number = -code if code < 0 else code - 128 if 128 < code < 160 else None
    try:
        name = signal.Signals(number).name if number is not None else None
    except ValueError:
        return None
    return name if code < 0 or name in KILL_SIGNALS else None


def exit_text(code: int) -> str:
    """`exit <code>`, and the signal behind it when there is one: `exit 137, killed by SIGKILL (...)`."""
    name = signal_name(code)
    if name is None:
        return f"exit {code}"
    return (f"exit {code}, killed by {name}" + (" (often the machine running out of memory, not the code)"
                                                if name == "SIGKILL" else ""))


def _run_commands(step: str, commands: list[tuple[list[str], int]], cwd: Path, env: dict | None = None,
                  sink: list | None = None, timeout: int = STEP_TIMEOUT, recorded: list | None = None) -> bool:
    """Run (argv, expected exit) pairs in order; print the first failure and return False."""
    return _print_result(_step_lines(step, commands, cwd, env, sink, timeout, recorded))


def _print_result(result: tuple[bool, list[str]]) -> bool:
    """Print the lines of a (passed, lines) step result and return whether it passed."""
    for line in result[1]:
        _out(line)
    return result[0]


PARALLEL_STEPS = ("test", "scan", "extra_gate")  # the steps `parallel_steps` runs together, and the print order


def _run_parallel(checks: dict, cwd: Path, steps: tuple[str, ...] = PARALLEL_STEPS, sink: list | None = None) -> bool:
    """Run test, scan and extra_gate at once, one thread each, then print them in that order.

    Each step's commands stay sequential inside its thread and its output is held until all three finished.
    The first failing step in the fixed order decides the result and the later steps print nothing, so the
    printed lines are exactly what the serial run prints. An exception in a thread is raised after the join.
    """
    results: dict = {}

    failures: dict = {}

    def work(step: str) -> None:
        _LOCAL.failure = None
        try:
            results[step] = _gate_step(step, checks, cwd, sink if step == "test" else None)
        except BaseException as exc:  # re-raised in the calling thread, in step order
            results[step] = exc
        failures[step] = _LOCAL.failure

    threads = [threading.Thread(target=work, args=(step,), name=f"pk-gate-{step}", daemon=True) for step in steps]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    global _FAILURE
    _FAILURE = next((failures[step] for step in steps if failures.get(step) is not None), _FAILURE)  # 0.8.0: in step order
    for step in steps:
        result = results[step]
        if isinstance(result, BaseException):
            raise result
        passed, lines = result
        for line in lines:
            _out(line)
        if not passed:
            return False
    return True


def _run_late_steps(checks: dict, cwd: Path, skip: tuple[str, ...] = (), sink: list | None = None) -> bool:
    """test, scan and extra_gate in `cwd`: concurrent when checks.yaml says `parallel_steps: true`, else in order.

    A step named in `skip` does not run (the test step of a hand-back that reuses its evidence). `sink` receives
    every test command's argv, exit and output.
    """
    steps = tuple(step for step in PARALLEL_STEPS if step not in skip)
    if checks["parallel_steps"]:
        return _run_parallel(checks, cwd, steps, sink)
    return all(_print_result(_gate_step(step, checks, cwd, sink if step == "test" else None)) for step in steps)


def _build_tree(tree: dict, trial: Path) -> dict | None:
    """`tree` with the trial's tree object, or None when `git write-tree` gave none: build and compile_check then run
    unmarked, never keyed without it."""
    written = stepmarks.trial_tree(trial)
    return {**tree, "trial": written} if written else None


def _gate_step(step: str, checks: dict, cwd: Path, sink: list | None,
               tree: str = "tree", read: bool = True) -> tuple[bool, list[str]]:
    """One of build, compile_check, test, scan, extra_gate as (passed, lines): through `_marked_step` while a gate
    resumes (KF-80), with the identity `_RESUME[tree]` (build and compile_check use `build_tree`)."""
    commands, timeout = _step_commands(checks, step), step_limit(checks, step)
    if step == "test" and (checks.get("test_run") or {}).get("mode") == "none":
        return True, ["step test: no package changed; nothing run"]
    said, workers, after = [], 1, None
    if step == "test":  # 0.10.0: the full suite part by part, each part's result kept on its own
        parted, said, after = part_commands(checks, cwd)  # 0.10.1: in dependency order when the list gives one
        if parted is not None:
            commands, workers = parted, checks["test_scope"]["parts"]["workers"]
    if _RESUME is None or _RESUME[tree] is None:
        passed, lines = _step_lines(step, commands, cwd, sink=sink, timeout=timeout, workers=workers, after=after)
    else:
        passed, lines = _marked_step(step, commands, cwd, task_id=_RESUME["task"], tree=_RESUME[tree], sink=sink,
                                     timeout=timeout, where=stepmarks.where(), workers=workers, after=after,
                                     read=read)
    return passed, [*said, *lines]


def _commands(argvs: list[list[str]]) -> list[tuple[list[str], int]]:
    return [(argv, 0) for argv in argvs]


def _plan_test(root: Path, checks: dict, trial: Path, tiers: list[str], merge: bool = False) -> None:
    """Set this run's test plan (`checks["test_run"]`, 0.9.0) for the trial merge and print it when the project has a
    test_scope section; the trial is removed when that fails. The merge check runs the full suite unless
    `test_scope.merge_check` is `scoped`."""
    try:
        scope = checks["test_scope"]
        if merge and scope["merge_check"] != "scoped":
            plan = {**test_plan(checks, None, [], tiers),
                    "reason": "test_scope.merge_check is full: the merge check runs the whole suite"}
        else:
            plan = trial_plan(root, checks, trial, tiers)
    except BaseException:
        problem = _remove_trial(root, trial)
        if problem:
            _out(f"warning: {problem}", sys.stderr)
        raise
    checks["test_run"] = plan
    if scope["configured"]:
        for line in scope_lines(plan):
            _out(line)


def _with_trial(root: Path, trial: Path, body) -> int:
    """Run `body()` and always remove the trial worktree; a removal failure fails a passing run."""
    try:
        code = body()
    finally:
        problem = _remove_trial(root, trial)
        if problem and sys.exc_info()[0] is not None:
            _out(f"warning: {problem}", sys.stderr)
            problem = None
    if problem:
        raise KitError(_show(problem))
    return code


# --- hand-back gate ----------------------------------------------------------------

def _task_branch(task_id, branch) -> str:
    """`task_id`, checked, when `branch` is its branch `task/<ID>` (the name `pk worktree new` gives it).

    A task is judged by its own SPEC and PLAN on main, so the ID and the branch may not name different tasks.
    """
    if not isinstance(task_id, str) or not _TASK.match(task_id):
        raise KitError(f"not a usable task id: {_show(task_id)}")
    if branch != f"task/{task_id}":
        raise KitError(f"the branch of task {task_id} is task/{task_id}, not {_show(branch)}")
    return task_id


def _branch_task(branch) -> str:
    """The task ID a task branch `task/<ID>` belongs to; KitError for any other branch name."""
    task_id = branch[len("task/"):] if isinstance(branch, str) and branch.startswith("task/") else ""
    if not _TASK.match(task_id):
        raise KitError(f"merge-check needs a task branch named task/<ID>, not {_show(branch)}")
    return task_id


def _task_worktree(root: Path, task_id: str, branch: str, override, allow=None,
                   command: str = "pk gate handback") -> Path:
    """The task's worktree, checked; `allow(path)` names uncommitted paths that may be there (none by default)."""
    try:
        here = git(root, "symbolic-ref", "HEAD").removeprefix("refs/heads/")
    except KitError:
        here = None
    if here == branch:  # the command was started inside the task worktree, where `root` is that worktree
        raise KitError(f"run {command} from the main checkout: {_show(root)} is the worktree of "
                       f"{_show(branch)}")
    wt = Path(override) if override is not None else root / ".worktrees" / task_id.lower()
    if not wt.is_dir():
        raise KitError(f"task worktree not found: {_show(wt)}")
    wt = wt.resolve()
    if wt == root:
        raise KitError(f"task worktree must not be the main checkout: {_show(wt)}")
    if Path(git(wt, "rev-parse", "--show-toplevel")).resolve() != wt:
        raise KitError(f"task worktree {_show(wt)} is not the top level of a git worktree")
    common = Path(wt, git(wt, "rev-parse", "--git-common-dir")).resolve()
    if common != Path(root, git(root, "rev-parse", "--git-common-dir")).resolve():
        raise KitError(f"task worktree {_show(wt)} belongs to a different repository")
    try:  # the full ref: `--short` turns into `heads/<name>` when a tag has the same name
        current = git(wt, "symbolic-ref", "HEAD").removeprefix("refs/heads/")
    except KitError:
        current = "a detached HEAD"
    if current != branch:
        raise KitError(f"task worktree {_show(wt)} is on {_show(current)}, not on {_show(branch)}")
    dirty = [path for path in _changes(wt) if allow is None or not allow(path)]
    if dirty:
        raise KitError(f"task worktree {_show(wt)} is not clean: {_show(', '.join(dirty))}")
    return wt


def _norm_guard(entry: str) -> str:
    while entry.startswith("./"):
        entry = entry[2:]
    return entry


def guard_entry(path: str, entries) -> str | None:
    """The first entry of `entries` that guards `path`: an exact path, or a directory (an entry ending in `/`)."""
    return next((e for e in entries if path == e or (e.endswith("/") and path.startswith(e))), None)


def guarded_edit_lines(spec: str) -> set[str]:
    """The paths a SPEC's `Guarded edit: <path>` lines name, `./` dropped."""
    return {_norm_guard(m.group(1)) for m in map(_GUARDED.match, spec.splitlines()) if m}


def _guarded_changes(root: Path, task_id: str, branch: str, main: str, guarded: list[str]) -> list[str]:
    """Guarded paths the branch changed against its merge-base with main and the SPEC does not allow.

    An entry is an exact path, or a directory when it ends in `/` (everything under it is guarded).
    The SPEC allows a changed path with `Guarded edit: <path>`; a directory entry may be allowed whole
    with `Guarded edit: <directory>/`. ALWAYS_GUARDED is added to `guarded`, and no SPEC line allows it: only
    `pk adopt` writes those files, on main. EXT_GUARDED (the extension declaration and code, 0.7.0) is added too, and
    a SPEC line allows it like any guarded entry.
    """
    entries = [_norm_guard(entry) for entry in guarded] + list(EXT_GUARDED) + list(ALWAYS_GUARDED)
    main = _branch_ref(main)
    changed = sorted(_own_changes(root, branch, main))

    def guard(path: str) -> str | None:
        return guard_entry(path, entries)

    def always(path: str) -> bool:
        return any(path == e or (e.endswith("/") and path.startswith(e)) for e in ALWAYS_GUARDED)

    touched = [(path, guard(path)) for path in changed if guard(path)]
    if not touched:
        return []
    try:  # the SPEC on main: a branch cannot allow its own edit
        spec = drop_bom(_git_bytes(root, "show", f"{main}:program/tasks/{task_id}/SPEC.md").decode("utf-8", "replace"))
    except KitError:
        spec = ""
    allowed = guarded_edit_lines(spec)
    return [path for path, entry in touched
            if always(path) or (path not in allowed and entry not in allowed)]


def is_glob(entry: str) -> bool:
    """Whether a tiers path entry is a glob (0.5.5): it holds `*` or `?`."""
    return "*" in entry or "?" in entry


@functools.lru_cache(maxsize=256)
def _glob(entry: str) -> re.Pattern:
    """The pattern of a glob entry: `**/` any number of directories (none too), `**` anything, `*` anything within
    one path segment, `?` one character within a segment; every other character stands for itself."""
    out, index = [], 0
    while index < len(entry):
        if entry.startswith("**/", index):
            out.append("(?:[^/]+/)*")
            index += 3
        elif entry.startswith("**", index):
            out.append(".*")
            index += 2
        else:
            char = entry[index]
            out.append("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char))
            index += 1
    return re.compile("".join(out) + r"\Z")


def _under(path: str, entries) -> str | None:
    """The entry of `entries` that covers `path`, or None: the path itself, or a directory above it.

    The trailing `/` of a directory entry is optional: `auth` and `auth/` both cover `auth/policy.py`, so an
    entry written without the slash still guards the directory. Neither covers `authz/x.py`. An entry with `*` or
    `?` is a glob (0.5.5, KF-32): it covers a path it matches whole, or a path under a directory it matches, so
    `apps/web/src/**/*.css` covers every stylesheet under `apps/web/src/` and `apps/*/public/` everything under
    each app's `public/`. `*` never crosses a `/`; `**` does.
    """
    for entry in entries:
        if is_glob(entry):
            pattern, parts = _glob(entry.rstrip("/")), path.split("/")
            if any(pattern.match("/".join(parts[:end])) for end in range(len(parts), 0, -1)):
                return entry
        elif path == entry or path.startswith(entry.rstrip("/") + "/"):
            return entry
    return None


def status_at(root: Path, task_id: str, ref: str = MAIN) -> dict | None:
    """The task's status record as committed at `ref`, or None when there is none; KitError when it does not read."""
    rel = f"program/status/{task_id}.json"
    try:
        raw = _git_bytes(root, "show", f"{ref}:{rel}")
    except KitError:
        return None
    try:
        import json
        record = json.loads(drop_bom(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:
        raise KitError(f"{rel} on {_show(ref)} does not read: {_show(exc)}") from exc
    problems = status_module._shape_problems(record)
    if problems:
        raise KitError(f"{rel} on {_show(ref)}: {_show('; '.join(problems))}")
    return record


def task_meta(root: Path, task_id: str, ref: str = MAIN) -> dict:
    """{tier, fast, ruling} of the task as its status record at `ref` says (default main: the authority).

    No record there, or a record written before tiers existed, is the full tier on the SPEC path. A record
    that does not read is a KitError: an unreadable tier is never taken for a lighter one.
    """
    record = status_at(root, task_id, ref)
    if record is None:
        return {"tier": "full", "fast": False, "ruling": ""}
    return {"tier": status_module.tier_of(record), "fast": status_module.is_fast(record),
            "ruling": record.get("ruling", "")}


def _ruling_on_main(root: Path, ruling: str) -> bool:
    """Whether main's `program/rulings.md` holds ruling `R<n>`."""
    match = re.match(r"R(\d+)\Z", ruling or "")
    if not match:
        return False
    try:
        data = _git_bytes(root, "show", f"{MAIN}:program/rulings.md")
        return int(match.group(1)) in {entry["number"] for entry, _ in rulings_module._parse(data)}
    except KitError:
        return False


def _tier_step(root: Path, task_id: str, branch: str, checks: dict, meta: dict) -> bool:
    """The guard of every lighter path, judged from main; prints `FAILED: tier ...` and returns False.

    A full-tier task on the SPEC path passes untouched. Any other task must have its lower tier switched on
    in main's checks.yaml, its ruling on main, no change to a full-tier path and, on the light tier, changes
    only under the light paths.
    """
    tier, fast, ruling = meta["tier"], meta["fast"], meta["ruling"]
    if tier == "full":
        if fast:
            _out(f"FAILED: tier {task_id} is full-tier and the fast path is never available for the full tier")
        return not fast
    tiers = checks["tiers"]
    if not tiers["full_paths"]:
        _out(f"FAILED: tier {task_id} is {tier} but {MAIN}'s checks.yaml lists no tiers.full_paths: "
             "the lower tiers are not switched on")
        return False
    if fast and not _ruling_on_main(root, ruling):
        _out(f"FAILED: tier {task_id} is on the fast path by {ruling or 'no ruling'}, "
             f"which is not a ruling in program/rulings.md on {MAIN}")
        return False
    changed = sorted(_own_changes(root, branch))
    full = [path for path in changed if _under(path, (*BUILTIN_FULL, *tiers["full_paths"]))]
    if full:
        _out(f"FAILED: tier {task_id} is {tier} but changes full-tier paths: {', '.join(full)} "
             f"(raise it on {MAIN}: pk status tier {task_id} full --ruling R<n>)")
        return False
    if tier == "light":
        if not tiers["light_paths"] or not _ruling_on_main(root, tiers["light_ruling"]):
            _out(f"FAILED: tier {task_id} is light but {MAIN} has not switched the light tier on "
                 "(tiers.light_ruling must be a ruling on main and tiers.light_paths must list paths)")
            return False
        outside = [path for path in changed if not _under(path, tiers["light_paths"])]
        if outside:
            _out(f"FAILED: tier {task_id} is light but changes paths outside tiers.light_paths: "
                 f"{', '.join(outside)}")
            return False
    return True


def _tier_unchanged(tree: Path, task_id: str, meta: dict) -> bool:
    """Whether the status record in `tree` (a worktree or a trial merge) still says what main's says.

    A record that dropped the `tier` field main's record names is a change, though it reads as `full`: only a
    record written before tiers existed is exempt from the full tier's acceptance quota.
    """
    path = tree / "program" / "status" / f"{task_id}.json"
    if not path.is_file():
        return True
    try:
        record = read_json(path)
    except KitError:
        record = None
    own = ({"tier": status_module.tier_of(record), "fast": status_module.is_fast(record),
            "ruling": record.get("ruling", "")} if isinstance(record, dict) else None)
    if own is not None and "tier" not in record and "tier" in (status_at(tree, task_id) or {}):
        own = None
    if own != meta:
        _out(f"FAILED: tier program/status/{task_id}.json changes the tier, fast path or ruling recorded on {MAIN}")
        return False
    return True


def _results_problems(data, task_id: str, head: str | None, root=None) -> list[str]:
    """Why a results record does not pass the hand-back gate (empty when it does); `head` None skips the head check.

    The rules live in `evidence.gate_problems` (the status machine applies them too), the derived-output lint
    included; here every problem is escaped, because it quotes values the record controls.
    """
    return [_show(problem) for problem in evidence_module.gate_problems(data, task_id, head, root)]


def _changes(wt: Path) -> list[str]:
    """Every dirty path of a worktree, one string each (a rename reads `new (renamed from old)`).

    Reads `git status --porcelain=v1 -z` raw: each entry is two status characters, a space and the path,
    and a rename or copy is followed by a field holding its source path.
    """
    fields = _git_fields(wt, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    changes, index = [], 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        path = entry[3:]
        if entry[0] in "RC" or entry[1] in "RC":
            source = fields[index] if index < len(fields) else "?"
            index += 1
            path = f"{path} (renamed from {source})"
        changes.append(path)
    return changes


def _unexpected_changes(wt: Path, allowed: str) -> list[str]:
    return [path for path in _changes(wt) if path != allowed]


def _evidence_step(wt: Path, task_id: str, env: dict | None = None, reused: dict | None = None,
                   limit: int = STEP_TIMEOUT, gate_run: dict | None = None) -> bool:
    """Run produce.py (with `env`), or write the reused record when `reused` names one, then judge the task's
    latest results record.

    A record appended by this run must pass the gate's checks at the worktree HEAD. When produce.py appended
    nothing, the latest record must still be fresh: its `head` an ancestor of HEAD and none of its inputs changed
    since (a task whose own source changed needs a new record; a shared input changed by another task does not
    make it refresh anything else). The record history must be intact since the branch left main. The new record
    and the task's own pointer (`program/evidence/<ID>/latest.json`) are the only changes allowed in the worktree.
    produce.py runs under `limit` seconds (`evidence_limit`).
    """
    produce = f"program/evidence/{task_id}/produce.py"
    if not (wt / produce).is_file():
        _out(f"FAILED: evidence {produce} is missing")
        return False
    try:
        before = store.read_pointer(wt, task_id).get("results")
    except KitError as exc:
        _out("FAILED: evidence " + " ".join(str(exc).split()))
        return False
    if reused is not None:
        try:
            written = reuse_module.write(wt, task_id, reused, gate_run=gate_run)
        except KitError as exc:
            _out("FAILED: evidence " + " ".join(str(exc).replace(str(wt) + "/", "").split()))
            return False
        _out(f"step evidence: reused {reused['entry']['path']}, wrote {written['path']}")
    elif not _run_commands("evidence", [(["python3", produce], 0)], wt, env=env, timeout=limit):
        return False
    head = git(wt, "rev-parse", "HEAD")
    try:
        entry = store.read_pointer(wt, task_id).get("results")
        if entry is None:
            _out("FAILED: evidence")
            _out(f"{store.pointer_path(task_id)} names no results record of {task_id}")
            return False
        data = store.load(wt, entry["path"], entry["digest"])
    except KitError as exc:
        _out("FAILED: evidence " + " ".join(str(exc).replace(str(wt) + "/", "").split()))
        return False
    new = entry != before
    problems = _results_problems(data, task_id, head if new else None, wt)
    if not problems and not new:
        recorded = data["head"]
        code, _ = run_argv(["git", "-C", str(wt), "merge-base", "--is-ancestor", recorded, head], wt)
        changed = stale_module.changed_inputs(wt, head, store.input_digests(data["inputs"])) if code == 0 else {}
        late = latework.late_work(wt, task_id, recorded, head) if code == 0 and not changed else None
        if late:  # the record still holds for its inputs, but it is the one QA would accept: say what merge refuses
            _out(f"late work: {produce} appended no results record, and pk merge refuses the tip over the latest one "
                 f"until a new record names it: {_show(late)}")
        if code != 0:
            problems = [f"head: {recorded} of the latest record is not an ancestor of {head}"]
        elif changed:
            problems = [f"the task's own inputs changed since {recorded} ({_show(', '.join(changed))}): "
                        f"{produce} must append a new results record"]
    base = git(wt, "merge-base", MAIN, head)
    problems += [_show(p) for p in store.integrity(wt, base, {entry["path"]} if new else set())]
    if problems:
        _out("FAILED: evidence")
        for problem in problems:
            _out(problem)
        return False
    allowed = {store.pointer_path(task_id), entry["path"]} if new else set()
    extra = [path for path in _changes(wt) if path not in allowed]
    for path in extra:
        _out(f"FAILED: evidence unexpected change: {path}")
    return not extra


def _stale_step(wt: Path) -> bool:
    """The drift report against the worktree's HEAD: information, never a failure; an unreadable record fails."""
    report = stale_module.drift_report(wt, "HEAD", references=False)  # the task's own record; pk stale has the rest
    _out(f"drift: {report['drifted']} of {report['checked']} record(s) drifted from HEAD")
    for row in report["tasks"]:
        if row["state"] == "drifted":
            _out(f"{row['task_id']} drifted since {row['head']}: {', '.join(row['changed_inputs'])}")
    for row in report["unreadable"]:
        _out(f"FAILED: stale unreadable record {row['path']}: {row['error']}")
    return not report["unreadable"]


_TIER_LINE = re.compile(r"Tier:\s*([a-z]+)\s*\Z")
_RULING_LINE = re.compile(r"Ruling:\s*(\S*)\s*\Z")


def _frozen_brief(root: Path, tree: Path, task_id: str, meta: dict) -> bytes | None:
    """Main's BRIEF.md of a fast-path task, when the tree's copy is byte-identical, it has the fast-path headings
    and its `Tier:` and `Ruling:` lines say what the status record on main says.

    The brief stands in for SPEC, PLAN and the spec-QA record, so it is held to the same rule: it must be on
    main (part of the dispatch commit) and a branch may not change it. Prints the failure line and returns None
    otherwise.
    """
    rel = f"program/tasks/{task_id}/BRIEF.md"
    try:
        authoritative = _git_bytes(root, "show", f"{MAIN}:{rel}")
    except KitError:
        _out(f"FAILED: brief {rel} is missing on {MAIN}")
        return None
    own = tree / rel
    if (own.read_bytes() if own.is_file() else None) != authoritative:
        _out(f"FAILED: brief {rel} differs from {MAIN} {FIX_ON_MAIN}")
        return None
    problems = brief_problems(authoritative.decode("utf-8", "replace"), meta["tier"], meta["ruling"],
                              where=f"on {MAIN} ", against="the status record says")
    if problems:
        _out(f"FAILED: brief {rel} {problems[0]}")
        return None
    return authoritative


def brief_problems(text: str, tier: str, ruling: str, where: str = "", against: str = "the status record says",
                   commands: bool = False) -> list[str]:
    """What stops a fast-path brief `text` from standing for a task of `tier` by `ruling`, in the gate's order.

    The four fast-path sections (one problem naming every missing one); then exactly one `Tier:` and one `Ruling:`
    line saying `tier` and `ruling`; with `commands` (0.5.5, the dispatch check) a standard-tier brief must list at
    least one exact command that parses. The hand-back gate and the merge check print the first; `pk status set
    <ID> in_progress --fast` (KF-24) refuses with all of them, before anything is committed.
    """
    lines = {line.strip() for line in drop_bom(text).splitlines()}
    problems = []
    missing = [heading for heading in FAST_BRIEF_HEADINGS if heading not in lines]
    if missing:
        problems.append(f"lacks the section(s) {', '.join(missing)}")
    for label, pattern, recorded in (("Tier", _TIER_LINE, tier), ("Ruling", _RULING_LINE, ruling)):
        stated = sorted(m.group(1) for m in map(pattern.match, lines) if m)
        if stated != [recorded]:
            problems.append(f"{where}says "
                            f"{', '.join(f'{label}: {_show(value)}' for value in stated) if stated else f'no {label}: line'}, "
                            f"{against} {recorded or 'none'}")
    if commands and tier != "light":
        try:
            if not parse_plan(drop_bom(text)):
                problems.append(f'lists no command under "{PLAN_SECTION}" (a {tier}-tier brief lists at least one)')
        except KitError as exc:
            problems.append(str(exc))
    return problems


def _spec_tier_ok(root: Path, task_id: str, tier: str) -> bool:
    """A SPEC-path task below the full tier must carry `Tier: <tier>` in its SPEC on main, and it must agree."""
    try:
        spec = drop_bom(_git_bytes(root, "show", f"{MAIN}:program/tasks/{task_id}/SPEC.md").decode("utf-8", "replace"))
    except KitError:
        return True  # the identity check reports a missing SPEC
    stated = [m.group(1) for m in map(_TIER_LINE.match, spec.splitlines()) if m]
    if (tier != "full" and stated != [tier]) or (stated and stated != [tier]):
        _out(f"FAILED: spec program/tasks/{task_id}/SPEC.md on {MAIN} says "
             f"{'Tier: ' + ', '.join(stated) if stated else 'no Tier: line'}, the status record says {tier}")
        return False
    return True


def _definition(root: Path, tree: Path, task_id: str, meta: dict) -> bytes | None:
    """The bytes the task's commands are read from: main's BRIEF.md on the fast path, else main's PLAN.md."""
    if not _frozen_contract(root, tree, task_id):
        return None
    if meta["fast"]:
        return _frozen_brief(root, tree, task_id, meta)
    if not _spec_tier_ok(root, task_id, meta["tier"]):
        return None
    return _frozen_plan(root, tree, task_id)


def _frozen_contract(root: Path, tree: Path, task_id: str) -> bool:
    """Whether the task's CONTRACT.md, when main has one, is byte-identical in `tree`; prints the failure line.

    The contract of a task with a server part and a client part is part of its definition: it goes to main in
    the dispatch commit, where every worktree sees it, and the controller appends changes to it on main. A
    branch that edits its own copy has changed the interface the other part is building against.
    """
    rel = f"program/tasks/{task_id}/CONTRACT.md"
    try:
        authoritative = _git_bytes(root, "show", f"{MAIN}:{rel}")
    except KitError:
        return True  # no contract on main: nothing to hold the branch to
    own = tree / rel
    if (own.read_bytes() if own.is_file() else None) != authoritative:
        _out(f"FAILED: contract {rel} differs from {MAIN} {FIX_ON_MAIN}")
        return False
    return True


def _frozen_plan(root: Path, tree: Path, task_id: str) -> bytes | None:
    """Main's PLAN.md for the task, when the task's SPEC.md, PLAN.md and review.md in `tree` are byte-identical
    to main's.

    Otherwise prints the failure line of the first file that fails and returns None: a branch may not narrow
    the SPEC it is reviewed against, ease the PLAN it is run by or rewrite the spec-QA record (`review.md`) of
    its own dispatch. All three must exist on main and be the same bytes in `tree`. A review record that main
    does not have is `FAILED: review <path> is missing on main`, whatever the branch holds: the record is part
    of the dispatch commit, so a task without one was dispatched without spec QA and a branch cannot supply it.
    """
    plan = None
    for step, name in (("spec", "SPEC.md"), ("plan", "PLAN.md"), ("review", "review.md")):
        rel = f"program/tasks/{task_id}/{name}"
        try:
            authoritative = _git_bytes(root, "show", f"{MAIN}:{rel}")
        except KitError:
            authoritative = None
        if authoritative is None and name == "review.md":
            _out(f"FAILED: {step} {rel} is missing on {MAIN}")
            return None
        own = tree / rel
        if authoritative is None or (own.read_bytes() if own.is_file() else None) != authoritative:
            _out(f"FAILED: {step} {rel} differs from {MAIN} {FIX_ON_MAIN}")
            return None
        if name == "PLAN.md":
            plan = authoritative
    return plan


PLANTS_WRAP_ENV = "PK_PLANTS_WRAP"  # 0.10.0: the wrapper of the plants beside the test step (shell words)
EARLY_STOP_GRACE = 10  # seconds the plants beside the test step get to end after SIGTERM, before SIGKILL
EARLY_START_GRACE = 120  # seconds the evidence step gives them to start judging (their producer's own set-up)


class EarlyPlants:
    """The planted bugs judged beside the test step (0.10.0, `evidence.early_plants`).

    Once the build and the compile check passed, the gate adds a detached worktree of the task's head (outside the
    task worktree, so the test step and the scans never see it) and starts the task's producer there, in the
    background, under the wrapper PK_PLANTS_WRAP names (shell words, for example a second slot of the machine;
    `pk remote` sets it from `remote.plants_wrap`), with PK_PLANTS_EARLY naming a verdict file. In that run the
    producer's commands are not run (each says it passed, so the producer reaches its planted bugs), its planted bugs
    are judged as always, and `Evidence.planted_bugs` writes their verdicts to the file and ends the run; `write`
    refuses, so that run never makes a record.

    The test, scan, extra-gate, e2e and plan steps run meanwhile. A failure of any of them stops it (its process group
    gets SIGTERM, then SIGKILL) and the gate fails as before. Before the evidence step the gate waits for it, within
    the evidence step's limit, when it started judging (within EARLY_START_GRACE seconds); one that had not (still
    waiting for its wrapper's slot) is stopped. Its verdicts reach the evidence step's producer through PK_GATE_PLANTS: `planted_bugs` takes a
    killed row (and a self-test row that did not build) judged at the same head with the same file, edit and argv,
    and judges every other row itself, as before. So a row that was not killed beside the test step is judged again,
    alone, in the evidence step, and the record is the one the gate always judged. Each way it ends is printed as a
    `step plants-early:` line; a run that gave no verdicts keeps its output as a kept log.
    """

    def __init__(self, wt: Path, task_id: str, folder: Path, sha: str):
        self.wt, self.task_id, self.folder, self.sha = wt, task_id, folder, sha
        self.tree = folder / "early-tree"
        self.verdicts = folder / "early-plants.json"
        self.log = folder / "early-plants.log"
        self.proc: subprocess.Popen | None = None
        self.started = time.monotonic()
        self.ended: str | None = None
        self._tracked = None

    @classmethod
    def start(cls, wt: Path, task_id: str, folder: Path) -> "EarlyPlants | None":
        sha = git(wt, "rev-parse", "HEAD")
        run = cls(wt, task_id, folder, sha)
        raw = os.environ.get(PLANTS_WRAP_ENV, "").strip()
        try:
            wrap = shlex.split(raw)
        except ValueError:
            _out(f"step plants-early: not started ({PLANTS_WRAP_ENV} is not shell words); the evidence step judges "
                 "every row")
            return None
        produce = f"program/evidence/{task_id}/produce.py"
        if not (wt / produce).is_file():
            return None  # the evidence step says the producer is missing
        code, output = run_argv(["git", "-C", str(wt), "worktree", "add", "-q", "--detach", str(run.tree), sha], wt)
        if code != 0:
            _out(f"step plants-early: not started (no worktree of {sha[:12]}: {_show(' '.join(output.split()))[:200]}"
                 "); the evidence step judges every row")
            return None
        env = dict(os.environ, **{evidence_module.EARLY_PLANTS_ENV: str(run.verdicts)})
        for name in (evidence_module.GATE_TEST_ENV, evidence_module.GATE_PLANTS_ENV):
            env.pop(name, None)
        argv = [*wrap, "python3", produce]
        try:
            with open(run.log, "wb") as out:
                run.proc = subprocess.Popen(argv, cwd=str(run.tree), env=env, stdout=out, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            run._remove_tree()
            _out(f"step plants-early: not started (cannot run {_show(argv[0])}: {_show(exc)}); the evidence step "
                 "judges every row")
            return None
        try:
            import sweep  # late: the registry of pk's long-running children (0.6.2, KF-60)

            run._tracked = sweep.tracked(wt, run.proc.pid, "gate plants-early", argv)
            run._tracked.__enter__()
        except Exception:  # noqa: BLE001 - the registry only helps pk sweep; the run goes on without it
            run._tracked = None
        how = f"under {_show(shlex.join(wrap))}" if wrap else "with no wrapper"
        _out(f"step plants-early: started beside the test step, {how}, in a worktree of {sha[:12]}")
        return run

    def _signal(self, sig: int) -> None:
        """`sig` to its process group (it leads its own session), so the mirrors' builds and tests end with it."""
        try:
            os.killpg(self.proc.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:
            with contextlib.suppress(OSError):
                self.proc.send_signal(sig)

    def _end(self) -> int | None:
        """Stop the run (SIGTERM, then SIGKILL after EARLY_STOP_GRACE s) and return its exit, or None."""
        import signal as signals

        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self._signal(signals.SIGTERM)
            try:
                self.proc.wait(timeout=EARLY_STOP_GRACE)
            except subprocess.TimeoutExpired:
                self._signal(signals.SIGKILL)
                self.proc.wait()
        return self.proc.returncode

    def _seconds(self) -> str:
        return f"{time.monotonic() - self.started:.0f} s"

    def stop(self, why: str) -> None:
        """Stop it because a step beside it failed; say how far it got."""
        if self.proc is None or self.ended is not None:
            return
        running = self.proc.poll() is None
        self._end()
        self.ended = "stopped"
        rows = self._judged_lines()
        if running:
            _out(f"step plants-early: stopped after {self._seconds()} ({why}); {rows} planted-bug line(s) printed "
                 "by then")
        else:
            _out(f"step plants-early: had ended ({exit_text(self.proc.returncode)}) when {why}")

    def _log_text(self) -> str:
        """Its output so far, any bytes that are not UTF-8 replaced; empty when it cannot be read."""
        try:
            with open(self.log, "rb") as handle:
                raw = handle.read()
        except OSError:
            return ""
        return raw.decode("utf-8", "replace")

    def _judged_lines(self) -> int:
        text = self._log_text()
        return sum(1 for line in text.splitlines() if line.startswith("plant "))

    def finish(self, limit: int) -> Path | None:
        """Before the evidence step: wait for it (within `limit` seconds) if it started judging, else stop it; the
        verdict file when it gave one for this head, else None (the evidence step then judges every row)."""
        if self.proc is None or self.ended is not None:
            return None
        if self.proc.poll() is None:
            marker = self.verdicts.with_name(self.verdicts.name + ".started")
            until = time.monotonic() + EARLY_START_GRACE
            while not marker.exists() and self.proc.poll() is None and time.monotonic() < until:
                time.sleep(0.2)
            if not marker.exists() and self.proc.poll() is None:
                self._end()
                self.ended = "stopped"
                _out(f"step plants-early: stopped after {self._seconds()}: it had not started judging when the "
                     "evidence step began; the evidence step judges every row")
                return None
            _out("step plants-early: still judging; the evidence step waits for it")
            try:
                self.proc.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                self._end()
                self.ended = "stopped"
                _out(f"step plants-early: stopped at the evidence step's limit ({limit} s); the evidence step judges "
                     "every row")
                return None
        self.ended = "finished"
        code = self.proc.returncode
        try:
            data = json.loads(read_text(self.verdicts))
        except (KitError, ValueError):
            data = None
        rows = data.get("rows") if isinstance(data, dict) and data.get("head") == self.sha else None
        if code != 0 or not isinstance(rows, list):
            output = self._log_text()
            lines = _failure_tail("plants-early", f"step plants-early: {' '.join(['python3', 'produce.py'])} "
                                  f"({exit_text(code)})", output)
            _out(f"step plants-early: gave no verdicts ({exit_text(code)}, after {self._seconds()}); the evidence "
                 "step judges every row")
            for line in lines:
                _out(line)
            return None
        killed = sum(1 for row in rows if isinstance(row, dict) and row.get("killed") is True)
        _out(f"step plants-early: {len(rows)} row(s) judged beside the test step in {self._seconds()}, {killed} "
             "killed; the evidence step takes the killed rows and judges the rest")
        return self.verdicts

    def _remove_tree(self) -> None:
        run_argv(["git", "-C", str(self.wt), "worktree", "remove", "--force", str(self.tree)], self.wt)
        shutil.rmtree(self.tree, ignore_errors=True)
        run_argv(["git", "-C", str(self.wt), "worktree", "prune"], self.wt)

    def close(self) -> None:
        """Always, when the gate leaves: stop it if it still runs, then remove its worktree."""
        if self.proc is not None and self.proc.poll() is None:
            self._end()
            if self.ended is None:
                _out(f"step plants-early: stopped after {self._seconds()} (the gate ended first)")
        if self._tracked is not None:
            with contextlib.suppress(Exception):
                self._tracked.__exit__(None, None, None)
        self._remove_tree()


def _run_light(checks: dict, where: Path) -> int:
    """The light tier's whole gate: build, compile check and scans. No tests, no PLAN commands, no evidence."""
    for step in LIGHT_STEPS:
        if not _run_commands(step, _commands(checks[step]), where, timeout=step_limit(checks, step)):
            return 1
    return 0


def _reusable(checks: dict, task_id: str, wt: Path, no_reuse: bool) -> dict | None:
    """The record the hand-back may reuse (`evidence.reuse_unchanged_code`), saying why or why not; else None."""
    if not checks["evidence"]["reuse_unchanged_code"]:
        return None
    if no_reuse:
        _out("evidence reuse: off for this run (--no-reuse)")
        return None
    found, why = reuse_module.find(wt, task_id, checks["evidence"])
    if found is None:
        _out(f"evidence reuse: none, {why}")
        return None
    _out(f"evidence reuse: {found['entry']['path']} at {found['data']['head']} has the same code as HEAD; "
         "the test step and produce.py do not run")
    return found


ESTIMATE_SHARE = 0.8  # warn when the planted bugs alone are estimated to take this share of the evidence step's limit
LIMIT_MARGIN = 2  # the scaled evidence limit is this many times the planted-bug estimate (0.5.5)
ROW_SECONDS = 120  # seconds per judged row and worker when no record timed its planted bugs (0.5.5)


def _last_rows(wt: Path, task_id: str) -> tuple[str, int, float | None] | None:
    """(path, judged planted-bug rows, measured seconds per row and worker or None) of the task's latest results
    record, or None when there is none or it does not read."""
    try:
        entry = store.read_pointer(wt, task_id).get("results")
        data = store.load(wt, entry["path"], entry["digest"]) if entry is not None else None
    except KitError:
        return None
    if not isinstance(data, dict) or evidence_module.validate_results(data):
        return None
    rows = sum(1 for row in data["planted_bugs"] if not evidence_module.is_deferred(row))
    timing = data.get("planted_bugs_timing")
    per_row = timing["seconds"] * timing["workers"] / timing["rows"] if isinstance(timing, dict) else None
    return entry["path"], rows, per_row


def evidence_limit(wt: Path, task_id: str, config: dict | None = None, workers: int | None = None) -> tuple[int, str]:
    """The evidence step's time limit in seconds and the line that says where it came from (0.5.5, KF-23).

    `evidence.step_timeout` of checks.yaml (`config`, the parsed `evidence` section) when set. Otherwise it scales
    with the task's latest results record: LIMIT_MARGIN times its judged planted-bug rows, times the seconds per row
    and worker that record measured (ROW_SECONDS when it timed nothing), divided by this run's workers. Never below
    STEP_TIMEOUT, the 3600 s every gate step had before; a task without a record gets exactly that.
    """
    configured = (config or {}).get("step_timeout")
    if configured is not None:
        limit = max(STEP_TIMEOUT, configured)
        return limit, f"evidence limit: {limit} s (evidence.step_timeout in program/checks.yaml)"
    last = _last_rows(wt, task_id)
    try:
        count = evidence_module.plant_workers(wt, workers)
    except KitError:
        count = 1
    if last is None:
        return STEP_TIMEOUT, f"evidence limit: {STEP_TIMEOUT} s (no results record to scale from)"
    path, rows, measured = last
    per_row = measured if measured is not None else ROW_SECONDS
    scaled = math.ceil(LIMIT_MARGIN * rows * per_row / count)
    how = (f"{LIMIT_MARGIN} x {rows} judged planted-bug rows in {path} x {per_row:.1f} s per row and worker "
           f"({'measured' if measured is not None else 'no timing recorded: the default'}) / {count} worker(s) "
           f"is {scaled} s")
    if scaled <= STEP_TIMEOUT:
        return STEP_TIMEOUT, f"evidence limit: {STEP_TIMEOUT} s, the floor ({how})"
    return scaled, f"evidence limit: {scaled} s ({how}; evidence.step_timeout in program/checks.yaml sets it)"


def plant_estimate(wt: Path, task_id: str, workers: int | None = None, limit: int = STEP_TIMEOUT) -> str | None:
    """A warning when the judged planted-bug rows may not fit the evidence step's `limit`, else None (0.5.3).

    The estimate needs a results record that timed its planted bugs (`planted_bugs_timing`, written from 0.5.3): its
    judged row count, times the seconds per row and worker it measured, divided by the workers this run will use.
    Without one there is no estimate. It is a warning: the gate runs on."""
    try:
        entry = store.read_pointer(wt, task_id).get("results")
        data = store.load(wt, entry["path"], entry["digest"]) if entry is not None else None
        count = evidence_module.plant_workers(wt, workers)
    except KitError:
        return None
    timing = data.get("planted_bugs_timing") if isinstance(data, dict) else None
    if not isinstance(timing, dict) or evidence_module.validate_results(data):
        return None
    rows = sum(1 for row in data["planted_bugs"] if not evidence_module.is_deferred(row))
    per_row = timing["seconds"] * timing["workers"] / timing["rows"]
    estimate = rows * per_row / count
    if estimate < ESTIMATE_SHARE * limit:
        return None
    return (f"evidence estimate: about {estimate:.0f} s for {rows} judged planted-bug rows with {count} worker(s) "
            f"({per_row:.1f} s per row and worker in {entry['path']}), against the evidence step's {limit} s limit; "
            "mark gap rows `defer: true` in the producer and judge them with pk gate plants after the gate, raise "
            "evidence.plant_workers in program/checks.yaml, or split the task (a warning: the gate runs on)")


def _run_steps(checks: dict, task_id: str, wt: Path, trial: Path, authoritative: bytes, meta: dict,
               no_reuse: bool = False, e2e: list[str] | None = None, no_resume: bool = False,
               root: Path | None = None, sha: str | None = None) -> int:
    global _RESUME
    resume = checks["gate_runs"]["resume_passed_steps"] and not no_resume and meta["tier"] != "light"
    if resume:  # 0.8.0, KF-80: the identity of the tree the steps run on, read once from the trial merge itself
        tree = stepmarks.tree_identity(root or wt, wt, trial)
        if tree is not None and sha is not None and tree["head"] != sha:
            tree = None  # the branch moved since the gate began: nothing is resumed or marked
        if tree is not None:
            _RESUME = {"task": task_id, "wt": wt, "tree": tree,
                       "build_tree": _build_tree(tree, trial),
                       "common": Path(git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir"))}
    try:
        return _run_steps_resuming(checks, task_id, wt, trial, authoritative, meta, no_reuse, e2e)
    finally:
        _RESUME = None


def _run_steps_resuming(checks: dict, task_id: str, wt: Path, trial: Path, authoritative: bytes, meta: dict,
                        no_reuse: bool, e2e: list[str] | None) -> int:
    if not _tier_unchanged(wt, task_id, meta):
        return 1
    if meta["tier"] == "light":
        return _run_light(checks, trial)
    reused = _reusable(checks, task_id, wt, no_reuse)
    limit = STEP_TIMEOUT
    if reused is None:
        limit, said = evidence_limit(wt, task_id, checks["evidence"])
        if limit != STEP_TIMEOUT:  # the 3600 s every gate printed nothing about stays silent
            _out(said)
        warning = plant_estimate(wt, task_id, limit=limit)
        if warning:
            _out(warning)
    after = fail_fast_after(checks)  # 0.14.0: the quick checks; the producer check never needs the build
    if after is not None and not fail_fast_step(checks, task_id, wt, authoritative, meta["fast"],
                                                "all" if after == "start" else "producer"):
        return 1
    rebuild = after == "build" and _RESUME is not None and not _fail_fast_marked(checks, task_id, authoritative)
    for step in ("build", "compile_check"):  # rebuild: a resumed build writes nothing into this fresh trial merge
        if _RESUME is not None:
            ok = _print_result(_gate_step(step, checks, trial, None, "build_tree", read=not rebuild))
        else:
            ok = _run_commands(step, _commands(checks[step]), trial, timeout=step_limit(checks, step))
        if not ok:
            return 1
    if after == "build" and not fail_fast_step(checks, task_id, trial, authoritative, meta["fast"], "checks",
                                               "build_tree"):  # in the trial merge the build just built
        return 1
    results = Path(tempfile.mkdtemp(prefix="pk-gate-test-"))  # outside the worktree, removed below
    early = None
    try:
        if reused is None and checks["evidence"]["early_plants"]:  # 0.10.0: the plants beside the test step
            early = EarlyPlants.start(wt, task_id, results)
        return _late_and_evidence(checks, task_id, wt, authoritative, meta, reused, results, limit, e2e or [],
                                  early)
    finally:
        if early is not None:
            early.close()
        shutil.rmtree(results, ignore_errors=True)


def _late_and_evidence(checks: dict, task_id: str, wt: Path, authoritative: bytes, meta: dict, reused: dict | None,
                       results: Path, limit: int = STEP_TIMEOUT, e2e: list[str] | None = None,
                       early: "EarlyPlants | None" = None) -> int:
    sink: list = []
    if reused is not None:
        _out("step test: skipped (the reused record holds its results)")
    if not _run_late_steps(checks, wt, skip=("test",) if reused is not None else (), sink=sink):
        if early is not None:
            early.stop("a step beside it failed")
        return 1
    if not _e2e_step(checks, wt, e2e or [], merge=False):
        if early is not None:
            early.stop("the e2e step failed")
        return 1
    path = results / "test-step.json"
    head = git(wt, "rev-parse", "HEAD")
    write_json(path, test_step_file(checks, wt, head, sink, task_id, head, gate_run(checks)))
    try:
        plan = parse_plan(drop_bom(authoritative.decode("utf-8", "replace")))
    except KitError as exc:
        _out(f"FAILED: plan {exc}")
        return 1
    if not plan:
        _out(f'FAILED: {"brief" if meta["fast"] else "plan"} no commands under "{PLAN_SECTION}"')
        return 1
    # KF-33 (0.6.0): with evidence.plan_reuse_test, a PLAN command identical to a test command of this run's test step
    # (same argv, same worktree) takes its result; the test step's results file for produce.py stays as it was.
    recorded = _full_entries(sink) if checks["evidence"]["plan_reuse_test"] and reused is None else None
    if not _run_commands("plan", plan, wt, recorded=recorded, timeout=step_limit(checks, "plan")):
        if early is not None:
            early.stop("the plan step failed")
        return 1
    env = dict(os.environ, **{evidence_module.GATE_TEST_ENV: str(path)})
    env.pop(evidence_module.GATE_PLANTS_ENV, None)
    verdicts = early.finish(limit) if early is not None else None
    if verdicts is not None:
        env[evidence_module.GATE_PLANTS_ENV] = str(verdicts)
    if not _evidence_step(wt, task_id, env=env, reused=reused, limit=limit):
        return 1
    return 0 if _stale_step(wt) else 1


def _stack_ok(root: Path, task_id: str, checks: dict, sha: str, before=()) -> bool:
    """Whether the task carries no other task's unmerged work (`stack`, 0.15.0; always True while `stacked_tasks` is
    off). Prints `FAILED: stack ...` and returns False otherwise. `before`: the members before it in its train."""
    global _REFUSED_AT
    problem = stack.problem(root, task_id, checks["stacked_tasks"], sha, before)
    if problem:
        _REFUSED_AT = "stack"
        _out(f"FAILED: stack {problem}")
    return problem is None


def _ext_ready(root: Path, what: str) -> bool:
    """Whether the gate may run as far as the extensions go (0.7.0): PK_EXT_FROM is unset and every declared module
    loaded from main. Prints `FAILED: ext ...` and returns False otherwise."""
    problem = ext.development_refusal(what) or ext.load_problem(root, what)
    if problem:
        _out(f"FAILED: ext {problem}")
        return False
    return True


EXT_CHECK = "ext-check"


def ext_check_step(root: Path, checks: dict, branch: str, tree: Path) -> bool:
    """`pk ext check` on the tree the merge would make, whenever that tree declares extensions (0.7.0).

    The gates judge a branch by main's extensions, so a branch that changes `program/extensions.yaml` or anything
    under `program/extensions/` would otherwise reach main untried; so would a branch that changes code an extension
    imports from elsewhere in the repository. So whenever `tree` (the trial merge: the branch's tree merged with main)
    holds `program/extensions.yaml`, this kit step runs `pk ext check` in it with PK_EXT_FROM=worktree, in one child
    process, so the declaration and every module must load and register cleanly from the merged tree; nothing of
    theirs runs in the gate itself. Prints `step ext-check: ok` or `FAILED: ext-check ...` with the child's output
    tail; True when it passed or did not apply (no declaration in the merged tree).
    """
    if not (Path(tree) / ext.DECLARATION).is_file():
        return True
    changed = [path for path in _own_changes(root, branch, MAIN_REF) if _under(path, ext.PATHS)]
    said = (f"the branch changes {_listed(changed)}" if changed
            else "the branch changes no extension file (code they import may have changed)")
    pk_script = Path(__file__).resolve().parent / "pk.py"
    code, output = run_argv([sys.executable, str(pk_script), "ext", "check"], tree,
                            env=dict(os.environ, **{ext.ENV: ext.WORKTREE}), timeout=step_limit(checks, "ext"))
    if code == 0:
        _out(f"step {EXT_CHECK}: ok ({_listed(changed) + ' changed: ' if changed else ''}the merged tree's "
             "extensions load)")
        return True
    _out(f"FAILED: {EXT_CHECK} {said}, and the merged tree's extensions do not load "
         f"(pk ext check with {ext.ENV}={ext.WORKTREE} in the trial merge: {exit_text(code)})")
    for line in _failure_tail(EXT_CHECK, f"step {EXT_CHECK}: pk ext check ({exit_text(code)})", output):
        _out(line)
    return False


def prepare_tree_step(root: Path, checks: dict, tree: Path, purpose: str, head: str) -> bool:
    """The extensions' tree preparers (0.7.1) in `tree`, the tree the kit just made, before any step runs there.

    Each prints `step ext:<module>.prepare_tree: ok (<purpose> tree)` or `FAILED: ext:<module>.prepare_tree <why>`;
    what it printed follows with the tail prefix. False on the first refusal: one that raised, exited, timed out,
    returned anything but None or changed what `git status` shows (a path that is not git-ignored). Without
    extensions, or without a preparer, it prints nothing and returns True.
    """
    try:
        results = ext.prepare_tree(root, tree, purpose, head, step_limit(checks, "ext"))
    except KitError as exc:
        _out(f"FAILED: ext {exc}")
        return False
    for module, problem, lines in results:
        label = f"ext:{module}.prepare_tree"
        _out(f"FAILED: {label} {problem}" if problem else f"step {label}: ok ({purpose} tree)")
        tail = (_failure_tail(label, f"step {label}: {problem}", "\n".join(lines), lines) if problem
                else [TAIL_PREFIX + line for line in lines[-TAIL_LINES:]])
        for line in tail:
            _out(line)
        if problem:
            return False
    return True


def ext_steps(gate: str, root: Path, checks: dict, task_id: str, branch: str, head: str, path: Path,
              worktree: Path | None = None, trial: Path | None = None) -> int:
    """The extensions' gate steps for `gate` (0.7.0), after the kit's own and before the `OK:` line: 0 when all pass.

    Each prints `step ext:<module>.<name>: ok`, or `FAILED: ext:<module>.<name> ...`; its lines (and anything it
    or a child process it started printed while it ran) follow with the tail prefix, so none can read as an `OK:`
    line. Each runs under the step timeout. Main is read again here: a module that no longer loads fails the gate.
    """
    try:
        steps = ext.steps_for(root, gate)  # refuses when a module stopped loading since the gate began (M2)
    except KitError as exc:
        _out(f"FAILED: ext {exc}")
        return 1
    if not steps:
        return 0
    limit = step_limit(checks, "ext")
    ctx = ext.GateContext(gate=gate, root=root, task_id=task_id, branch=branch, path=Path(path), head=head,
                          worktree=worktree, trial=trial)
    for module, name, fn in steps:
        label = f"ext:{module}.{name}"
        ok, lines = ext.run_step(fn, ctx, limit)
        if ok:
            _out(f"step {label}: ok")
        else:
            _out(f"FAILED: {label} (not ok)")
        tail = (_failure_tail(label, f"step {label}: not ok", "\n".join(lines), lines) if not ok
                else [TAIL_PREFIX + line for line in lines[-TAIL_LINES:]])
        for line in tail:
            _out(line)
        if not ok:
            return 1
    return 0


def _concluded(root: Path, task_id: str | None, kind: str, branch, run) -> int:
    """Run a gate body, then print its outcome line and, when it passed, the `OK:` line last (0.8.0, KF-79).

    The class is the first failed step's (`_FAILURE`), else `refused`. The record goes beside the kept logs (never
    when the branch names no task), a retryable class that repeats at the same head, main and step becomes `test`,
    and the exit code is 75 for `infra` and `timeout`, else 1. An exception from `run` is not an outcome.
    """
    global _FAILURE, _PATTERNS, _REFUSED_AT, _PASSED
    _FAILURE, _PATTERNS, _REFUSED_AT, _PASSED = None, [], "gate", None
    refusal = None
    try:
        code = run()
    except KitError as exc:  # a refusal that raises (trial merge, rules unreadable): record it, then raise as before
        code, refusal = 1, exc
    try:
        head = _branch_head(root, branch)
    except KitError:
        head = ""
    try:
        main = git(root, "rev-parse", MAIN_REF)
    except KitError:
        main = ""
    if code == 0:
        rec = outcome.record(task_id=task_id or "", kind=kind, result="pass", cls="none", step="", reason="",
                             head=head, main=main, where="local")
    else:
        failure = _FAILURE
        reason = failure["reason"] if failure else _show(refusal) if refusal else "the gate refused the run"
        rec = outcome.record(task_id=task_id or "", kind=kind, result="fail",
                             cls=failure["cls"] if failure else "refused", step=failure["step"] if failure
                             else _REFUSED_AT, reason=reason, head=head, main=main, where="local")
    try:
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        if task_id:
            rec = outcome.demote_repeat(common, task_id, rec)
            outcome.write(common, task_id, rec)
    except (KitError, OSError, ValueError) as exc:  # the line and the exit code stand; say the file is missing
        _out(f"gate outcome file: none ({_show(exc)})")
    _out(outcome.line(rec))
    if refusal is not None:
        raise refusal
    if code == 0 and _PASSED is not None:
        _print_ok(*_PASSED)
    return outcome.exit_code(rec)


def handback(root, task_id: str, branch: str, worktree=None, no_reuse: bool = False,
             no_resume: bool = False) -> int:
    """The hand-back gate; 0 and a final `OK:` line only when every step passed.

    `no_reuse` runs the test step and produce.py even when `evidence.reuse_unchanged_code` would reuse a record.
    `no_resume` (0.8.0, KF-80) runs every step even when `gate_runs.resume_passed_steps` is on, and leaves no marks.
    From 0.8.0 (KF-79) it prints `gate outcome: ...` before the `OK:` line and exits 75 for an `infra` or `timeout`
    failure, 1 for the rest.
    """
    root = Path(root).resolve()
    return _concluded(root, task_id, "handback", branch,
                      lambda: _handback(root, task_id, branch, worktree, no_reuse, no_resume))


def _handback(root: Path, task_id: str, branch: str, worktree, no_reuse: bool, no_resume: bool = False) -> int:
    global _PATTERNS, _REFUSED_AT, _PASSED
    if not _ext_ready(root, "the hand-back gate"):
        return 1
    _task_branch(task_id, branch)
    sha = _branch_head(root, branch)
    wt = _task_worktree(root, task_id, branch, worktree)
    checks = load_checks_at(root, MAIN, require=("build", "test", "scan"))
    _PATTERNS = checks["gate_runs"]["timeout_patterns"]
    if not _stack_ok(root, task_id, checks, sha):
        return 1
    guarded = _guarded_changes(root, task_id, branch, MAIN, checks["guarded_files"])
    if guarded:
        _REFUSED_AT = "guarded_files"
        _out(f"FAILED: guarded files changed: {', '.join(guarded)}")
        return 1
    meta = task_meta(root, task_id)
    if not _tier_step(root, task_id, branch, checks, meta):
        return 1
    authoritative = _definition(root, wt, task_id, meta)
    if authoritative is None:
        return 1
    if meta["tier"] != "light" and not _early_evidence(wt, task_id):
        return 1
    _accepted_late_work(wt, task_id)
    e2e = e2e_reasons(root, branch, checks, merge=False) if meta["tier"] != "light" else []
    with heavy(root, checks, f"gate-handback-{task_id}"), keeping(root, task_id):
        _REFUSED_AT = "trial_merge"
        trial = trial_merge(root, branch)
        _REFUSED_AT = "gate"
        if meta["tier"] != "light":
            _plan_test(root, checks, trial, [meta["tier"]])
        code = _limited(root, checks, lambda: _with_trial(
            root, trial, lambda: (0 if prepare_tree_step(root, checks, trial, "handback", sha) else 1)
            # 0.7.7 (KF-78): and the task worktree, where test, scan, extra_gate, e2e, plan and evidence run
            or (0 if prepare_tree_step(root, checks, wt, "worktree", sha) else 1)
            or (0 if ext_check_step(root, checks, branch, trial) else 1)
            or _run_steps(checks, task_id, wt, trial, authoritative, meta, no_reuse, e2e, no_resume, root, sha)
            or ext_steps("handback", root, checks, task_id, branch, sha, wt, worktree=wt, trial=trial)))
    if code:
        return code
    if git(wt, "rev-parse", "HEAD") != sha or _branch_head(root, branch) != sha:
        _out(f"FAILED: {branch} moved during the gate")
        return 1
    _deferred_lines(wt, task_id, branch)
    _PASSED = ("handback", branch, sha)
    return 0


EARLY = "(checked before the build)"


def _early_evidence(wt: Path, task_id: str) -> bool:
    """The evidence step's cheap refusals, before the trial merge, the build and the test step (0.6.0, KF-35).

    The producer must exist, and the branch since it left main must keep the kit's ownership of the record folders
    and pointers (`store.tree_problems`, what `pk evidence check-tree` prints: no record modified or deleted, no file
    there that is not a valid record, no hand-made pointer). Both were refused before only after the test step; the
    lines are the evidence step's, with EARLY appended. Prints the failure and returns False.
    """
    produce = f"program/evidence/{task_id}/produce.py"
    if not (wt / produce).is_file():
        _out(f"FAILED: evidence {produce} is missing {EARLY}")
        return False
    problems = store.tree_problems(wt, git(wt, "merge-base", MAIN, "HEAD"))
    if problems:
        _out(f"FAILED: evidence {EARLY}")
        for problem in problems:
            _out(_show(problem))
        return False
    return True


FAIL_FAST = "fail_fast"  # the step of gate_runs.fail_fast (0.14.0): a task's quick checks, before the test step
FAIL_FAST_PARTS = ("all", "producer", "checks")  # everything; the producer check alone; the PLAN lines and commands


def whole_suite(checks: dict, argv: list[str]) -> bool:
    """Whether `argv` is a command the test step itself runs: one of `test`, of this run's test plan, or
    `test_scope.parts.run` with a part filled in (0.14.0). Such a PLAN line is never a quick check."""
    argv = list(argv)
    if argv in [list(item) for item in checks.get("test") or []]:
        return True
    if argv in [list(item) for item, _ in (checks.get("test_run") or {}).get("commands") or []]:
        return True
    run = ((checks.get("test_scope") or {}).get("parts") or {}).get("run")
    return bool(run) and part_of(run, argv) is not None


def fail_fast_after(checks: dict) -> str | None:
    """Where `gate_runs.fail_fast` runs its PLAN lines and commands: `build` (after build and compile_check, in the
    trial merge they built), `start` (before the build, in the task worktree), or None when it is off (0.14.0)."""
    config = (checks.get("gate_runs") or {}).get("fail_fast")
    return None if config is None else config["after"]


def fail_fast_commands(checks: dict, task_id: str, authoritative: bytes,
                       part: str = "all") -> tuple[list[tuple[list[str], int]], list[str]]:
    """(the quick checks `gate_runs.fail_fast` runs before the test step, in order; the lines saying what) (0.14.0).

    The PLAN's `## Exact Commands` lines that are not whole-suite commands (`whole_suite`), with their expected exits;
    then `fail_fast.commands`; then the task's producer with `fail_fast.producer`'s arguments. `part` `checks` gives
    the first two, `producer` the last, `all` all three. KitError when the PLAN does not parse or lists no command:
    what the plan step would refuse after the test step."""
    config = (checks.get("gate_runs") or {}).get("fail_fast")
    if config is None:
        return [], []
    if part not in FAIL_FAST_PARTS:
        raise ValueError(f"not a fail_fast part: {part!r}")
    commands, said = [], []
    if config["plan"] and part != "producer":
        plan = parse_plan(drop_bom(authoritative.decode("utf-8", "replace")))
        if not plan:
            raise KitError(f'no commands under "{PLAN_SECTION}"')
        quick = [(argv, expect) for argv, expect in plan if not whole_suite(checks, argv)]
        commands += quick
        left = len(plan) - len(quick)
        said.append(f"fail fast: {len(quick)} PLAN line(s) early" + (
            f"; {left} whole-suite line(s) left to the test and plan steps" if left else ""))
    if config["commands"] and part != "producer":
        commands += [(list(argv), 0) for argv in config["commands"]]
        said.append(f"fail fast: {len(config['commands'])} command(s) of gate_runs.fail_fast.commands")
    if config["producer"] is not None and part != "checks":
        commands.append((["python3", f"program/evidence/{task_id}/produce.py", *config["producer"]], 0))
        said.append(f"fail fast: the producer with {' '.join(config['producer'])}")
    return commands, said


def _fail_fast_marked(checks: dict, task_id: str, authoritative: bytes) -> bool:
    """Whether the PLAN lines and commands that `after: build` runs in the trial merge have a mark on this tree, or
    are none: only then may the build and compile check before them be resumed (0.14.0)."""
    try:
        commands, _ = fail_fast_commands(checks, task_id, authoritative, "checks")
    except KitError:
        return False
    if not commands:
        return True
    tree = _RESUME.get("build_tree") if _RESUME is not None else None
    if tree is None:
        return True  # build and compile_check are not resumed without the trial's tree
    mark = stepmarks.load(_RESUME["common"], task_id, stepmarks.key(FAIL_FAST, commands, tree))
    return mark is not None and mark["step"] == FAIL_FAST


def fail_fast_step(checks: dict, task_id: str, cwd: Path, authoritative: bytes, fast: bool = False,
                   part: str = "all", tree: str = "tree") -> bool:
    """`gate_runs.fail_fast` (0.14.0): run the task's quick checks (`fail_fast_commands` of `part`) in `cwd`, under
    the plan step's per-command limit, and stop at the first failure, which is recorded and reported as any step's is
    (step `fail_fast`). Off (absent), it prints and runs nothing. With step resume on, a pass on clean trees is marked
    under the identity `_RESUME[tree]` and not run again on the same tree. The checks must leave `cwd` as they found
    it. The plan and evidence steps still run every command later, in the task worktree, as before."""
    if (checks.get("gate_runs") or {}).get("fail_fast") is None:
        return True
    try:
        commands, said = fail_fast_commands(checks, task_id, authoritative, part)
    except KitError as exc:
        _out(f"FAILED: {'brief' if fast else 'plan'} {_show(exc)} {EARLY if part == 'all' else ''}".rstrip())
        return False
    for line in said:
        _out(line)
    if not commands:
        return True
    before = _changes(cwd)
    timeout = step_limit(checks, "plan")
    if _RESUME is not None and _RESUME.get(tree) is not None:
        result = _marked_step(FAIL_FAST, commands, cwd, task_id=task_id, tree=_RESUME[tree], timeout=timeout,
                              where=stepmarks.where())
    else:
        result = _step_lines(FAIL_FAST, commands, cwd, timeout=timeout)
    if not _print_result(result):
        return False
    changed = [path for path in _changes(cwd) if path not in before]
    if changed:
        _out(f"FAILED: {FAIL_FAST} the quick checks changed the tree they ran in: {_show(_listed(changed))}")
        return False
    return True


def _accepted_late_work(wt: Path, task_id: str) -> None:
    """Before the long run: when QA accepted the latest results record and the branch went on after its head, say
    what pk merge would refuse (`latework`): this run writes a new record, which QA must accept again."""
    try:
        pointer = store.read_pointer(wt, task_id)
        results, acceptance = pointer.get("results"), pointer.get("acceptance")
        if results is None or acceptance is None or acceptance["results_digest"] != results["digest"] \
                or acceptance["decision"] != "accepted_development":
            return
        late = latework.early_problem(wt, task_id, results["head"], "pk gate handback")
    except KitError:
        return  # the evidence step reports an unreadable pointer or record
    if late:
        _out(f"late work: {_show(late)}; this run appends a new results record, and QA must accept it again before "
             "the merge")


def _deferred_lines(wt: Path, task_id: str, branch: str) -> None:
    """The gate's last lines before OK: how many planted-bug rows the record deferred, and the command to judge them."""
    try:
        entry = store.read_pointer(wt, task_id).get("results")
        data = store.load(wt, entry["path"], entry["digest"]) if entry is not None else None
    except KitError:
        return
    if data is None:
        return
    deferred = [row for row in data.get("planted_bugs", []) if evidence_module.is_deferred(row)]
    if not deferred:
        return
    pending = evidence_module.plants_coverage(wt, task_id, entry, data)["pending"]
    _out(f"deferred: {len(deferred)} planted-bug row(s) of {entry['path']} are deferred and not judged by this gate "
         f"({len(pending)} pending); QA's acceptance and the merge need each one killed in a plants record")
    if pending:
        _out(f"deferred: judge them with: pk gate plants {task_id} --branch {branch} --all-pending")


def merge_check(root, branch: str, inspected: str | None = None, suite: bool = True) -> int:
    """The controller's independent gate run before a merge; 0 and a final `OK:` line only when all of it passed.

    It does not rely on the hand-back gate having been run: the guarded-file check and the tier check, then on
    the trial merge the SPEC, PLAN and review.md identity check (BRIEF.md on the fast path) and every build,
    compile_check, test, scan and extra_gate command of main's `checks.yaml`. The task is the one the branch
    `task/<ID>` names; any other branch is refused. A light-tier task runs only the build, the compile check
    and the scans, and only when `inspected` names the branch tip: the controller's statement that it read the
    diff at that commit, which is the review a light task gets.

    `suite=False` is for a member of an integration round whose combined tree already passed every command
    (`land.py` checks that before it asks): the guarded-file, tier, inspection and identity checks and the trial
    merge still run, the commands do not, and no `OK:` line is printed, because this is not a merge check.

    From 0.8.0 (KF-79) a full check prints `gate outcome: ...` before the `OK:` line and exits 75 for an `infra` or
    `timeout` failure, 1 for the rest; the record is written for the task the branch names.
    """
    root = Path(root).resolve()
    if not suite:
        return _merge_check(root, branch, inspected, suite)
    try:
        task_id = _branch_task(branch)
    except KitError:
        task_id = None  # no outcome file; the check itself refuses the branch
    return _concluded(root, task_id, "merge", branch, lambda: _merge_check(root, branch, inspected, suite))


def _merge_check(root: Path, branch: str, inspected: str | None, suite: bool) -> int:
    global _PATTERNS, _REFUSED_AT, _PASSED
    if not _ext_ready(root, "the merge check"):
        return 1
    task_id = _branch_task(branch)
    sha = _branch_head(root, branch)
    checks = load_checks_at(root, MAIN, require=("build", "test", "scan"))
    _PATTERNS = checks["gate_runs"]["timeout_patterns"]
    if not _stack_ok(root, task_id, checks, sha):
        return 1
    guarded = _guarded_changes(root, task_id, branch, MAIN, checks["guarded_files"])
    if guarded:
        _REFUSED_AT = "guarded_files"
        _out(f"FAILED: guarded files changed: {', '.join(guarded)}")
        return 1
    meta = task_meta(root, task_id)
    if not _tier_step(root, task_id, branch, checks, meta):
        return 1
    if meta["tier"] == "light" and inspected != sha:
        _out(f"FAILED: inspection {task_id} is light-tier: read the diff of {branch} at {sha}, then pass "
             f"--inspected {sha}")
        return 1
    e2e = e2e_reasons(root, branch, checks, merge=True) if suite and meta["tier"] != "light" else []

    def steps() -> int:
        if not prepare_tree_step(root, checks, trial, "merge", sha):  # 0.7.1: before anything runs in the trial
            return 1
        if _definition(root, trial, task_id, meta) is None or not _tier_unchanged(trial, task_id, meta):
            return 1
        if not ext_check_step(root, checks, branch, trial):  # 0.7.0: a round member's merged tree too
            return 1
        if not suite:
            return 0
        if meta["tier"] == "light":
            return _run_light(checks, trial) or ext_steps("merge", root, checks, task_id, branch, sha, trial,
                                                          trial=trial)
        for step in ("build", "compile_check"):
            if not _run_commands(step, _commands(checks[step]), trial, timeout=step_limit(checks, step)):
                return 1
        if not _run_late_steps(checks, trial):
            return 1
        if not _e2e_step(checks, trial, e2e, merge=True):
            return 1
        return ext_steps("merge", root, checks, task_id, branch, sha, trial, trial=trial)

    with heavy(root, checks, f"gate-merge-check-{task_id}") if suite else contextlib.nullcontext(), \
            keeping(root, task_id):
        _REFUSED_AT = "trial_merge"
        trial = trial_merge(root, branch)
        _REFUSED_AT = "gate"
        if suite and meta["tier"] != "light":
            _plan_test(root, checks, trial, [meta["tier"]], merge=True)
        code = _limited(root, checks, lambda: _with_trial(root, trial, steps)) if suite else _with_trial(
            root, trial, steps)
    if code:
        return code
    if _branch_head(root, branch) != sha:
        _out(f"FAILED: {branch} moved during the merge check")
        return 1
    if not suite:
        _out(f"round member {branch}: guarded files, tier, definition and trial merge hold at {sha}")
        return 0
    _PASSED = ("merge", branch, sha)
    return 0


# --- gate trains (0.9.0) ---------------------------------------------------------

def regate_lines(task_ids: list[str]) -> list[str]:
    """One line per member: the single-task hand-back gate to run in place of the train."""
    return [f"train: re-gate {task_id} alone: pk gate handback {task_id} --branch task/{task_id}"
            for task_id in task_ids]


def train(root, task_ids: list[str], no_reuse: bool = False) -> int:
    """`pk gate train ID1 ID2 ...` (0.9.0): one hand-back gate run for several tasks; 0 when every member passed.

    Before anything heavy: every member is a task branch with its clean worktree and passes the hand-back gate's
    cheap refusals (guarded files, tier, its SPEC, PLAN and review.md or brief, the early evidence checks), and
    `pk merge check` alone; a light-tier member is refused (it has no test step to share). Then, under the heavy lock,
    the tree of main with every member merged in order (`train_merge`: a member that does not merge onto main and
    the members before it refuses the train) runs the shared steps once: build, compile_check, the test step (the
    test plan over the union of the members' changes, the full suite when any member needs it), scan, extra_gate and
    e2e when a member's change asks for it. Then, member by member in order, in each member's worktree: the PLAN
    commands, produce.py (or a reused record) with `gate_run.train` naming the train, its members, the member's
    position, main and the tree object tested, the drift report and the extensions' steps.
    With `gate_runs.fail_fast` (0.14.0) each member's quick checks run in its worktree before the shared build (the
    PLAN lines and commands only with `after: start`; the gate builds no member's worktree); one that fails stops the
    train before anything is built or tested.

    A shared step that fails fails the train: no producer runs, so no member gets a record, and each member's
    single-task re-gate is printed. A member that fails stops the train there: the members before it keep their
    records, and the failed member and those after it are named for re-gates. Each member gets its own outcome
    record; one `OK:` line per member is printed, last, only when every member passed. Steps are never resumed from
    marks in a train.
    """
    root = Path(root).resolve()
    global _FAILURE, _PATTERNS, _REFUSED_AT, _PASSED
    _FAILURE, _PATTERNS, _REFUSED_AT, _PASSED = None, [], "gate", None
    state = {"members": [], "passed": [], "failed": None, "shared": False}
    refusal = None
    try:
        code = _train(root, list(task_ids), no_reuse, state)
    except KitError as exc:
        code, refusal = 1, exc
    try:
        main = git(root, "rev-parse", MAIN_REF)
    except KitError:
        main = ""
    try:
        common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    except KitError:
        common = None
    worst = None
    for task_id in task_ids:
        if not _TASK.match(str(task_id)):
            continue
        try:
            head = _branch_head(root, f"task/{task_id}")
        except KitError:
            head = ""
        if task_id in state["passed"] and code == 0:
            rec = outcome.record(task_id=task_id, kind="handback", result="pass", cls="none", step="", reason="",
                                 head=head, main=main, where="local")
        elif task_id in state["passed"]:
            continue  # its record stands; it needs no new outcome
        else:
            failure = _FAILURE if (state["shared"] or state["failed"] == task_id) else None
            reason = (failure["reason"] if failure else _show(refusal) if refusal
                      else f"train refused before its steps ran" if not state["members"]
                      else f"{state['failed']} failed its quick checks before the shared steps"
                      if state.get("early") else "an earlier member of the train failed")
            rec = outcome.record(task_id=task_id, kind="handback", result="fail",
                                 cls=failure["cls"] if failure else "refused",
                                 step=failure["step"] if failure else _REFUSED_AT, reason=reason, head=head,
                                 main=main, where="local")
        try:
            if common is not None:
                rec = outcome.demote_repeat(common, task_id, rec)
                outcome.write(common, task_id, rec)
        except (KitError, OSError, ValueError) as exc:
            _out(f"gate outcome file: none ({_show(exc)})")
        _out(f"{task_id}: {outcome.line(rec)}")
        if worst is None or (rec["result"] == "fail" and worst["result"] == "pass"):
            worst = rec
    if refusal is not None:
        raise refusal
    if code == 0:
        for task_id, branch, sha in state["ok"]:
            _print_ok("handback", branch, sha)
        return 0
    return outcome.exit_code(worst) if worst is not None and worst["result"] == "fail" else 1


def _train(root: Path, task_ids: list[str], no_reuse: bool, state: dict) -> int:
    global _PATTERNS, _REFUSED_AT
    if len(task_ids) < 2:
        raise KitError("a gate train takes at least two task IDs (one task: pk gate handback)")
    if len(set(task_ids)) != len(task_ids):
        raise KitError("a gate train names each task once")
    if not _ext_ready(root, "the gate train"):
        return 1
    checks = load_checks_at(root, MAIN, require=("build", "test", "scan"))
    _PATTERNS = checks["gate_runs"]["timeout_patterns"]
    members = []
    for task_id in task_ids:
        branch = f"task/{task_id}"
        _task_branch(task_id, branch)
        sha = _branch_head(root, branch)
        wt = _task_worktree(root, task_id, branch, None, command="pk gate train")
        _out(f"train: member {len(members) + 1} of {len(task_ids)}: {task_id} at {sha}")
        if not _stack_ok(root, task_id, checks, sha, [(m["id"], m["sha"]) for m in members]):
            return _refused(task_ids)
        guarded = _guarded_changes(root, task_id, branch, MAIN, checks["guarded_files"])
        if guarded:
            _REFUSED_AT = "guarded_files"
            _out(f"FAILED: guarded files changed: {', '.join(guarded)}")
            return _refused(task_ids)
        meta = task_meta(root, task_id)
        if meta["tier"] == "light":
            _out(f"FAILED: tier {task_id} is light: a light task has no test step to share; gate it alone")
            return _refused(task_ids)
        if not _tier_step(root, task_id, branch, checks, meta):
            return _refused(task_ids)
        authoritative = _definition(root, wt, task_id, meta)
        if authoritative is None or not _early_evidence(wt, task_id):
            return _refused(task_ids)
        _accepted_late_work(wt, task_id)
        _REFUSED_AT = "merge_check"
        _, resolved, remaining = conflicts.check(root, branch)
        if remaining:
            _out(f"FAILED: merge {branch} does not pass pk merge check alone: it conflicts with main in: "
                 f"{', '.join(remaining)}")
            return _refused(task_ids)
        _REFUSED_AT = "gate"
        members.append({"id": task_id, "branch": branch, "sha": sha, "wt": wt, "meta": meta,
                        "authoritative": authoritative,
                        "e2e": e2e_reasons(root, branch, checks, merge=False)})
    main = git(root, "rev-parse", MAIN_REF)
    import trains  # late: trains reads the store only

    ident = trains.train_id(main, [(m["id"], m["sha"]) for m in members])
    _out(f"train: {ident}: {' then '.join(m['id'] for m in members)} onto main at {main}")
    with heavy(root, checks, f"gate-train-{ident}"), keeping(root, members[0]["id"]):
        _REFUSED_AT = "trial_merge"
        try:
            tree_dir = train_merge(root, [m["branch"] for m in members], main)
        except KitError as exc:
            _out(f"FAILED: merge the members do not merge in order: {_show(exc)}")
            return _refused(task_ids)
        _REFUSED_AT = "gate"
        state["members"] = members
        try:
            tip = git(tree_dir, "rev-parse", "HEAD")
            tree = git(tree_dir, "rev-parse", "HEAD^{tree}")
            checks["test_run"] = test_plan(checks, main, changed_paths(tree_dir, main, tip),
                                           [m["meta"]["tier"] for m in members])
        except BaseException:
            problem = _remove_trial(root, tree_dir)
            if problem:
                _out(f"warning: {problem}", sys.stderr)
            raise
        for line in scope_lines(checks["test_run"]):
            _out(line)
        _out(f"train: the shared steps run once on main + {' + '.join(m['id'] for m in members)} (tree {tree})")
        code = _limited(root, checks, lambda: _with_trial(root, tree_dir, lambda: _train_steps(
            root, checks, members, tree_dir, tip, tree, main, ident, no_reuse, state)))
    if code:
        return code
    state["ok"] = []
    for m in members:
        if git(m["wt"], "rev-parse", "HEAD") != m["sha"] or _branch_head(root, m["branch"]) != m["sha"]:
            _out(f"FAILED: {m['branch']} moved during the gate train")
            state["passed"] = [p for p in state["passed"] if p != m["id"]]
            return 1
        state["ok"].append((m["id"], m["branch"], m["sha"]))
    return 0


def _refused(task_ids: list[str]) -> int:
    """Print the single-task re-gates of a train refused before its steps ran; 1."""
    _out("train: refused before anything ran; nothing was built or tested")
    for line in regate_lines(task_ids):
        _out(line)
    return 1


def _train_steps(root: Path, checks: dict, members: list[dict], tree_dir: Path, tip: str, tree: str, main: str,
                 ident: str, no_reuse: bool, state: dict) -> int:
    """The shared steps on the train's tree, then each member's own steps in its worktree."""
    ids = [m["id"] for m in members]
    if not prepare_tree_step(root, checks, tree_dir, "handback", tip):
        state["shared"] = True
        return _shared_failed(ids)
    for m in members:
        if not prepare_tree_step(root, checks, m["wt"], "worktree", m["sha"]) or \
                not _tier_unchanged(m["wt"], m["id"], m["meta"]):
            state["shared"] = True
            return _shared_failed(ids)
    if not ext_check_step(root, checks, members[-1]["branch"], tree_dir):
        state["shared"] = True
        return _shared_failed(ids)
    after = fail_fast_after(checks)
    if after == "build":  # the gate builds no member's worktree: only the producer checks run early in a train
        _out("fail fast: a train runs the PLAN lines and commands early only with gate_runs.fail_fast.after: start "
             "(the gate builds no member's worktree); here only the producer checks run early")
    for position, m in enumerate(members, 1):  # 0.14.0: each member's quick checks before the shared build
        if after is None:
            break
        with keeping(root, m["id"]):
            passed = fail_fast_step(checks, m["id"], m["wt"], m["authoritative"], m["meta"]["fast"],
                                    "all" if after == "start" else "producer")
        if not passed:
            state["failed"], state["early"] = m["id"], True
            _out(f"FAILED: train {ident} stopped at {m['id']}'s quick checks (gate_runs.fail_fast); nothing was "
                 "built or tested, so no member gets a record")
            for line in regate_lines(ids):
                _out(line)
            return 1
    for step in ("build", "compile_check"):
        if not _run_commands(step, _commands(checks[step]), tree_dir, timeout=step_limit(checks, step)):
            state["shared"] = True
            return _shared_failed(ids)
    sink: list = []
    if not _run_late_steps(checks, tree_dir, sink=sink):
        state["shared"] = True
        return _shared_failed(ids)
    reasons = [f"{m['id']}: {reason}" for m in members for reason in m["e2e"]]
    if not _e2e_step(checks, tree_dir, reasons, merge=False):
        state["shared"] = True
        return _shared_failed(ids)
    _out("train: the shared steps passed; each member's own steps follow, in order")
    results = Path(tempfile.mkdtemp(prefix="pk-gate-test-"))
    import trains  # late: trains reads the store only

    try:
        order = [(m["id"], m["sha"]) for m in members]
        for position, m in enumerate(members, 1):
            _out(f"train: member {position} of {len(members)}: {m['id']}")
            context = {"kind": "train", "test_scope": scope_record(checks["test_run"]),
                       "train": trains.context(ident, order, position, main, tree)}
            path = results / f"test-step-{position}.json"
            taken, said = train_member_reuse(checks, tree_dir, tip, m["sha"], sink)  # 0.13.0
            if said:
                _out(said)
            member = {"root": str(m["wt"]), "head": m["sha"], "train": ident,
                      "commands": [dict(entry, train=ident) for entry in taken]} if taken else None
            write_json(path, test_step_file(checks, tree_dir, tip, sink, m["id"], m["sha"], context, member))
            with keeping(root, m["id"]):
                passed = _train_member(checks, m, path, context, no_reuse, member)
            if not passed:
                state["failed"] = m["id"]
                _out(f"FAILED: train {ident} stopped at {m['id']}; the members before it keep their records")
                for line in regate_lines(ids[position - 1:]):
                    _out(line)
                return 1
            if ext_steps("handback", root, checks, m["id"], m["branch"], m["sha"], m["wt"], worktree=m["wt"],
                         trial=tree_dir):
                state["failed"] = m["id"]
                for line in regate_lines(ids[position - 1:]):
                    _out(line)
                return 1
            state["passed"].append(m["id"])
            _deferred_lines(m["wt"], m["id"], m["branch"])
        return 0
    finally:
        shutil.rmtree(results, ignore_errors=True)


def _shared_failed(task_ids: list[str]) -> int:
    _out("FAILED: train a shared step failed, so no member gets a record")
    for line in regate_lines(task_ids):
        _out(line)
    return 1


def _train_member(checks: dict, m: dict, path: Path, context: dict, no_reuse: bool,
                  member: dict | None = None) -> bool:
    """One member's own steps in its worktree: PLAN commands, produce.py (or a reused record), the train check of the
    new record and the drift report. `member` (0.13.0): the test-step entries that serve this member's worktree."""
    wt, task_id = m["wt"], m["id"]
    reused = _reusable(checks, task_id, wt, no_reuse)
    limit = STEP_TIMEOUT
    if reused is None:
        limit, said = evidence_limit(wt, task_id, checks["evidence"])
        if limit != STEP_TIMEOUT:
            _out(said)
        warning = plant_estimate(wt, task_id, limit=limit)
        if warning:
            _out(warning)
    try:
        plan = parse_plan(drop_bom(m["authoritative"].decode("utf-8", "replace")))
    except KitError as exc:
        _out(f"FAILED: plan {exc}")
        return False
    if not plan:
        _out(f'FAILED: {"brief" if m["meta"]["fast"] else "plan"} no commands under "{PLAN_SECTION}"')
        return False
    # The shared test step ran on the train's tree, not in this worktree: a PLAN command takes only the results
    # `train_member_reuse` found to serve this member's own tree (0.13.0, test_scope.parts.changed).
    recorded = member["commands"] if member and checks["evidence"]["plan_reuse_test"] and reused is None else None
    if not _run_commands("plan", plan, wt, recorded=recorded, timeout=step_limit(checks, "plan")):
        return False
    env = dict(os.environ, **{evidence_module.GATE_TEST_ENV: str(path)})
    if not _evidence_step(wt, task_id, env=env, reused=reused, limit=limit, gate_run=context):
        return False
    entry = store.read_pointer(wt, task_id).get("results")
    data = store.load(wt, entry["path"], entry["digest"]) if entry is not None else None
    if not isinstance(data, dict) or (data.get("gate_run") or {}).get("train") != context["train"]:
        _out(f"FAILED: evidence {entry['path'] if entry else 'the new record'} does not name train "
             f"{context['train']['id']} (its producer's kit is older than 0.9.0: merge main into "
             f"task/{task_id}, or gate it alone)")
        return False
    return _stale_step(wt)


# --- gate claims -------------------------------------------------------------------

def _mapping(data, label: str, key: str) -> dict:
    """The mapping under top-level `key` of a loaded file; absent or empty gives {}."""
    if data is not None and not isinstance(data, dict):
        raise KitError(f"{_show(label)}: expected a mapping")
    value = {} if data is None or data.get(key) is None else data[key]
    if not isinstance(value, dict):
        raise KitError(f"{_show(label)}: '{_show(key)}' must be a mapping")
    return value


def _environments(root: Path) -> dict[str, bool]:
    path = root / "program" / "environments.yaml"
    found = {}
    for name, info in _mapping(read_yaml(path), "program/environments.yaml", "environments").items():
        if not isinstance(info, dict) or not isinstance(info.get("exists"), bool):
            raise KitError(f"program/environments.yaml: {_show(name)}.exists must be true or false")
        found[str(name)] = info["exists"]
    return found


def _record_path(value, gate_id: str) -> str:
    if (not isinstance(value, str) or not value or "\\" in value or value.startswith("/")
            or _CONTROL.search(value)):
        raise KitError(f"gate {_show(gate_id)}: record path must be a relative posix path without control "
                       f"characters: {_show(repr(value))}")
    pure = PurePosixPath(value)
    if ".." in pure.parts or not pure.parts:
        raise KitError(f"gate {_show(gate_id)}: record path must stay inside the project: {_show(value)}")
    return pure.as_posix()


def _record_task(item: dict, gate_id: str) -> tuple[str, str | None]:
    """(the record's name in claim documents, the task whose latest records it means, or None).

    A record names its task as `task: <ID>`; a 0.1 entry `path: program/evidence/<ID>/results.json` still names
    task <ID>. Any other path names no task, so nothing can evidence it.
    """
    if "task" in item:
        task_id = item.get("task")
        if not isinstance(task_id, str) or not _TASK.match(task_id):
            raise KitError(f"gate {_show(gate_id)}: record task must be a task or gate ID: {_show(repr(task_id))}")
        return task_id, task_id
    path = _record_path(item.get("path"), gate_id)
    parts = PurePosixPath(path).parts
    named = parts[2] if len(parts) == 4 and parts[:2] == ("program", "evidence") and _TASK.match(parts[2]) else None
    return path, named


def _gate(root: Path, gate_id: str) -> tuple[str, list[tuple[str, str | None]]]:
    """(environment, [(record name, task)]) of a gate; KitError when it is unknown or malformed."""
    if not isinstance(gate_id, str) or not GATE_ID.match(gate_id):
        raise KitError(f"not a valid gate id (expected {GATE_SHAPE}): {_show(gate_id)}")
    gates = _mapping(read_yaml(root / "program" / "gates.yaml"), "program/gates.yaml", "gates")
    entry = gates.get(gate_id)
    if entry is None:
        raise KitError(f"unknown gate: {_show(gate_id)}")
    if not isinstance(entry, dict) or not isinstance(entry.get("environment"), str):
        raise KitError(f"gate {_show(gate_id)}: environment must name an entry of environments.yaml")
    records = entry.get("records")
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise KitError(f"gate {_show(gate_id)}: records must be a list of {{path, acceptance}} mappings")
    if not records:  # nothing to evidence: never "0 documents written" and never "consistent"
        raise KitError(f"gate {_show(gate_id)}: records is empty; a gate with no records claims nothing")
    return entry["environment"], [_record_task(item, gate_id) for item in records]


def _claim_name(record: str) -> str:
    name = record.replace("/", "__")
    return name if name.endswith(".json") else name + ".json"


def _loaded(root: Path, entry: dict | None) -> dict | None:
    """The record a pointer entry names, or None when there is none or it cannot be trusted."""
    if entry is None:
        return None
    try:
        return store.load(root, entry["path"], entry["digest"])
    except KitError:
        return None


def _states(task_id: str | None, own: str, environments: dict[str, bool], index: dict, source: Path):
    """({environment: state}, latest acceptance digest or None) for one record of a gate.

    Evidenced only when the task's latest acceptance accepts, is not blocked there, and binds the task's latest
    results record, and both records are present with their pointed-at digests.
    """
    results = store.latest(index, task_id, "results") if task_id else None
    acceptance = store.latest(index, task_id, "acceptance") if task_id else None
    accepted = _loaded(source, acceptance) or {}
    results_ok = results is not None and _loaded(source, results) is not None
    blocked_by = accepted.get("blocked_by")
    states = {}
    for name, exists in environments.items():
        state = NOT_EVALUATED
        if exists and name == own:
            if isinstance(blocked_by, list) and name in blocked_by:
                state = BLOCKED
            elif (isinstance(blocked_by, list) and accepted.get("decision") == "accepted_development"
                  and results_ok and accepted.get("evidence_sha256") == results["digest"]):
                state = EVIDENCED
        states[name] = state
    return states, acceptance["digest"] if acceptance is not None else None


def _expected_claims(root: Path, gate_id: str) -> dict[str, dict]:
    own, records = _gate(root, gate_id)
    environments = _environments(root)
    if own not in environments:
        raise KitError(f"gate {_show(gate_id)}: environment {_show(own)} is not named in program/environments.yaml")
    commit = git(root, "rev-parse", "HEAD")
    index = store.read_index(root)
    source = root
    docs: dict[str, dict] = {}
    for record, task_id in records:
        name = _claim_name(record)
        if name in docs:
            raise KitError(f"gate {_show(gate_id)}: records collide on the claim file {_show(name)}")
        states, acceptance_sha = _states(task_id, own, environments, index, source)
        docs[name] = {"gate": gate_id, "record": record, "environment": states,
                      "acceptance_sha256": acceptance_sha, "generated_from_commit": commit}
        adopted = _adopted_record(root, task_id)
        if adopted is not None:  # 0.7.0: finished before adoption; it evidences nothing here, and says where to look
            docs[name].update(adopted=ADOPTED_CLAIM, references=adopted["references"])
    return docs


ADOPTED_CLAIM = "adopted; see references"


def _adopted_record(root: Path, task_id: str | None) -> dict | None:
    """The task's status record when it is `adopted` (0.7.0), else None; a record that does not read is not one."""
    if not task_id or not (root / "program" / "status" / f"{task_id}.json").is_file():
        return None
    try:
        record = status_module.read(root, task_id)
    except KitError:
        return None
    return record if record["status"] == status_module.ADOPTED else None


def _claims_dir(root: Path, gate_id: str) -> Path:
    return root / "program" / "claims" / gate_id


def _refuse_symlink(directory: Path) -> None:
    if directory.is_symlink():
        raise KitError(f"{_show(directory)} is a symlink; refusing to use the claims directory through it")


def _differing(doc: dict, actual: dict) -> list[str]:
    """The keys in which a claim document on disk differs from its recomputation, the commit excluded."""
    return sorted(key for key in set(doc) | set(actual) if key != "generated_from_commit"
                  and doc.get(key, _MISSING) != actual.get(key, _MISSING))


def _current(path: Path, doc: dict) -> bool:
    """Whether the claim file at `path` already says what `doc` says, whatever commit it was generated from."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        actual = read_json(path)
    except KitError:
        return False
    return (isinstance(actual, dict) and isinstance(actual.get("generated_from_commit"), str)
            and not _differing(doc, actual))


def _write_claims(root: Path, gate_id: str) -> tuple[list[Path], int]:
    """(every claim path of the gate, how many of them were written)."""
    docs = _expected_claims(root, gate_id)
    directory = _claims_dir(root, gate_id)
    _refuse_symlink(directory)
    paths, written = [], 0
    for name, doc in docs.items():
        paths.append(directory / name)
        if not _current(directory / name, doc):
            write_json(directory / name, doc)
            written += 1
    if directory.is_dir():
        for entry in sorted(directory.iterdir()):
            if entry.name not in docs and (entry.is_file() or entry.is_symlink()):
                entry.unlink()
    return paths, written


def claims(root, gate_id: str) -> list[Path]:
    """Bring `program/claims/<GATE>/<record-name>.json` up to date, one per record; return every claim path.

    A file is rewritten only when something other than `generated_from_commit` would change, so committing
    the claims (which moves HEAD) does not make them dirty again on the next run: the commit a file names is
    HEAD as of its last real change. Files of records no longer in the gate are dropped.
    """
    return _write_claims(Path(root).resolve(), gate_id)[0]


def validate_claims(root, gate_id: str) -> list[str]:
    """One line per claim file that is missing, extra or differs from a recomputation (commit excluded)."""
    root = Path(root).resolve()
    docs = _expected_claims(root, gate_id)
    directory = _claims_dir(root, gate_id)
    _refuse_symlink(directory)
    problems = []
    for name, doc in docs.items():
        path = directory / name
        rel = path.relative_to(root).as_posix()
        if not path.is_file():
            problems.append(f"{_show(rel)}: missing")
            continue
        try:
            actual = read_json(path)
        except KitError as exc:
            problems.append(f"{_show(rel)}: unreadable: {_show(' '.join(str(exc).replace(str(path), rel).split()))}")
            continue
        if not isinstance(actual, dict):
            problems.append(f"{_show(rel)}: not a JSON object")
            continue
        differing = _differing(doc, actual)
        if differing:
            problems.append(f"{_show(rel)}: differs in {_show(', '.join(differing))}")
    if directory.is_dir():
        for entry in sorted(directory.iterdir()):
            if entry.name not in docs:
                problems.append(f"{_show(entry.relative_to(root).as_posix())}: extra file "
                                f"(no such record in {_show(gate_id)})")
    return problems


# --- binding ----------------------------------------------------------------------

def _pointer_at(root: Path, commit: str, task_id: str) -> dict:
    """{kind: entry} of the task's pointer committed at `commit` ({} when it has none); KitError when malformed."""
    rel = store.pointer_path(task_id)
    try:
        raw = _git_bytes(root, "show", f"{commit}:{rel}")
    except KitError:
        return {}
    try:
        text = drop_bom(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise KitError(f"{rel} at {commit} is not UTF-8") from exc
    return store.pointer_from_text(text, task_id, f"{rel} at {commit}")


def binding(root, task_id: str, branch: str) -> list[str]:
    """Problems that stop the task's latest results record from being a true record of its `head` on the branch
    (empty, with a printed line, when it holds).

    Read from git objects only, never from a working tree: the task's pointer on the branch tip names a results
    record that is committed there with that digest, validates and passes the lint; the pointer entry names the
    record's own `head`; that `head` is an ancestor of the tip; every recorded input hash is the sha256 of that
    path's blob at `head`; and no commit since the branch left main modified or deleted a record file. Drift
    (inputs changed between `head` and the tip, the branch's HEAD) is reported on the printed line, never a problem.
    """
    root = Path(root).resolve()
    refusal = ext.development_refusal("the binding check")
    if refusal:
        return [refusal]
    _task_branch(task_id, branch)
    tip = _branch_head(root, branch)
    pointer = store.pointer_path(task_id)
    try:
        entry = _pointer_at(root, tip, task_id).get("results")
    except KitError as exc:
        return [_show(exc)]
    if entry is None:
        return [f"{pointer} on {_show(branch)} names no results record of {task_id}"]
    rel = entry["path"]
    try:
        raw = _git_bytes(root, "show", f"{tip}:{rel}")
    except KitError:
        return [f"{_show(rel)} is not committed on {_show(branch)}"]
    try:
        data = store.parse(rel, raw, entry["digest"])
    except KitError as exc:
        return [_show(exc)]
    problems = _results_problems(data, task_id, None, root)
    if problems:
        return [f"{_show(rel)}: {problem}" for problem in problems]
    head = data["head"]
    if entry["head"] != head:
        return [f"{pointer}: the results entry names head {_show(entry['head'])}, but {_show(rel)} "
                f"names {head}"]
    code, _ = run_argv(["git", "-C", str(root), "merge-base", "--is-ancestor", head, tip], root)
    if code != 0:
        return [f"{_show(rel)}: head {_show(head)} is not an ancestor of {_show(branch)} ({tip})"]
    inputs = store.input_digests(data["inputs"])  # either shape: the 0.4.0 mapping or the 0.4.1 list
    changed = stale_module.changed_inputs(root, head, inputs)
    if changed:
        path, actual = next(iter(changed.items()))
        found = (f"its blob at the recorded head {head} hashes to {actual}" if actual is not None
                 else f"it is not a file at the recorded head {head}")
        return [f"{_show(rel)}: inputs: {_show(path)} is recorded as {inputs[path]} but {found}"]
    rewritten = store.rewritten(root, git(root, "merge-base", MAIN, tip), tip)
    if rewritten:
        return [_show(rewritten[0])]
    drift = stale_module.changed_inputs(root, tip, inputs)
    state = (f"drifted since {head} at the tip: {_show(', '.join(drift))}" if drift else "fresh at the tip")
    _out(f"binding holds: results record {entry['digest'][:12]} at {head} bound; {state}")
    return []


# --- command -----------------------------------------------------------------------

def _report(problems: list[str]) -> int:
    for problem in problems:
        _out("error: " + problem, sys.stderr)
    return 1


def _show_outcome(root, task_id: str, as_json: bool) -> int:
    """`pk gate outcome ID [--json]`: the task's latest gate outcome (0.8.0, KF-79); exits 0 with or without one."""
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    rec = outcome.latest(common, task_id)
    if as_json and rec is None:
        _out("null")
    elif rec is None:
        _out(f"no gate outcome for {task_id}")
    elif as_json:
        _out(json.dumps(rec, sort_keys=True))  # one line: `_out` escapes control characters
    else:
        _out(f"{outcome.line(rec)} ({rec.get('where', '?')}, {rec.get('at', '?')})")
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    action = getattr(args, "gate_action", None)
    if action not in ("handback", "train", "merge-check", "binding", "rejudge", "plants", "claims", "validate",
                      "outcome"):
        raise KitError("gate needs an action: handback, train, merge-check, binding, rejudge, plants, claims, "
                       "validate or outcome")
    if action == "rejudge":
        import rejudge  # late: rejudge imports this module

        return rejudge.cmd_rejudge(args)
    if action == "plants":
        import plants  # late: plants imports this module

        return plants.cmd_plants(args)
    root = find_root()
    if action == "outcome":
        return _show_outcome(root, args.task_id, args.json)
    import lock as lock_module  # a signal while the gate waits for or holds the heavy lock (0.6.1)

    try:
        if action == "handback":
            return handback(root, args.task_id, args.branch, worktree=args.worktree, no_reuse=args.no_reuse,
                            no_resume=args.no_resume)
        if action == "train":
            return train(root, args.task_ids, no_reuse=args.no_reuse)
        if action == "merge-check":
            return merge_check(root, args.branch, inspected=args.inspected)
    except lock_module.Signalled as exc:
        _out(f"FAILED: stopped by signal {exc.signum} (the heavy lock is released and the trial merge removed)")
        return 128 + exc.signum
    if action == "binding":
        problems = binding(root, args.task_id, args.branch)
        return _report(problems) if problems else 0
    if action == "claims":
        paths, written = _write_claims(Path(root).resolve(), args.gate)
        unchanged = len(paths) - written
        _out(f"wrote {written} claim documents" + (f", {unchanged} unchanged" if unchanged else ""))
        return 0
    problems = validate_claims(root, args.gate)
    if problems:
        return _report(problems)
    _out(f"claims consistent for {args.gate}")
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="gate_action", metavar="action", parser_class=type(parser))
    hand = actions.add_parser("handback", help="the hand-back gate an implementer passes before QA")
    hand.add_argument("task_id", metavar="ID", help="task ID, for example P0-M01-S01-T01")
    hand.add_argument("--branch", required=True, help="the task branch")
    hand.add_argument("--worktree", help="the task worktree (default: <root>/.worktrees/<id lowercased>)")
    hand.add_argument("--no-reuse", action="store_true", help="run the test step and produce.py even when "
                                                              "evidence.reuse_unchanged_code would reuse a record")
    hand.add_argument("--no-resume", action="store_true", help="run every step even when "
                                                               "gate_runs.resume_passed_steps is on, and keep no marks")
    trained = actions.add_parser(
        "train", help="one hand-back gate run for several tasks (0.9.0): build, compile check, the test step and scans "
                      "once on main with every member merged in order, then each member's PLAN commands and producer; "
                      "each record names the train, and members merge in train order")
    trained.add_argument("task_ids", metavar="ID", nargs="+", help="two or more task IDs, in the order they will merge; "
                                                                   "each with its branch task/<ID> and worktree")
    trained.add_argument("--no-reuse", action="store_true", help="run every member's producer even when "
                                                                 "evidence.reuse_unchanged_code would reuse a record")
    # No subcommand takes a main-branch option: the rules are always read from `main`.
    merge = actions.add_parser("merge-check", help="the controller's gate run before a merge: guarded files, "
                                                   "SPEC, PLAN and review.md, then build, test and scan on a "
                                                   "trial merge")
    merge.add_argument("--branch", required=True, help="the task branch to merge, task/<ID>")
    merge.add_argument("--inspected", metavar="SHA", help="light tier only: the branch tip whose diff the "
                                                          "controller read")
    bind = actions.add_parser("binding", help="QA check: the task's latest results record is a true record of its "
                                              "head; drift to the tip is reported")
    bind.add_argument("task_id", metavar="ID", help="task ID, for example P0-M01-S01-T01")
    bind.add_argument("--branch", required=True, help="the task branch")
    import rejudge  # late: rejudge imports this module

    rejudge.configure(actions)
    import plants  # late: plants imports this module

    plants.configure(actions)
    last = actions.add_parser("outcome", help="the task's latest gate outcome (class, step, where, when)")
    last.add_argument("task_id", metavar="ID", help="task ID, for example P0-M01-S01-T01")
    last.add_argument("--json", action="store_true", help="print the stored record as JSON")
    make = actions.add_parser("claims", help="write the claim documents of a gate")
    make.add_argument("gate", metavar="GATE", help="gate ID, for example G-P0")
    check = actions.add_parser("validate", help="fail on drift between claim documents and a recomputation")
    check.add_argument("gate", metavar="GATE", help="gate ID, for example G-P0")


def register(add_command) -> None:
    add_command("gate", cmd_gate, help="gate runner: handback, train, merge-check, binding, rejudge, plants, claims, "
                                       "validate, outcome", configure=_configure)

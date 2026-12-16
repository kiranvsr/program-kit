#!/usr/bin/env python3
"""The outcome of a gate run, as a class (0.8.0, KF-79), standard library only.

A gate that fails says why in one of five classes: `none` (it passed), `test` (the code is wrong), `refused` (a rule
the gate checks before or between the steps said no), `infra` (the machine, not the code: a missing tool, a killed
step, a full disk) and `timeout` (a step ran out of time). `infra` and `timeout` are retryable: the gate exits
`EXIT_RETRYABLE` (75) for them and 1 for the others, and prints one line before its `OK:` line or last failure:

    gate outcome: fail, timeout (step limit reached) at test
    gate outcome: pass

Each run writes `<git common dir>/pk-logs/<ID>/<stamp>-outcome.json` beside the kept logs (`keptlogs`). A retryable
failure that repeats at the same head, main and step is `test` the second time, so an agent never retries forever.
`checks.yaml` may name `gate_runs.timeout_patterns` (regular expressions that mark a project's own timeout output).
`gate_runs.fail_fast` (0.14.0, off when absent) runs a task's quick checks before the build (`gate.fail_fast_step`).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import keptlogs
from common import KitError

CLASSES = ("none", "test", "refused", "infra", "timeout")
RETRYABLE = ("infra", "timeout")
EXIT_RETRYABLE = 75
INFRA_MARKERS = ("No space left on device", "Cannot allocate memory")  # matched case-insensitively
KINDS = ("handback", "merge", "remote")
GATE_RUNS_KEYS = ("timeout_patterns", "resume_passed_steps", "fail_fast")
FAIL_FAST_KEYS = ("plan", "producer", "commands", "after")  # gate_runs.fail_fast (0.14.0)
FAIL_FAST_AFTER = ("build", "start")


def _argv_list(value, what: str) -> list[str]:
    if not (isinstance(value, list) and value and all(isinstance(part, str) and part for part in value)):
        raise KitError(f"checks.yaml: {what} must be one argv list of non-empty strings")
    return list(value)


def parse_fail_fast(value) -> dict | None:
    """`gate_runs.fail_fast` (0.14.0) as {plan, producer, commands, after}, or None when absent or false (off).

    `true` is `{plan: true, after: build}`. `after`: `build` (default) runs the PLAN lines and commands after the
    build and compile check, in the trial merge they built; `start` before the build, in the task worktree. `plan`
    (default true): the PLAN's `## Exact Commands` lines that are not whole-suite commands; `producer`: the
    arguments (for example `[--check-table]`) of a read-only run of the task's produce.py; `commands`: the project's
    own quick argv lists. The producer check always runs in the task worktree before the build."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: gate_runs.fail_fast must be true, false or a mapping of "
                       + ", ".join(FAIL_FAST_KEYS))
    unknown = sorted(str(key) for key in value if key not in FAIL_FAST_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: gate_runs.fail_fast: unknown key {', '.join(unknown)} "
                       f"(expected {', '.join(FAIL_FAST_KEYS)})")
    plan = value.get("plan", True)
    if not isinstance(plan, bool):
        raise KitError("checks.yaml: gate_runs.fail_fast.plan must be true or false")
    producer = value.get("producer")
    if producer is not None:
        producer = _argv_list(producer, "gate_runs.fail_fast.producer")
    commands = value.get("commands")
    if commands is None:
        commands = []
    if not isinstance(commands, list):
        raise KitError("checks.yaml: gate_runs.fail_fast.commands must be a list of argv lists")
    commands = [_argv_list(argv, "every gate_runs.fail_fast.commands entry") for argv in commands]
    after = value.get("after", "build")
    if after not in FAIL_FAST_AFTER:
        raise KitError("checks.yaml: gate_runs.fail_fast.after must be build or start")
    if not plan and producer is None and not commands:
        raise KitError("checks.yaml: gate_runs.fail_fast turns nothing on (plan is false, no producer, no commands); "
                       "remove it or set false")
    return {"plan": plan, "producer": producer, "commands": commands, "after": after}


def parse(value) -> dict:
    """The `gate_runs` section: {timeout_patterns: [compiled regex], resume_passed_steps: bool, fail_fast: dict or
    None}; None gives [], False, None."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: gate_runs must be a mapping")
    unknown = sorted(str(key) for key in value if key not in GATE_RUNS_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: gate_runs: unknown key {', '.join(unknown)} (expected {', '.join(GATE_RUNS_KEYS)})")
    raw = value.get("timeout_patterns")
    if raw is None:
        raw = []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise KitError("checks.yaml: gate_runs.timeout_patterns must be a list of regular expressions")
    patterns = []
    for item in raw:
        try:
            patterns.append(re.compile(item))
        except re.error as exc:
            raise KitError(f"checks.yaml: gate_runs.timeout_patterns: invalid regular expression {item!r}: {exc}") \
                from None
    resume = value.get("resume_passed_steps")
    if resume is None:
        resume = False
    if not isinstance(resume, bool):
        raise KitError("checks.yaml: gate_runs.resume_passed_steps must be true or false")
    return {"timeout_patterns": patterns, "resume_passed_steps": resume,
            "fail_fast": parse_fail_fast(value.get("fail_fast"))}


def classify(step: str, argv: list[str], code: int, output: str, patterns: list) -> tuple[str, str]:
    """(class, reason) of a failed command: missing tool, killed, a full disk or memory, a time limit, else test."""
    import gate  # late: gate imports this module

    if code == 127:
        return "infra", f"missing tool: {argv[0]}"
    name = gate.signal_name(code)
    if name in ("SIGKILL", "SIGTERM"):
        return "infra", f"killed by {name}"
    lowered = output.lower()
    for marker in INFRA_MARKERS:
        if marker.lower() in lowered:
            return "infra", marker
    if code == 124:
        return "timeout", "step limit reached"
    for pattern in patterns:
        if pattern.search(output):
            return "timeout", f"matched {pattern.pattern}"
    return "test", f"exit {code}"


def record(*, task_id: str, kind: str, result: str, cls: str, step: str, reason: str, head: str, main: str,
           where: str) -> dict:
    """One outcome record; `kind` is handback, merge or remote, `result` pass or fail."""
    if kind not in KINDS:
        raise ValueError(f"not an outcome kind: {kind!r}")
    if cls not in CLASSES:
        raise ValueError(f"not an outcome class: {cls!r}")
    return {"task": task_id, "kind": kind, "result": result, "class": cls, "step": step, "reason": reason,
            "head": head, "main": main, "where": where,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def write(common: Path, task_id: str, rec: dict) -> Path:
    """Write `rec` as `<kept-log folder>/<stamp>-outcome.json` (`-2`, `-3` when that name exists); return the path."""
    where = keptlogs.folder(common, task_id)
    where.mkdir(parents=True, exist_ok=True)
    base, n = f"{keptlogs.stamp()}-outcome", 1
    while True:  # reserve the final name exclusively, so two writers in one second never share a file
        path = where / (f"{base}.json" if n == 1 else f"{base}-{n}.json")
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
            break
        except FileExistsError:
            n += 1
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        for left in (tmp, path):
            left.unlink(missing_ok=True)
        raise
    return path


def latest(common: Path, task_id: str) -> dict | None:
    """The task's newest outcome record by `at`, skipping files that are unreadable or not a record; None if none."""
    try:
        where = keptlogs.folder(common, task_id)
        files = sorted(where.glob("*-outcome*.json"))
    except (OSError, ValueError):
        return None
    found = []
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("at"), str):
            found.append(((data["at"], len(path.name), path.name), data))
    return max(found, key=lambda item: item[0])[1] if found else None


def demote_repeat(common: Path, task_id: str, rec: dict) -> dict:
    """`rec`, or a copy with class `test` when its retryable class repeats the latest outcome's (same head, main and
    step, retryable class): a second infra or timeout at the same place is not worth a third try."""
    if rec.get("class") not in RETRYABLE:
        return rec
    old = latest(common, task_id)
    if old is None or old.get("class") not in RETRYABLE:
        return rec
    if any(old.get(key) != rec.get(key) for key in ("head", "main", "step")):
        return rec
    return {**rec, "class": "test", "reason": f"repeated {old['class']} at this head"}


def line(rec: dict) -> str:
    """`gate outcome: pass`, or `gate outcome: fail, <class> (<reason>) at <step>`."""
    if rec["result"] == "pass":
        return "gate outcome: pass"
    return f"gate outcome: fail, {rec['class']} ({rec['reason']}) at {rec['step']}"


def exit_code(rec: dict) -> int:
    """0 for a pass, EXIT_RETRYABLE for a retryable class, else 1."""
    if rec["result"] == "pass":
        return 0
    return EXIT_RETRYABLE if rec["class"] in RETRYABLE else 1

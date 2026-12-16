#!/usr/bin/env python3
"""Marks of gate steps that passed on a tree (0.8.0, KF-80), standard library only.

With `gate_runs.resume_passed_steps: true` in `checks.yaml`, the hand-back gate leaves one mark for each of the steps
build, compile_check, test, scan, extra_gate (and from 0.14.0 fail_fast) that passed on a clean tree, and a later gate
run on the same tree does not run that step again; it prints that it passed earlier. A mark is the file

    <git common dir>/pk-logs/<ID>/steps/<key>.json      {key, step, at, where, entries}

and its `<key>` is the sha256 of the step, its commands (argv and expected exit) and the tree's identity: the head
merged and the main it was merged into (both read from the trial merge), the hash of main's `program/checks.yaml` and
the kit's version at the head (build and compile_check add the trial's tree object). Ignored files and the environment
or tool versions are not in the key. Any change of those, a dirty tree or a changed command gives another key, so an
old mark is never read for a different tree.
`pk merge` removes the folder with the task's other kept logs (`keptlogs.remove`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import keptlogs
from common import KitError

RESUMABLE = ("build", "compile_check", "test", "scan", "extra_gate", "fail_fast")  # fail_fast: 0.14.0
DIR = "steps"
_KEY = re.compile(r"[0-9a-f]{64}\Z")
NAME = re.compile(r"[0-9a-f]{64}\.json\Z")  # a mark's file name; anything else in the folder is never sent or taken
WHERE_ENV = "PK_STEP_WHERE"  # set by `pk remote` on a lane: `<VAR>:<lane>`, the variable's name and never its value
_WHERE = re.compile(r"[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+\Z")


def where() -> str:
    """Where this gate runs, for a mark: `<VAR>:<lane>` on a lane (`WHERE_ENV`), else `local`."""
    given = os.environ.get(WHERE_ENV, "").strip()
    return given if _WHERE.match(given) else "local"


def _git(cwd: Path, *argv: str) -> str | None:
    """The stdout of `git <argv>` in `cwd`, or None when it failed (or could not run)."""
    try:
        done = subprocess.run(["git", *argv], cwd=str(cwd), capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else None


def head(path: Path) -> str:
    """`path`'s HEAD commit, or an empty text."""
    return (_git(path, "rev-parse", "HEAD") or "").strip()


def tree_identity(root: Path, wt: Path, trial: Path | None = None) -> dict | None:
    """The tree's identity {head, main, checks, kit}: the head merged, main's head, the sha256 of main's
    `program/checks.yaml` and the text of `kit/VERSION` at the head (empty text for one that is missing).

    With `trial` (the trial merge the steps run on, committed from 0.8.1) main is the merge's first parent and head
    its second, so the identity names what was merged and not what the refs say later; the trial must be a merge and
    the worktree's HEAD must still be that head, else None (no identity, no resume). Without it main is
    `refs/heads/main`. A git failure raises KitError."""
    main = None
    if trial:
        parents = (_git(trial, "rev-parse", "HEAD^1", "HEAD^2") or "").split()
        main, merged = parents if len(parents) == 2 else ("", "")
        if not main or not merged or merged != head(wt):
            return None
    else:
        main = (_git(root, "rev-parse", "refs/heads/main") or "").strip()
    try:
        shown = subprocess.run(["git", "show", f"{main or 'refs/heads/main'}:program/checks.yaml"], cwd=str(root),
                               capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise KitError(f"cannot read program/checks.yaml of main: {exc}") from None
    if shown.returncode != 0:
        raise KitError("cannot read program/checks.yaml of main: " + shown.stderr.decode("utf-8", "replace").strip())
    return {"head": merged if trial else head(wt), "main": main, "checks": hashlib.sha256(shown.stdout).hexdigest(),
            "kit": (_git(wt, "show", "HEAD:kit/VERSION") or "").strip()}


def trial_tree(trial: Path) -> str:
    """The tree object of the trial merge's index (`git write-tree`), or an empty text when it has none."""
    return (_git(trial, "write-tree") or "").strip()


def is_clean(path: Path, staged_ok: bool = False) -> bool:
    """Whether `git status --porcelain` in `path` prints nothing (and succeeds).

    `staged_ok` (the trial merge, which is the staged result of a merge) accepts a path that differs only in the index:
    a line whose second column is a blank. Any change of the working files, or an untracked file, still counts."""
    out = _git(path, "status", "--porcelain")
    if out is None:
        return False
    return all(line[1:2] == " " for line in out.splitlines()) if staged_ok else out == ""


def key(step: str, commands: list[tuple[list[str], int]], tree: dict) -> str:
    return hashlib.sha256(json.dumps([step, commands, tree], sort_keys=True).encode("utf-8")).hexdigest()


def save(common: Path, task_id: str, key: str, step: str, entries: list[dict], where: str = "local") -> Path:
    """Write the mark atomically (a temp file, then `os.replace`) and return its path."""
    folder = keptlogs.folder(common, task_id) / DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{key}.json"
    mark = {"key": key, "step": step, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "where": where, "entries": entries}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(mark, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def valid(data: object, key: str) -> bool:
    """Whether `data` is a mark of `key`: the shape `save` writes."""
    if not isinstance(data, dict) or data.get("key") != key:
        return False
    if not all(isinstance(data.get(name), str) and data[name] for name in ("step", "at", "where")):
        return False
    entries = data.get("entries")
    return isinstance(entries, list) and all(
        isinstance(item, dict) and isinstance(item.get("argv"), list) and isinstance(item.get("exit"), int)
        and not isinstance(item.get("exit"), bool) and isinstance(item.get("output"), str) for item in entries)


def load(common: Path, task_id: str, key: str) -> dict | None:
    """The mark stored under `key`, or None when it is missing, unreadable, not that shape or of another key."""
    if not _KEY.match(key):
        return None
    try:
        data = json.loads((keptlogs.folder(common, task_id) / DIR / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if valid(data, key) else None

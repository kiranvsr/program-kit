#!/usr/bin/env python3
"""`pk remote`: run heavy steps on other machines over plain ssh, git and tar (0.6.0), opt-in by checks.yaml.

    pk remote status
    pk remote doctor [--host VAR]
    pk remote gate <ID> [--lane L|auto] [--host VAR] [--size S|any] [--force-main] [--preflight | --no-preflight]
                   [--dry-run]
                   [-- extra pk gate handback args]
    pk remote gate --train <ID> <ID> ... [the same options] [-- extra pk gate train args]
    pk remote plants <ID> (--rows ID,... | --all-pending) [--chunk-seconds N [--per-row-seconds S]
                     [--chunk K/M | --plan]] [--rejudge] [--lane L|auto] [--host VAR] [--size S|any] [--force-main]
                     [--preflight | --no-preflight] [--dry-run]
    pk remote run [--lane L|auto] [--host VAR] [--size S|any] [--get PATH]... [--force-main]
                  [--preflight | --no-preflight] [--dry-run] <owner>
                  -- <command> ...
    pk remote log <ID> [--host VAR] [--lane L] [--file NAME] [--grep PATTERN | --tail N | --copy DEST]
    pk remote attach <ID|owner> [--forget]

From 0.10.0, with `remote.detach`, `pk remote gate` (one task) and `pk remote run` start the lane step detached on its
host (`<dir>/runs/<id>/`) and follow it with short ssh polls, retried while the host does not answer; a host
unreachable past `detach.unreachable_seconds` exits 75 with the run left going, and `pk remote attach` follows it again
and copies back what a normal finish copies (`_detached`, `_follow`, `_follow_and_finish`).

`<ID>` is any task ID `pk gate handback` takes: a register task or an ad-hoc `AH-<nnnn>` (`pk adhoc add`), with its
branch `task/<ID>` and its worktree from `pk worktree new <ID>` (0.7.3, KF-71: an ad-hoc batch or chore takes an ID
first, then runs its gate here like any task).

Provider-neutral and host-neutral: the kit names no host, user, path or provider. The `remote` section of main's
program/checks.yaml says where (`parse`); the ssh destination is read at run time from the environment variable
it names (`host_env`, default PK_REMOTE_HOST), never from the file. From 0.7.2 `hosts_env: [VAR, ...]` names one
variable per machine instead (giving both is refused): each holds one destination, one that is unset or empty is
skipped with a note, and none set is the refusal of an unset `host_env`. Every host has the same layout and lane
names. On each host, under `dir`:

- `<dir>/repo.git`, a bare mirror. The runner pushes main and the task branch (for `run`, the worktree's HEAD as
  `refs/runs/<name>`, and main) to the chosen host's mirror ONLY, by its ssh path, in one atomic push: the mirror is
  the lanes' alone. It never pushes to origin or to any other remote, and the remote machine needs no credential of
  the project's host. The task branch and `refs/runs/<name>` are forced, as before 0.7.3. From 0.7.3 (KF-67) main
  is not: when the mirror's main is not an ancestor of this checkout's main (a stale clone, or a main that has
  diverged), the push is refused, nothing is pushed and nothing runs, because a step queued on the mirror's newer
  main would run on old code; `--force-main` replaces the mirror's main anyway.
- `<dir>/<lane>` for each lane, a clone of the mirror; each is its own checkout, so each has its own `pk lock`. On
  the lane, under that lane's lock (taken with the kit of the pushed main, extracted with `git archive`, so a lane's
  own checkout may be older), the step first removes every other entry of the lane's `.worktrees/` (0.7.2, below),
  then resets the lane's main to the mirror's, checks the task branch out in `.worktrees/<id lowercased>` (for
  `run`, a detached `.worktrees/run-<name>` with this worktree's uncommitted changes, deletions included, laid over
  it), runs the extensions' prepare_tree hooks there with purpose `remote` and the lane's checkout as `ctx.root`
  (0.7.3, KF-73; only when main declares extensions; a refusal fails the step), runs each `setup` argv in that
  worktree (PK_LANE_ROOT names the lane root), then the step from the lane root (for `run`, from the same relative
  directory): `lane_wrap[lane]` + `wrap` + the command, with `env` exported and
  PK_PLANT_WORKERS set to `workers`. Output streams back and to `<dir>/<lane>.log`, timestamped, between a start
  and an end line. The exit status is the step's.
- The kit on the lane (0.7.4, KF-75). The step's kit commands (`pk gate handback`, `pk gate plants`, `pk ext
  prepare-tree`) run, from the lane root, with the run tree's own kit (`<tree>/kit/scripts/pk.py`) when the run tree's
  kit/VERSION (for `run`, with the shipped changes) is newer than main's, so a branch that upgrades the kit runs on a
  lane before main carries it; otherwise with main's, as before, so a branch cut before main's last kit upgrade is
  judged as the main checkout judges it. Only the lane lock keeps main's kit (its on-disk format is the same across
  0.7.x). Trust: the run tree's code already runs on the lane as the step's tests and producer, which can write any
  record, so its kit adds no new power; QA re-checks the record and the merge check runs here with main's kit. When
  the kit chosen is older than a kit command the step needs (`pk ext prepare-tree`, 0.7.3, when main declares
  extensions), the step is refused before any lane is polled or anything pushed, never failing mid-step. `--dry-run`
  names the kit.
- Lane sizes (0.7.2). A `lanes` entry is a bare name (size `default`) or `{name: L, size: S}`; `sizes: {gate: S,
  plants: S, run: S}` gives the size a step kind takes by default (a kind left out takes any), `--size S|any`
  overrides it. `--lane auto` (the default) polls each host in order, one ssh call per host per poll, and takes the
  first lane of that size whose lock is free (or stale), in host order then lane order; it never falls back to
  another size and waits, saying for which size, while every such lane is busy. A host that does not answer is
  skipped for that poll with one note (a lone host is retried, as before). `--lane L` pins a lane on any host,
  `--host VAR` pins a host. A lane taken between the pick and the lock waits on the lock. With `hosts_env` the
  chosen lane is printed and logged as `VAR:lane`, never with the destination's value; a `host_env` section prints
  as 0.7.0 did.
- Lane worktrees (0.7.2, KF-66). Every step, under the lane's lock and before its own worktree is prepared, removes
  every direct child of `<lane root>/.worktrees` but its own (a symbolic link is unlinked, never followed; nothing
  outside that directory is touched), then runs `git worktree prune`, so at most one worktree stays per lane. A step
  whose records are still to be copied back marks its worktree in the lane's git dir (`pk-fetch/<name>`) until the
  copy-back has read it; the next step waits for that mark (at most FETCH_WAIT seconds) before it removes or resets
  the worktree. `keep_worktrees: true` turns the removal off. `disk_warn_percent` (1 to 99) warns, at each step's
  start and in `pk remote status`, when the base directory's file system is at least that full (`df -P`).
- After a gate step, `latest.json` and the new `results/` and `plants/` records of the task come back into the local
  task worktree; after a plants step only the new plants record files (never `latest.json`), which
  `pk gate plants --adopt` then lists in the local pointer. Only regular files under record names come back (for
  `run`, the `--get` paths). The controller commits them on the task branch as after a local run. From 0.9.1 (R1558)
  `run` also lists the new untracked files under `program/evidence/` in its worktree that no `--get` path brought
  back, one `not copied back:` line each with the `--get` that would; it copies nothing more.
- Kept logs (0.7.6, KF-77). A failing gate step on a lane keeps its full output in the lane checkout's git dir,
  `<dir>/<lane>/.git/pk-logs/<ID>/<stamp>-<step>.log`, with a digest of its failure lines beside it (`keptlogs`;
  the stamp is set by the runner as PK_LOG_STAMP). After a failed gate step the digest comes back to this checkout's
  `<git common dir>/pk-logs/<ID>/<VAR>-<lane>-<stamp>-<step>.digest`, and the runner names the log on the lane by
  host variable, lane and path, with a ready `pk remote log` command. `pk remote log <ID>` lists a task's kept logs
  on every lane (one ssh call per host); `--grep PATTERN`, `--tail N` or `--copy DEST` reads the newest (or
  `--file NAME`). Every lane step, after the lane's main is reset to the mirror's, removes the kept logs of each
  task that main says is done and of each older than 14 days (keptlogs.KEEP_DAYS); `pk merge` removes this
  checkout's.
- `pk remote status` shows every configured host by its variable name: the base directory's disk use, then each
  lane's size, checkout, lock (free, busy with its holder and age, stale, or missing) and last log lines; a host that
  does not answer is shown as unreachable and status still exits 0.
- `pk remote doctor` (0.7.3, KF-72) checks each configured host with one ssh call, with `remote.env` exported as a
  step has it: python3 3.11 or later, git and tar on PATH, `<dir>/repo.git` a bare repository, each lane a checkout
  whose origin is that mirror, and that a DOCKER_HOST socket or SSL_CERT_FILE the lane's environment names exists
  there (a value carried over from another machine does not). It prints `ok` or `problem:` lines per host and exits
  1 on any problem, an unreachable host included. `kit/playbooks/12_lanes.md` is the set-up.
- Every value that reaches a shell is quoted (shlex); IDs, lanes, sizes and owners are checked; an argument naming
  this machine's home or worktree is refused (the command runs elsewhere). `--dry-run` prints the push, the lane plan
  and the ssh command, and runs nothing.

PK_REMOTE_SSH replaces the ssh command (`ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=60`) and
serves the push too (as GIT_SSH_COMMAND, unless that is set); PK_REMOTE_POLL sets the seconds between lane polls.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path, PurePosixPath

import conflicts
import evidence as evidence_module
import ext as ext_module
import gate
import keptlogs
import latework
import lock
import outcome
import plants as plants_module
import stack
import stepmarks
import store
from common import KitError, find_root, git, read_text

KEYS = ("host_env", "hosts_env", "dir", "dir_env", "lanes", "sizes", "setup", "env", "wrap", "lane_wrap", "workers",
        "keep_worktrees", "disk_warn_percent", "doctor", "before_push",
        "plants_wrap", "detach")  # 0.10.0
DOCTOR_KEYS = ("tools", "min_free_gb", "before_steps")
BEFORE_PUSH_SECONDS = 600  # seconds one `remote.before_push` check may take before the gate stops (KF-86)
SHOWN_LINES = 20  # output lines of a failed check shown
SHOWN_WIDTH = 300  # characters of one such line shown
TOOL_SECONDS = 60  # seconds a project tool probe of `pk remote doctor` may take on a lane (KF-83)
DEFAULT_HOST_ENV = "PK_REMOTE_HOST"
DEFAULT_SIZE = "default"  # the size of a lane given by its bare name (0.7.2)
KINDS = ("gate", "plants", "run")  # the step kinds remote.sizes may name
FETCH_WAIT = 120  # seconds a step waits for an earlier step's copy-back before it removes that step's worktree
SSH_ENV = "PK_REMOTE_SSH"
POLL_ENV = "PK_REMOTE_POLL"
POLL_SECONDS = 20.0
SSH_DEFAULT = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=60")
PUSH_TRIES = 3
MAIN_SPEC = "refs/heads/main:refs/heads/main"
ADOPT_LOCK = "pk-remote-adopt"  # the local lock around adopting, so parallel chunks never race on latest.json
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_LANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9@._-]*\Z")
_VERSION = re.compile(r"[0-9]+(\.[0-9]+)*\Z")
PK_SCRIPT = "kit/scripts/pk.py"
KIT_VERSION = "kit/VERSION"
PREPARE_TREE_SINCE = (0, 7, 3)  # the first kit with `pk ext prepare-tree` (KF-73)


# --- the checks.yaml section ------------------------------------------------------------------------------

RUNS = "runs"  # 0.10.0: <dir>/runs/<run id>/ on a host holds a detached run's script, output, exit and copy-back
FOLLOW_DIR = "pk-remote"  # 0.10.0: <git common dir>/pk-remote/<run id>.json, the runs this checkout follows
FOLLOW_CALL_SECONDS = 120  # the limit of one follow poll's ssh call
DETACH_KEYS = ("unreachable_seconds", "poll_seconds")
DETACH_DEFAULTS = {"unreachable_seconds": 1800, "poll_seconds": 15}
FOLLOW_MARK = b"\npk-follow "


def _detach(value) -> dict | None:
    """`remote.detach` (0.10.0): true, or {unreachable_seconds, poll_seconds}; None when absent or false."""
    if value is None or value is False:
        return None
    if value is True:
        return dict(DETACH_DEFAULTS)
    if not isinstance(value, dict) or set(value) - set(DETACH_KEYS):
        raise KitError("checks.yaml: remote.detach must be true or false, or a mapping of " + ", ".join(DETACH_KEYS))
    found = dict(DETACH_DEFAULTS)
    for key in DETACH_KEYS:
        item = value.get(key, found[key])
        if not (isinstance(item, (int, float)) and not isinstance(item, bool) and item > 0):
            raise KitError(f"checks.yaml: remote.detach.{key} must be a number of seconds above 0")
        found[key] = item
    return found


def _argv(value, where: str, empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (not value and not empty) or not all(isinstance(p, str) and p for p in value):
        raise KitError(f"checks.yaml: {where} must be {'an' if empty else 'a non-empty'} argv list of strings "
                       "(quote numbers), not a shell string")
    return list(value)


def _check_dir(base, where: str) -> str:
    if not isinstance(base, str) or not base.strip() or base != base.strip() or any(ch in base for ch in ":\n\r\0") \
            or base.startswith("~") or ".." in PurePosixPath(base).parts:
        raise KitError(f"{where} must be a directory path on the remote, absolute or relative to its home, without "
                       "~, .., a colon or a line break")
    return base.rstrip("/") or "/"


def _lanes(value) -> tuple[list[str], dict[str, str], bool]:
    """(lane names, size of each lane, whether any lane was given as a map) of `remote.lanes`."""
    if not isinstance(value, list) or not value:
        raise KitError("checks.yaml: remote.lanes must list at least one lane name (letters, digits, '.', '_', '-'; "
                       "not auto), each a clone of <dir>/repo.git at <dir>/<lane>")
    names, sizes, mapped = [], {}, False
    for item in value:
        size = DEFAULT_SIZE
        if isinstance(item, dict):
            mapped = True
            if "name" not in item or set(item) - {"name", "size"}:
                raise KitError("checks.yaml: remote.lanes: a lane given as a map has a name and a size only, for "
                               "example {name: lane1, size: big}")
            item, size = item["name"], item.get("size", DEFAULT_SIZE)
        if not (isinstance(item, str) and _LANE.match(item) and item not in ("auto", "repo.git")):
            raise KitError("checks.yaml: remote.lanes must list at least one lane name (letters, digits, '.', '_', "
                           "'-'; not auto), each a clone of <dir>/repo.git at <dir>/<lane>")
        if not (isinstance(size, str) and _LANE.match(size) and size not in ("any", "auto")):
            raise KitError(f"checks.yaml: remote.lanes: the size of {item} must be a word (letters, digits, '.', '_', "
                           "'-'; not any or auto), for example big or small")
        names.append(item)
        sizes[item] = size
    if len(set(names)) != len(names):
        raise KitError("checks.yaml: remote.lanes names a lane twice")
    return names, sizes, mapped


def _doctor(value) -> dict | None:
    """`remote.doctor` (0.8.0, KF-83), checked: {tools: [{argv, remedy}], min_free_gb: int, before_steps: bool}, only
    the keys given; None when absent."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise KitError("checks.yaml: remote.doctor must be a mapping of " + ", ".join(DOCTOR_KEYS))
    unknown = sorted(str(key) for key in value if key not in DOCTOR_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: remote.doctor: unknown key {', '.join(unknown)} "
                       f"(expected {', '.join(DOCTOR_KEYS)})")
    out = {}
    tools = value.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
            raise KitError("checks.yaml: remote.doctor.tools must be a list of mappings of argv and remedy")
        out["tools"] = []
        for number, tool in enumerate(tools, 1):
            strays = sorted(str(key) for key in tool if key not in ("argv", "remedy"))
            if strays:
                raise KitError(f"checks.yaml: remote.doctor.tools[{number}]: unknown key {', '.join(strays)} "
                               "(expected argv, remedy)")
            remedy = tool.get("remedy")
            if remedy is not None and not (isinstance(remedy, str) and remedy.strip() and "\n" not in remedy):
                raise KitError(f"checks.yaml: remote.doctor.tools[{number}].remedy must be one line of text")
            out["tools"].append({"argv": _argv(tool.get("argv"), f"remote.doctor.tools[{number}].argv"),
                                 "remedy": remedy})
    free = value.get("min_free_gb")
    if free is not None:
        if not (isinstance(free, int) and not isinstance(free, bool) and free >= 1):
            raise KitError("checks.yaml: remote.doctor.min_free_gb must be a whole number of GiB, 1 or more")
        out["min_free_gb"] = free
    before = value.get("before_steps")
    if before is not None:
        if not isinstance(before, bool):
            raise KitError("checks.yaml: remote.doctor.before_steps must be true or false")
        out["before_steps"] = before
    return out


def parse(value) -> dict | None:
    """The `remote` section of checks.yaml, checked, or None when absent (pk remote refuses then).

    {host_env: str, dir: str | None, dir_env: str | None, lanes: [str], setup: [[str]], env: {str: str},
    wrap: [str], lane_wrap: {lane: [str]}, workers: int | None}. Exactly one of `dir` and `dir_env` (the variable
    that holds it) names the base directory on the remote; a relative one is relative to the remote user's home.

    The keys of 0.7.2 appear only when the section uses them, so a 0.7.0 section parses to the same mapping:
    `hosts_env: [str]` (then `host_env` is None), `lane_sizes: {lane: size}` (when a lane is given as a map),
    `sizes: {kind: size}`, `keep_worktrees: bool` and `disk_warn_percent: int`. `config` fills the defaults."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise KitError("checks.yaml: remote must be a mapping of " + ", ".join(KEYS))
    unknown = sorted(str(key) for key in value if key not in KEYS)
    if unknown:
        raise KitError(f"checks.yaml: remote: unknown key {', '.join(unknown)} (expected {', '.join(KEYS)})")
    hosts_env = value.get("hosts_env")
    if hosts_env is not None:
        if value.get("host_env") is not None:
            raise KitError("checks.yaml: remote: give host_env (one machine) or hosts_env (several), not both")
        if not isinstance(hosts_env, list) or not hosts_env or not all(isinstance(name, str) and _ENV_NAME.match(name)
                                                                       for name in hosts_env):
            raise KitError("checks.yaml: remote.hosts_env must list environment variable names, one per machine "
                           "(each holds that machine's ssh destination; the file never does)")
        if len(set(hosts_env)) != len(hosts_env):
            raise KitError("checks.yaml: remote.hosts_env names a variable twice")
        host_env = None
    else:
        host_env = value.get("host_env") or DEFAULT_HOST_ENV
        if not isinstance(host_env, str) or not _ENV_NAME.match(host_env):
            raise KitError("checks.yaml: remote.host_env must name an environment variable (it holds the ssh "
                           f"destination; the file never does), for example {DEFAULT_HOST_ENV}")
    base, base_env = value.get("dir"), value.get("dir_env")
    if (base is None) == (base_env is None):
        raise KitError("checks.yaml: remote needs exactly one of dir (the base directory on the remote) and dir_env "
                       "(the environment variable that holds it)")
    if base is not None:
        _check_dir(base, "checks.yaml: remote.dir")
    if base_env is not None and not (isinstance(base_env, str) and _ENV_NAME.match(base_env)):
        raise KitError("checks.yaml: remote.dir_env must name an environment variable")
    lanes, lane_sizes, mapped = _lanes(value.get("lanes"))
    sizes = value.get("sizes")
    if sizes is not None:
        if not isinstance(sizes, dict) or not all(kind in KINDS for kind in sizes):
            raise KitError("checks.yaml: remote.sizes must map gate, plants and run (any of them) to a lane size")
        for kind, size in sizes.items():
            if size not in lane_sizes.values():
                raise KitError(f"checks.yaml: remote.sizes.{kind}: {size!r} is not the size of a lane in remote.lanes "
                               f"({', '.join(sorted(set(lane_sizes.values())))})")
    keep = value.get("keep_worktrees")
    if keep is not None and not isinstance(keep, bool):
        raise KitError("checks.yaml: remote.keep_worktrees must be true or false")
    warn = value.get("disk_warn_percent")
    if warn is not None and not (isinstance(warn, int) and not isinstance(warn, bool) and 1 <= warn <= 99):
        raise KitError("checks.yaml: remote.disk_warn_percent must be a whole number from 1 to 99")
    before_push = value.get("before_push")
    if before_push is not None and not isinstance(before_push, list):
        raise KitError("checks.yaml: remote.before_push must be a list of argv lists")
    setup = value.get("setup") or []
    if not isinstance(setup, list):
        raise KitError("checks.yaml: remote.setup must be a list of argv lists")
    env = value.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and _ENV_NAME.match(k) and isinstance(v, str)
                                            for k, v in env.items()):
        raise KitError("checks.yaml: remote.env must map environment variable names to strings (quote numbers)")
    if "PK_LOCK_NAME" in env:
        lock.lock_name(env["PK_LOCK_NAME"])
    lane_wrap = value.get("lane_wrap") or {}
    if not isinstance(lane_wrap, dict):
        raise KitError("checks.yaml: remote.lane_wrap must map lane names to argv lists")
    strays = sorted(str(lane) for lane in lane_wrap if lane not in lanes)
    if strays:
        raise KitError(f"checks.yaml: remote.lane_wrap names {', '.join(strays)}, not in remote.lanes")
    workers = value.get("workers")
    if workers is not None and not (isinstance(workers, int) and not isinstance(workers, bool)
                                    and 1 <= workers <= evidence_module.MAX_WORKERS):
        raise KitError(f"checks.yaml: remote.workers must be a whole number from 1 to {evidence_module.MAX_WORKERS}")
    parsed = {"host_env": host_env, "dir": base, "dir_env": base_env, "lanes": list(lanes),
              "setup": [_argv(item, "remote.setup: each command") for item in setup], "env": dict(env),
              "wrap": _argv(value.get("wrap") or [], "remote.wrap", empty=True),
              "lane_wrap": {lane: _argv(argv, f"remote.lane_wrap.{lane}", empty=True)
                            for lane, argv in lane_wrap.items()},
              "workers": workers}
    plants_wrap = value.get("plants_wrap")
    if plants_wrap is not None:
        plants_wrap = _argv(plants_wrap, "remote.plants_wrap")
    for key, item in (("plants_wrap", plants_wrap), ("detach", _detach(value.get("detach"))),
                      ("hosts_env", hosts_env), ("lane_sizes", lane_sizes if mapped else None), ("sizes", sizes),
                      ("keep_worktrees", keep), ("disk_warn_percent", warn), ("doctor", _doctor(value.get("doctor"))),
                      ("before_push", None if before_push is None else [
                          _argv(item, "remote.before_push: each check") for item in before_push])):
        if item is not None:
            parsed[key] = dict(item) if isinstance(item, dict) else list(item) if isinstance(item, list) else item
    return parsed


def config(parsed: dict) -> dict:
    """A parsed section with the 0.7.2 keys filled: `hosts_env` (the variables, in order), `lane_sizes`, `sizes`,
    `keep_worktrees` and `disk_warn_percent` (None: no warning)."""
    return {**parsed, "hosts_env": parsed.get("hosts_env"),
            "host_vars": list(parsed.get("hosts_env") or [parsed["host_env"]]),
            "lane_sizes": dict(parsed.get("lane_sizes") or {lane: DEFAULT_SIZE for lane in parsed["lanes"]}),
            "sizes": dict(parsed.get("sizes") or {}), "keep_worktrees": bool(parsed.get("keep_worktrees")),
            "disk_warn_percent": parsed.get("disk_warn_percent")}


# --- configuration at run time ------------------------------------------------------------------------------

def _settings(root: Path, quiet: bool = False) -> dict:
    """The `remote` section of main's committed checks.yaml (`config`), with the hosts (and a `dir_env` directory)
    read from the environment; KitError naming the fix when the section, every host or the directory is missing.

    `hosts` lists {var, host} of each set host variable in order; an unset one is skipped with one note (none with
    `quiet`). `host` and `host_var` name the first."""
    parsed = gate.load_checks_at(root, gate.MAIN)["remote"]
    if parsed is None:
        raise KitError("program/checks.yaml on main has no remote section: pk remote is opt-in; see the remote "
                       "example in kit/templates/checks.yaml")
    settings = config(parsed)
    hosts, unset = [], []
    for var in settings["host_vars"]:
        host = os.environ.get(var, "").strip()
        if not host:
            unset.append(var)
            continue
        if not _HOST.match(host):
            raise KitError(f"{var} does not hold an ssh destination this runner uses (letters, digits, @ . _ -; "
                           "anything else goes in an alias of your ssh config)")
        hosts.append({"var": var, "host": host})
    if not hosts:
        if settings["hosts_env"] is None:
            raise KitError(f"{settings['host_env']} is not set: export it with the ssh destination of the lanes' "
                           "machine (an ssh alias or user@host; the kit never stores it)")
        raise KitError(f"none of {', '.join(settings['host_vars'])} is set: export each with the ssh destination of "
                       "its lanes' machine (an ssh alias or user@host; the kit never stores it)")
    if not quiet:
        for var in unset:
            _say(f"{var} is not set; its lanes are skipped")
    if settings["dir"] is not None:
        base = _check_dir(settings["dir"], "checks.yaml: remote.dir")
    else:
        raw = os.environ.get(settings["dir_env"], "").strip()
        if not raw:
            raise KitError(f"{settings['dir_env']} is not set: export it with the base directory on the remote "
                           "(remote.dir_env in program/checks.yaml)")
        base = _check_dir(raw, settings["dir_env"])
    return {**settings, "hosts": hosts, "unset": unset, "host": hosts[0]["host"], "host_var": hosts[0]["var"],
            "base": base}


def _on(settings: dict, host: dict) -> dict:
    """The settings for one host: `host` and `host_var` name it."""
    return {**settings, "host": host["host"], "host_var": host["var"]}


def _label(settings: dict) -> str:
    """How the chosen host is printed: its variable's name with `hosts_env`; a `host_env` section prints the
    destination, as 0.7.0 did."""
    return settings["host"] if settings.get("hosts_env") is None else settings["host_var"]


def _ssh() -> list[str]:
    raw = os.environ.get(SSH_ENV, "").strip()
    return shlex.split(raw) if raw else list(SSH_DEFAULT)


def _poll() -> float:
    raw = os.environ.get(POLL_ENV, "").strip()
    try:
        value = float(raw) if raw else POLL_SECONDS
    except ValueError:
        raise KitError(f"{POLL_ENV} must be a number of seconds above 0, not {raw!r}") from None
    if not value > 0:
        raise KitError(f"{POLL_ENV} must be a number of seconds above 0, not {raw!r}")
    return value


def _q(value) -> str:
    return shlex.quote(str(value))


def _lock_name(settings: dict) -> str:
    return lock.lock_name(settings["env"].get("PK_LOCK_NAME") or lock.DEFAULT_NAME)


def _say(text: str) -> None:
    print(f"remote: {gate._show(text)}", file=sys.stderr, flush=True)


def _local_paths_problem(values: list[str], wt: Path) -> str | None:
    """Why an argument names a path of this machine, which the lane does not have, or None."""
    for value in values:
        for mark in (str(Path.home()), str(wt)):
            if mark and mark != "/" and mark in value:
                return (f"{value!r} names a path on this machine ({mark}); the command runs on the lane, so use a "
                        "path relative to the worktree")
    return None


def _take(rest: list[str], flags: dict[str, bool]) -> tuple[dict, list[str]]:
    """Known options at the front of a REMAINDER (`flags`: option -> takes a value), then an optional `--`.

    Parsed here, not by argparse: Python versions differ in whether a `--` before a REMAINDER reaches it."""
    found = {}
    while rest and rest[0] in flags:
        option = rest.pop(0)
        if flags[option]:
            if not rest:
                raise KitError(f"{option} needs a value")
            found[option] = rest.pop(0)
        else:
            found[option] = True
    if rest and rest[0] == "--":
        rest = rest[1:]
    return found, rest


# --- the remote shell ---------------------------------------------------------------------------------------

def _free_function(settings: dict) -> str:
    """A shell function `pk_free <lane dir>` printing free, stale, busy or missing for the lane's lock (as
    `pk lock status` judges it: a recorded pid that is not running is stale)."""
    name = _lock_name(settings)
    return ("pk_free() { c=$(git -C \"$1\" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || "
            "{ echo missing; return; }; l=\"$c/" + name + ".lock\"; if [ ! -d \"$l\" ]; then echo free; return; fi; "
            "p=$(sed -n 's/^pid=//p' \"$l/owner\" 2>/dev/null); if [ -n \"$p\" ] && ! kill -0 \"$p\" 2>/dev/null; "
            "then echo stale; else echo busy; fi; }")


def _exports(settings: dict) -> list[str]:
    lines = [f"export {key}={_q(value)}" for key, value in settings["env"].items()]
    if settings["workers"] is not None:
        lines.append(f"export PK_PLANT_WORKERS={settings['workers']}")
    if settings.get("plants_wrap"):  # 0.10.0: the wrapper of the gate's plants beside its test step
        lines.append(f"export {gate.PLANTS_WRAP_ENV}={_q(shlex.join(settings['plants_wrap']))}")
    lines.append("export PYTHONUNBUFFERED=1")
    return lines


def _prepare_task(task_id: str, branch: str) -> list[str]:
    """Lines that reset the lane's main to the mirror's and check the task branch out in its lane worktree (files an
    earlier step left go first, so the checkout cannot trip on them)."""
    return [*_reset_main_lines(), *_worktree_lines(task_id, branch)]


def _reset_main_lines() -> list[str]:
    return ["git fetch -q --prune origin", "git checkout -q -f -B main origin/main", "git reset -q --hard origin/main"]


def _worktree_lines(task_id: str, branch: str) -> list[str]:
    """Lines that check the task branch out in its lane worktree, after the lane's main was reset."""
    w, b = _q(f".worktrees/{task_id.lower()}"), _q(branch)
    return [
        f"if [ -e {w}/.git ]; then",
        f"  git -C {w} reset -q --hard && git -C {w} clean -fdq",
        f"  git -C {w} checkout -q -f -B {b} origin/{b} && git -C {w} reset -q --hard origin/{b}",
        f"  git -C {w} clean -fdq",
        "else",
        f"  rm -rf {w}; git worktree prune; git worktree add -q -f -B {b} {w} origin/{b}",
        "fi",
    ]


# Stray processes of a lane worktree (0.11.1): a tool that a step started in its own session (Node's
# `detached`, as Playwright starts its web server) is out of the step's process group, so a timeout that ends the step
# leaves it running, holding its port. `_reap(paths)` stops every process of this user (never this one or its
# ancestors) whose working directory is inside one of `paths` or whose arguments name a file inside one: SIGTERM, then
# SIGKILL for any still there after 10 s. Linux reads /proc; elsewhere `ps` arguments only. Standard library only.
_REAP_DEF = """\
import os, signal, subprocess, time
def _reap(paths):
    roots = [os.path.realpath(p) for p in paths if os.path.isdir(p)]
    if not roots:
        return 0
    me, uid = os.getpid(), os.getuid()
    def under(text):
        return any(text == r or text.startswith(r + "/") for r in roots)
    def mine():
        chain, pid = set(), me
        while pid > 1 and pid not in chain:
            chain.add(pid)
            try:
                out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout
                pid = int(out.strip() or 0)
            except (OSError, ValueError):
                break
        return chain
    def tied():
        skip, found = mine(), []
        try:
            out = subprocess.run(["ps", "-e", "-ww", "-o", "pid=,uid=,args="], capture_output=True, text=True).stdout
        except OSError:
            return found
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid, owner, args = int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""
            if pid in skip or owner != uid:
                continue
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = ""
            if (cwd and under(cwd)) or any(under(word) for word in args.split()):
                found.append(pid)
        return found
    first = tied()
    for pid in first:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    until = time.time() + float(os.environ.get("PK_REAP_WAIT", "10"))
    left = first
    while left and time.time() < until:
        time.sleep(0.2)
        left = [pid for pid in tied() if pid in first]
    for pid in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return len(first)
"""

# Run as `python3 -c _REAP <dir>...` (each relative to the current directory): report how many it stopped.
_REAP = _REAP_DEF + """\
import sys
n = _reap(sys.argv[1:])
if n:
    print(f"remote: stopped {n} process(es) left running in {' '.join(sys.argv[1:])}", flush=True)
"""


# Run with python3 from the lane root, under the lane's lock: remove every direct child of <lane root>/.worktrees but
# `keep` (argv 1, comma-separated names: a gate train keeps every member's, 0.9.0), never following a symbolic link (a link is unlinked; rmtree unlinks the links inside a tree), after
# waiting at most `wait` seconds (argv 3) for each entry's copy-back mark in <git common dir>/pk-fetch (argv 2).
_CLEAN = _REAP_DEF + """\
import os, shutil, sys, time
keep, common, wait = set(sys.argv[1].split(",")), sys.argv[2], float(sys.argv[3])
top = os.path.join(os.path.realpath(os.getcwd()), ".worktrees")
if os.path.islink(top) or (os.path.lexists(top) and not os.path.isdir(top)):
    print("remote: .worktrees is not a plain directory here; no lane worktree removed", flush=True)
    sys.exit(0)
gone = 0
for name in sorted(os.listdir(top)) if os.path.isdir(top) else []:
    path = os.path.join(top, name)
    link = os.path.islink(path)
    if os.path.dirname(path) != top or not (link or os.path.realpath(path) == path):
        continue
    mark, until, said = os.path.join(common, "pk-fetch", name), time.time() + wait, False
    while os.path.exists(mark) and time.time() < until:
        if not said:
            print(f"remote: waiting for the copy-back from .worktrees/{name}", flush=True)
            said = True
        time.sleep(0.5)
    if os.path.lexists(mark):
        os.unlink(mark)
    stopped = 0 if link else _reap([path])  # under the lane's lock nothing of this lane should still run there
    if stopped:
        print(f"remote: stopped {stopped} process(es) left running in .worktrees/{name}", flush=True)
    if name in keep and not link:
        continue
    if link or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path)
    gone += 1
if gone:
    print(f"remote: removed {gone} earlier lane worktree(s) under .worktrees", flush=True)
"""


def _common_dir() -> str:
    return "$(git rev-parse --path-format=absolute --git-common-dir)"


def _clean_lines(settings: dict, keep: str) -> list[str]:
    """Lines (under the lane's lock, from the lane root, before the step's worktree is prepared) that remove every
    other lane worktree and prune git's list of them; none with keep_worktrees."""
    if settings["keep_worktrees"]:
        return []
    return [f"python3 -c {_q(_CLEAN)} {_q(keep)} \"{_common_dir()}\" {FETCH_WAIT} || "
            "echo 'remote: the lane worktree clean-up failed; the step runs on'",
            "git worktree prune"]


def _mark_lines(settings: dict, name: str) -> list[str]:
    """Lines that mark the step's worktree as waiting for its copy-back, which removes the mark."""
    if settings["keep_worktrees"]:
        return []
    return [f"pk_marks=\"{_common_dir()}/pk-fetch\"", "mkdir -p \"$pk_marks\"", f": > \"$pk_marks\"/{_q(name)}"]


def _prune_lines() -> list[str]:
    """Lines (from the lane root, after its main is reset to the mirror's) that remove the kept logs of failed gate
    steps (0.7.6, KF-77) of each task the lane's main says is done, and of each older than keptlogs.KEEP_DAYS."""
    return [f"python3 -c {_q(keptlogs.PRUNE)} \"{_common_dir()}\" {keptlogs.KEEP_DAYS} . HEAD || "
            "echo 'remote: the kept-log clean-up failed; the step runs on'"]


def _disk_lines(settings: dict) -> list[str]:
    """Lines that warn on standard error when the base directory's file system is at least disk_warn_percent full."""
    warn = settings["disk_warn_percent"]
    if warn is None:
        return []
    return [f"pct=$(df -P \"$base\" 2>/dev/null | awk {_q('NR==2 {sub(/%/, "", $5); print $5}')})",
            f"if [ -n \"$pct\" ] && [ \"$pct\" -ge {int(warn)} ] 2>/dev/null; then echo \"remote: warning: the disk "
            f"of \"{_q(settings['host_var'])}\" is $pct% used (remote.disk_warn_percent {int(warn)})\" >&2; fi"]


def _prepare_lines(tree: str, head: str, kit: str) -> list[str]:
    """Lines that run the extensions' prepare_tree hooks (purpose remote, 0.7.3, KF-73) in the lane's step tree, from
    the lane root, so `ctx.root` is the lane's checkout, with the lane kit `kit` (`_lane_kit`, 0.7.4, KF-75); only
    when main declares extensions."""
    return [f"if git -C \"$lane_root\" cat-file -e HEAD:{ext_module.DECLARATION} 2>/dev/null; then",
            f"  (cd \"$lane_root\" && python3 {_q(kit)} ext prepare-tree remote {_q(tree)} --head {_q(head)})",
            "fi"]


def _version_key(text: str | None) -> tuple[int, ...] | None:
    return tuple(int(part) for part in text.split(".")) if text and _VERSION.match(text) else None


def _kit_version_at(root: Path, commit: str) -> str | None:
    try:
        return git(root, "show", f"{commit}:{KIT_VERSION}").strip() or None
    except KitError:
        return None


def _lane_kit(root: Path, main_sha: str, tree: str, tree_version: str | None, what: str) -> tuple[str, str]:
    """(the pk.py the lane runs the step's kit commands with, relative to the lane root; a line naming that kit).

    0.7.4 (KF-75): the run tree's own kit (`<tree>/kit/scripts/pk.py`) when its kit/VERSION is newer than main's, so a
    branch that upgrades the kit runs on a lane before main carries the new kit; otherwise main's, as before 0.7.4, so
    a branch cut before main's last kit upgrade is judged as the main checkout judges it. Only the lane lock stays with
    main's kit (`_lane_script`). Refused here, before any lane is polled or anything pushed, when the kit chosen is
    older than a kit command the step needs: `pk ext prepare-tree` (0.7.3) when main declares extensions."""
    main_version = _kit_version_at(root, main_sha)
    tree_key, main_key = _version_key(tree_version), _version_key(main_version)
    newer = tree_key is not None and main_key is not None and tree_key > main_key
    script, version, whose = ((f"{tree}/{PK_SCRIPT}", tree_version, "the run tree's") if newer
                              else (PK_SCRIPT, main_version, "main's"))
    versions = f"main's {main_version or 'unknown'}, the run tree's {tree_version or 'unknown'}"
    key = _version_key(version)
    try:
        git(root, "cat-file", "-e", f"{main_sha}:{ext_module.DECLARATION}")
        declares = True
    except KitError:
        declares = False
    if declares and key is not None and key < PREPARE_TREE_SINCE:
        raise KitError(f"pk remote {what}: refused before any push: the lane would run this step's kit commands with "
                       f"{whose} kit {version} ({versions}), older than "
                       f"{'.'.join(map(str, PREPARE_TREE_SINCE))}, the first kit with `pk ext prepare-tree`, "
                       "which the lane runs because main declares extensions (KF-73). Nothing was pushed and nothing "
                       "ran; run the step here, or merge a kit of that version or later first")
    return script, f"kit on the lane: {whose} ({versions}); the lane lock takes main's"


def _setup_lines(settings: dict, where: str) -> list[str]:
    return [f"(cd {_q(where)} && PK_LANE_ROOT=\"$lane_root\" {shlex.join(argv)})" for argv in settings["setup"]]


def _prefix(settings: dict, lane_name: str) -> list[str]:
    return [*settings["lane_wrap"].get(lane_name, []), *settings["wrap"]]


def _lane_script(settings: dict, lane_name: str, owner: str, main_sha: str, body: list[str], short: str) -> str:
    """The script the ssh command runs: take the lane's lock with the pushed main's kit and run `body` under it from
    the lane root, its output timestamped to the caller and the lane's log; exit with the body's status."""
    inner = "\n".join(["set -e", "lane_root=$(pwd)", *body])
    where = "" if settings.get("hosts_env") is None else _q(f" on {settings['host_var']}:{lane_name}")
    return "\n".join([
        *_exports(settings),
        f"base={_q(settings['base'])}",
        'case "$base" in /*) ;; *) base="$(pwd)/$base" ;; esac',  # relative to the home the ssh session starts in
        f"log=\"$base\"/{_q(lane_name + '.log')}",
        "tmp=$(mktemp -d) || exit 1",
        "trap 'rm -rf \"$tmp\"' EXIT",
        f"git --git-dir=\"$base/repo.git\" archive {_q(main_sha)} kit/scripts | tar -x -C \"$tmp\" || "
        "{ echo 'remote: the pushed main has no kit/scripts to take the lane lock with' >&2; exit 1; }",
        *_disk_lines(settings),
        f"cd \"$base\"/{_q(lane_name)} || exit 1",
        f"echo \"$(date -u +%Y-%m-%dT%H:%M:%SZ) start {owner} at {short}\"{where} >> \"$log\"",
        "{ python3 \"$tmp/kit/scripts/pk.py\" lock run " + _q(owner) + " -- sh -c " + _q(inner) + " 2>&1; "
        "echo $? > \"$tmp/rc\"; } | while IFS= read -r line; do printf '%s %s\\n' \"$(date -u +%H:%M:%S)\" "
        "\"$line\"; done | tee -a \"$log\"",
        "rc=$(cat \"$tmp/rc\" 2>/dev/null || echo 1)",
        # only ssh itself may exit 255 (the caller reads it as an unreachable lane): a body's 255 becomes 1
        f"if [ \"$rc\" = {SSH_FAILED} ]; then rc=1; echo \"$(date -u +%Y-%m-%dT%H:%M:%SZ) note: exit {SSH_FAILED} "
        f"is not ssh's; reported as 1\" >> \"$log\"; fi",
        f"echo \"$(date -u +%Y-%m-%dT%H:%M:%SZ) end {owner} exit $rc\" >> \"$log\"",
        "exit \"$rc\"",
    ])


def _dest(settings: dict, shown: bool) -> str:
    """The ssh destination, or for printing with `hosts_env` a stand-in naming its variable (never the value)."""
    return f"<{settings['host_var']}>" if shown and settings.get("hosts_env") is not None else settings["host"]


def _scrub(settings: dict, text: str) -> str:
    """`text` (an error from ssh or git) with the destination replaced by its variable's stand-in under hosts_env."""
    return text.replace(settings["host"], _dest(settings, True)) if settings.get("hosts_env") is not None else text


def _ssh_argv(settings: dict, script: str, shown: bool = False) -> list[str]:
    return [*_ssh(), _dest(settings, shown), "sh -c " + _q(script)]


def _main_spec(force_main: bool) -> str:
    """The refspec of main: a fast-forward only, unless `--force-main` (KF-67)."""
    return ("+" if force_main else "") + MAIN_SPEC


def _push_argv(settings: dict, refspecs: list[str], shown: bool = False) -> list[str]:
    return ["git", "push", "-q", "--atomic", "--porcelain", f"{_dest(settings, shown)}:{settings['base']}/repo.git",
            *refspecs]


def _main_refused(output: str) -> bool:
    """Whether the porcelain output of a push says the mirror refused main as not a fast-forward."""
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) >= 3 and fields[0] == "!" and fields[1] == MAIN_SPEC and fields[2].startswith("[rejected]"):
            return True
    return False


def _push(root: Path, settings: dict, refspecs: list[str]) -> None:
    """Push `refspecs` to the lanes' mirror by its ssh path (never to a named remote), all or none, retried on a lost
    ref race; KitError at once when the mirror's main is not an ancestor of the main pushed (KF-67)."""
    env = dict(os.environ)
    if not env.get("GIT_SSH_COMMAND"):
        env["GIT_SSH_COMMAND"] = shlex.join(_ssh())
    for attempt in range(1, PUSH_TRIES + 1):
        proc = subprocess.run(_push_argv(settings, refspecs), cwd=str(root), env=env, capture_output=True, text=True)
        if proc.returncode == 0:
            return
        if _main_refused(proc.stdout):
            raise KitError("pk remote: refused: the main of the lanes' mirror is not an ancestor of this checkout's "
                           "main (this main is behind it or has diverged), so pushing would rewind the mirror and a "
                           "step queued there would run on old code. Nothing was pushed and nothing ran. Bring this "
                           "main up to date (or run from the checkout whose main is current) and try again; "
                           "--force-main replaces the mirror's main anyway")
        if attempt == PUSH_TRIES:
            raise KitError(f"pk remote: the push to the lanes' mirror {settings['base']}/repo.git failed: "
                           + _scrub(settings, " ".join((proc.stderr or proc.stdout).split()))[:600])
        time.sleep(1)


def _remote(settings: dict, script: str, stdin: bytes | None = None, capture: bool = False):
    argv = _ssh_argv(settings, script)
    if capture:
        return subprocess.run(argv, input=stdin, capture_output=True)
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL)
    import sweep  # late: the registry of pk's long-running children (0.6.2, KF-60)

    with sweep.tracked(Path.cwd(), proc.pid, "pk remote", [argv[0], _dest(settings, True), "(lane script)"]):
        proc.communicate(stdin)
    return proc


def _wanted_size(settings: dict, kind: str, size: str | None) -> str | None:
    """The lane size a step of `kind` takes: `--size` (any: None), else remote.sizes, else None (any)."""
    if size is not None:
        if size != "any" and size not in settings["lane_sizes"].values():
            raise KitError(f"no lane has size {gate._show(size)} (remote.lanes sizes: "
                           f"{', '.join(sorted(set(settings['lane_sizes'].values())))}, or any)")
        return None if size == "any" else size
    return settings["sizes"].get(kind)


def _candidates(settings: dict, wanted: str, host_var: str | None, size: str | None) -> list[tuple[dict, str]]:
    """(host, lane) pairs a step may take, in host order then lane order."""
    hosts = settings["hosts"]
    if host_var is not None:
        if host_var not in settings["host_vars"]:
            raise KitError(f"no host variable {gate._show(host_var)} in remote."
                           + ("host_env" if settings["hosts_env"] is None else "hosts_env")
                           + f" ({', '.join(settings['host_vars'])})")
        hosts = [host for host in hosts if host["var"] == host_var]
        if not hosts:
            raise KitError(f"{host_var} is not set: export it with the ssh destination of its lanes' machine")
    if wanted != "auto":
        if wanted not in settings["lanes"]:
            raise KitError(f"no lane {gate._show(wanted)} in remote.lanes ({', '.join(settings['lanes'])}, or auto)")
        lanes = [wanted]
    else:
        lanes = [lane for lane in settings["lanes"] if size is None or settings["lane_sizes"][lane] == size]
    return [(host, lane) for host in hosts for lane in lanes]


def _plan(settings: dict, pairs: list[tuple[dict, str]], wanted: str, size: str | None) -> str:
    """The dry run's words for where the step goes."""
    hosts = list(dict.fromkeys(host["var"] for host, _ in pairs))
    if settings["hosts_env"] is None:
        where = settings["host"]
    else:
        where = hosts[0] if len(hosts) == 1 else " or ".join(hosts) + " (in that order)"
    if wanted != "auto":
        return f"{where}, lane {wanted}" + (" (the first host where it is free)" if len(pairs) > 1 else "")
    lanes = ", ".join(dict.fromkeys(lane for _, lane in pairs))
    sized = f" {size} lane" if size is not None else ""
    return f"{where}, lane auto (the first free{sized} of {lanes}; waits while all are busy)"


def _pick(settings: dict, pairs: list[tuple[dict, str]], wanted: str, size: str | None) -> tuple[dict, str]:
    """A pinned lane on its one host as it is; else, polling each host with one ssh call per poll, the first pair
    whose lock is free or stale, waiting while every one is busy. A host that does not answer is skipped for that
    poll with one note; a lone host is retried, as before."""
    if wanted != "auto" and len(pairs) == 1:
        return pairs[0]
    order: dict[str, tuple[dict, list[str]]] = {}
    for host, lane in pairs:
        order.setdefault(host["var"], (host, []))[1].append(lane)
    alone, noted, announced = len(order) == 1, set(), False
    while True:
        answered = False
        for var, (host, lanes) in order.items():
            on = _on(settings, host)
            script = "\n".join([_free_function(on), f"base={_q(on['base'])}",
                                "for l in " + " ".join(_q(lane) for lane in lanes) + "; do",
                                '  s=$(pk_free "$base/$l"); if [ "$s" = free ] || [ "$s" = stale ]; then echo "$l"; '
                                "exit 0; fi",
                                "done", "echo none"])
            proc = _remote(on, script, capture=True)
            found = proc.stdout.decode("utf-8", "replace").split()[-1:] if proc.returncode == 0 else []
            if found and found[0] in lanes:
                return host, found[0]
            if found:
                answered = True
            elif not alone and var not in noted:
                _say(f"{_label(on)} does not answer; its lanes are skipped until it does")
                noted.add(var)
        if not announced and (answered or alone):  # an ssh hiccup while polling is retried, not fatal
            if not answered:
                _say("cannot reach the lanes yet; trying again")
            elif wanted != "auto":
                _say(f"lane {wanted} is busy on every host; waiting for it")
            elif size is not None:
                _say(f"every lane of size {size} is busy; waiting for one (no other size is taken)")
            else:
                _say("every lane is busy; waiting for one")
            announced = True
        time.sleep(_poll())


# --- copying back -------------------------------------------------------------------------------------------

def _fetch_files(settings: dict, where: str, listing: str,
                 mark: tuple[str, str] | None = None, key: str | None = None) -> list[tuple[str, bytes]]:
    """(relative path, bytes) of the files the remote `listing` command names (NUL-separated, relative to the remote
    directory `where`), read through one tar stream; [] when `where` is not there. `mark` (lane directory, worktree
    name) is the copy-back mark the step left, removed when this ends. While a detached run is copied back (0.10.0)
    the files come from the tar its lane step collected under `key` instead (`_collect_lines`)."""
    if _DETACHED is not None and key is not None:
        proc = _remote(settings, "\n".join([*_run_dir_lines(settings, _DETACHED["id"]),
                                            f"f=\"$d\"/{_q(key + '.tar')}", '[ -f "$f" ] || exit 3', 'cat "$f"']),
                       capture=True)
        if proc.returncode == 3:
            return []
        if proc.returncode != 0:
            raise KitError("pk remote: cannot read the run's files back: "
                           + _scrub(settings, " ".join(proc.stderr.decode("utf-8", "replace").split()))[:400])
        return _members(proc.stdout)
    clear = []
    if mark is not None and not settings["keep_worktrees"]:
        lane_dir, name = mark
        clear = [f"c=$(git -C {_q(lane_dir)} rev-parse --path-format=absolute --git-common-dir 2>/dev/null) && "
                 "trap " + _q('rm -f "$c/pk-fetch/"' + _q(name)) + " EXIT"]
    script = "\n".join([*clear, f"cd {_q(where)} || exit 3", "l=$(mktemp) || exit 1", f"{listing} > \"$l\" || exit 1",
                        "COPYFILE_DISABLE=1 tar -cf - --null -T \"$l\"", "rc=$?", "rm -f \"$l\"", "exit $rc"])
    proc = _remote(settings, script, capture=True)
    if proc.returncode == 3:
        return []
    if proc.returncode != 0:
        raise KitError("pk remote: cannot read the step's files back: "
                       + _scrub(settings, " ".join(proc.stderr.decode("utf-8", "replace").split()))[:400])
    return _members(proc.stdout)


def _members(raw: bytes) -> list[tuple[str, bytes]]:
    """(name, bytes) of each regular file of a tar stream; KitError for a link or device (nothing is copied)."""
    found = []
    if not raw.strip(b"\0"):
        return found
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isreg():
                raise KitError(f"pk remote: {gate._show(member.name)} came back as a link or device; nothing copied")
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            handle = archive.extractfile(member)
            found.append((name, handle.read() if handle is not None else b""))
    return found


def _write_new(target: Path, raw: bytes, mode: int | None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(raw)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, target)


def _link_new(target: Path, raw: bytes) -> bool:
    """Write `target` only when it does not exist: a temp file hard-linked to its name, so an existing file is never
    replaced, not even by a writer that came first in between; False when the name was taken."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(raw)
    try:
        os.link(tmp, target)
    except FileExistsError:
        return False
    finally:
        tmp.unlink()
    return True


def _bring_records(wt: Path, task_id: str, files: list[tuple[str, bytes]], kinds: tuple[str, ...],
                   pointer: bool) -> list[str]:
    """Write the copied-back records (and, with `pointer`, latest.json) into the task worktree; the paths written.

    Only record names of this task in `kinds` whose bytes match their name (and its pointer, checked) are accepted,
    or nothing is written; a record that is here with the same bytes is left, one with other bytes refused."""
    records, pointer_raw = [], None
    for name, raw in files:
        if pointer and name == store.pointer_path(task_id):
            pointer_raw = raw
            continue
        try:
            owner, kind, _ = store.check_rel(name)
        except KitError:
            owner, kind = None, None
        if owner != task_id or kind not in kinds or store.altered(name, raw):
            raise KitError(f"pk remote: {gate._show(name)} is not a {' or '.join(kinds)} record of {task_id} under "
                           "its own name; nothing copied")
        if (wt / name).exists() and (wt / name).read_bytes() != raw:
            raise KitError(f"pk remote: {name} is here with other bytes; nothing copied")
        records.append((name, raw))
    if pointer_raw is not None:
        store.pointer_from_text(pointer_raw.decode("utf-8", "replace"), task_id, store.pointer_path(task_id))
    written = []
    for name, raw in records:
        if not (wt / name).exists():
            _write_new(wt / name, raw, 0o444)
            written.append(name)
    if pointer_raw is not None:
        _write_new(wt / store.pointer_path(task_id), pointer_raw, None)
        written.append(store.pointer_path(task_id))
    return written


def _digests_listing(task_id: str, stamp: str) -> str:
    return (f"{{ d=\"$(git rev-parse --git-common-dir)\"/{keptlogs.DIR}/{_q(task_id)}; if [ -d \"$d\" ]; then "
            f"find \"$d\" -maxdepth 1 -type f -name {_q(stamp + '-*.digest')} -print0; fi; }}")


def _outcome_listing(task_id: str, stamp: str) -> str:
    return (f"{{ d=\"$(git rev-parse --git-common-dir)\"/{keptlogs.DIR}/{_q(task_id)}; if [ -d \"$d\" ]; then "
            f"find \"$d\" -maxdepth 1 -type f -name {_q(stamp + '-outcome*.json')} -print0; fi; }}")


def _marks_listing(task_id: str) -> str:
    return (f"{{ d=\"$(git rev-parse --git-common-dir)\"/{keptlogs.DIR}/{_q(task_id)}/{stepmarks.DIR}; "
            "if [ -d \"$d\" ]; then find \"$d\" -maxdepth 1 -type f -name '[0-9a-f]*.json' -print0; fi; }")


def _records_listing(task_id: str, kind: str) -> str:
    """The lane worktree's new records of a gate (results, plants and the pointer) or of a plants step."""
    folder = f"{store.BASE}/{task_id}"
    if kind == "gate":
        return (f"git ls-files -z -m -o --exclude-standard -- {_q(folder + '/results')} {_q(folder + '/plants')} "
                f"{_q(store.pointer_path(task_id))}")
    return f"git ls-files -z -o --exclude-standard -- {_q(folder + '/' + store.PLANTS)}"


def _kept_digests(root: Path, settings: dict, lane: str, task_id: str, stamp: str) -> None:
    """After a failed gate step: copy back the failure digest of each log this run kept on the lane (0.7.6, KF-77)
    into this checkout's `<git common dir>/pk-logs/<ID>/` as `<VAR>-<lane>-<name>.digest`, and say where the full
    log stays on the lane (by host variable, lane and path, never the host) and how to read it."""
    listing = _digests_listing(task_id, stamp)
    try:
        found = _fetch_files(settings, f"{settings['base']}/{lane}", listing, key="digests")
    except KitError as exc:
        _say(f"the failure digest did not come back: {exc}")
        return
    var = settings["host_var"]
    here = keptlogs.folder(Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")), task_id)
    for name, raw in sorted(found):
        base = PurePosixPath(name).name
        if not (base.startswith(stamp + "-") and base.endswith(".digest")):
            continue
        text = raw.decode("utf-8", "replace")
        log = f"{settings['base']}/{lane}/{PurePosixPath(name).parent}/{base[:-len('.digest')]}.log"
        here.mkdir(parents=True, exist_ok=True)
        target = here / f"{var}-{lane}-{base}"
        _write_new(target, raw, None)
        failures = sum(1 for line in text.splitlines() if not line.startswith("# "))
        _say(f"kept log on {var}:{lane}: {log} (the step's full output; kept until {task_id} is merged, or "
             f"{keptlogs.KEEP_DAYS} days)")
        _say(f"failure digest ({failures} line(s)) copied to {target}")
        _say(f"read it: pk remote log {task_id} --host {var} --lane {lane} --file {PurePosixPath(log).name} --tail 200 "
             "(or --grep PATTERN, or --copy DEST)")


SSH_FAILED = 255  # ssh's own exit code when the connection or the login fails


def _common(root: Path) -> Path:
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def _infra(root: Path, settings: dict, lane: str, task_id: str, head: str, main: str, reason: str, then: str,
           cls: str = "infra", step: str = "remote", code: int = outcome.EXIT_RETRYABLE, where: str | None = None,
           demote: bool = False) -> int:
    """A remote-kind outcome (default `infra`) written here and said, then exit 75 (`code`; KF-79, KF-83, KF-86);
    `then` is the last line; `where` names a local place (default the host and lane); `demote` lets a repeat at the
    same head, main and step become a `test` outcome, its exit then 1."""
    rec = outcome.record(task_id=task_id, kind="remote", result="fail", cls=cls, step=step,
                         reason=reason, head=head, main=main, where=where or f"{settings['host_var']}:{lane}")
    if demote:
        rec = outcome.demote_repeat(_common(root), task_id, rec)
        code = outcome.exit_code(rec)
    try:
        outcome.write(_common(root), task_id, rec)
    except (KitError, OSError, ValueError) as exc:
        _say(f"gate outcome file: none ({gate._show(exc)})")
    _say(outcome.line(rec))
    _say(f"exit {code}; {then}")
    return code


def _unreachable(root: Path, settings: dict, lane: str, task_id: str, head: str, main: str) -> int:
    """The lane did not answer (ssh exit 255): an `infra` outcome here, nothing copied back, exit 75 (KF-79)."""
    return _infra(root, settings, lane, task_id, head, main, f"lane unreachable (ssh exit {SSH_FAILED})",
                  "the lane did not answer, so nothing came back: run the gate again")


def _lane_outcome(root: Path, settings: dict, lane: str, task_id: str, stamp: str) -> None:
    """Copy this run's outcome record back from the lane as `<VAR>-<lane>-<stamp>-outcome.json` beside the kept logs,
    its `where` now `<VAR>:<lane>`."""
    listing = _outcome_listing(task_id, stamp)
    var, found = settings["host_var"], []
    try:
        found = _fetch_files(settings, f"{settings['base']}/{lane}", listing, key="outcome")
    except KitError as exc:
        _say(f"the lane's gate outcome did not come back: {exc}")
    here = keptlogs.folder(_common(root), task_id)
    for name, raw in sorted(found):
        base = PurePosixPath(name).name
        if not (base.startswith(stamp + "-outcome") and base.endswith(".json")):
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))
            if not isinstance(rec, dict) or not isinstance(rec.get("at"), str):
                raise ValueError("not an outcome record")
            rec["where"] = f"{var}:{lane}"
            data = (json.dumps(rec, indent=2, sort_keys=True) + "\n").encode("utf-8")
        except ValueError as exc:
            _say(f"the lane's gate outcome {base} is not readable: {exc}")
            continue
        target = here / f"{var}-{lane}-{base}"
        try:
            here.mkdir(parents=True, exist_ok=True)
            _write_new(target, data, None)
        except OSError as exc:
            _say(f"gate outcome file: none ({gate._show(exc)})")
            continue
        _say(f"gate outcome copied to {target}")


def _resume_on(root: Path, pk_args: list[str]) -> bool:
    """Whether the gate resumes passed steps (`gate_runs.resume_passed_steps` on main, no `--no-resume`): only then do
    step marks travel (0.8.0, KF-80)."""
    try:
        on = gate.load_checks_at(root, gate.MAIN)["gate_runs"]["resume_passed_steps"]
    except KitError:
        return False
    return bool(on) and "--no-resume" not in pk_args


def _marks_tar(root: Path, task_id: str) -> bytes | None:
    """A tar of the task's local step marks (valid ones, named as marks are), or None when there are none."""
    folder = keptlogs.folder(_common(root), task_id) / stepmarks.DIR
    try:
        names = sorted(item.name for item in folder.iterdir() if stepmarks.NAME.match(item.name))
    except OSError:
        return None
    raw, count = io.BytesIO(), 0
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name in names:
            if stepmarks.load(_common(root), task_id, name[:-5]) is None:
                continue
            try:
                data = (folder / name).read_bytes()
            except OSError:
                continue
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            archive.addfile(info, io.BytesIO(data))
            count += 1
    return raw.getvalue() if count else None


def _marks_lines(task_id: str) -> list[str]:
    """Lane script lines that place the marks read from stdin in the lane's `pk-logs/<ID>/steps/`, each by a rename
    from a folder beside it (a partial copy is never a mark); a failure is said and the step runs on."""
    steps = f"\"$(git rev-parse --path-format=absolute --git-common-dir)\"/{keptlogs.DIR}/{_q(task_id)}/{stepmarks.DIR}"
    return [f"d={steps}",
            "mkdir -p \"$d\" && t=$(mktemp -d \"$d/.in.XXXXXX\") && { tar -xf - -C \"$t\" 2>/dev/null && "
            "for f in \"$t\"/[0-9a-f]*.json; do [ -f \"$f\" ] || continue; mv -f \"$f\" \"$d\"/; done; "
            "r=$?; rm -rf \"$t\"; [ $r = 0 ]; } || "
            "echo 'step marks: could not be placed on the lane; the gate runs on' >&2"]


def _lane_marks(root: Path, settings: dict, lane: str, task_id: str) -> None:
    """Copy the marks the lane's gate wrote back into this task's steps folder, only names not there yet, each
    `where` now `<VAR>:<lane>`. A failure is said and nothing else changes (the gate's exit code is the lane's)."""
    listing = _marks_listing(task_id)
    var, here, wrote = settings["host_var"], keptlogs.folder(_common(root), task_id) / stepmarks.DIR, 0
    try:
        found = _fetch_files(settings, f"{settings['base']}/{lane}", listing, key="marks")
        for name, raw in sorted(found):
            base = PurePosixPath(name).name
            if not stepmarks.NAME.match(base):
                continue
            try:
                mark = json.loads(raw.decode("utf-8"))
            except ValueError:
                continue
            if not stepmarks.valid(mark, base[:-5]):
                continue
            mark["where"] = f"{var}:{lane}"
            if _link_new(here / base, (json.dumps(mark, indent=2, sort_keys=True) + "\n").encode("utf-8")):
                wrote += 1
    except (KitError, tarfile.TarError, OSError, EOFError) as exc:
        _say(f"step marks: none copied back from the lane ({gate._show(_scrub(settings, str(exc)))})")
        return
    if wrote:
        _say(f"step marks copied back: {wrote}")


# --- the steps ----------------------------------------------------------------------------------------------

def _task_checks(root: Path, task_id: str, branch: str, kind: str) -> Path:
    """The local task worktree the step's records come back into; KitError unless it is fit for `kind`: clean for a
    gate; for plants, clean but for plants records and the pointer, with the latest results record committed."""
    wt = root / ".worktrees" / task_id.lower()
    if not wt.is_dir():
        raise KitError(f"pk remote {kind}: no local task worktree {wt} (pk worktree new {task_id}; ad-hoc work takes "
                       "an ID first: pk adhoc add)")
    try:
        git(root, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")
    except KitError:
        raise KitError(f"pk remote {kind}: no local branch {branch}") from None
    dirty = gate._changes(wt)
    if kind == "plants":
        dirty = [path for path in dirty if not (latework.own_path(path, task_id) and (
            path.startswith(f"{store.BASE}/{task_id}/{store.PLANTS}/") or path == store.pointer_path(task_id)))]
    if dirty:
        raise KitError(f"pk remote {kind}: the task worktree {wt} has uncommitted changes ({', '.join(dirty[:5])}); "
                       "the lane runs the committed branch, so commit them first")
    if kind == "plants":
        try:
            text = git(root, "show", f"refs/heads/{branch}:{store.pointer_path(task_id)}")
            committed = store.pointer_from_text(text, task_id, store.pointer_path(task_id)).get("results")
        except KitError:
            committed = None
        here = store.read_pointer(wt, task_id).get("results")
        if committed is None or here is None or committed["digest"] != here["digest"]:
            raise KitError(f"pk remote plants: the latest results record of {task_id} here is not the one committed "
                           f"on {branch}; commit the evidence first (the lane judges the committed record)")
    return wt


def _stack_checks(root: Path, task_ids: list[str]) -> None:
    """KitError when a task carries another's unmerged work (`stack`, 0.15.0), decided here, where every task branch
    is; the lane, which gets only main and the branches it runs, decides again by the same rules."""
    config, before = stack.setting(root), []
    for task_id in task_ids if config else []:
        head = _sha(root, f"refs/heads/task/{task_id}")
        problem = stack.problem(root, task_id, config, head, before)
        if problem:
            raise KitError(f"pk remote gate: refused before any push: {problem}")
        before.append((task_id, head))


def _sha(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")


def _dry(settings: dict, what: str, plan: str, refspecs: list[str], command: list[str], script: str,
         kit_note: str) -> None:
    print(f"remote: {gate._show(what)} on {plan}")
    print(f"remote: {kit_note}")
    print("remote: push (to the lanes' mirror only, never to origin): "
          + shlex.join(_push_argv(settings, refspecs, shown=True)))
    print(f"remote: on the lane, under its pk lock {_lock_name(settings)!r}: {shlex.join(command)}")
    print("remote: ssh: " + shlex.join(_ssh_argv(settings, script, shown=True)))
    print("remote: dry run: nothing pushed, nothing run")


def _target(settings: dict, kind: str, wanted: str, host_var: str | None, size: str | None,
            dry_run: bool) -> tuple[dict, str, str | None]:
    """(settings for the chosen host, lane, the dry run's plan or None): `--lane` and `--size` together are refused."""
    if wanted != "auto" and size is not None:
        raise KitError("pass --lane (one lane, whatever its size) or --size, not both")
    size = _wanted_size(settings, kind, size) if wanted == "auto" else None
    pairs = _candidates(settings, wanted, host_var, size)
    if not pairs:
        raise KitError(f"no lane of size {size} in remote.lanes")
    if dry_run:
        host, lane = pairs[0]
        return _on(settings, host), lane, _plan(settings, pairs, wanted, size)
    host, lane = _pick(settings, pairs, wanted, size)
    return _on(settings, host), lane, None


def _step(root: Path, settings: dict, task_id: str, branch: str, kind: str, pk_args: list[str], wanted: str,
          dry_run: bool, host_var: str | None = None, size: str | None = None, force_main: bool = False,
          preflight: bool | None = None, no_before_push: bool = False) -> int:
    """Push main and the task branch, run one pk step for the task on a lane under its lock, and copy back what the
    step wrote (for plants, then adopt it)."""
    wt = None if dry_run else _task_checks(root, task_id, branch, kind)
    if kind == "gate":
        _stack_checks(root, [task_id])
    problem = _local_paths_problem(pk_args, root)
    if problem:
        raise KitError(f"pk remote {kind}: {problem}")
    refspecs = [_main_spec(force_main), f"+refs/heads/{branch}:refs/heads/{branch}"]
    main_sha, head = _sha(root, "refs/heads/main"), _sha(root, f"refs/heads/{branch}")
    owner = f"remote-{kind}-{task_id}"
    name = task_id.lower()
    kit, kit_note = _lane_kit(root, main_sha, f".worktrees/{name}", _kit_version_at(root, head), f"{kind} {task_id}")
    detached = kind == "gate" and settings.get("detach") is not None  # 0.10.0
    run_id = f"{kind}-{task_id}"
    if detached and not dry_run:
        _refuse_running(root, settings, run_id)
    settings, lane, plan = _target(settings, kind, wanted, host_var, size, dry_run)
    command = [*_prefix(settings, lane), "python3", kit, "gate",
               "handback" if kind == "gate" else "plants", task_id, "--branch", branch, *pk_args]
    stamp = keptlogs.stamp()  # names this run's kept logs on the lane, so its digest is found (0.7.6, KF-77)
    resume = kind == "gate" and _resume_on(root, pk_args)
    collect = [("records", f".worktrees/{name}", _records_listing(task_id, kind), False),
               ("outcome", ".", _outcome_listing(task_id, stamp), False),
               *([("marks", ".", _marks_listing(task_id), False)] if resume else []),
               ("digests", ".", _digests_listing(task_id, stamp), False)]

    def lane_script(marks: bytes | None) -> str:
        body = [*(_marks_lines(task_id) if marks else []), *_clean_lines(settings, name),
                *([] if detached else _mark_lines(settings, name)),
                *_prepare_task(task_id, branch), *_prune_lines(), *_prepare_lines(f".worktrees/{name}", head, kit),
                *_setup_lines(settings, f".worktrees/{name}"), f"export {keptlogs.STAMP_ENV}={_q(stamp)}",
                *([f"export {stepmarks.WHERE_ENV}={_q(settings['host_var'] + ':' + lane)}"] if resume else []),
                *(_ending(command, collect, f".worktrees/{name}") if detached else ["exec " + shlex.join(command)])]
        return _lane_script(settings, lane, owner, main_sha, body, head[:12])

    if dry_run:
        _dry(settings, f"{kind} {task_id}", plan, refspecs, command, lane_script(None), kit_note)
        if detached:
            print(f"remote: detached (remote.detach): the host keeps the run in {settings['base']}/{RUNS}/{run_id} "
                  f"and this command follows it with short ssh polls; pk remote attach {task_id} follows it again")
        if kind == "gate":
            print(f"remote: a failing step keeps its full output on the lane, at {settings['base']}/{lane}/.git/"
                  f"{keptlogs.DIR}/{task_id}/{stamp}-<step>.log (until {task_id} is merged, or "
                  f"{keptlogs.KEEP_DAYS} days); its failure digest comes back here; read the log with "
                  f"pk remote log {task_id}")
        return 0
    if kit != PK_SCRIPT:
        _say(kit_note)
    stopped = _preflight_stop(root, settings, lane, kind, task_id, head, main_sha, preflight)
    if stopped is not None:
        return stopped
    if kind == "gate":
        stopped = _before_push_stop(root, settings, lane, task_id, head, main_sha, wt, no_before_push)
        if stopped is not None:
            return stopped
    if _sha(root, f"refs/heads/{branch}") != head:  # the preflight and the checks sit between the read and the push
        reason, then = f"{branch} moved during the checks", "nothing was pushed: run again"
        if kind == "gate":
            return _infra(root, settings, lane, task_id, head, main_sha, reason + "; run again", then, cls="refused",
                          code=1, where="local")
        _say(f"{reason}; {then}")
        return 1
    marks = _marks_tar(root, task_id) if resume else None  # built after the preflight, before the push
    rec = {"id": run_id, "kind": kind, "task_id": task_id, "branch": branch, "wt": str(wt), "name": name,
           "lane": lane, "host_var": settings["host_var"], "stamp": stamp, "resume": resume, "head": head,
           "main": main_sha}
    script = lane_script(marks)
    _push(root, settings, refspecs)
    _say(f"{task_id} {kind} on {_label(settings)}:{lane} at {head[:12]}: {shlex.join(command)}")
    if detached:
        return _detached(root, settings, rec, script, marks)
    proc = _remote(settings, script, stdin=marks)
    if kind == "gate" and proc.returncode == SSH_FAILED:  # ssh itself failed: the lane never answered (KF-79)
        return _unreachable(root, settings, lane, task_id, head, main_sha)
    return _step_back(root, settings, rec, proc.returncode)


def _step_back(root: Path, settings: dict, rec: dict, code: int) -> int:
    """After a gate or plants step on a lane ended with `code`: copy back what it wrote (for plants, then adopt it)."""
    kind, task_id, lane, name, wt = rec["kind"], rec["task_id"], rec["lane"], rec["name"], Path(rec["wt"])
    lane_dir = f"{settings['base']}/{lane}"
    lane_wt = f"{lane_dir}/.worktrees/{name}"
    listing = _records_listing(task_id, kind)
    if kind == "gate":
        written = _bring_records(wt, task_id, _fetch_files(settings, lane_wt, listing, (lane_dir, name), "records"),
                                 ("results", "plants"), True)
    else:
        written = _bring_records(wt, task_id, _fetch_files(settings, lane_wt, listing, (lane_dir, name), "records"),
                                 (store.PLANTS,), False)
    for path in written:
        _say(f"copied back {path}")
    if kind == "gate":
        _lane_outcome(root, settings, lane, task_id, rec["stamp"])
        if rec["resume"]:
            _lane_marks(root, settings, lane, task_id)
    if kind == "gate" and code != 0:
        _kept_digests(root, settings, lane, task_id, rec["stamp"])
    if kind == "plants" and written:
        with lock.held(f"remote-adopt-{task_id}", name=ADOPT_LOCK, cwd=root):
            plants_module.adopt(root, task_id, rec["branch"])
    _say(f"exit {code}; commit the copied evidence on {rec['branch']} as after a local run")
    return code


# --- detached runs (0.10.0) -----------------------------------------------------------------------------------

_DETACHED: dict | None = None  # {id} while a detached run's files are copied back from its run folder


def _run_dir_lines(settings: dict, run_id: str) -> list[str]:
    """Shell lines that set `d` to the run's folder on the host, `<dir>/runs/<run id>` (dir relative to the home)."""
    return [f"base={_q(settings['base'])}", 'case "$base" in /*) ;; *) base="$(pwd)/$base" ;; esac',
            f"d=\"$base\"/{RUNS}/{_q(run_id)}"]


def _ending(command: list[str], collect: list[tuple[str, str, str, bool]], where: str | None = None) -> list[str]:
    """The end of a detached lane step's body, in place of `exec <command>`: run it, stop what it left running in its
    worktree `where` (from the lane root; 0.11.1), then (still under the lane's lock, before another step may remove
    the worktree) put what the copy-back reads into the run's folder: for each (key, directory from the lane root,
    listing, listing only) the listing as `<key>.list` and, unless listing only, a tar of the files it names as
    `<key>.tar`; then exit with the command's status."""
    lines = [f"{shlex.join(command)} && pk_rc=0 || pk_rc=$?"]
    if where is not None:
        lines.append(f"(cd \"$lane_root\" && python3 -c {_q(_REAP)} {_q(where)}) || "
                     "echo 'remote: the stray-process sweep failed' >&2")
    for key, where, listing, only in collect:
        out = f"\"$PK_RUN_DIR\"/{_q(key)}"
        tar = "" if only else (f" && COPYFILE_DISABLE=1 tar -cf {out}.tar.part --null -T {out}.list && "
                               f"mv -f {out}.tar.part {out}.tar")
        lines.append(f"(cd \"$lane_root\"/{_q(where)} 2>/dev/null && {listing} > {out}.list{tar}) || "
                     f"echo 'remote: the copy-back of {key} could not be collected' >&2")
    lines.append("exit $pk_rc")
    return lines


# The run's own process on the host: it outlives the ssh session that started it (nohup, its own session when setsid
# exists), runs the lane script with its input, keeps the output, then writes the exit status.
_RUNNER = r"""d=$1
echo $$ > "$d/pid"
PK_RUN_DIR=$d
export PK_RUN_DIR
sh "$d/script" < "$d/stdin" > "$d/out" 2>&1
echo $? > "$d/rc.part" && mv -f "$d/rc.part" "$d/rc"
"""


def _launch_script(settings: dict, run_id: str, script: str) -> str:
    """One ssh call: refuse (exit 4) while a run of this id is still going on the host; else lay out its folder, keep
    the input read from standard input, start the runner detached and wait until it wrote its pid."""
    return "\n".join([
        *_run_dir_lines(settings, run_id),
        'if [ -f "$d/pid" ] && kill -0 "$(cat "$d/pid")" 2>/dev/null; then echo "pk-detach: running"; exit 4; fi',
        'rm -rf "$d" && mkdir -p "$d" || exit 1',
        'cat > "$d/stdin"',
        f"printf '%s' {_q(script)} > \"$d/script\"",
        f"printf '%s' {_q(_RUNNER)} > \"$d/runner\"",
        'if command -v setsid >/dev/null 2>&1; then setsid nohup sh "$d/runner" "$d" >/dev/null 2>&1 </dev/null &',
        'else nohup sh "$d/runner" "$d" >/dev/null 2>&1 </dev/null & fi',
        'i=0; while [ ! -f "$d/pid" ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done',
        'echo "pk-detach: started"',
    ])


def _poll_script(settings: dict, run_id: str, offset: int) -> str:
    """One follow poll: the run's output after `offset` bytes, then a `pk-follow <size> <state>` line: running, done
    <exit>, gone (its process ended without an exit status) or missing (no such run on the host)."""
    return "\n".join([
        *_run_dir_lines(settings, run_id),
        "[ -d \"$d\" ] || { printf '\\npk-follow 0 missing\\n'; exit 0; }",
        's=$(wc -c < "$d/out" 2>/dev/null || echo 0); s=$((s+0))',
        f"if [ \"$s\" -gt {int(offset)} ]; then tail -c +{int(offset) + 1} \"$d/out\" | head -c $((s - {int(offset)})); fi",
        'if [ -f "$d/pid" ] && kill -0 "$(cat "$d/pid")" 2>/dev/null; then st=running; '
        'elif [ -f "$d/rc" ]; then st="done $(cat "$d/rc")"; else st=gone; fi',
        "printf '\\npk-follow %s %s\\n' \"$s\" \"$st\"",
    ])


def _poll_once(settings: dict, run_id: str, offset: int) -> tuple[bytes, int, str] | None:
    """(new output, new offset, state) of one poll, or None when the host did not answer in time."""
    try:
        proc = subprocess.run(_ssh_argv(settings, _poll_script(settings, run_id, offset)), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=FOLLOW_CALL_SECONDS)
    except subprocess.TimeoutExpired:
        return None
    at = proc.stdout.rfind(FOLLOW_MARK)
    if proc.returncode != 0 or at < 0:
        return None
    fields = proc.stdout[at + len(FOLLOW_MARK):].decode("utf-8", "replace").split()
    if len(fields) < 2 or not fields[0].isdigit():
        return None
    data = proc.stdout[:at]
    size = int(fields[0])
    return data, offset + len(data) if size >= offset else 0, " ".join(fields[1:])


def _follow_seconds(settings: dict) -> tuple[float, float]:
    """(seconds between polls, seconds a host may stay unreachable) of remote.detach; PK_REMOTE_POLL overrides the
    first."""
    detach = settings["detach"]
    poll = _poll() if os.environ.get(POLL_ENV, "").strip() else float(detach["poll_seconds"])
    return poll, float(detach["unreachable_seconds"])


def _follow(settings: dict, rec: dict, root: Path) -> tuple[str, int | None]:
    """Follow a detached run with short ssh polls, printing its output as it comes: ("done", exit), ("gone", None),
    ("missing", None) or ("unreachable", None) once the host did not answer for remote.detach.unreachable_seconds. A
    poll that fails is tried again, sooner first, then at most once a minute (or each poll interval, if longer)."""
    poll, limit = _follow_seconds(settings)
    offset, down, tries = int(rec.get("offset", 0)), None, 0
    out = sys.stdout.buffer
    while True:
        got = _poll_once(settings, rec["id"], offset)
        now = time.monotonic()
        if got is None:
            if down is None:
                down = now
                _say(f"{_label(settings)}:{rec['lane']} did not answer; trying again (the run goes on there)")
            if now - down >= limit:
                return "unreachable", None
            time.sleep(min(poll * 2 ** tries, max(poll, 60.0), max(0.0, limit - (now - down)) + 0.01))
            tries += 1
            continue
        if down is not None:
            _say(f"{_label(settings)}:{rec['lane']} answers again after {now - down:.0f} s; following on")
            down, tries = None, 0
        data, offset, state = got
        if data:
            out.write(data)
            out.flush()
        if offset != rec.get("offset"):
            rec["offset"] = offset
            _save_follow(root, rec)
        if state.startswith("done "):
            code = state.split()[1]
            return "done", int(code) if code.lstrip("-").isdigit() else 1
        if state in ("gone", "missing"):
            return state, None
        time.sleep(poll)


def _follow_path(root: Path, run_id: str) -> Path:
    return _common(root) / FOLLOW_DIR / f"{run_id}.json"


def _save_follow(root: Path, rec: dict) -> None:
    path = _follow_path(root, rec["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_new(path, (json.dumps(rec, indent=2, sort_keys=True) + "\n").encode("utf-8"), None)


def _load_follow(root: Path, run_id: str) -> dict | None:
    try:
        rec = json.loads(read_text(_follow_path(root, run_id)))
    except (KitError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("id") == run_id else None


def _drop_follow(root: Path, run_id: str) -> None:
    try:
        _follow_path(root, run_id).unlink()
    except FileNotFoundError:
        pass


def _host_of(settings: dict, rec: dict) -> dict:
    """The settings for the host a followed run is on; KitError when its variable is not set here now."""
    for host in settings["hosts"]:
        if host["var"] == rec["host_var"]:
            return _on(settings, host)
    raise KitError(f"{rec['host_var']} is not set: export it with the ssh destination of the host the run of "
                   f"{rec['id']} is on, then run pk remote attach again")


def _refuse_running(root: Path, settings: dict, run_id: str) -> None:
    """Before anything is pushed: refuse while this checkout follows a run of `run_id` that is still going, that ended
    but was never copied back, or whose host does not answer; forget one its host no longer has."""
    rec = _load_follow(root, run_id)
    if rec is None:
        return
    where = f"{rec['host_var']}:{rec['lane']}"
    got = _poll_once(_host_of(settings, rec), run_id, int(rec.get("offset", 0)))
    state = got[2] if got is not None else "unreachable"
    if state in ("gone", "missing"):
        _drop_follow(root, run_id)
        return
    what = {"running": "is still going", "unreachable": "may still be going (its host does not answer)"}.get(
        state, "ended but its results were never copied back")
    raise KitError(f"pk remote: refused: the run {run_id} on {where} {what}; pk remote attach {run_id.split('-', 1)[1]} "
                   f"follows it and copies its results back (pk remote attach {run_id.split('-', 1)[1]} --forget "
                   "stops following it from here). Nothing was pushed and nothing started")


def _launch(settings: dict, rec: dict, script: str, stdin: bytes | None) -> bool:
    """Start the detached run; False when the host did not answer (the follow then says whether it started). A run
    of the same id still going there is refused."""
    proc = subprocess.run(_ssh_argv(settings, _launch_script(settings, rec["id"], script)), input=stdin or b"",
                          capture_output=True)
    if proc.returncode == 4 and b"pk-detach: running" in proc.stdout:
        raise KitError(f"pk remote: refused: a run {rec['id']} is still going on {rec['host_var']} (started from another "
                       "checkout or a lost follow record); nothing new started")
    if proc.returncode != 0 or b"pk-detach: started" not in proc.stdout:
        _say(f"the start of the run on {_label(settings)}:{rec['lane']} did not answer cleanly "
             f"(ssh exit {proc.returncode}); following it to see whether it started")
        return False
    return True


def _detached(root: Path, settings: dict, rec: dict, script: str, stdin: bytes | None) -> int:
    """Start a lane step as a detached run on its host (remote.detach), then follow it and copy back its results."""
    rec = {**rec, "offset": 0, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    _save_follow(root, rec)
    try:
        _launch(settings, rec, script, stdin)
    except KitError:
        _drop_follow(root, rec["id"])
        raise
    _say(f"the run {rec['id']} goes on on {_label(settings)}:{rec['lane']} whatever happens to this session; "
         f"pk remote attach {rec['id'].split('-', 1)[1]} follows it again")
    return _follow_and_finish(root, settings, rec)


def _follow_and_finish(root: Path, settings: dict, rec: dict) -> int:
    global _DETACHED
    state, code = _follow(settings, rec, root)
    ident, where = rec["id"].split("-", 1)[1], f"{rec['host_var']}:{rec['lane']}"
    if state == "unreachable":
        then = (f"the run goes on on {where}; pk remote attach {ident} follows it and copies its results back")
        reason = f"lane unreachable for {_follow_seconds(settings)[1]:.0f} s while following the run (ssh)"
        if rec["kind"] == "gate":
            return _infra(root, settings, rec["lane"], rec["task_id"], rec["head"], rec["main"], reason, then)
        _say(f"{reason}; exit {outcome.EXIT_RETRYABLE}; {then}")
        return outcome.EXIT_RETRYABLE
    if state != "done":
        _drop_follow(root, rec["id"])
        reason = ("the lane run ended without an exit status" if state == "gone"
                  else "the lane has no such run (it never started, or its folder was removed)")
        if rec["kind"] == "gate":
            return _infra(root, settings, rec["lane"], rec["task_id"], rec["head"], rec["main"], reason,
                          "nothing came back: run the gate again")
        _say(f"{reason}; exit {outcome.EXIT_RETRYABLE}; nothing came back: run it again")
        return outcome.EXIT_RETRYABLE
    _DETACHED = {"id": rec["id"]}
    try:
        result = (_step_back(root, settings, rec, code) if rec["kind"] == "gate"
                  else _run_back(settings, rec, code))
    except KitError as exc:
        raise KitError(f"{exc} (the run's results stay on {where}: pk remote attach {ident} copies them back)") \
            from None
    finally:
        _DETACHED = None
    _remote(settings, "\n".join([*_run_dir_lines(settings, rec["id"]), 'rm -rf "$d"']), capture=True)
    _drop_follow(root, rec["id"])
    return result


def cmd_attach(args) -> int:
    """`pk remote attach <ID|owner>` (0.10.0): follow again a detached run this checkout started (a gate by its task
    ID, a run by its owner) and, when it ends, copy back what the command that started it would have."""
    root = find_root()
    settings = _settings(root, quiet=True)
    found = [rec for rec in (_load_follow(root, f"{kind}-{args.name}") for kind in ("gate", "run")) if rec]
    if not found:
        raise KitError(f"no detached run of {args.name} is followed from this checkout (pk remote gate or pk remote "
                       "run with remote.detach writes one)")
    if len(found) > 1:
        raise KitError(f"{args.name} names both a gate and a run; their records are {', '.join(r['id'] for r in found)}")
    rec = found[0]
    if args.forget:
        _drop_follow(root, rec["id"])
        _say(f"no longer following {rec['id']} from here; it is not stopped on {rec['host_var']}:{rec['lane']}")
        return 0
    on = _host_of(settings, rec)
    _say(f"following {rec['id']} on {_label(on)}:{rec['lane']} (started {rec.get('started', '?')})")
    return _follow_and_finish(root, on, rec)


def _age(seconds: int) -> str:
    if seconds < 0:
        return "?"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    if seconds < 86400:
        return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"
    return f"{seconds // 86400}d{seconds % 86400 // 3600:02d}h"


def _started(text: str) -> int | None:
    import calendar
    try:
        return calendar.timegm(time.strptime(text.strip(), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _host_status(settings: dict) -> list[str]:
    """The status lines of one host, from one ssh call: disk use, then each lane's size, checkout, lock and last log
    lines; one `unreachable` line when the host does not answer."""
    name = _lock_name(settings)
    lanes = settings["lanes"]
    script = "\n".join([
        _free_function(settings), f"base={_q(settings['base'])}", "echo \"now $(date -u +%s)\"",
        'echo "disk $(df -P "$base" 2>/dev/null | awk \'NR==2 {print $5}\')"',
        'echo "up $(uptime 2>/dev/null)"',
        "for l in " + " ".join(_q(lane) for lane in lanes) + "; do",
        '  d="$base/$l"; echo "lane $l"; echo "head $(git -C "$d" log --oneline -1 2>/dev/null || echo no checkout)"',
        '  s=$(pk_free "$d"); echo "lock $s"',
        '  if [ "$s" != free ] && [ "$s" != missing ]; then',
        f'    sed "s/^/owner /" "$(git -C "$d" rev-parse --path-format=absolute --git-common-dir)/{name}.lock/owner" '
        "2>/dev/null || true",
        "  fi",
        '  tail -3 "$base/$l.log" 2>/dev/null | cut -c1-160 | sed "s/^/log /"',
        "done", "echo pk-status-end"])
    proc = _remote(settings, script, capture=True)
    raw = proc.stdout.decode("utf-8", "replace").splitlines()
    if proc.returncode != 0 or "pk-status-end" not in raw:
        return [f"host {settings['host_var']}: unreachable"]
    now, disk, up, found = None, "", "", []
    for line in raw:
        word, _, rest = line.partition(" ")
        if word == "now" and rest.strip().isdigit():
            now = int(rest)
        elif word == "disk":
            disk = rest.strip()
        elif word == "up":
            up = rest.strip()
        elif word == "lane" and rest in lanes:
            found.append({"lane": rest, "head": "", "state": "missing", "owner": [], "log": []})
        elif found and word in ("head", "lock"):
            found[-1]["head" if word == "head" else "state"] = rest
        elif found and word in ("owner", "log"):
            found[-1][word].append(rest)
    out = [f"host {settings['host_var']}: disk {disk or '?'} used under {settings['base']}"]
    warn, percent = settings["disk_warn_percent"], disk.rstrip("%")
    if warn is not None and percent.isdigit() and int(percent) >= warn:
        out.append(f"warning: the disk of {settings['host_var']} is {disk} used (remote.disk_warn_percent {warn})")
    if up:
        out.append(up)
    for lane in found:
        fields = dict(item.partition("=")[::2] for item in lane["owner"])
        state = lane["state"]
        if state == "busy" and fields.get("owner"):
            began = _started(fields.get("started", ""))
            state += f" (held by {fields['owner']}" + (f" for {_age(now - began)}" if now and began else "") + ")"
        out += [f"== {lane['lane']}: {lane['head']}", f"size: {settings['lane_sizes'][lane['lane']]}",
                f"lock: {state}", *(f"  {item}" for item in lane["owner"]), *(f"  {item}" for item in lane["log"])]
    return [gate._show(line) for line in out]


def cmd_status(args) -> int:
    root = find_root()
    settings = _settings(root, quiet=True)
    for var in settings["host_vars"]:
        host = next((item for item in settings["hosts"] if item["var"] == var), None)
        for line in [f"host {var}: not set"] if host is None else _host_status(_on(settings, host)):
            print(line, flush=True)
    return 0


# Run with `sh` on each host by `pk remote doctor`, after the exports and `base=`: one `ok <what>` or
# `problem <what>` line per check, then `pk-doctor-end`.
_DOCTOR = r"""
v=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2]); raise SystemExit(sys.version_info[:2] < (3, 11))' \
  2>/dev/null) && echo "ok python3 $v" || echo "problem python3 3.11 or later is not on PATH (found: ${v:-none})"
for t in git tar; do command -v "$t" >/dev/null 2>&1 && echo "ok $t" || echo "problem $t is not on PATH"; done
if [ "$(git --git-dir="$base/repo.git" rev-parse --is-bare-repository 2>/dev/null)" = true ]; then
  echo "ok mirror"
else
  echo "problem no bare mirror at $base/repo.git (git init --bare, then push main once)"
fi
mirror=$(cd "$base/repo.git" 2>/dev/null && pwd -P)
for l in $lanes; do
  if ! o=$(git -C "$base/$l" config remote.origin.url 2>/dev/null); then
    echo "problem lane $l: no checkout at $base/$l (git clone $base/repo.git $base/$l)"; continue
  fi
  case "$o" in /*) ;; *) o="$base/$l/$o" ;; esac
  if [ -n "$mirror" ] && [ "$(cd "$o" 2>/dev/null && pwd -P)" = "$mirror" ]; then echo "ok lane $l"
  else echo "problem lane $l: its origin is not the mirror $base/repo.git"; fi
done
if [ "${minfree:-0}" -gt 0 ]; then
  kb=$(df -Pk "$base" 2>/dev/null | awk 'NR==2 {print $4}')
  case "$kb" in ''|*[!0-9]*) echo "problem free space of $base is unknown (df failed)" ;;
    *) gb=$((kb / 1048576))
       if [ "$gb" -ge "$minfree" ]; then echo "ok free space $gb GiB"
       else echo "problem only $gb GiB free under the base directory (remote.doctor.min_free_gb $minfree) — fix: free space on the host"; fi ;;
  esac
fi
case "${DOCKER_HOST:-}" in
  unix:*) s="${DOCKER_HOST#unix:}"; s="/${s#"${s%%[!/]*}"}"  # the socket path, its leading slashes made one
          if [ -S "$s" ]; then echo "ok DOCKER_HOST"
          else echo "problem DOCKER_HOST names a socket that is not on this host (from another machine?)"; fi ;;
esac
if [ -n "${SSL_CERT_FILE:-}" ]; then
  if [ -f "$SSL_CERT_FILE" ]; then echo "ok SSL_CERT_FILE"
  else echo "problem SSL_CERT_FILE names a file that is not on this host (from another machine?)"; fi
fi
echo pk-doctor-end
"""


# Run before `_DOCTOR` (0.8.0, KF-83): `pk_tool <shown> <argv0> <remedy> <argv...>` runs a project tool in each lane's checkout
# under `timeout` when the host has it (else a background watcher), and says `ok` or `problem` for the lane.
_TOOLS = r"""
command -v timeout >/dev/null 2>&1 && have_timeout=1 || have_timeout=
command -v setsid >/dev/null 2>&1 && have_setsid=1 || have_setsid=
pk_tool() {
  shown=$1; argv0=$2; remedy=$3; shift 3
  for l in $lanes; do
    [ -d "$base/$l" ] || continue
    flag="${TMPDIR:-/tmp}/pk-tool-$$-$l"; rm -f "$flag"
    if [ -n "$have_timeout" ]; then
      (cd "$base/$l" && timeout -k 5 "$secs" "$@") >/dev/null 2>&1 </dev/null; c=$?
    else
      # the tool leads its own process group, so the whole of it can be killed: setsid, else job control
      if [ -n "$have_setsid" ]; then
        (cd "$base/$l" && exec setsid "$@") >/dev/null 2>&1 </dev/null & p=$!
      else
        set -m 2>/dev/null
        (cd "$base/$l" && exec "$@") >/dev/null 2>&1 </dev/null & p=$!
      fi
      (sleep "$secs"; : >"$flag"; kill -s TERM -- "-$p" 2>/dev/null || kill -s TERM "$p"
       sleep 5; kill -s KILL -- "-$p" 2>/dev/null || kill -s KILL "$p") >/dev/null 2>&1 & w=$!
      set +m 2>/dev/null
      wait "$p" 2>/dev/null; c=$?
      kill -s KILL -- "-$w" 2>/dev/null || kill -s KILL "$w" 2>/dev/null; wait "$w" 2>/dev/null
      [ -e "$flag" ] && c=124
    fi
    [ -n "$have_timeout" ] && [ "$c" = 137 ] && c=124
    rm -f "$flag"
    fix=; [ -n "$remedy" ] && fix=" — fix: $remedy"
    if [ "$c" = 0 ]; then printf '%s\n' "ok lane $l tool $argv0"
    elif [ "$c" = 124 ]; then printf '%s\n' "problem lane $l: $shown timed out$fix"
    else printf '%s\n' "problem lane $l: $shown exited $c$fix"; fi
  done
}
"""


def _doctor_raw(settings: dict, lanes: list[str]) -> list[str] | None:
    """The `ok` and `problem` lines of one host's checks for `lanes` from one ssh call, each as `ok <what>` or
    `problem <what>`; None when the host does not answer."""
    doc = settings.get("doctor") or {}
    tools = [f"pk_tool {_q(shlex.join(tool['argv']))} {_q(tool['argv'][0])} {_q(tool.get('remedy') or '')} "
             f"{shlex.join(tool['argv'])}"
             for tool in doc.get("tools") or []]
    script = "\n".join([*_exports(settings), f"base={_q(settings['base'])}",
                        'case "$base" in /*) ;; *) base="$(pwd)/$base" ;; esac',
                        "lanes=" + _q(" ".join(lanes)), f"secs={int(TOOL_SECONDS)}",
                        f"minfree={int(doc.get('min_free_gb') or 0)}", _TOOLS, *tools, _DOCTOR])
    proc = _remote(settings, script, capture=True)
    raw = proc.stdout.decode("utf-8", "replace").splitlines()
    if "pk-doctor-end" not in raw:
        return None
    return [gate._show(_scrub(settings, line)) for line in raw if line.partition(" ")[0] in ("ok", "problem")]


def _host_doctor(settings: dict) -> list[str]:
    """The doctor lines of one host, from one ssh call; one problem line when the host does not answer."""
    raw = _doctor_raw(settings, settings["lanes"])
    if raw is None:
        return [f"host {settings['host_var']}: problem: unreachable"]
    return [f"host {settings['host_var']}: " + ("ok " if line.startswith("ok ") else "problem: ") + line.partition(" ")[2]
            for line in raw]


def preflight(settings: dict, lane: str) -> list[str]:
    """The problems of one host for one lane (python3, git, tar, the mirror, the lane's checkout, free space and the
    project's tools); an empty list means ready (KF-83)."""
    raw = _doctor_raw(settings, [lane])
    if raw is None:
        return ["host unreachable"]
    return [line.partition(" ")[2] for line in raw if line.startswith("problem ")]


def _preflight_stop(root: Path, settings: dict, lane: str, kind: str, ident: str, head: str, main: str,
                    flag: bool | None) -> int | None:
    """Exit 75 when the preflight (on with `remote.doctor.before_steps`, or `--preflight`; off with `--no-preflight`)
    finds a problem, before anything is pushed: a gate writes an `infra` outcome; None when ready or not asked."""
    if not (flag if flag is not None else bool((settings.get("doctor") or {}).get("before_steps"))):
        return None
    problems = preflight(settings, lane)
    if not problems:
        return None
    for problem in problems:
        _say(f"preflight {_label(settings)}:{lane}: {problem}")
    reason = f"preflight: {problems[0]}"
    then = "the lane is not ready, so nothing was pushed: fix it (pk remote doctor), then run the step again"
    if kind == "gate":
        return _infra(root, settings, lane, ident, head, main, reason, then)
    _say(f"exit {outcome.EXIT_RETRYABLE}; {then}")
    return outcome.EXIT_RETRYABLE


def _check_run(argv: list[str], wt: Path, env: dict) -> tuple[int | None, str]:
    """(exit code, output) of one check run without a shell, in `wt`, its own process group killed on a timeout
    (None, whatever it printed)."""
    try:
        proc = subprocess.Popen(argv, cwd=str(wt), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:  # not found, not executable: a failed check, not a traceback
        return 127, f"cannot run {argv[0]}: {exc}"
    try:
        out, _ = proc.communicate(timeout=BEFORE_PUSH_SECONDS)
        return proc.returncode, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        return None, out.decode("utf-8", "replace")
    except BaseException:
        proc.kill()
        proc.wait()
        raise


def _before_push_stop(root: Path, settings: dict, lane: str, task_id: str, head: str, main: str, wt: Path,
                      skip: bool) -> int | None:
    """Run `remote.before_push` (KF-86), each argv in the task worktree with PK_BASE (main's sha) and PK_HEAD (the
    branch tip being gated). None when all pass or none is set; a failure is a `test` outcome, exit 1, a timeout an
    `infra` outcome, exit 75, both before anything is pushed."""
    checks = settings.get("before_push") or []
    if not checks:
        return None
    if skip:
        _say("before push: skipped (--no-before-push)")
        return None
    env = {**os.environ, "PK_BASE": main, "PK_HEAD": head}
    for argv in checks:
        shown = _scrub(settings, gate._show(shlex.join(argv)))
        code, text = _check_run(argv, wt, env)
        if code == 0:
            continue
        if code is None:
            return _infra(root, settings, lane, task_id, head, main, f"before push: {argv[0]} timed out",
                          "a check timed out, so nothing was pushed: run the gate again", step="before_push",
                          where="local", demote=True)
        _say(f"before push: {shown} exited {code}")
        for line in text.splitlines()[-SHOWN_LINES:]:
            _say(_scrub(settings, gate._show(line[:SHOWN_WIDTH])))
        return _infra(root, settings, lane, task_id, head, main, f"{argv[0]} exited {code}",
                      "a check failed, so nothing was pushed: fix it, then run the gate again", cls="test",
                      step="before_push", code=1, where="local")
    _say(f"before push: ok ({len(checks)} check(s))")
    return None


def _flag(on: bool, off: bool) -> bool | None:
    if on and off:
        raise KitError("pass --preflight or --no-preflight, not both")
    return True if on else False if off else None


def cmd_doctor(args) -> int:
    root = find_root()
    settings = _settings(root, quiet=True)
    if args.host is not None and args.host not in settings["host_vars"]:
        raise KitError(f"no host variable {gate._show(args.host)} in remote."
                       + ("host_env" if settings["hosts_env"] is None else "hosts_env")
                       + f" ({', '.join(settings['host_vars'])})")
    bad = False
    for var in settings["host_vars"]:
        if args.host is not None and var != args.host:
            continue
        host = next((item for item in settings["hosts"] if item["var"] == var), None)
        lines = [f"host {var}: not set (skipped)"] if host is None else _host_doctor(_on(settings, host))
        for line in lines:
            bad = bad or ": problem:" in line
            print(line, flush=True)
    print("remote doctor: " + ("problems found" if bad else "ok"), flush=True)
    return 1 if bad else 0


TRAIN_MODULE = "kit/scripts/trains.py"  # main's kit runs `pk gate train` when it has this (0.9.0)


def _train_ids(first: str, extra: list[str]) -> tuple[list[str], list[str]]:
    """(the train's task IDs, the rest): the IDs after the first run up to `--` or the first option."""
    ids = [first]
    while extra and extra[0] != "--" and not extra[0].startswith("-"):
        ids.append(extra.pop(0))
    return ids, extra


def _train(root: Path, settings: dict, task_ids: list[str], pk_args: list[str], wanted: str, dry_run: bool,
           host_var: str | None = None, size: str | None = None, force_main: bool = False,
           preflight: bool | None = None, no_before_push: bool = False) -> int:
    """`pk remote gate --train ID1 ID2 ...` (0.9.0): one `pk gate train` on one lane for every member.

    Refused before anything is pushed: a member whose local worktree is not clean, a member that does not pass
    `pk merge check` alone, members that do not merge in order (the train's tree is built here, then removed), main's
    kit without `pk gate train`, and a failing `remote.before_push` check of any member. Then main and every member's
    branch go to the chosen lane's mirror in one push; on the lane every member's worktree is prepared (and its
    `setup` run) and `pk gate train` runs with main's kit. Each member's records and outcome come back into its own
    worktree. A train that fails names each member's single-task `pk remote gate` re-gate."""
    if len(task_ids) < 2 or len(set(task_ids)) != len(task_ids):
        raise KitError("pk remote gate --train takes two or more distinct task IDs, in the order they will merge")
    branches = [f"task/{task_id}" for task_id in task_ids]
    for task_id, branch in zip(task_ids, branches):
        gate._task_branch(task_id, branch)
    wts = {task_id: None if dry_run else _task_checks(root, task_id, branch, "gate")
           for task_id, branch in zip(task_ids, branches)}
    _stack_checks(root, task_ids)
    problem = _local_paths_problem(pk_args, root)
    if problem:
        raise KitError(f"pk remote gate: {problem}")
    main_sha = _sha(root, "refs/heads/main")
    heads = {task_id: _sha(root, f"refs/heads/{branch}") for task_id, branch in zip(task_ids, branches)}
    try:
        git(root, "cat-file", "-e", f"{main_sha}:{TRAIN_MODULE}")
    except KitError:
        raise KitError("pk remote gate --train: refused before any push: main's kit has no gate trains (0.9.0 or "
                       "later); merge the kit upgrade first, or gate each task alone") from None
    for task_id, branch in zip(task_ids, branches):
        _, _, remaining = conflicts.check(root, branch)
        if remaining:
            raise KitError(f"pk remote gate --train: refused before any push: {branch} does not pass pk merge check "
                           f"alone: it conflicts with main in {', '.join(remaining)}")
    try:
        trial = gate.train_merge(root, branches, main_sha)
    except KitError as exc:
        raise KitError(f"pk remote gate --train: refused before any push: the members do not merge in order: "
                       f"{exc}") from None
    problem = gate._remove_trial(root, trial)
    if problem:
        raise KitError(problem)
    refspecs = [_main_spec(force_main), *(f"+refs/heads/{branch}:refs/heads/{branch}" for branch in branches)]
    names = [task_id.lower() for task_id in task_ids]
    owner = f"remote-train-{task_ids[0]}"
    settings, lane, plan = _target(settings, "gate", wanted, host_var, size, dry_run)
    command = [*_prefix(settings, lane), "python3", PK_SCRIPT, "gate", "train", *task_ids, *pk_args]
    stamp = keptlogs.stamp()
    body = [*_clean_lines(settings, ",".join(names))]
    for name in names:
        body += _mark_lines(settings, name)
    body += [*_reset_main_lines()]
    for task_id, branch in zip(task_ids, branches):
        body += _worktree_lines(task_id, branch)
    body += _prune_lines()
    for task_id, name in zip(task_ids, names):
        body += [*_prepare_lines(f".worktrees/{name}", heads[task_id], PK_SCRIPT),
                 *_setup_lines(settings, f".worktrees/{name}")]
    body += [f"export {keptlogs.STAMP_ENV}={_q(stamp)}", "exec " + shlex.join(command)]
    script = _lane_script(settings, lane, owner, main_sha, body, heads[task_ids[0]][:12])
    kit_note = "kit on the lane: main's (a train runs with main's kit)"
    if dry_run:
        _dry(settings, f"train {' '.join(task_ids)}", plan, refspecs, command, script, kit_note)
        return 0
    first = task_ids[0]
    stopped = _preflight_stop(root, settings, lane, "gate", first, heads[first], main_sha, preflight)
    if stopped is not None:
        return stopped
    for task_id in task_ids:
        stopped = _before_push_stop(root, settings, lane, task_id, heads[task_id], main_sha, wts[task_id],
                                    no_before_push)
        if stopped is not None:
            _train_regates(task_ids)
            return stopped
    moved = [branch for task_id, branch in zip(task_ids, branches) if _sha(root, f"refs/heads/{branch}") != heads[task_id]]
    if moved:
        _say(f"{', '.join(moved)} moved during the checks; nothing was pushed: run again")
        return 1
    _push(root, settings, refspecs)
    _say(f"train {' then '.join(task_ids)} on {_label(settings)}:{lane}: {shlex.join(command)}")
    proc = _remote(settings, script)
    if proc.returncode == SSH_FAILED:
        for task_id in task_ids:
            _unreachable(root, settings, lane, task_id, heads[task_id], main_sha)
        return outcome.EXIT_RETRYABLE
    lane_dir = f"{settings['base']}/{lane}"
    back = set()
    for task_id, name in zip(task_ids, names):
        folder = f"{store.BASE}/{task_id}"
        listing = (f"git ls-files -z -m -o --exclude-standard -- {_q(folder + '/results')} {_q(folder + '/plants')} "
                   f"{_q(store.pointer_path(task_id))}")
        written = _bring_records(wts[task_id], task_id,
                                 _fetch_files(settings, f"{lane_dir}/.worktrees/{name}", listing, (lane_dir, name)),
                                 ("results", "plants"), True)
        for path in written:
            _say(f"copied back {path}")
        if any(path != store.pointer_path(task_id) for path in written):
            back.add(task_id)
        _lane_outcome(root, settings, lane, task_id, stamp)
        if proc.returncode != 0:
            _kept_digests(root, settings, lane, task_id, stamp)
    if proc.returncode != 0:
        _train_regates([task_id for task_id in task_ids if task_id not in back])
    _say(f"exit {proc.returncode}; commit each member's copied evidence on its branch as after a local run")
    return proc.returncode


def _train_regates(task_ids: list[str]) -> None:
    for task_id in task_ids:
        _say(f"re-gate {task_id} alone: pk remote gate {task_id}")


def cmd_gate(args) -> int:
    root = find_root()
    settings = _settings(root)
    found, extra = _take(list(args.rest), {"--lane": True, "--host": True, "--size": True, "--dry-run": False,
                                           "--force-main": False, "--preflight": False, "--no-preflight": False,
                                           "--no-before-push": False, "--train": False})
    task_id = args.task_id
    if args.train or found.get("--train"):
        ids, extra = _train_ids(task_id, extra)
        more, extra = _take(extra, {"--lane": True, "--host": True, "--size": True, "--dry-run": False,
                                    "--force-main": False, "--preflight": False, "--no-preflight": False,
                                    "--no-before-push": False})
        found.update(more)
        return _train(root, settings, ids, extra, found.get("--lane", args.lane),
                      bool(found.get("--dry-run") or args.dry_run), found.get("--host", args.host),
                      found.get("--size", args.size), bool(found.get("--force-main") or args.force_main),
                      _flag(bool(found.get("--preflight") or args.preflight),
                            bool(found.get("--no-preflight") or args.no_preflight)),
                      bool(found.get("--no-before-push") or args.no_before_push))
    gate._task_branch(task_id, f"task/{task_id}")
    return _step(root, settings, task_id, f"task/{task_id}", "gate", extra, found.get("--lane", args.lane),
                 bool(found.get("--dry-run") or args.dry_run), found.get("--host", args.host),
                 found.get("--size", args.size), bool(found.get("--force-main") or args.force_main),
                 _flag(bool(found.get("--preflight") or args.preflight),
                       bool(found.get("--no-preflight") or args.no_preflight)),
                 bool(found.get("--no-before-push") or args.no_before_push))


def cmd_plants(args) -> int:
    root = find_root()
    settings = _settings(root)
    task_id, branch = args.task_id, f"task/{args.task_id}"
    gate._task_branch(task_id, branch)
    names = [name.strip() for part in args.rows or [] for name in part.split(",") if name.strip()]
    if bool(names) == bool(args.all_pending):
        raise KitError("pass --rows ID[,ID...] or --all-pending")
    plants_module._check_options(names, args.all_pending, args.chunk_seconds, args.per_row_seconds, args.plan,
                                 args.chunk)
    pk_args = ["--rows", ",".join(names)] if names else ["--all-pending"]
    if args.chunk_seconds is not None:  # the plan is cut here and pinned, so every lane cuts the same one
        planned = plants_module.chunk_plan(root, task_id, branch, args.chunk_seconds, args.per_row_seconds,
                                           settings["workers"])
        seconds, count, chunks = plants_module._seconds(planned["per_row"]), planned["workers"], planned["chunks"]
        pk_args += ["--chunk-seconds", str(args.chunk_seconds), "--per-row-seconds", seconds, "--workers", str(count)]
        if args.plan:
            print(f"remote: plan over all {sum(len(c) for c in chunks)} deferred row(s), {seconds} s per row slot "
                  f"({planned['source']}), at most {args.chunk_seconds} s a chunk with {count} worker(s): "
                  f"{len(chunks)} chunk(s); start them at once, each takes a free lane")
            for number, rows in enumerate(chunks, 1):
                left = sum(1 for row in rows if row["id"] not in planned["killed"])
                print(f"remote: chunk {number}/{len(chunks)}: {len(rows)} row(s), about "
                      f"{plants_module.estimate(rows, count, planned['per_row']):.0f} s, {left} not killed yet: "
                      + ", ".join(gate._show(row["id"]) for row in rows))
                print(f"  pk remote plants {task_id} --all-pending --chunk-seconds {args.chunk_seconds} "
                      f"--per-row-seconds {seconds} --chunk {number}/{len(chunks)}")
            return 0
        if args.chunk is not None:
            pk_args += ["--chunk", args.chunk]
    if args.rejudge:
        pk_args.append("--rejudge")
    return _step(root, settings, task_id, branch, "plants", pk_args, args.lane, args.dry_run, args.host, args.size,
                 args.force_main, _flag(args.preflight, args.no_preflight))


def _run_name(wt: Path) -> str:
    return "run-" + (re.sub(r"[^A-Za-z0-9._-]", "-", wt.name) or "worktree")


def _changed_files(wt: Path) -> tuple[list[str], list[str]]:
    """(changed and untracked files to ship, deleted files) of the worktree against its HEAD, staged or not."""
    def listed(*argv):
        return [item for item in gate._git_fields(wt, *argv) if item]

    changed = listed("diff", "-z", "--name-only", "--no-renames", "--diff-filter=d", "HEAD")
    untracked = listed("ls-files", "-z", "-o", "--exclude-standard")
    deleted = listed("diff", "-z", "--name-only", "--no-renames", "--diff-filter=D", "HEAD")
    shipped = sorted(path for path in set(changed) | set(untracked) if os.path.lexists(wt / path))
    return shipped, sorted(deleted)


def _tar(wt: Path, paths: list[str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for path in paths:
            archive.add(str(wt / path), arcname=path, recursive=False)
    return buffer.getvalue()


def _gets(values: list[str]) -> list[str]:
    out = []
    for value in values:
        pure = PurePosixPath(value)
        if not value or value.startswith("/") or ".." in pure.parts or "\\" in value:
            raise KitError(f"--get {value!r} must be a path relative to the worktree, without ..")
        out.append(pure.as_posix())
    return out


def _under(rel: str, gets: list[str]) -> bool:
    return ".." not in rel.split("/") and any(rel == g or rel.startswith(g.rstrip("/") + "/") for g in gets)


def _left_evidence(settings: dict, where: str, shipped: list[str], gets: list[str]) -> list[str]:
    """The new untracked files under `program/evidence/` in a run's worktree on the lane that no `--get` path covers
    (0.9.1, R1558: a run's results record stayed on the lane unseen). One ssh call; [] when the listing fails."""
    if _DETACHED is not None:  # 0.10.0: the listing the detached run kept
        script = "\n".join([*_run_dir_lines(settings, _DETACHED["id"]), 'cat "$d/left.list" 2>/dev/null || exit 3'])
    else:
        script = f"cd {_q(where)} || exit 3\ngit ls-files -z -o --exclude-standard -- program/evidence"
    proc = _remote(settings, script, capture=True)
    if proc.returncode != 0:
        return []
    found = [item for item in proc.stdout.decode("utf-8", "replace").split("\0") if item]
    return sorted(rel for rel in found if rel not in shipped and not _under(rel, gets))


def _worktree_kit_version(wt: Path, shipped: list[str], deleted: list[str], head: str) -> str | None:
    """The kit/VERSION of the run tree `pk remote run` makes: HEAD's, unless the shipped changes change or delete it."""
    if KIT_VERSION in deleted:
        return None
    if KIT_VERSION in shipped:
        try:
            return (wt / KIT_VERSION).read_text(encoding="utf-8").strip() or None
        except (OSError, UnicodeDecodeError):
            return None
    return _kit_version_at(wt, head)


def cmd_run(args) -> int:
    root = find_root()
    settings = _settings(root)
    owner = args.owner
    if not _OWNER.match(owner or ""):
        raise KitError(f"owner {owner!r}: letters, digits, '.', '_' and '-' only")
    _, command = _take(list(args.rest), {})
    if not command:
        raise KitError("pk remote run: no command given (pk remote run <owner> -- <command> [args...])")
    here = Path.cwd()
    wt = Path(git(here, "rev-parse", "--show-toplevel")).resolve()
    sub = git(here, "rev-parse", "--show-prefix").strip().rstrip("/")
    args.preflight = _flag(args.preflight, args.no_preflight)
    gets = _gets(args.get or [])
    problem = _local_paths_problem([*command, *gets], wt)
    if problem:
        raise KitError(f"pk remote run: {problem}")
    name = _run_name(wt)
    head, main_sha = _sha(wt, "HEAD"), _sha(wt, "refs/heads/main")
    refspecs = [f"+{head}:refs/runs/{name}", _main_spec(args.force_main)]
    shipped, deleted = _changed_files(wt)
    kit, kit_note = _lane_kit(wt, main_sha, f".worktrees/{name}", _worktree_kit_version(wt, shipped, deleted, head),
                              f"run {owner}")
    detached = settings.get("detach") is not None  # 0.10.0
    run_id = f"run-{owner}"
    if detached and not args.dry_run:
        _refuse_running(wt, settings, run_id)
    settings, lane, plan = _target(settings, "run", args.lane, args.host, args.size, args.dry_run)
    full = [*_prefix(settings, lane), *command]
    r = _q(f".worktrees/{name}")
    gets_listing = ("for p in " + " ".join(_q(g) for g in gets)
                    + "; do if [ -e \"$p\" ]; then find \"$p\" -type f -print0; fi; done")
    left_listing = "git ls-files -z -o --exclude-standard -- program/evidence"
    collect = [*([("gets", f".worktrees/{name}", gets_listing, False)] if gets else []),
               ("left", f".worktrees/{name}", left_listing, True)]
    body = [
        *_clean_lines(settings, name),
        *(_mark_lines(settings, name) if gets and not detached else []),
        f"git fetch -q origin +refs/heads/main:refs/remotes/origin/main {_q(f'+refs/runs/{name}:refs/runs/{name}')}",
        "git checkout -q -f -B main origin/main",
        *_prune_lines(),
        f"if [ -e {r}/.git ]; then",
        f"  git -C {r} reset -q --hard && git -C {r} clean -fdq",
        f"  git -C {r} checkout -q -f --detach {head} && git -C {r} reset -q --hard {head} && git -C {r} clean -fdq",
        "else",
        f"  rm -rf {r}; git worktree prune; git worktree add -q -f --detach {r} {head}",
        "fi",
        f"cd {r}",
        "tar -xf -",
        *([f"rm -f -- {' '.join(_q(path) for path in deleted)}"] if deleted else []),
        *_prepare_lines(f".worktrees/{name}", head, kit),
        *_setup_lines(settings, "."),
        f"cd ./{_q(sub)}" if sub else ":",
        *(_ending(full, collect, f".worktrees/{name}") if detached else ["exec " + shlex.join(full)]),
    ]
    script = _lane_script(settings, lane, f"run-{owner}", main_sha, body, head[:12])
    if args.dry_run:
        _dry(settings, f"run {owner}", plan, refspecs, full, script, kit_note)
        print(f"remote: ships {len(shipped)} changed or untracked file(s)"
              + (": " + ", ".join(shipped[:20]) if shipped else "")
              + (f"; deletes {len(deleted)}: " + ", ".join(deleted[:20]) if deleted else ""))
        return 0
    data = _tar(wt, shipped)
    if kit != PK_SCRIPT:
        _say(kit_note)
    stopped = _preflight_stop(wt, settings, lane, "run", owner, head, main_sha, args.preflight)
    if stopped is not None:
        return stopped
    _push(wt, settings, refspecs)
    _say(f"{owner} on {_label(settings)}:{lane} at {head[:12]}: {shlex.join(command)}")
    rec = {"id": run_id, "kind": "run", "owner": owner, "wt": str(wt), "name": name, "lane": lane,
           "host_var": settings["host_var"], "shipped": shipped, "gets": gets, "head": head, "main": main_sha}
    if detached:
        return _detached(wt, settings, rec, script, data)
    proc = _remote(settings, script, stdin=data)
    return _run_back(settings, rec, proc.returncode)


def _run_back(settings: dict, rec: dict, code: int) -> int:
    """After `pk remote run` ended with `code`: say the evidence left on the lane and copy back the --get paths."""
    wt, name, lane, shipped, gets = Path(rec["wt"]), rec["name"], rec["lane"], rec["shipped"], rec["gets"]
    where = f"{settings['base']}/{lane}/.worktrees/{name}"
    for rel in _left_evidence(settings, where, shipped, gets):  # 0.9.1 (R1558): said, never copied unasked
        _say(f"not copied back: {gate._show(rel)} (pk remote run --get {shlex.quote(rel)} brings it back)")
    if gets:
        listing = ("for p in " + " ".join(_q(g) for g in gets)
                   + "; do if [ -e \"$p\" ]; then find \"$p\" -type f -print0; fi; done")
        found = _fetch_files(settings, where, listing, (f"{settings['base']}/{lane}", name), "gets")
        strays = [rel for rel, _ in found if not _under(rel, gets)]
        if strays:
            raise KitError(f"pk remote run: {gate._show(strays[0])} came back outside the --get paths; nothing copied")
        for rel, raw in found:
            _write_new(wt / rel, raw, None)
            _say(f"copied back {rel}")
        missing = [g for g in gets if not any(_under(rel, [g]) for rel, _ in found)]
        if missing:
            _say("not there on the lane: " + ", ".join(missing))
    _say(f"exit {code}")
    return code


# --- kept logs (0.7.6, KF-77) ---------------------------------------------------------------------------------

def _kept_logs(settings: dict, task_id: str, lanes: list[str]) -> list[dict] | None:
    """{lane, size, path} of each kept log of the task on one host's `lanes`, newest name last, `path` relative to the
    base directory; None when the host does not answer. One ssh call."""
    script = "\n".join([
        f"base={_q(settings['base'])}", 'case "$base" in /*) ;; *) base="$(pwd)/$base" ;; esac',
        "for l in " + " ".join(_q(lane) for lane in lanes) + "; do",
        '  c=$(git -C "$base/$l" rev-parse --git-common-dir 2>/dev/null) || continue',
        '  case "$c" in /*) ;; *) c="$base/$l/$c" ;; esac',  # relative to the lane: no symbolic link resolved away
        f'  for f in "$c"/{keptlogs.DIR}/{_q(task_id)}/*.log; do',
        '    if [ -f "$f" ] && [ ! -L "$f" ]; then echo "log $l $(wc -c < "$f" | tr -d \' \') ${f#"$base"/}"; fi',
        "  done", "done", "echo pk-log-end"])
    proc = _remote(settings, script, capture=True)
    raw = proc.stdout.decode("utf-8", "replace").splitlines()
    if proc.returncode != 0 or "pk-log-end" not in raw:
        return None
    found = []
    for line in raw:
        parts = line.split(" ", 3)
        if len(parts) == 4 and parts[0] == "log" and parts[1] in lanes and parts[2].isdigit() \
                and parts[3].startswith(parts[1] + "/") and ".." not in PurePosixPath(parts[3]).parts:
            found.append({"lane": parts[1], "size": int(parts[2]), "path": parts[3]})
    return sorted(found, key=lambda item: PurePosixPath(item["path"]).name)


def _shown(text: str) -> list[str]:
    """Lines of a kept log as printed here: colour sequences dropped, control characters escaped, and a line that
    would read as an `OK:` line prefixed with `| `."""
    out = []
    for line in keptlogs.plain(text).splitlines():
        line = gate._show(line)
        out.append("| " + line if line.startswith("OK: ") else line)
    return out


def cmd_log(args) -> int:
    root = find_root()
    settings = _settings(root, quiet=True)
    task_id = args.task_id
    gate._task_branch(task_id, f"task/{task_id}")
    if args.tail is not None and args.tail < 1:
        raise KitError("--tail takes a number of lines above 0")
    if args.file is not None and (not re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*\.log\Z", args.file)):
        raise KitError(f"--file {gate._show(args.file)}: a kept log's file name, as the listing shows it")
    pairs = _candidates(settings, args.lane or "auto", args.host, None)
    order: dict[str, tuple[dict, list[str]]] = {}
    for host, lane in pairs:
        order.setdefault(host["var"], (host, []))[1].append(lane)
    found = []
    for var, (host, lanes) in order.items():
        listed = _kept_logs(_on(settings, host), task_id, lanes)
        if listed is None:
            _say(f"{var} does not answer; its kept logs are not listed")
            continue
        found += [{**item, "var": var, "host": host} for item in listed
                  if args.file is None or PurePosixPath(item["path"]).name == args.file]
    action = args.grep is not None or args.tail is not None or args.copy is not None
    if not action:
        if not found:
            print(f"remote: no kept log of {task_id} on the lanes (a failing gate step keeps one; a done task's go)")
        for item in found:
            print(gate._show(f"{item['var']}:{item['lane']} {PurePosixPath(item['path']).name} {item['size']} bytes "
                             f"{settings['base']}/{item['path']}"))
        return 0
    if not found:
        raise KitError(f"no kept log of {task_id}" + (f" named {args.file}" if args.file else "") + " on the lanes")
    item = max(found, key=lambda entry: PurePosixPath(entry["path"]).name)
    on, path = _on(settings, item["host"]), item["path"]
    _say(f"{item['var']}:{item['lane']} {settings['base']}/{path}")
    where = f"base={_q(settings['base'])}; case \"$base\" in /*) ;; *) base=\"$(pwd)/$base\" ;; esac; f=\"$base\"/{_q(path)}"
    if args.copy is not None:
        proc = _remote(on, f"{where}; cat -- \"$f\"", capture=True)
        if proc.returncode != 0:
            raise KitError(f"pk remote log: cannot read {path}")
        target = Path(args.copy)
        if target.is_dir():
            target = target / PurePosixPath(path).name
        _write_new(target, proc.stdout, None)
        _say(f"copied {len(proc.stdout)} bytes to {target}")
        return 0
    if args.tail is not None:
        script = f"{where}; tail -n {int(args.tail)} -- \"$f\""
    else:
        script = f"{where}; grep -n -E -e {_q(args.grep)} -- \"$f\"; rc=$?; [ $rc -le 1 ] && exit 0; exit $rc"
    proc = _remote(on, script, capture=True)
    if proc.returncode != 0:
        raise KitError(f"pk remote log: cannot read {path}: "
                       + _scrub(on, " ".join(proc.stderr.decode("utf-8", "replace").split()))[:300])
    lines = _shown(proc.stdout.decode("utf-8", "replace"))
    for line in lines:
        print(line)
    if args.grep is not None and not lines:
        _say(f"no line matches {args.grep}")
    return 0


def configure(parser) -> None:
    actions = parser.add_subparsers(dest="action", metavar="action", required=True, parser_class=type(parser))
    actions.add_parser("status", help="each host's disk use and each lane's size, checkout, lock and last log lines")
    doctor = actions.add_parser("doctor", help="check each host's lane set-up: python3, git, tar, the mirror, each "
                                               "lane's origin, remote.doctor's tools and free space, and the "
                                               "DOCKER_HOST and SSL_CERT_FILE its environment names")
    doctor.add_argument("--host", metavar="VAR", help="only the host whose ssh destination this variable holds")
    lane_help = ("a lane of remote.lanes (on any host, unless --host), or auto (default): the first free one of the "
                 "wanted size, in host order then lane order, waiting while all are busy")
    host_help = "only the host whose ssh destination this variable of remote.hosts_env (or host_env) holds"
    size_help = "the lane size for auto (default: remote.sizes for this kind of step, else any), or any"
    dry_help = "print the push, the lane plan and the ssh command; run nothing"
    force_help = ("replace the mirror's main even when it is not an ancestor of this main (by default such a push is "
                  "refused: it would rewind the mirror)")

    pre_help = ("check the lane (as pk remote doctor does) before pushing anything, and exit 75 on a problem; on by "
                "default with remote.doctor.before_steps")

    def where(parser) -> None:
        parser.add_argument("--lane", default="auto", help=lane_help)
        parser.add_argument("--host", metavar="VAR", help=host_help)
        parser.add_argument("--size", metavar="SIZE", help=size_help)
        parser.add_argument("--force-main", action="store_true", help=force_help)
        parser.add_argument("--preflight", action="store_true", help=pre_help)
        parser.add_argument("--no-preflight", action="store_true", help="skip the preflight, whatever remote.doctor says")

    step = actions.add_parser("gate", help="pk gate handback for the task on a lane; copies its evidence back")
    where(step)
    step.add_argument("--dry-run", action="store_true", help=dry_help)
    step.add_argument("--no-before-push", action="store_true",
                      help="skip the checks of remote.before_push (they run locally before the push)")
    step.add_argument("--train", action="store_true",
                      help="a gate train (0.9.0): ID and the IDs after it, in merge order, in one pk gate train on "
                           "one lane; refused before any push unless each passes pk merge check alone and all merge "
                           "in order")
    step.add_argument("task_id", metavar="ID", help="a register task or an ad-hoc AH-<nnnn>, with its worktree")
    step.add_argument("rest", nargs=argparse.REMAINDER, metavar="-- args", help="passed to pk gate handback")
    chunk = actions.add_parser("plants", help="pk gate plants for the task on a lane; copies the new plants records "
                                              "back and adopts them")
    chunk.add_argument("task_id", metavar="ID")
    chunk.add_argument("--rows", action="append", metavar="ID[,ID...]")
    chunk.add_argument("--all-pending", action="store_true")
    chunk.add_argument("--chunk-seconds", type=int, metavar="N")
    chunk.add_argument("--per-row-seconds", type=float, metavar="S",
                       help="default: measured here, as pk gate plants does, and passed to the lane")
    chunk.add_argument("--chunk", metavar="K/M")
    chunk.add_argument("--plan", action="store_true", help="print the chunks and their pk remote commands; run nothing")
    chunk.add_argument("--rejudge", action="store_true")
    where(chunk)
    chunk.add_argument("--dry-run", action="store_true", help=dry_help)
    run = actions.add_parser("run", help="one heavy command for the current worktree (its HEAD and uncommitted "
                                         "changes) on a lane, under the lane's lock")
    where(run)
    run.add_argument("--get", action="append", metavar="PATH",
                     help="a path relative to the worktree to copy back after the run, whatever its exit (repeat)")
    run.add_argument("--dry-run", action="store_true", help=dry_help)
    run.add_argument("owner", help="who runs it (letters, digits, . _ -)")
    run.add_argument("rest", nargs=argparse.REMAINDER, metavar="-- command ...")
    attach = actions.add_parser("attach", help="follow again a detached gate or run (remote.detach) this checkout "
                                               "started, and copy back its results when it ends")
    attach.add_argument("name", metavar="ID|owner", help="the task ID of a gate, or the owner of a run")
    attach.add_argument("--forget", action="store_true",
                        help="stop following it from here (the run itself goes on; nothing is copied back)")
    log = actions.add_parser("log", help="the kept logs of a task's failed gate steps on the lanes: list them, or grep, "
                                         "tail or copy back the newest (or --file)")
    log.add_argument("task_id", metavar="ID")
    log.add_argument("--host", metavar="VAR", help=host_help)
    log.add_argument("--lane", help="only this lane of remote.lanes")
    log.add_argument("--file", metavar="NAME", help="the kept log of this name (as listed); default: the newest")
    what = log.add_mutually_exclusive_group()
    what.add_argument("--grep", metavar="PATTERN", help="print the log's lines matching this extended regex, numbered")
    what.add_argument("--tail", type=int, metavar="N", help="print the log's last N lines")
    what.add_argument("--copy", metavar="DEST", help="copy the log here (a file, or a directory to put it in)")


def cmd_remote(args) -> int:
    return {"status": cmd_status, "doctor": cmd_doctor, "gate": cmd_gate, "plants": cmd_plants,
            "run": cmd_run, "log": cmd_log, "attach": cmd_attach}[args.action](args)


def register(add_command) -> None:
    add_command("remote", cmd_remote, help="run heavy steps on other machines over ssh, git and tar (opt-in: the "
                                           "remote section of program/checks.yaml)", configure=configure)

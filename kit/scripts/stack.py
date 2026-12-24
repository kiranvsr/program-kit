#!/usr/bin/env python3
"""Stacked tasks (0.15.0, `stacked_tasks` in checks.yaml, off when absent): a task built on another task's handed-back,
unmerged branch (standard library only).

`pk worktree new <B> --on <A>` cuts `task/<B>` from the tip of `task/<A>` and merges main into it (main holds B's
definition). With the setting on, B's hand-back gate, its place in a gate train, `pk merge` and `pk merge check` are
refused, before anything expensive, while B carries work of a task that main does not have. A branch cut or merged by
hand is judged the same way: the command leaves no mark, and nothing here reads one.

What a branch carries is decided from commits, never from the files at its tip, so a later commit cannot hide it. Of
the branch's commits that main does not have (`_unmerged`), task Y's work is carried when
1. one of them writes under `program/evidence/<Y>/` (every full and standard task commits its producer and report
   there) and main holds no evidence of Y and no merged record of it. This needs no branch `task/<Y>`: it holds on a
   remote lane, after the branch is deleted, and for a squashed or cherry-picked copy; or
2. `task/<Y>` holds some of the same commits. The evidence folders those commits write say whose they are, then the
   status files; when they name neither task, or both by status, the task main dispatched first owns them. So of two
   branches that share early commits exactly one waits for the other.

A task's later change is judged too (`_stale`). Once A is on main, a B that holds an earlier copy of A is refused while
it lacks a change A made after that copy (a commit of A's that writes more than its own evidence and status files,
`latework`), so B is gated on the A that landed. A B that holds all of A's work passes without merging main again.

A gate train is the one place B may be gated before A is on main: when A is a member before it, B holds all of A's
work at A's tested head, and nothing else unmerged. That is sound because of what `trains` already demands of B's
record: `pk merge` lands B only when A landed at exactly the head the train tested.

Known limits: A's code copied into B by hand, without A's commits or evidence folder, is B's own work here (it is in
B's diff, its review and its gate). Main is the local branch `main`.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import conflicts
import latework
import register as register_module
import store
from common import KitError, PRIMARY_BRANCH, git, main_section

MAIN_REF = f"refs/heads/{PRIMARY_BRANCH}"
SETTING = "stacked_tasks"
KEYS = ("max_depth",)
DEFAULT_DEPTH = 3
_EVIDENCE = re.compile(r'"?program/evidence/([^/"]+)/')
_STATUS = re.compile(r'"?program/status/([^/"]+)\.json"?\Z')
# the subject of the merge that landed a task: `pk merge`'s own, or git's default for `git merge task/<ID>` on main
_LANDING = re.compile(r"\AMerge (?:task/(\S+) \(|branch 'task/([^']+)'\Z)")


def parse(value) -> dict | None:
    """`stacked_tasks` as {max_depth}, or None when absent or false (off). `true` takes the default.

    `max_depth` (default 3, at least 2) counts the tasks of a stack that are not on main, the new one included."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict):
        raise KitError(f"checks.yaml: {SETTING} must be true, false or a mapping of {', '.join(KEYS)}")
    unknown = sorted(str(key) for key in value if key not in KEYS)
    if unknown:
        raise KitError(f"checks.yaml: {SETTING}: unknown key {', '.join(unknown)} (expected {', '.join(KEYS)})")
    depth = value.get("max_depth", DEFAULT_DEPTH)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 2:
        raise KitError(f"checks.yaml: {SETTING}.max_depth must be a whole number, at least 2")
    return {"max_depth": depth}


def setting(root) -> dict | None:
    """`stacked_tasks` as main has it committed, or None when it is off."""
    return main_section(root, SETTING)


# --- what a branch carries ---------------------------------------------------------

def _lines(root: Path, *argv: str) -> list[str]:
    raw = subprocess.run(["git", "-C", str(root), "-c", "core.quotePath=true", *argv], capture_output=True)
    if raw.returncode != 0:
        raise KitError(f"git {argv[0]} failed: {raw.stderr.decode('utf-8', 'replace').strip()}")
    return raw.stdout.decode("utf-8", "surrogateescape").split("\n")


def _commits(root: Path, tip: str, without) -> list[str]:
    return [line for line in _lines(root, "rev-list", tip, "--not", *without) if line]


def _unmerged(root: Path, tip: str, without) -> dict[str, dict[str, set[str]]]:
    """{commit: {evidence: task IDs, status: task IDs}} of the commits of `tip` that no ref of `without` has, oldest
    first: whose evidence folders and status files each one writes. A merge counts for what it changes against every
    parent. A path with a control character is quoted by git, so no file name can pass for a commit line."""
    found: dict[str, dict[str, set[str]]] = {}
    here = None
    for line in _lines(root, "log", "--topo-order", "--reverse", "-c", "--name-only", "--no-renames", "--root",
                       "--format=%x01%H", tip, "--not", *without, "--"):
        if line.startswith("\x01"):
            here = found.setdefault(line[1:], {"evidence": set(), "status": set()})
        elif here is not None and line:
            for kind, pattern in (("evidence", _EVIDENCE), ("status", _STATUS)):
                match = pattern.match(line)
                if match:
                    here[kind].add(match.group(1))
    return found


def _on_main(root: Path, task_id: str) -> bool:
    """Whether main already holds the task's work, as main has it committed: its evidence pointer, or a record that
    says merged (light tier) or adopted."""
    import gate  # late: gate imports this module

    if subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{MAIN_REF}:{store.BASE}/{task_id}/latest.json"],
                      capture_output=True).returncode == 0:
        return True
    record = gate.status_at(root, task_id, MAIN_REF)
    return record is not None and record["status"] in ("merged", "adopted")


def _dispatched(root: Path, task_id: str) -> tuple[str, str]:
    """When main dispatched the task (its record's first `in_progress`), then its ID: a total order. A task main has
    no readable record of comes last."""
    import gate  # late: gate imports this module

    try:
        record = gate.status_at(root, task_id, MAIN_REF)
    except KitError:
        record = None
    at = next((entry["at"] for entry in (record or {}).get("history", []) if entry["status"] == "in_progress"), "~")
    return at, task_id


def _shared_is_other(root: Path, task_id: str, other: str, writes: list[dict]) -> bool:
    """Whether the commits `task_id` and `other` share are `other`'s work (rule 2 of the module)."""
    for kind in ("evidence", "status"):
        named = set().union(*(item[kind] for item in writes))
        if other in named and (kind == "evidence" or task_id not in named):
            return True
        if task_id in named and other not in named:
            return False
    return _dispatched(root, other) < _dispatched(root, task_id)


def carried(root, task_id: str, tip: str, landed=()) -> list[tuple[str, str]]:
    """[(task ID, its first commit)] of the tasks whose unmerged work the commit `tip` of `task/<task_id>` carries,
    oldest first. `landed` names further commits taken as if they were on main (the members before it in a train)."""
    root = Path(root)
    without = [MAIN_REF, *landed]
    unmerged = _unmerged(root, tip, without)
    if not unmerged:
        return []
    names = [ref[len("refs/heads/task/"):] for ref in git(root, "for-each-ref", "--format=%(refname)",
                                                          f"--no-merged={MAIN_REF}", "refs/heads/task/").splitlines()]
    found: dict[str, str] = {}
    for commit, writes in unmerged.items():
        for other in sorted(writes["evidence"]):
            if other != task_id and other not in found and not _on_main(root, other) and (
                    other in names or register_module.is_task_id(root, other)):
                found[other] = commit
    if not found:
        for other in names:
            if other == task_id:
                continue
            theirs = set(_commits(root, f"refs/heads/task/{other}", without))
            shared = [commit for commit in unmerged if commit in theirs]
            if shared and _shared_is_other(root, task_id, other, [unmerged[commit] for commit in shared]):
                found[other] = shared[0]
    order = list(unmerged)
    return sorted(found.items(), key=lambda item: order.index(item[1]))


# --- a copy of a task that has changed since ------------------------------------------

def _changed_since(root: Path, other: str, head: str, without) -> str | None:
    """The first change task `other` made that `without` lacks, among the commits up to `head`, as words, or None.
    Its evidence and status files, and clean merges of main, are no change (`latework`)."""
    for line in reversed(git(root, "rev-list", "--topo-order", "--parents", head, "--not", *without).splitlines()):
        commit, *parents = line.split()
        late = latework._late_paths(root, other, commit, parents)
        paths = ["(a merge git cannot make again)"] if isinstance(late, str) else late[0]
        if paths:
            shown = ", ".join(paths[:3]) + (f" and {len(paths) - 3} more" if len(paths) > 3 else "")
            return f"{commit[:12]} changes {shown}"
    return None


def _stale(root: Path, task_id: str, tip: str) -> str | None:
    """Why the branch holds an older copy of a task that is on main now, or None.

    A branch cut from main, or that merged main, meets main at a commit of main's own line (`--first-parent`), and
    nothing more is read. One that holds a landed task's commits without the merge that landed them meets main at
    those commits; then each such merge is found and the task's commits the branch lacks are looked at."""
    try:
        bases = git(root, "merge-base", "--all", MAIN_REF, tip).split()
    except KitError:
        return None  # no history in common
    line = set(git(root, "rev-list", "--first-parent", MAIN_REF).split())
    if all(base in line for base in bases):
        return None
    held = set(git(root, "rev-list", tip).split())
    for entry in reversed(git(root, "log", "--first-parent", "--merges", "--format=%H %s", MAIN_REF, "--not",
                              tip, "--").splitlines()):
        commit, _, subject = entry.partition(" ")
        match = _LANDING.match(subject)
        other = match and (match.group(1) or match.group(2))
        parents = git(root, "rev-list", "--parents", "-n", "1", commit).split()[1:]
        if not other or other == task_id or len(parents) != 2:
            continue
        before, head = parents
        if not held.intersection(_commits(root, head, [before])):
            continue
        change = _changed_since(root, other, head, [tip, before])
        if change:
            return (f"task/{task_id} holds an older copy of {other}, which changed before it landed ({change}): merge "
                    f"{PRIMARY_BRANCH} into task/{task_id}, then run its hand-back gate")
    return None


def base(root, main: str, ref: str) -> str:
    """What a branch's own changes are read against: `git merge-base`. A stacked branch whose parent landed can meet
    main at two commits, the parent's and the commit of main that was merged in; git then names either, and main's or
    the parent's changes would read as the branch's own (a guarded file, a full-tier path). With `stacked_tasks` on it
    is the tree git makes of the two, so exactly the branch's changes are left; when they conflict, git's choice."""
    root = Path(root)
    found = git(root, "merge-base", main, ref)
    if setting(root) is None:
        return found
    both = git(root, "merge-base", "--all", main, ref).split()
    if len(both) != 2:
        return found
    tree, staged = conflicts.merge_tree(root, *both)
    return found if tree is None or staged else tree


# --- the refusal ----------------------------------------------------------------------

def problem(root, task_id: str, config: dict | None, tip: str | None = None, before=()) -> str | None:
    """Why `task/<task_id>` may not be gated or merged yet, or None; None at once when `config` (main's
    `stacked_tasks`) is off. `before` is [(task ID, head)] of the members before it in its gate train."""
    if config is None:
        return None
    root = Path(root)
    tip = tip or git(root, "rev-parse", "--verify", f"refs/heads/task/{task_id}^{{commit}}")
    under = carried(root, task_id, tip, [head for _, head in before])
    if under:
        first, commit = under[0]
        names = ", ".join(other for other, _ in under)
        return (f"task/{task_id} carries work of {names} that is not on {PRIMARY_BRANCH} (first commit "
                f"{commit[:12]}): land {first} first (pk merge {first}), merge {PRIMARY_BRANCH} into task/{task_id} "
                f"if {first} changed since, then run this again; if that work does not belong in it, cut "
                f"task/{task_id} again from {PRIMARY_BRANCH}")
    for other, head in before:
        if set(_commits(root, head, [MAIN_REF])).intersection(_commits(root, tip, [MAIN_REF])):
            change = _changed_since(root, other, head, [tip, MAIN_REF])
            if change:
                return (f"task/{task_id} holds an older copy of {other}, which changed since ({change}): merge "
                        f"task/{other} into task/{task_id} first")
    return _stale(root, task_id, tip)


# --- pk worktree new <B> --on <A> ---------------------------------------------------------

def _not_handed_back(root: Path, task_id: str, tip: str) -> str | None:
    """Why `task/<task_id>` is not handed back at `tip`, or None, read from its commits.

    Handed back: its record there says review or done, or it is in_progress and the branch committed the task's
    report.md, after the commit that last returned it (a rejection or a reopen) when there is one."""
    import gate  # late: gate imports this module

    record = gate.status_at(root, task_id, tip)
    state = record["status"] if record else "in_progress"
    if state in ("review", "done"):
        return None
    if state != "in_progress":
        return f"its record says {state}"
    report = f"{store.BASE}/{task_id}/report.md"
    span = ("log", "-1", "--format=%H", tip, "--not", MAIN_REF, "--")
    written = git(root, *span, report)
    if not written or not git(root, "ls-tree", "--name-only", tip, "--", report):
        return f"its branch has not committed {report}"
    returned = git(root, *span, f"program/status/{task_id}.json")
    if returned and subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", returned, written],
                                   capture_output=True).returncode != 0:
        return f"it was returned at {returned[:12]} and its report has not changed since"
    return None


def base_for(root, task_id: str, on: str) -> tuple[str, str]:
    """(the commit to cut `task/<task_id>` from, a line saying what it stands on) for `--on <on>`; KitError when the
    setting is off, `on` has no branch, is not handed back or is on main already, or the stack would be too deep."""
    root = Path(root)
    config = setting(root)
    if config is None:
        raise KitError(f"stacked tasks are off: set {SETTING}: true in program/checks.yaml on {PRIMARY_BRANCH}, or cut "
                       f"the task from {PRIMARY_BRANCH}: pk worktree new {task_id}")
    if on == task_id:
        raise KitError(f"{task_id} cannot be stacked on itself")
    if not register_module.is_task_id(root, on):
        raise KitError(f"--on: {on!r} is not a task id")
    try:
        tip = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/task/{on}^{{commit}}")
    except KitError:
        raise KitError(f"--on {on}: branch task/{on} not found") from None
    if not _commits(root, tip, [MAIN_REF]):
        raise KitError(f"--on {on}: task/{on} has nothing {PRIMARY_BRANCH} lacks: cut the task from "
                       f"{PRIMARY_BRANCH}: pk worktree new {task_id}")
    import gate  # late: gate imports this module

    if gate.task_meta(root, on, MAIN_REF)["tier"] == "light":
        raise KitError(f"--on {on}: a light-tier task commits no report to hand back; land it first (pk merge {on} "
                       f"--inspected <sha>), then pk worktree new {task_id}")
    waits = _not_handed_back(root, on, tip)
    if waits:
        raise KitError(f"--on {on}: {on} is not handed back: {waits}")
    under = carried(root, on, tip)
    depth = len(under) + 2
    if depth > config["max_depth"]:
        raise KitError(f"--on {on}: {task_id} would be task {depth} of a stack ({', '.join([*(t for t, _ in under), on])}"
                       f" are not on {PRIMARY_BRANCH}), over {SETTING}.max_depth {config['max_depth']}: land "
                       f"{under[0][0] if under else on} first")
    old = _stale(root, on, tip)
    if old:
        raise KitError(f"--on {on}: {old}")
    return tip, (f"stacked on task/{on} at {tip[:12]} (task {depth} of at most {config['max_depth']}), {PRIMARY_BRANCH} "
                 f"merged in; its gate and merge wait until {on} is on {PRIMARY_BRANCH}")

#!/usr/bin/env python3
"""Stacked tasks (0.15.0, `stacked_tasks` in checks.yaml, off when absent): a task built on another task's handed-back,
unmerged branch (standard library only).

`pk worktree new <B> --on <A>` cuts `task/<B>` from the tip of `task/<A>`, merges main into it (main holds B's
definition) and names that tip in the merge's subject. With the setting on, B's hand-back gate, its place in a gate
train, `pk merge` and `pk merge check` are refused, before anything expensive, while B carries work of a task that main
does not have. Setting and landings are read from main; what a branch carries is read from its commits that main does
not have (`_unmerged`), never from the files at its tip, so a later commit cannot hide it. Task Y's work is carried by
1. the stack's own commit, when the commit of `task/<Y>` it names is not on main: every `--on` stack is caught, also
   when Y's branch was rewritten or deleted since;
2. a commit that adds a file under `program/evidence/<Y>/` (every full and standard task commits its producer and
   report there), unless Y landed before it: this catches a stack made by hand, a squash and a cherry-pick, on a remote
   lane too, which has no branch `task/<Y>`. A change to a file that is there already is anybody's; and
3. a commit `task/<Y>` holds too, when it is Y's (`_whose`): one it had before it wrote its own evidence or status
   file, or that a merge brought into this branch. A fast-forward or a cut by hand leaves no trace of whose the commits
   are; then neither branch passes until that is settled, and the message says how.

Work of a Y that landed otherwise (rewritten, rebased, squashed) stays in B whatever is merged into it, so B is cut
again from main (`COPY`). A Y that landed with a later change on top asks only that main is merged into B (`_stale`).

A gate train is the one place B may be gated before A is on main: when A is a member before it, B holds all of A's
work at A's tested head, and nothing else unmerged. That is sound because of what `trains` already demands of B's
record: `pk merge` lands B only when A landed at exactly the head the train tested.

Known limits: a stack made by hand is seen by what git keeps. A's commits without its evidence folder are B's own work
here once `task/<A>` no longer holds them (deleted, rewritten or squash-merged), and so is A's code copied by hand; all
of it is in B's diff, its review and its gate. Main is the local branch `main`.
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
OPEN, SHARED, COPY = "open", "shared", "copy"  # not on main; nothing says whose; on main, but not these commits
_EVIDENCE = re.compile(r'"?program/evidence/([^/"]+)/')
_STATUS = re.compile(r'"?program/status/([^/"]+)\.json"?\Z')
# the subject of the merge that landed a task: `pk merge`'s own, or git's default for `git merge task/<ID>` on main
_LANDING = re.compile(r"\AMerge (?:task/(\S+) \(|branch 'task/([^']+)'\Z)")
_MARK = re.compile(r"\AStack task/\S+ on task/(\S+) at ([0-9a-f]{40})\Z")  # `mark`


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


def _unmerged(root: Path, tip: str, without) -> dict[str, dict]:
    """The commits of `tip` that no ref of `without` has, oldest first, as {commit: {parents, subject,
    mark: (task, commit) of a stack's own commit or None, evidence, added, status: task IDs}}, by whose evidence folders
    it writes, adds a file to and whose status files it writes. A merge counts for what it changes against every parent.
    A path with a control character is quoted by git, so no file name can pass for a commit line."""
    found: dict[str, dict] = {}
    here: dict = {}
    for line in _lines(root, "log", "--topo-order", "--reverse", "-c", "--name-status", "--no-renames", "--root",
                       "--format=%x01%H%x01%P%x01%s", tip, "--not", *without, "--"):
        if line.startswith("\x01"):
            _, commit, parents, subject = line.split("\x01", 3)
            mark = _MARK.match(subject)
            here = found[commit] = {"parents": parents.split(), "subject": subject, "mark": mark and mark.groups(),
                                    "evidence": set(), "added": set(), "status": set()}
        elif line:
            how, _, path = line.partition("\t")
            match = _EVIDENCE.match(path)
            if match:
                here["evidence"].add(match.group(1))
                if set(how) == {"A"}:
                    here["added"].add(match.group(1))
            match = _STATUS.match(path)
            if match:
                here["status"].add(match.group(1))
    return found


def mark(task_id: str, on: str, tip: str) -> str:
    """The subject of the commit `pk worktree new <task_id> --on <on>` starts the branch with."""
    return f"Stack task/{task_id} on task/{on} at {tip}"


def _ancestor(root: Path, older: str, newer: str) -> bool:
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", older, newer],
                          capture_output=True).returncode == 0


def _landing(root: Path, task_id: str) -> str | None:
    """The commit of main's own line that last brought the task's work in, or None while it has not landed: the one that
    added its evidence pointer (also when that was reverted since), or that wrote a record that says merged (light
    tier) or adopted."""
    import gate  # late: gate imports this module

    last = ("log", "-1", "--first-parent", "-m", "--format=%H", MAIN_REF)
    found = git(root, *last, "--diff-filter=A", "--", f"{store.BASE}/{task_id}/latest.json")
    if found:
        return found
    record = gate.status_at(root, task_id, MAIN_REF)
    if record is None or record["status"] not in ("merged", "adopted"):
        return None
    return git(root, *last, "--", f"program/status/{task_id}.json") or None


def _line(unmerged: dict[str, dict], tip: str) -> set[str]:
    """The branch's own line: `tip` and its first parents, as far as main lacks them."""
    found = set()
    while tip in unmerged and tip not in found:
        found.add(tip)
        tip = next(iter(unmerged[tip]["parents"]), "")
    return found


def _whose(task_id: str, tip: str, mine: dict[str, dict], other: str, their_tip: str,
           theirs: dict[str, dict]) -> tuple[str, str] | None:
    """(OPEN or SHARED, the first such commit) when commits that `task_id` and `other` both hold are, or may be, the
    other task's; None when all of them are this one's own."""
    shared = [commit for commit in mine if commit in theirs]
    named = next((commit for commit in shared if other in mine[commit]["evidence"] | mine[commit]["status"]), None)
    if named:
        return OPEN, shared[0]
    my_line, their_line = _line(mine, tip), _line(theirs, their_tip)
    # this task's own for certain: what a stack was cut from
    own = {item["mark"][1] for item in theirs.values() if item["mark"] and item["mark"][0] == task_id}
    for commit in reversed(shared):  # parents come after their children here
        if commit in own:
            own.update(mine[commit]["parents"])
    for commit in shared:
        if commit in their_line and commit not in my_line and commit not in own:  # a merge brought it in
            return OPEN, commit
    # and what it had when it wrote its evidence or status, but for what a merge of the other's branch brought in
    own |= {commit for commit in shared if task_id in mine[commit]["evidence"] | mine[commit]["status"]}
    for commit in reversed(shared):
        if commit in own:
            parents = mine[commit]["parents"]
            own.update(parents[:1] if f"task/{other}" in mine[commit]["subject"] else parents)
    unsaid = next((commit for commit in shared if commit not in own
                   and (commit in their_line or commit not in my_line)), None)
    return (SHARED, unsaid) if unsaid else None


def _found(root: Path, task_id: str, tip: str, landed=()) -> list[tuple[str, str, str]]:
    """[(task ID, its first commit, OPEN, SHARED or COPY)] of the tasks whose work the commit `tip` of `task/<task_id>`
    carries and main does not have, oldest first. `landed` names further commits taken as if they were on main (the
    members before it in a train)."""
    without = [MAIN_REF, *landed]
    unmerged = _unmerged(root, tip, without)
    if not unmerged:
        return []
    landings: dict[str, str | None] = {}

    def landing(other: str) -> str | None:
        if other not in landings:
            landings[other] = _landing(root, other)
        return landings[other]

    found: dict[str, tuple[str, str]] = {}

    def add(other: str, first: str, held: str) -> None:
        """`first` is work of `other`; `held` the commit that shows whether the branch had main's landing of it."""
        at = landing(other)
        kind = COPY if at and not _ancestor(root, at, held) else OPEN
        if other not in found or (kind == COPY and found[other][1] != COPY):
            found[other] = first, kind

    for commit, item in unmerged.items():
        if item["mark"] and item["mark"][0] != task_id and item["mark"][1] in unmerged:
            add(item["mark"][0], item["mark"][1], item["mark"][1])
        for other in sorted(item["added"]):
            if other == task_id or not register_module.is_task_id(root, other):
                continue
            at = landing(other)
            if not at or not _ancestor(root, at, commit):
                add(other, commit, commit)
    if not found:
        # a branch that shares any of the commits holds one of the oldest: one query, however many branches wait
        roots = [commit for commit, item in unmerged.items() if not any(p in unmerged for p in item["parents"])]
        names = git(root, "for-each-ref", "--format=%(refname)", *(f"--contains={commit}" for commit in roots),
                    "refs/heads/task/").splitlines()
        for ref in names:
            other = ref[len("refs/heads/task/"):]
            if other == task_id or not register_module.is_task_id(root, other):
                continue
            theirs = _unmerged(root, ref, without)
            whose = _whose(task_id, tip, unmerged, other, git(root, "rev-parse", ref), theirs)
            if whose:
                found[other] = whose[1], whose[0]
    order = list(unmerged)
    return sorted(((other, commit, kind) for other, (commit, kind) in found.items()),
                  key=lambda item: order.index(item[1]))


def carried(root, task_id: str, tip: str) -> list[str]:
    """The tasks whose work the commit `tip` of `task/<task_id>` carries and main does not have, oldest first."""
    return [other for other, _, kind in _found(Path(root), task_id, tip) if kind != SHARED]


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


def _brought(root: Path, subject: str, before: str, head: str) -> set[str]:
    """The tasks a merge on main landed: the one its subject names, else those whose evidence its commits write."""
    match = _LANDING.match(subject)
    if match:
        return {match.group(1) or match.group(2)}
    return set().union(*(item["evidence"] for item in _unmerged(root, head, [before]).values()))


def _off_line(root: Path, tip: str) -> list[str]:
    """The commits at which `tip` meets main that are not of main's own line (`--first-parent`): the commits of a task
    that landed. A branch cut from main, or that merged main, has none."""
    try:
        bases = git(root, "merge-base", "--all", MAIN_REF, tip).split()
    except KitError:
        return []  # no history in common
    line = set(git(root, "rev-list", "--first-parent", MAIN_REF).split())
    return [base for base in bases if base not in line]


def _stale(root: Path, task_id: str, tip: str) -> str | None:
    """Why the branch lacks a later change of a task it holds commits of and that is on main now, or None."""
    if not _off_line(root, tip):
        return None
    held = set(git(root, "rev-list", tip).split())
    for entry in reversed(git(root, "log", "--first-parent", "--merges", "--format=%H %P %x01%s", MAIN_REF, "--not",
                              tip, "--").splitlines()):
        commits, _, subject = entry.partition("\x01")
        _, before, *heads = commits.split()
        match = _LANDING.match(subject)  # by its subject alone: main fast-forwarded over a merge of main has others
        other = match and (match.group(1) or match.group(2))
        if not other or other == task_id or len(heads) != 1:
            continue
        if not held.intersection(_commits(root, heads[0], [before])):
            continue
        change = _changed_since(root, other, heads[0], [tip, before])
        if change:
            return (f"task/{task_id} holds an older copy of {other}, which changed before it landed ({change}): merge "
                    f"{PRIMARY_BRANCH} into task/{task_id}, then run its hand-back gate")
    return None


def landed_itself(root, task_id: str) -> bool:
    """Whether main took in `task/<task_id>` itself, for a branch that meets main off main's own line. It meets it at a
    commit of the parent it is stacked on when only that one landed (`pk status reopen` asks)."""
    root = Path(root)
    tip = git(root, "rev-parse", "--verify", f"refs/heads/task/{task_id}^{{commit}}")
    if _ancestor(root, tip, MAIN_REF) or _landing(root, task_id):
        return True
    line = git(root, "log", "--first-parent", "--format=%H %P %x01%s", MAIN_REF).splitlines()
    for base in _off_line(root, tip):
        after = set(git(root, "rev-list", "--ancestry-path", f"{base}..{MAIN_REF}").split())
        entry = next((entry for entry in reversed(line) if entry.split(" ", 1)[0] in after), "")
        commits, _, subject = entry.partition("\x01")
        _, before, *heads = commits.split() or ("", "")
        names = _brought(root, subject, before, heads[0]) if len(heads) == 1 else set()
        if not names or task_id in names:
            return True
    return False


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

def _refusal(task_id: str, found: list[tuple[str, str, str]]) -> str | None:
    """What `_found` means for `task/<task_id>`, with a step that ends it, or None when it found nothing."""
    again = (f"cut task/{task_id} again from {PRIMARY_BRANCH}: set its branch and worktree aside, run pk worktree new "
             f"{task_id} and cherry-pick only its own commits")
    for kind in (COPY, OPEN, SHARED):
        some = [(other, commit) for other, commit, how in found if how == kind]
        if not some:
            continue
        first, commit = some[0]
        names = ", ".join(other for other, _ in some)
        if kind == COPY:
            return (f"task/{task_id} holds commits of {names} that are not on {PRIMARY_BRANCH}, though {names} landed "
                    f"(first commit {commit[:12]}): it was rewritten or squashed after they were taken, and no merge "
                    f"takes them out; {again}")
        if kind == OPEN:
            return (f"task/{task_id} carries work of {names} that is not on {PRIMARY_BRANCH} (first commit "
                    f"{commit[:12]}): land {first} first (pk merge {first}), merge {PRIMARY_BRANCH} into "
                    f"task/{task_id} if {first} changed since, then run this again. If that work landed another way, "
                    f"or does not belong here, {again}")
        return (f"task/{task_id} and task/{first} hold the same commits, not on {PRIMARY_BRANCH} (first commit "
                f"{commit[:12]}), and git does not say whose they are. The task whose work they are commits its "
                f"report, or changes it; the other then merges that branch and waits for it. If they do not belong "
                f"in task/{task_id}, {again}")
    return None


def problem(root, task_id: str, config: dict | None, tip: str | None = None, before=()) -> str | None:
    """Why `task/<task_id>` may not be gated or merged yet, or None; None at once when `config` (main's
    `stacked_tasks`) is off. `before` is [(task ID, head)] of the members before it in its gate train."""
    if config is None:
        return None
    root = Path(root)
    tip = tip or git(root, "rev-parse", "--verify", f"refs/heads/task/{task_id}^{{commit}}")
    said = _refusal(task_id, _found(root, task_id, tip, [head for _, head in before]))
    if said:
        return said
    for number, (other, head) in enumerate(before):
        if set(_commits(root, head, [MAIN_REF])).intersection(_commits(root, tip, [MAIN_REF])):
            change = _changed_since(root, other, head, [tip, MAIN_REF, *(earlier for _, earlier in before[:number])])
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
    found = _found(root, on, tip)
    wrong = _refusal(on, [item for item in found if item[2] != OPEN])
    if wrong:
        raise KitError(f"--on {on}: {wrong}")
    under = [other for other, _, _ in found]
    depth = len(under) + 2
    if depth > config["max_depth"]:
        raise KitError(f"--on {on}: {task_id} would be task {depth} of a stack ({', '.join([*under, on])}"
                       f" are not on {PRIMARY_BRANCH}), over {SETTING}.max_depth {config['max_depth']}: land "
                       f"{under[0] if under else on} first")
    old = _stale(root, on, tip)
    if old:
        raise KitError(f"--on {on}: {old}")
    return tip, (f"stacked on task/{on} at {tip[:12]} (task {depth} of at most {config['max_depth']}), {PRIMARY_BRANCH} "
                 f"merged in; its gate and merge wait until {on} is on {PRIMARY_BRANCH}")

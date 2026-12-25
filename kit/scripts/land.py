#!/usr/bin/env python3
"""Landing work on main: `pk merge` and the integration round, `pk integrate` (standard library only).

`pk merge <ID>` is the whole per-merge chain in one command, for exactly one task: it refuses a branch QA has
not accepted (a light-tier task instead needs the controller's `--inspected <tip>`), runs the merge check
and requires it to pass, merges with `git merge --no-ff` (from 0.6.0 a conflict on the task's own status file takes
the branch's record, as the trial merge did: `conflicts`), records a light-tier task `merged` with the commit
that was inspected, rewrites the claim documents of the gates that name the task, regenerates the hand-off
block, removes the task's kept logs of failed gate steps here (0.7.6, KF-77: `keptlogs`) and commits exactly the
bookkeeping files it wrote. Merges stay one at a time: the command takes one ID
and merges one branch.

"Accepted" is derived, never read from a word in a file: the branch tip's status record must say `done`, and
the evidence committed at the tip must hold what `pk status set <ID> done` requires (the latest acceptance
binds the latest results record, which passes the hand-back checks). The acceptance binds the commit that was
reviewed: after the `head` that record names, the branch may add only the task's own evidence and status
files and clean merges of main. A later commit that changes anything else, or a merge commit whose tree is
not what git makes of its two parents, is refused: it was not reviewed.

An integration round verifies several accepted branches together, once. `pk integrate start NAME ID...`
merges the members' tips onto a branch `round/NAME` (worktree `.worktrees/round-NAME`); `pk integrate check
NAME` runs every check of main's `checks.yaml` once on that combined tree and records the tree it tested;
`pk merge ID --round NAME` then lands each member, one at a time, without running the suite again; and
`pk integrate close NAME` compares the tested tree with main and fails on any difference outside the
controller's documents until `--recheck` has run main's checks over the final tree. The guards: a full-tier
task is never a member (it merges through its own merge check); a member must be accepted before the round
starts; a member whose tip moved, or a main that moved outside the round, voids the round; every member
still passes the guarded-file, tier and definition checks and a trial merge when it lands.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path

import agents
import conflicts
import ctlstate
import evidence as evidence_module
import gate
import handoff as handoff_module
import keptlogs
import latework
import rulings as rulings_module
import stack
import status as status_module
import store
import tracker
import trains
from common import (KitError, PRIMARY_BRANCH, Refusal, find_root, git, read_json, read_yaml, run_argv, utc_now,
                    write_json)

MAIN = PRIMARY_BRANCH
ROUND_NAME = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
CONTROLLER_FILES = ("program/HANDOFF.md", ctlstate.STATE_FILE, "program/rulings.md", "program/costs.jsonl",
                    "program/progress.md", "program/lessons.jsonl")
CONTROLLER_DIRS = ("program/claims/", "program/rounds/")
SUITE = ("build", "compile_check", "test", "scan", "extra_gate")


def _controller_path(path: str, status_of=()) -> bool:
    return (path in CONTROLLER_FILES or path.startswith(CONTROLLER_DIRS)
            or path in {f"program/status/{task_id}.json" for task_id in status_of})


def _main_checkout(root: Path, what: str, touches=()) -> None:
    """KitError unless `root` is the main checkout, on main, with nothing staged and no uncommitted change where the
    command writes.

    `touches` is what the command writes besides the controller's own files: for `pk merge` the paths the merge
    changes and the task's status file (`_merge_writes`). From 0.6.0 (KF-39) an uncommitted or untracked file
    anywhere else is left alone: it stays uncommitted and goes into no commit. The controller's own files (the
    hand-off, the state, rulings, costs, progress, claims, rounds) may be dirty as before and are committed with the
    bookkeeping, unless the merge itself changes one. Anything staged is refused, because the command commits.
    """
    try:
        here = git(root, "symbolic-ref", "HEAD")
    except KitError:
        here = ""
    if here != f"refs/heads/{MAIN}" or Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise KitError(f"run {what} from the main checkout, on {MAIN}")
    if git(root, "diff", "--cached", "--name-only"):
        raise KitError(f"{what}: unstage what is staged first; it commits only the files it writes")
    written = set(touches)
    if not written:
        return
    dirty = {*gate._git_fields(root, "diff", "--name-only", "--no-renames", "-z"),
             *gate._git_fields(root, "ls-files", "--others", "--exclude-standard", "-z")}
    hit = sorted(dirty & written)
    if hit:
        raise KitError(f"{what}: the main checkout has uncommitted changes: {', '.join(hit)}, which this merge or its "
                       "bookkeeping writes; commit them or set them aside (uncommitted changes elsewhere may stay)")


def _merge_writes(root: Path, branch: str, task_id: str) -> list[str]:
    """The paths `pk merge` writes outside the controller's own files: what the merge changes, and the task's status
    file (a light task is recorded merged)."""
    changed = gate._git_fields(root, "diff", "--name-only", "--no-renames", "-z", f"{MAIN}...refs/heads/{branch}")
    return [*changed, conflicts.status_path(task_id)]


def _tip_status(root: Path, task_id: str, sha: str) -> str:
    """The task's status as its record at commit `sha` says (`not_started` when it has none there)."""
    try:
        record = json.loads(git(root, "show", f"{sha}:program/status/{task_id}.json"))
    except (KitError, ValueError):
        return "not_started"
    return record.get("status", "not_started") if isinstance(record, dict) else "not_started"


def _own_path(path: str, task_id: str) -> bool:
    """Whether `path` is one the kit writes for the task after its review (`latework.own_path`)."""
    return latework.own_path(path, task_id)


def _late_work(root: Path, task_id: str, head: str, sha: str) -> str | None:
    """Why the commits after the reviewed commit `head` stop the tip `sha` from landing, or None
    (`latework.late_work`: the same rule `pk evidence accept`, `pk status set done` and the gate apply early)."""
    return latework.late_work(root, task_id, head, sha)


def _late_plants_problem(root: Path, trial: Path, task_id: str, head: str, sha: str) -> str | None:
    """Why a `plants` record added after the reviewed commit is not one of the accepted record (or its reuse chain)."""
    found = store.load_latest(trial, task_id, "results")
    if found is None:
        return None
    entry, data = found
    try:
        chain = evidence_module.plants_chain(trial, entry, data)
    except KitError as exc:
        return f"{task_id}: {' '.join(str(exc).split())}"
    for path in latework.late_plants(root, task_id, head, sha):
        try:
            record = store.load(trial, path)
        except KitError as exc:
            return f"{task_id}: {' '.join(str(exc).split())}"
        part_of = record.get("part_of") if isinstance(record.get("part_of"), dict) else {}
        if part_of.get("digest") not in chain:
            return (f"{task_id}: {path} was added after the reviewed commit {head[:12]} and is bound to the results "
                    f"record {str(part_of.get('digest'))[:12]}, not to the accepted record {entry['path']} "
                    f"({entry['digest'][:12]}): a plants record counts only for the gate record it was judged for; "
                    f"judge the deferred rows of the accepted record with pk gate plants {task_id} --branch "
                    f"task/{task_id} --all-pending")
    return None


def _accepted_problem(root: Path, task_id: str, sha: str, tier: str) -> str | None:
    """Why the branch tip is not ready to land, or None.

    A light-tier task lands from `in_progress`. Any other task must be accepted, and that is derived here from
    the evidence committed at the tip (in a temporary detached worktree, removed again), exactly as
    `pk status set <ID> done` derives it: a status file that says `done` is not an acceptance. Whether the full
    tier's quota applies is read from main's record (`tier`), never from the branch's. Then nothing but the
    task's own evidence and status files may have changed since the commit that was reviewed.
    """
    held = _tip_status(root, task_id, sha)
    if tier == "light":
        return None if held == "in_progress" else f"{task_id}: a light-tier task lands from in_progress, not {held}"
    if held != "done":
        return (f"{task_id}: its branch says {held}; only a task QA has set done is merged (pk status set "
                f"{task_id} done --role qa, after pk evidence accept)")
    trial = Path(tempfile.mkdtemp(prefix="pk-trial-"))
    try:
        git(root, "worktree", "add", "--detach", str(trial), sha)
    except KitError:
        shutil.rmtree(trial, ignore_errors=True)  # git never registered it: this is the empty mkdtemp directory
        raise
    head, broken, plants = None, [], None
    on_main = gate.status_at(root, task_id)  # the tier is main's; only a record from before tiers is exempt
    full = tier == "full" and not (on_main is not None and "tier" not in on_main)
    try:
        problem = status_module._acceptance_problem(trial, task_id, full=full)
        if problem is None:
            head = store.load_latest(trial, task_id, "results")[1]["head"]
            broken = store.integrity(trial, git(root, "merge-base", MAIN, sha), schema=True)  # what pk evidence validate checks
            plants = _late_plants_problem(root, trial, task_id, head, sha)
    except KitError as exc:
        problem = f"{task_id}: {exc}"
    finally:
        leftover = gate._remove_trial(root, trial)
    if leftover:
        raise KitError(leftover)
    if problem:
        return (f"{' '.join(problem.replace(str(trial) + '/', '').split())}: its branch says done, but the evidence "
                "committed at its tip does not accept it, and only an accepted task is merged")
    late = _late_work(root, task_id, head, sha)
    if late or not broken:
        return late or plants
    return (f"{task_id}: the evidence at the tip of task/{task_id} fails the store's integrity check: "
            f"{' '.join(broken[0].replace(str(trial) + '/', '').split())}"
            + (f" (and {len(broken) - 1} more)" if len(broken) > 1 else ""))


def _gates_naming(root: Path, task_id: str) -> list[str]:
    """The gates of `program/gates.yaml` that list `task_id` among their records."""
    path = root / "program" / "gates.yaml"
    if not path.is_file():
        return []
    data = read_yaml(path)
    gates = data.get("gates") if isinstance(data, dict) else None
    found = []
    for gate_id in gates if isinstance(gates, dict) else {}:
        try:
            _, records = gate._gate(root, gate_id)
        except KitError:
            continue
        if any(named == task_id for _, named in records):
            found.append(gate_id)
    return found


def _quiet(function, *args, **kwargs):
    """Run a gate function, returning (its result, the lines it printed) without printing them."""
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = function(*args, **kwargs)
    return result, out.getvalue().splitlines()


_KILLED = re.compile(r"^FAILED: \S+ .*\(exit -?\d+, killed by (SIG[A-Z]+)")


def _merge_check(root: Path, branch: str, inspected: str | None, suite: bool) -> tuple[int, list[str], str]:
    """`gate.merge_check`, run once more when a command of it was killed by a signal (0.5.5, KF-29).

    A merge check that fails because the machine killed a command (SIGKILL when the web suite ran out of memory, in
    the program this came from) says nothing about the branch, and a second run usually passes. Any other failure is
    final at once. Returns (exit, the lines it printed, and what happened the first time, or "" when it ran once).
    """
    code, printed = _quiet(gate.merge_check, root, branch, inspected=inspected, suite=suite)
    killed = next((match.group(1) for line in printed if (match := _KILLED.match(line))), None)
    if code == 0 or killed is None:
        return code, printed, ""
    first = next(line for line in printed if _KILLED.match(line))
    code, printed = _quiet(gate.merge_check, root, branch, inspected=inspected, suite=suite)
    return code, printed, f"the first run was killed by {killed} ({first[len('FAILED: '):]}), so it ran once more"


def _merge_resolving(where: Path, branch: str, ref: str, task_id: str, message: list[str]) -> list[str]:
    """`git merge --no-ff` of `ref` in the checkout `where`; the lines saying which conflicts were resolved.

    A conflict `conflicts` resolves (the task's own status file takes the branch's record, 0.6.0, KF-37) is
    resolved and staged, and the merge is committed with the same message and trailers, so it is the tree the
    trial merge judged. Any other conflict aborts the merge and is a KitError naming it.
    """
    code, output = run_argv(["git", "-C", str(where), "merge", "--no-ff", *message, ref], where)
    if code == 0:
        return []
    lines, remaining = conflicts.resolve_index(where, branch, task_id)
    if lines and not remaining:
        code, output = run_argv(["git", "-C", str(where), "commit", "-q", *message], where)
        if code == 0:
            return lines
    run_argv(["git", "-C", str(where), "merge", "--abort"], where)
    if remaining:
        raise KitError(f"git merge of {branch} conflicts in: {', '.join(remaining)}")
    raise KitError(f"git merge of {branch} failed: {(output.strip().splitlines() or [f'exit {code}'])[-1]}")


# --- integration rounds ----------------------------------------------------------------

def _round_path(root: Path, name: str) -> Path:
    if not isinstance(name, str) or not ROUND_NAME.match(name):
        raise KitError(f"not a usable round name: {name!r} (lower-case letters, digits and '-')")
    return root / "program" / "rounds" / f"{name}.json"


def _round(root: Path, name: str) -> dict:
    path = _round_path(root, name)
    if not path.is_file():
        raise KitError(f"no integration round named {name} (pk integrate start {name} ID...)")
    data = read_json(path)
    if not (isinstance(data, dict) and isinstance(data.get("members"), list) and isinstance(data.get("base"), str)):
        raise KitError(f"{path}: not a round record")
    return data


def _outside_round(root: Path, data: dict) -> list[str]:
    """Commits on main since the round's base that are neither a member's merge nor controller documents only."""
    members = {member["sha"]: member["id"] for member in data["members"]}
    light = [member["id"] for member in data["members"] if member["tier"] == "light"]
    strangers = []
    for commit in git(root, "rev-list", "--first-parent", f"{data['base']}..{MAIN}").splitlines():
        parents = git(root, "rev-list", "--parents", "-n", "1", commit).split()[1:]
        if len(parents) == 2 and parents[1] in members:
            continue
        changed = git(root, "diff", "--name-only", f"{parents[0]}..{commit}").splitlines() if parents else ["(root)"]
        if not all(_controller_path(name, light) for name in changed):
            strangers.append(commit)
    return strangers


def round_start(root: Path, name: str, task_ids: list[str]) -> Path:
    """Merge the members' tips onto `round/<name>` in `.worktrees/round-<name>`; nothing is left on a refusal."""
    root = Path(root).resolve()
    _main_checkout(root, "pk integrate start")
    path = _round_path(root, name)
    worktree = root / ".worktrees" / f"round-{name}"
    if path.exists() or worktree.exists() or run_argv(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/round/{name}"], root)[0] == 0:
        raise KitError(f"round {name} already exists")
    if len(task_ids) < 2 or len(set(task_ids)) != len(task_ids):
        raise KitError("an integration round takes two or more different tasks")
    members = []
    for task_id in task_ids:
        sha = gate._branch_head(root, f"task/{task_id}")
        meta = gate.task_meta(root, task_id)
        if meta["tier"] == "full":
            raise KitError(f"{task_id} is full-tier: a full-tier task is never a member of an integration round; "
                           "it merges through its own merge check")
        problem = _accepted_problem(root, task_id, sha, meta["tier"])
        if problem:
            raise KitError(problem + " before it joins a round")
        members.append({"id": task_id, "branch": f"task/{task_id}", "sha": sha, "tier": meta["tier"]})
    base = git(root, "rev-parse", MAIN)
    trial = Path(tempfile.mkdtemp(prefix="pk-trial-"))
    git(root, "worktree", "add", "--detach", str(trial), MAIN)
    try:
        for member in members:
            try:
                _merge_resolving(trial, member["branch"], member["sha"], member["id"],
                                 ["-m", f"round {name}: merge {member['branch']}"])
            except KitError as exc:
                raise KitError(f"round {name}: {member['branch']} does not merge after the members before it: "
                               f"{exc}") from None
        head = git(trial, "rev-parse", "HEAD")
    finally:
        problem = gate._remove_trial(root, trial)
        if problem:
            print(f"warning: {problem}")
    git(root, "branch", "--", f"round/{name}", head)
    git(root, "worktree", "add", "--", str(worktree), f"round/{name}")
    write_json(path, {"name": name, "base": base, "head": head, "members": members, "tree": "", "checked_at": "",
                      "merged": [], "closed_at": "", "rechecked": []})
    return worktree


def round_check(root: Path, name: str) -> int:
    """Every check of main's checks.yaml, once, on the combined tree; records the tested tree and prints the OK line."""
    root = Path(root).resolve()
    if not gate._ext_ready(root, f"pk integrate check {name}"):  # 0.7.0: PK_EXT_FROM unset, every extension loaded
        return 1
    data = _round(root, name)
    worktree = root / ".worktrees" / f"round-{name}"
    dirty = gate._changes(worktree) if worktree.is_dir() else []
    if not worktree.is_dir() or git(worktree, "rev-parse", "HEAD") != data["head"] or dirty:
        said = (f"; git sees changes there: {gate._listed(dirty)} (a refused prepare_tree leaves what it wrote: clean "
                "them by hand, or start a new round)" if dirty else "")
        raise KitError(f"round {name}: {worktree} must be clean and at the round's head {data['head']}{said}")
    if _outside_round(root, data):
        raise KitError(f"round {name}: {MAIN} moved since the round started; start a new round")
    checks = gate.load_checks_at(root, MAIN, require=("build", "test", "scan"))
    for member in data["members"]:
        task_id, branch = member["id"], member["branch"]
        if gate._branch_head(root, branch) != member["sha"]:
            raise KitError(f"round {name}: {branch} moved since the round started; start a new round")
        meta = gate.task_meta(root, task_id)
        guarded = gate._guarded_changes(root, task_id, branch, MAIN, checks["guarded_files"])
        if guarded:
            gate._out(f"FAILED: guarded files changed: {', '.join(guarded)}")
            return 1
        if meta["tier"] == "full":
            gate._out(f"FAILED: tier {task_id} is full-tier and cannot be a member of a round")
            return 1
        if not (gate._tier_step(root, task_id, branch, checks, meta)
                and gate._definition(root, worktree, task_id, meta) is not None
                and gate._tier_unchanged(worktree, task_id, meta)):
            return 1
    e2e = sorted({reason for member in data["members"]
                  for reason in gate.e2e_reasons(root, member["branch"], checks, merge=True)})

    def suite() -> int:
        if not gate.prepare_tree_step(root, checks, worktree, "integrate", data["head"]):  # 0.7.1, before the suite
            return 1
        for step in SUITE:
            if not gate._run_commands(step, gate._commands(checks[step]), worktree,
                                      timeout=gate.step_limit(checks, step)):
                return 1
        if not gate._e2e_step(checks, worktree, e2e, merge=True):
            return 1
        for member in data["members"]:  # 0.7.0: the extensions' merge steps, once per member, on the combined tree
            if gate.ext_steps("merge", root, checks, member["id"], member["branch"], member["sha"], worktree):
                return 1
        return 0

    with gate.heavy(root, checks, f"integrate-check-{name}"):  # 0.6.1: checks.yaml's lock, limits and e2e
        if gate._limited(root, checks, suite):
            return 1
    if gate._changes(worktree):
        gate._out(f"FAILED: round the checks left {worktree} dirty")
        return 1
    data.update(tree=git(root, "rev-parse", f"{data['head']}^{{tree}}"), checked_at=utc_now())
    write_json(_round_path(root, name), data)
    gate._print_ok("round", f"round/{name}", data["head"])
    return 0


def _round_member(root: Path, name: str, task_id: str, sha: str) -> dict:
    """The round record, after checking the round was checked and `task_id` at `sha` is an unmerged member of it."""
    data = _round(root, name)
    if not data.get("tree") or data.get("closed_at"):
        raise KitError(f"round {name} has not passed its combined check (pk integrate check {name}), or is closed")
    member = next((item for item in data["members"] if item["id"] == task_id), None)
    if member is None:
        raise KitError(f"{task_id} is not a member of round {name}")
    if member["sha"] != sha:
        raise KitError(f"task/{task_id} moved since round {name} was checked ({member['sha']} then, {sha} now): "
                       "the tested tree no longer holds it; start a new round or merge it on its own")
    strangers = _outside_round(root, data)
    if strangers:
        raise KitError(f"{MAIN} moved outside round {name} ({strangers[0][:12]}): merge the rest on their own, or "
                       "start a new round")
    problem = _round_forged(root, name, data)
    if problem:
        raise KitError(f"round {name}: {problem}; the record is not what pk integrate start and check wrote: "
                       "start a new round")
    return data


def _round_forged(root: Path, name: str, data: dict) -> str | None:
    """Why the round record is not a description of the branch `round/<name>`, or None.

    Re-derived from git, so a record written by hand covers nothing: the branch is at the record's `head`, the
    tested `tree` is that commit's tree, and from `base` the head is one merge per member, in order, each of
    exactly the member's recorded commit.
    """
    try:
        head = git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/round/{name}^{{commit}}")
    except KitError:
        return f"branch round/{name} not found"
    if head != data.get("head"):
        return f"branch round/{name} is at {head}, the record says {data.get('head')}"
    if git(root, "rev-parse", f"{head}^{{tree}}") != data["tree"]:
        return f"the tested tree {data['tree']} is not the tree of round/{name}"
    chain = [line.split() for line in git(root, "rev-list", "--first-parent", "--reverse", "--parents",
                                          f"{data['base']}..{head}").splitlines()]
    wanted, parent = [member["sha"] for member in data["members"]], data["base"]
    if len(chain) != len(wanted):
        return f"round/{name} is {len(chain)} commit(s) from its base, the record lists {len(wanted)} member(s)"
    for (commit, *parents), sha in zip(chain, wanted):
        if parents != [parent, sha]:
            return f"{commit[:12]} of round/{name} is not the merge of the member at {sha[:12]}"
        parent = commit
    return None


def round_close(root: Path, name: str, recheck: bool = False, commit: bool = True, trailers=()) -> list[str]:
    """Compare the tested tree with main; lines to print. KitError while a difference is not re-checked."""
    root = Path(root).resolve()
    _main_checkout(root, "pk integrate close")
    data = _round(root, name)
    if not data.get("tree"):
        raise KitError(f"round {name} has not passed its combined check")
    forged = _round_forged(root, name, data)
    if forged:
        raise KitError(f"round {name}: {forged}; the record is not what pk integrate start and check wrote")
    waiting = [m["id"] for m in data["members"] if run_argv(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", m["sha"], MAIN], root)[0] != 0]
    if waiting:
        raise KitError(f"round {name}: not merged yet: {', '.join(waiting)} (pk merge <ID> --round {name})")
    light = [m["id"] for m in data["members"] if m["tier"] == "light"]
    differing = [path for path in git(root, "diff", "--name-only", data["tree"], MAIN).splitlines()
                 if not _controller_path(path, light)]
    lines = []
    if differing:
        lines += [f"changed since the tested tree: {path}" for path in differing]
        if not recheck:
            raise KitError("; ".join([*lines, f"re-check them: pk integrate close {name} --recheck runs "
                                              f"{MAIN}'s checks once over the final tree"]))
        checks = gate.load_checks_at(root, MAIN, require=("build", "test", "scan"))
        with gate.heavy(root, checks, f"integrate-close-{name}"):
            trial = Path(tempfile.mkdtemp(prefix="pk-trial-"))
            git(root, "worktree", "add", "--detach", str(trial), MAIN)
            code = gate._limited(root, checks, lambda: gate._with_trial(root, trial, lambda: 0 if (
                gate.prepare_tree_step(root, checks, trial, "integrate", git(trial, "rev-parse", "HEAD"))
                and all(gate._run_commands(step, gate._commands(checks[step]), trial,
                                           timeout=gate.step_limit(checks, step)) for step in SUITE)) else 1))
        if code:
            raise KitError(f"round {name}: the re-check failed on {MAIN}; fix it before anything else merges")
        lines.append(f"re-checked {len(differing)} changed path(s): {MAIN}'s checks pass on the final tree")
    else:
        lines.append(f"round {name}: {MAIN} matches the tested tree {data['tree']}")
    data.update(closed_at=utc_now(), rechecked=differing)
    write_json(_round_path(root, name), data)
    worktree = root / ".worktrees" / f"round-{name}"
    if worktree.is_dir() and not gate._changes(worktree):
        git(root, "worktree", "remove", "--", str(worktree))
        lines.append(f"removed: worktree {worktree} (branch round/{name} is kept: it names the tested tree)")
    if commit:
        sha = tracker.commit_paths(root, [f"program/rounds/{name}.json"], f"chore(program): round {name} closed",
                                   trailers)
        lines.append(f"committed {sha}" if sha else "nothing to commit")
    return lines


# --- pk merge ---------------------------------------------------------------------------

def merge(root: Path, task_id: str, inspected: str | None = None, round_name: str | None = None,
          commit: bool = True, trailers=()) -> list[str]:
    """Land one task: check, merge, record, claims, hand-off, commit. Returns the lines to print (under ten).

    From 0.12.0 the merge holds the lock `pk-merge` (`cost.MERGE_LOCK`) throughout, so `pk cost flush` can refuse
    while a merge runs: cost lines logged meanwhile go to the queue (`pk cost add --queue`), which the merge leaves alone."""
    import threading

    import cost as cost_module
    import lock as lock_module

    with lock_module.held(f"pk merge {task_id}", name=cost_module.MERGE_LOCK, cwd=root,
                          signals=threading.current_thread() is threading.main_thread()):
        return _merge(root, task_id, inspected, round_name, commit, trailers)


def _merge(root: Path, task_id: str, inspected: str | None, round_name: str | None, commit: bool,
           trailers) -> list[str]:
    root = Path(root).resolve()
    branch = f"task/{task_id}"
    sha = gate._branch_head(root, branch)
    _main_checkout(root, "pk merge", touches=_merge_writes(root, branch, task_id))
    stacked = stack.problem(root, task_id, stack.setting(root), sha)
    if stacked:  # 0.15.0: another task's unmerged work never lands under this one
        raise KitError(stacked)
    meta = gate.task_meta(root, task_id)
    tier = meta["tier"] + ("+fast" if meta["fast"] else "")
    problem = rulings_module.rewritten(root) or _accepted_problem(root, task_id, sha, meta["tier"])
    if problem:
        raise KitError(problem)
    refusals, _ = trains.problems(root, task_id, trains.record_at(root, task_id, sha), sha, strict=True)
    if refusals:  # 0.9.0: a train member lands only after the members before it, as they were tested
        raise KitError("; ".join(refusals))
    data = None
    if round_name is not None:
        if meta["tier"] == "full":
            raise KitError(f"{task_id} is full-tier: it merges through its own merge check, never through a round")
        data = _round_member(root, round_name, task_id, sha)
    code, printed, retried = _merge_check(root, branch, inspected, suite=data is None)
    if code != 0 or (data is None and (not printed or printed[-1] != f"OK: {branch} merges into {MAIN} at {sha}")):
        said = f"the merge check did not pass{f' (run twice: {retried})' if retried else ''}"
        raise KitError("; ".join([said, *printed[-6:]]))
    lines = [printed[-1] if data is None else f"round {round_name}: {branch} at {sha} is in the tested tree"]
    if retried:
        lines.insert(0, f"merge check: {retried}; the second run passed")
    message = ["-m", f"Merge {branch} ({tier} tier)"] + [part for line in trailers for part in ("-m", line)]
    lines += _merge_resolving(root, branch, f"refs/heads/{branch}", task_id, message)
    lines.append(f"merged: {branch} into {MAIN} at {git(root, 'rev-parse', 'HEAD')}")
    try:  # 0.7.6 (KF-77): the task is done, so its kept logs of failed gate steps go (a lane's go at its next step)
        removed = keptlogs.remove(Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")), task_id)
        if removed:
            lines.append(f"kept logs: removed {removed} file(s) of {task_id}")
    except (OSError, ValueError, KitError) as exc:
        lines.append(f"kept logs: not removed ({gate._show(exc)})")
    try:  # 0.16.0: nobody works on a merged task, so its listed agents end here
        finished = agents.end_task(root, task_id)
        if finished:
            lines.append(f"agents ended: {', '.join(finished)}")
    except KitError as exc:
        lines.append(f"agents: not ended ({gate._show(exc)})")
    wrote = ["program/HANDOFF.md", ctlstate.STATE_FILE, "program/costs.jsonl", "program/rulings.md",
             "program/lessons.jsonl"]
    problems = []
    if meta["tier"] == "light":
        try:
            status_module.transition(root, task_id, "merged", "controller", note=f"inspected at {sha}",
                                     inspected=sha)
            wrote.append(f"program/status/{task_id}.json")
            lines.append(f"{task_id}: merged (light tier: no QA, nothing evidenced)")
        except KitError as exc:
            problems.append(f"status: {exc}")
    try:  # 0.9.1 (R1559): a finished ad-hoc task's tracking closes here, keeping its note
        if status_module.read(root, task_id)["status"] in ("done", "merged") \
                and ctlstate.close_adhoc(root, task_id, utc_now()[:10]):
            lines.append(f"{task_id}: ad-hoc tracking closed")
    except KitError as exc:
        problems.append(f"ad-hoc tracking: {exc}")
    for gate_id in _gates_naming(root, task_id):
        try:
            gate._write_claims(root, gate_id)
            wrote.append(f"program/claims/{gate_id}")
            lines.append(f"claims: {gate_id} rewritten")
        except KitError as exc:
            problems.append(f"claims of {gate_id}: {exc}")
    if data is not None:
        data["merged"].append(task_id)
        write_json(_round_path(root, round_name), data)
        wrote.append(f"program/rounds/{round_name}.json")
        left = [member["id"] for member in data["members"] if member["id"] not in data["merged"]]
        lines.append(f"round {round_name}: {len(left)} member(s) still to merge ({', '.join(left)})" if left else
                     f"round {round_name}: every member is merged; close it now: pk integrate close {round_name}")
    try:
        lines.append("hand-off: updated" if handoff_module.update(root) else "hand-off: unchanged")
        problems += handoff_module.budget_problems(root)
    except KitError as exc:
        problems.append(f"hand-off: {exc}")
    if commit:
        done = tracker.commit_paths(root, wrote, f"chore(program): {task_id} merged ({tier} tier); hand-off and claims",
                                    trailers)
        lines.append(f"committed {done}" if done else "nothing to commit")
    if problems:  # merged and committed, then the reasons, on both streams (KF-15)
        raise Refusal("; ".join([*lines, *problems]))
    return lines


# --- commands ---------------------------------------------------------------------------

def merge_check(root: Path, task_id: str) -> int:
    """`pk merge check <ID>` (0.6.0, KF-38): whether task/<ID> merges into main without a conflict the kit leaves.

    Run before QA starts (and again when main moves during QA), so a conflict that only `pk merge` would find after
    the acceptance is found while it is still cheap. It merges as `git merge-tree` does, with the resolutions pk merge
    applies (the task's status file, `merge.union_files`); no checkout, no suite, no acceptance needed, nothing
    written. Prints the resolved lines and `OK: task/<ID> merges into main at <sha> without conflicts`, or a
    `FAILED:` line naming the conflicting files (exit 1). With an `e2e` section (0.6.1, F-0630) a line says when main's
    e2e specs changed since the branch left it, so QA knows the merge check will run the e2e step; nothing runs here.
    """
    branch = f"task/{task_id}"
    tip = gate._branch_head(Path(root).resolve(), branch)
    stacked = stack.problem(Path(root).resolve(), task_id, stack.setting(root), tip)
    if stacked:
        gate._out(f"FAILED: stack {stacked}")
        return 1
    sha, resolved, remaining = conflicts.check(Path(root).resolve(), branch)
    for line in resolved:
        gate._out(line)
    try:
        checks = gate.load_checks_at(Path(root).resolve(), MAIN)
    except KitError:
        checks = {}
    for reason in gate.e2e_reasons(Path(root).resolve(), branch, checks, merge=True) if checks.get("e2e") else []:
        gate._out(f"e2e: {reason}; the merge check (pk merge, pk gate merge-check) runs the e2e step")
    tip = gate._branch_head(Path(root).resolve(), branch)
    refusals, notes = trains.problems(Path(root).resolve(), task_id, trains.record_at(root, task_id, tip), tip,
                                      strict=False)
    for note in notes:  # 0.9.0: a train member still waiting for the members before it
        gate._out(f"train: {note}")
    if remaining:
        gate._out(f"FAILED: merge {branch} into {MAIN} at {sha} conflicts in: {', '.join(remaining)}")
        return 1
    if refusals:
        gate._out(f"FAILED: train {'; '.join(refusals)}")
        return 1
    print(f"OK: {branch} merges into {MAIN} at {sha} without conflicts")  # a checked branch name and a sha
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    import lock as lock_module  # a signal while the merge check waits for or holds the heavy lock (0.6.1)

    try:
        return _cmd_merge(args)
    except lock_module.Signalled as exc:
        raise KitError(f"stopped by signal {exc.signum} (the heavy lock is released and the trial merge removed)") \
            from None


def _cmd_merge(args: argparse.Namespace) -> int:
    if args.task_id == "check":
        if args.more is None:
            raise KitError("pk merge check <ID>: name the task whose branch task/<ID> to check against main")
        if args.inspected or args.round or args.no_commit or args.trailer:
            raise KitError("pk merge check takes only the ID: it merges nothing and commits nothing")
        return merge_check(find_root(), args.more)
    if args.more is not None:
        raise KitError(f"pk merge lands one task at a time: one ID, not {args.task_id} and {args.more} "
                       "(pk merge check <ID> checks one against main)")
    print("\n".join(merge(find_root(), args.task_id, inspected=args.inspected, round_name=args.round,
                          commit=not args.no_commit, trailers=args.trailer)))
    return 0


def cmd_integrate(args: argparse.Namespace) -> int:
    action = getattr(args, "integrate_action", None)
    root = find_root()
    if action == "start":
        print(round_start(root, args.name, args.task_ids))
    elif action == "check":
        return round_check(root, args.name)
    elif action == "close":
        print("\n".join(round_close(root, args.name, recheck=args.recheck, commit=not args.no_commit,
                                    trailers=args.trailer)))
    else:
        raise KitError("integrate needs an action: start, check or close")
    return 0


def _configure_merge(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("task_id", metavar="ID", help="the one task to land; its branch is task/<ID>; or the word "
                                                      "check, then the ID: pk merge check <ID> only tries the merge")
    parser.add_argument("more", metavar="CHECKED_ID", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--inspected", metavar="SHA", help="light tier: the branch tip whose diff you read")
    parser.add_argument("--round", metavar="NAME", help="the integration round whose combined check covers it")
    parser.add_argument("--no-commit", action="store_true", dest="no_commit",
                        help="leave the bookkeeping files uncommitted")
    parser.add_argument("--trailer", action="append", default=[], metavar="LINE",
                        help="a line to end the merge and bookkeeping commit messages with: your attribution line")


def _configure_integrate(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="integrate_action", metavar="action", parser_class=type(parser))
    starter = actions.add_parser("start", help="merge accepted branches onto round/<NAME> for one combined check")
    starter.add_argument("name", metavar="NAME")
    starter.add_argument("task_ids", metavar="ID", nargs="+")
    actions.add_parser("check", help="run main's checks once on the combined tree").add_argument("name", metavar="NAME")
    closer = actions.add_parser("close", help="compare the tested tree with main after the merges")
    closer.add_argument("name", metavar="NAME")
    closer.add_argument("--recheck", action="store_true", help="run main's checks over the final tree")
    closer.add_argument("--no-commit", action="store_true", dest="no_commit")
    closer.add_argument("--trailer", action="append", default=[], metavar="LINE")


def register(add_command) -> None:
    add_command("merge", cmd_merge, help="land one task: merge check, merge, claims, hand-off and one commit",
                configure=_configure_merge)
    add_command("integrate", cmd_integrate, help="integration rounds: start, check, close",
                configure=_configure_integrate)

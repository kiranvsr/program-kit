#!/usr/bin/env python3
"""The late-work rule: what a task branch may add after the commit QA reviewed (standard library only).

A results record binds the work to one commit, its `head`. After that commit a branch may add only what the kit
writes for the task: its status file and, under `program/evidence/<ID>/`, the pointer `latest.json`, the
implementer's `report.md`, and records directly in `results/`, `acceptance/` and (0.5.3) `plants/`. Anything else
(a producer's side file of extra planted-bug verdicts, a test, a fix) is work nobody reviewed.

`pk merge` has always refused such a tip. From 0.5.3 the same check runs at the first step that can see the file:
`pk evidence accept`, `pk status set <ID> done` and, before its long run, `pk gate handback`, so a file merge would
refuse is reported where it is still cheap to fix (F-0403 in the program this came from: a side file of extra
planted-bug verdicts was refused only at the merge, after QA had accepted). Planted bugs judged after the gate are
recorded by `pk gate plants`, as kit records bound to the gate record, never in a file of the producer's.

From 0.15.0 a project may let QA read a branch at its hand-back, while the gate runs (`early_review: true` in main's
checks.yaml). The gate's record then lands after the review, so with the setting on `pk evidence accept` also refuses
an accepting record until the gate's own is committed on the branch and passes and the controller has moved the task to
review (`early_acceptance_problem`), and `pk evidence bind` holds QA to the commit its acceptance names.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import conflicts
import store
from common import KitError, PRIMARY_BRANCH, git, main_section

MAIN = PRIMARY_BRANCH
OWN_FOLDERS = ("results/", "acceptance/", f"{store.PLANTS}/")


def own_path(path: str, task_id: str) -> bool:
    """Whether `path` is one the kit writes for the task after its review: all a branch may add then.

    The status file, and under `program/evidence/<ID>/` the pointer `latest.json`, a record name
    (`<utc>-<sha256[:12]>.json`) directly in `results/`, `acceptance/` or `plants/`, and the implementer's
    `report.md`. Anything else (`produce.py`, a `conftest.py`, a test file, a side file of planted-bug verdicts, in
    those folders too) is work.
    """
    folder = f"program/evidence/{task_id}/"
    if path.startswith(tuple(folder + sub for sub in OWN_FOLDERS)):
        try:  # only a record's own name, directly in its folder; its bytes: store.integrity
            store.check_rel(path)
        except KitError:
            return False
        return True
    return path in (f"program/status/{task_id}.json", f"{folder}latest.json", f"{folder}report.md")


def allowed(task_id: str) -> str:
    """The sentence naming what a branch may add after the reviewed commit."""
    return (f"after the commit QA reviews, a branch adds only its status file and, under program/evidence/{task_id}/, "
            f"latest.json, report.md and records directly in results/, acceptance/ and plants/ (planted bugs judged "
            f"after the gate are recorded with pk gate plants {task_id} --branch task/{task_id}, never in a file of "
            f"the producer's)")


def again(task_id: str) -> str:
    return (f"re-run the hand-back gate so a new results record names the tip, and have QA review and accept "
            f"that record (pk worktree review {task_id})")


def _names(root: Path, *args: str) -> list[str]:
    raw = subprocess.run(["git", "-C", str(root), *args, "--name-only", "--no-renames", "-z"],
                         capture_output=True)
    if raw.returncode != 0:
        raise KitError(f"git {' '.join(args)} failed: {raw.stderr.decode('utf-8', 'replace').strip()}")
    return [name for name in raw.stdout.decode("utf-8", "surrogateescape").split("\0") if name]


def _commit_exists(root: Path, ref: str) -> bool:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          capture_output=True).returncode == 0


def _commits(root: Path, head: str, sha: str) -> list[list[str]]:
    """[commit, *parents] of every commit of `head..sha` that is not on main (all of them without a main)."""
    span = ["rev-list", "--parents", f"{head}..{sha}"] + (["--not", MAIN] if _commit_exists(root, MAIN) else [])
    return [line.split() for line in git(root, *span).splitlines()]


def _late_paths(root: Path, task_id: str, commit: str, parents: list[str]) -> tuple[list[str], str] | str:
    """(late paths, how the commit is described) of one commit, or a refusal string when it cannot be checked."""
    if len(parents) == 1:
        return ([path for path in _names(root, "diff-tree", "-r", "--no-commit-id", commit)
                 if not own_path(path, task_id)], "was committed after")
    if len(parents) == 2:
        # a conflict: the tree merge-tree still writes holds the conflict markers, so it differs
        tree, staged = conflicts.merge_tree(root, *parents)
        if tree is None:
            return "cannot re-derive"
        late = [path for path in _names(root, "diff", tree, commit) if not own_path(path, task_id)]
        return (_union_resolved(root, commit, parents, late, staged),
                "is a merge that is not what git makes of its two parents; it was made after")
    return ["(a merge of more than two parents)"], "was made after"


def _union_resolved(root: Path, commit: str, parents: list[str], late: list[str], staged: dict) -> list[str]:
    """`late` without the conflicted files of `merge.union_files` (main's checks.yaml) that the merge `commit`
    resolved exactly as the kit resolves them, the line union of its two parents (0.6.0, KF-38)."""
    conflicted = [path for path in late if path in staged]
    if not conflicted:
        return late
    union = conflicts.union_files(root, MAIN) if _commit_exists(root, MAIN) else []
    if not union:
        return late
    kept = []
    for path in late:
        if path in conflicted:
            content, _ = conflicts.resolution(root, path, staged[path], parents[1], None, union)
            made = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{commit}:{path}"], capture_output=True)
            if content is not None and made.returncode == 0 and made.stdout == content:
                continue
        kept.append(path)
    return kept


def late_work(root, task_id: str, head: str, sha: str = "HEAD") -> str | None:
    """Why the commits after the reviewed commit `head` stop the tip `sha` from landing, or None.

    Every commit of `head..sha` that is not on main is looked at. A commit with one parent may change only the
    task's own evidence and status files. A merge commit must be what git makes of its two parents (outside
    those same files): a merge that carries an edit of its own, or a conflict resolved by hand, is work nobody
    reviewed. A conflict in a file of `merge.union_files` resolved as its line union is what the kit's own merge
    makes, and is not late work (0.6.0).
    """
    root = Path(root)
    for commit, *parents in _commits(root, head, sha):
        found = _late_paths(root, task_id, commit, parents)
        if isinstance(found, str):
            return (f"{task_id}: cannot re-derive the merge commit {commit[:12]} made after the reviewed commit "
                    f"{head[:12]} (git merge-tree --write-tree needs git 2.38 or later); {again(task_id)}")
        late, what = found
        if late:
            return (f"{task_id}: {commit[:12]} {what} the reviewed commit {head[:12]} and changes "
                    f"{', '.join(late)}: {allowed(task_id)}; {again(task_id)}")
    return None


def source_problem(root, task_id: str, head: str, source: str) -> str | None:
    """Why an acceptance's `source` commit cannot stand for the reviewed commit `head`, or None (0.5.5, KF-28).

    `source` is `head` itself, or a later commit of its branch (a descendant) whose commits after `head` change only
    what this module allows late: the status file and, under `program/evidence/<ID>/`, `latest.json`, `report.md`
    and records directly in `results/`, `acceptance/` and `plants/` (and clean merges of main). QA reviewing at the
    commit that added the implementer's report reviews the same work: the program this came from had acceptances
    refused for naming that commit (AH-0067, AH-0074). Anything else after `head` is unreviewed work, as for merge.
    """
    if source == head:
        return None
    root = Path(root)
    if not _commit_exists(root, source):
        return f"{source} is not a commit here"
    ancestor = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", head, source],
                              capture_output=True).returncode == 0
    if not ancestor:
        return f"{source[:12]} does not come after the reviewed commit {head[:12]}"
    return late_work(root, task_id, head, source)


def late_plants(root, task_id: str, head: str, sha: str = "HEAD") -> list[str]:
    """The `plants/` record paths the commits of `head..sha` (not on main) added."""
    root = Path(root)
    prefix = f"{store.BASE}/{task_id}/{store.PLANTS}/"
    found: list[str] = []
    for commit, *parents in _commits(root, head, sha):
        if len(parents) != 1:
            continue
        for path in _names(root, "diff-tree", "-r", "--no-commit-id", "--diff-filter=A", commit):
            if path.startswith(prefix) and own_path(path, task_id) and path not in found:
                found.append(path)
    return sorted(found)


def uncommitted(root, task_id: str) -> list[str]:
    """Uncommitted paths under the task's evidence folder that the kit does not write (merge would refuse them)."""
    folder = f"program/evidence/{task_id}/"
    raw = subprocess.run(["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--",
                          folder], capture_output=True)
    if raw.returncode != 0:
        return []
    fields = raw.stdout.decode("utf-8", "surrogateescape").split("\0")
    paths, index = [], 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if not entry:
            continue
        if entry[0] in "RC" or entry[1] in "RC":
            index += 1  # the rename's source path
        path = entry[3:]
        if not own_path(path, task_id) and path not in paths:
            paths.append(path)
    return sorted(paths)


def early_problem(root, task_id: str, head: str, step: str) -> str | None:
    """What `pk merge` would refuse in the checkout at `root`, reported at `step` (accept, done or the gate), or None.

    The committed late work after the reviewed commit `head`, then uncommitted files under the task's evidence
    folder that the kit does not write. A `head` that is not a commit here cannot be checked and is left to the
    checks that bind the record to its commit.
    """
    root = Path(root)
    if not _commit_exists(root, head):
        return None
    late = late_work(root, task_id, head)
    if late:
        return f"{step}: {late} (pk merge refuses this tip; it is reported here so it is fixed before the merge)"
    loose = uncommitted(root, task_id)
    if loose:
        return (f"{step}: {task_id}: {', '.join(loose)} under program/evidence/{task_id}/ is not a file the kit "
                f"writes, and pk merge refuses it after the reviewed commit {head[:12]}: {allowed(task_id)}")
    return None


# --- early review (0.15.0) -------------------------------------------------------------

def parse_early_review(value) -> bool:
    """`early_review` of checks.yaml: true lets QA start at the hand-back, while the gate runs; absent means false."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise KitError("checks.yaml: early_review must be true or false")
    return value


def early_review(root) -> bool:
    """Whether main's committed checks.yaml turns early review on."""
    return bool(main_section(root, "early_review"))


def early_acceptance_problem(root, task_id: str, digest: str, record: dict) -> str | None:
    """Why an accepting record may not be appended yet when `early_review` is on, or None; None at once when it is off.

    `pk evidence accept` reads the task worktree, where a gate that is still running (or failed in a later step) may
    have left a record. So the record it binds (`digest`) must be the one committed at HEAD, it must pass the
    hand-back gate's rules, and the task must be in review, which the controller sets once the gate's last line is OK.
    """
    if not early_review(root):
        return None
    import evidence  # late: evidence imports this module
    import status  # late: status imports evidence

    wait = "an early review ends as findings, not as an acceptance, until the gate has passed"
    entry = store.read_pointer(root, task_id, "HEAD").get("results")
    if entry is None or entry["digest"] != digest:
        return (f"{task_id}: the latest results record {digest[:12]} is not committed on the branch, so no gate has "
                f"passed on it as far as the branch says; {wait}")
    problems = evidence.gate_problems(record, task_id, root=root)
    if problems:
        return f"{task_id}: the latest results record {digest[:12]} is not a passing record: {problems[0]}; {wait}"
    state = status.read(Path(root), task_id)["status"]
    if state not in ("review", "done"):
        return (f"{task_id} is {state}, not in review: the controller moves it (pk status set {task_id} review) when "
                f"the hand-back gate has passed; {wait}")
    return None


def review_state(root, task_id: str, commit: str) -> str:
    """One line for a reviewer at `commit` when `early_review` is on: whether a passing gate record stands for it."""
    import evidence  # late: evidence imports this module

    try:
        entry = store.read_pointer(root, task_id, commit).get("results")
        record = store.load(root, entry["path"], entry["digest"], commit) if entry else None
        if record is not None and not evidence.gate_problems(record, task_id, root=root) \
                and source_problem(root, task_id, record["head"], commit) is None:
            return f"the gate's record {entry['digest'][:12]} stands for this commit"
    except KitError:
        pass
    return ("no passing gate record stands for this commit yet: read and report findings; do not accept, and write "
            "nothing in the task worktree while the gate runs")

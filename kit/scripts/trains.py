#!/usr/bin/env python3
"""Gate trains (program-kit 0.9.0): the merge order a train member's record binds (standard library only).

`pk gate train ID1 ID2 ...` (and `pk remote gate --train ID1 ID2 ...`) builds one tree, main with every member merged
in order, runs the shared steps (build, compile check, the test step, scans) on it once, then each member's PLAN
commands and producer in the member's own worktree. Each member's results record names the train in its
`gate_run.train`: the train's id, its members in order with their heads, the member's position, the main commit and
the tree object the shared steps ran on.

That record vouches for the member only when the members before it land first, as they were in the train. So:
- `pk merge <ID>` refuses a member until every earlier member is merged in order: its train head is an ancestor of
  main and main's pointer for it names a results record of that head (a member that changed after the train and
  merged so is not the member that was tested);
- `pk evidence accept` and `pk merge check` refuse only an order that can no longer hold (an earlier member merged at
  another head); an earlier member that is still to merge is a note, so review of the members runs side by side;
- all three refuse a member whose branch moved after the train: a commit after the record's head that is a merge
  (late work by `latework` covers the rest).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import store
from common import KitError, PRIMARY_BRANCH, git

MAIN_REF = f"refs/heads/{PRIMARY_BRANCH}"
PREFIX = "T-"


def train_id(main: str, members: list[tuple[str, str]]) -> str:
    """`T-<12 hex>`: the sha256 of the main commit and the members in order with their heads."""
    text = json.dumps([main, [list(member) for member in members]], separators=(",", ":"))
    return PREFIX + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def context(train: str, members: list[tuple[str, str]], position: int, main: str, tree: str) -> dict:
    """The `gate_run.train` of the member at `position` (1-based)."""
    return {"id": train, "members": [{"task_id": task_id, "head": head} for task_id, head in members],
            "position": position, "main": main, "tree": tree}


def of(record: dict | None) -> dict | None:
    """The train a results record names, or None."""
    run = record.get("gate_run") if isinstance(record, dict) else None
    train = run.get("train") if isinstance(run, dict) else None
    return train if isinstance(train, dict) else None


def _ok(root: Path, *argv: str) -> bool:
    return subprocess.run(["git", "-C", str(root), *argv], capture_output=True).returncode == 0


def _main_head_of(root: Path, task_id: str, ref: str) -> str | None:
    """The head of the results record `ref`'s pointer names for `task_id`, or None (no pointer, or no results)."""
    try:
        text = git(root, "show", f"{ref}:{store.pointer_path(task_id)}")
    except KitError:
        return None
    try:
        entry = store.pointer_from_text(text, task_id, store.pointer_path(task_id)).get("results")
    except KitError:
        return None
    return entry.get("head") if isinstance(entry, dict) else None


def earlier(root, train: dict, ref: str = MAIN_REF) -> tuple[list[str], list[str]]:
    """(earlier members still to merge, earlier members merged out of order), each as a line, for the member at the
    train's position, judged on `ref` (main)."""
    root = Path(root)
    pending, broken = [], []
    for member in train["members"][:train["position"] - 1]:
        task_id, head = member["task_id"], member["head"]
        merged = _ok(root, "merge-base", "--is-ancestor", head, ref)
        landed = _main_head_of(root, task_id, ref)
        if merged and landed == head:
            continue
        if landed is None and not merged:
            pending.append(f"{task_id} at {head[:12]}")
        else:
            said = f"merged with its record of {landed[:12]}" if landed else "in main without its train record"
            broken.append(f"{task_id} was tested at {head[:12]} but is {said}")
    return pending, broken


def moved(root, task_id: str, head: str, tip: str) -> str | None:
    """Why a member's branch moved after its train record's head, or None: a merge commit after it (main merged in,
    or anything else) changes the tree the train tested. Late work of one parent is `latework`'s to judge."""
    try:
        listing = git(Path(root), "rev-list", "--parents", f"{head}..{tip}")
    except KitError as exc:
        return f"{task_id}: cannot read its branch after {head[:12]}: {exc}"
    merges = [line.split()[0] for line in listing.splitlines() if len(line.split()) > 2]
    if merges:
        return (f"{task_id}: its branch moved after its train record's head {head[:12]} (merge commit "
                f"{merges[0][:12]}); the train tested another tree, so gate it again alone: pk gate handback "
                f"{task_id} --branch task/{task_id}")
    return None


def problems(root, task_id: str, record: dict, tip: str, strict: bool, ref: str = MAIN_REF) -> tuple[list[str], list[str]]:
    """(refusals, notes) for a member's train record at the branch tip `tip`.

    `strict` (pk merge): every earlier member must be merged in order. Otherwise (pk evidence accept, pk merge
    check) an earlier member still to merge is a note. Both refuse an order that can no longer hold and a branch
    that moved. A record that names no train gives ([], [])."""
    train = of(record)
    if train is None:
        return [], []
    label = f"train {train['id']} (member {train['position']} of {len(train['members'])})"
    mine = train["members"][train["position"] - 1]
    if mine != {"task_id": task_id, "head": record.get("head")}:
        return [f"{task_id}: {label} does not name {task_id} at its record's head"], []
    refusals, notes = [], []
    pending, broken = earlier(root, train, ref)
    order = ", ".join(member["task_id"] for member in train["members"])
    for line in broken:
        refusals.append(f"{task_id}: {label}: {line}; members merge in train order ({order}), so gate {task_id} "
                        f"again alone: pk gate handback {task_id} --branch task/{task_id}")
    if pending:
        said = f"{task_id}: {label}: merge {', '.join(pending)} first (members merge in train order: {order})"
        (refusals if strict else notes).append(said)
    went = moved(root, task_id, record["head"], tip)
    if went:
        refusals.append(went)
    return refusals, notes


def record_at(root, task_id: str, ref: str) -> dict | None:
    """The results record the task's pointer at `ref` names, or None when there is none or it does not read."""
    root = Path(root)
    try:
        text = git(root, "show", f"{ref}:{store.pointer_path(task_id)}")
        entry = store.pointer_from_text(text, task_id, store.pointer_path(task_id)).get("results")
        if entry is None:
            return None
        raw = subprocess.run(["git", "-C", str(root), "show", f"{ref}:{entry['path']}"], capture_output=True)
        if raw.returncode != 0:
            return None
        return store.parse(entry["path"], raw.stdout, entry["digest"])
    except KitError:
        return None

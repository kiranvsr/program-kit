#!/usr/bin/env python3
"""`pk review`: help for the reviewers of a task (standard library only).

`blind <ID>` gives spec QA a tree for its blind phase 1 (KF-84): a detached worktree of main,
`<root>/.worktrees/<id lowercased>-blind`, in which the lens and challenger reports of the task are deleted
(`git rm`, never committed, so the deletions live in that tree alone). Spec QA must write its findings before it
reads any report; the tree makes that structural instead of a promise. A tripwire then reads every regular file
under `program/` of the tree for a verdict marker at the start of a line; a copy of a report anywhere else in the
docs (a pasted copy, a committed scratch report) makes the command refuse, remove the tree and name the file.
Markers are never widened to make a refusal go away: find how the text got there.

`blind <ID> --remove` removes the tree. It refuses when the tree holds any change beyond the deletions the blind
step made (a modified, added or further deleted file), the deletions themselves not counting. Git-ignored files
inside the tree are not seen by that check and go with it, so notes belong outside the tree.

A tripwire refusal is printed on stdout as `FAILED: ...` with exit 1; every other refusal is the usual `error:`.
"""
from __future__ import annotations

import argparse
import fnmatch
import os
from pathlib import Path

import keptlogs
import register as register_module
from common import KitError, PRIMARY_BRANCH, find_root, git, read_json, write_json

VERDICT_FILES = ("lens-*.md", "challenge*.md")  # under program/tasks/<ID>/
VERDICT_MARKERS = ("# Lens report:", "# Challenger report:")  # at the start of a line
MAX_BYTES = 1_048_576
RECORD = "blind.json"
MAIN_REF = f"refs/heads/{PRIMARY_BRANCH}"  # the branch: a tag named main must not stand in for it


class TripwireRefusal(KitError):
    """Verdict text sits in the blind tree; `str()` is the refusal without its `FAILED: ` prefix."""


def tripwire(tree: Path, markers=VERDICT_MARKERS) -> list[str]:
    """The paths (relative to `tree`, sorted) of files under `program/` that hold a marker at a line start.

    Regular files only and symlinks never followed; a file over MAX_BYTES or not UTF-8 is skipped.
    """
    tree = Path(tree)
    found = []
    for folder, dirs, names in os.walk(tree / "program", followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(folder, d))]
        for name in names:
            path = Path(folder, name)
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
                    continue
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if any(line.startswith(tuple(markers)) for line in text.splitlines()):
                found.append(path.relative_to(tree).as_posix())
    return sorted(found)


def _tree(root: Path, task_id: str) -> Path:
    return Path(root) / ".worktrees" / f"{task_id.lower()}-blind"


def _record(root: Path, task_id: str) -> Path:
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return keptlogs.folder(common, task_id) / RECORD


def _status(tree: Path) -> set[str]:
    return {line for line in git(tree, "status", "--porcelain", "-z", "--untracked-files=all").split("\0") if line}


def blind(root: Path, task_id: str) -> Path:
    """Create the blind tree of `task_id` and return its path; refuses (and leaves nothing) otherwise."""
    root = Path(root).resolve()
    if not register_module.is_task_id(root, task_id):
        raise KitError(f"{task_id!r} is not a task id")
    path = _tree(root, task_id)
    if os.path.lexists(path):
        raise KitError(f"{path} already exists; remove it with `pk review blind {task_id} --remove`")
    git(root, "worktree", "add", "--detach", str(path), MAIN_REF)
    try:
        listed = git(path, "ls-files", "-z", "--", f"program/tasks/{task_id}").split("\0")
        prefix = f"program/tasks/{task_id}/"
        dropped = sorted(p for p in listed if p.startswith(prefix) and "/" not in p[len(prefix):]
                         and any(fnmatch.fnmatchcase(p[len(prefix):], pat) for pat in VERDICT_FILES))
        for name in dropped:
            git(path, "rm", "-q", "--", name)
        write_json(_record(root, task_id), {"task": task_id, "deleted": dropped})
        hits = tripwire(path)
    except BaseException:
        try:
            git(root, "worktree", "remove", "--force", str(path))
            _record(root, task_id).unlink(missing_ok=True)
        except (KitError, OSError):
            pass  # the original error is the one to report
        raise
    if hits:
        remove_blind(root, task_id)
        _record(root, task_id).unlink(missing_ok=True)
        raise TripwireRefusal(f"verdict text in the blind tree: {', '.join(hits)}; find how it got there (a copy into the "
                       "docs, a committed scratch report) rather than widening the markers")
    return path


def remove_blind(root: Path, task_id: str) -> None:
    """Remove the blind tree; refuses a change beyond the deletions the blind step made."""
    root = Path(root).resolve()
    path = _tree(root, task_id)
    if not register_module.is_task_id(root, task_id):
        raise KitError(f"{task_id!r} is not a task id")
    if not os.path.lexists(path):
        raise KitError(f"{path} does not exist")
    try:
        deleted = read_json(_record(root, task_id))["deleted"]
    except (OSError, KeyError, TypeError, ValueError):
        deleted = []
    extra = sorted(line for line in _status(path) - {f"D  {name}" for name in deleted})
    if extra:
        raise KitError(f"{path} holds changes of its own: {'; '.join(extra)}; keep or remove them first")
    git(root, "worktree", "remove", "--force", str(path))  # forced only because its own deletions are staged
    try:
        _record(root, task_id).unlink()
    except OSError:
        pass


def cmd_review(args: argparse.Namespace) -> int:
    action = getattr(args, "review_action", None)
    if action != "blind":
        raise KitError("review needs an action: blind")
    root = find_root()
    if args.remove:
        remove_blind(root, args.task_id)
        print(f"removed blind tree: {_tree(root, args.task_id)}")
    else:
        try:
            print(f"blind tree: {blind(root, args.task_id)}")
        except TripwireRefusal as refusal:
            print(f"FAILED: {refusal}")
            return 1
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="review_action", metavar="action", parser_class=type(parser))
    blinder = actions.add_parser("blind", help="a tree of main without the task's lens and challenger reports, "
                                               "for spec QA phase 1")
    blinder.add_argument("task_id", metavar="ID")
    blinder.add_argument("--remove", action="store_true", help="remove the blind tree")


def register(add_command) -> None:
    add_command("review", cmd_review, help="reviewer helpers: blind", configure=_configure)

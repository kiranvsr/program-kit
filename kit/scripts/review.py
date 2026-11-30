#!/usr/bin/env python3
"""`pk review`: help for the reviewers of a task (standard library only).

`blind <ID>` gives spec QA a tree for its blind phase 1 (KF-84): a detached worktree of main,
`<root>/.worktrees/<id lowercased>-blind`, in which the lens and challenger reports of the task are deleted
(`git rm`, never committed, so the deletions live in that tree alone). Spec QA must write its findings before it
reads any report; the tree removes the reports from what spec QA can see by accident, while the SPEC and PLAN under review are read from the controller's checkout and `review.md` is written outside the tree. A tripwire then reads every regular file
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
import hashlib
import json
import os
import string
from pathlib import Path

import keptlogs
import register as register_module
from common import KitError, PRIMARY_BRANCH, find_root, git, read_json, write_json

VERDICT_FILES = ("lens-*.md", "challenge*.md")  # under program/tasks/<ID>/
VERDICT_MARKERS = ("# Lens report:", "# Challenger report:")  # at the start of a line
MAX_BYTES = 1_048_576
RECORD = "blind.json"
OPTIONS_KEY = "options-key.json"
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


def parse_options(text: str) -> dict[str, list[str]]:
    """`## <point>` headings, each with `- <option>` lines; a duplicate point or any other text is refused."""
    points: dict[str, list[str]] = {}
    current = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if line.startswith("## "):
            current = line[3:].strip()
            if not current or current in points:
                raise KitError(f"line {number}: empty or duplicate point {current!r}")
            points[current] = []
        elif line.startswith("- ") and current is not None and line[2:].strip():
            points[current].append(line[2:].strip())
        else:
            raise KitError(f"line {number}: expected '## <point>' or '- <option>', got {line!r}")
    return points


def merge(task_id: str, author: dict, challenger: dict) -> tuple[str, dict]:
    """The merged options as markdown, and the key `{point: {label: author | challenger | both}}`.

    Labels follow a hash of the task, point and text, so neither source order nor file shows in them.
    """
    names = list(author) + [p for p in challenger if p not in author]
    lines, key = [], {}
    for point in names:
        source: dict[str, str] = {}
        for who, options in (("author", author), ("challenger", challenger)):
            for text in options.get(point, []):
                seen = source.get(text)  # `both` only when the other side has the same text, never a repeat in one
                source[text] = who if seen in (None, who) else "both"
        ordered = sorted(source, key=lambda t: hashlib.sha256(f"{task_id}\0{point}\0{t}".encode()).hexdigest())
        if len(ordered) > len(string.ascii_uppercase):
            raise KitError(f"point {point!r} has more than {len(string.ascii_uppercase)} options")
        key[point] = {string.ascii_uppercase[i]: source[t] for i, t in enumerate(ordered)}
        lines.append(f"## {point}")
        lines.extend(f"- {string.ascii_uppercase[i]}: {t}" for i, t in enumerate(ordered))
        lines.append("")
    return "\n".join(lines), key


def _options_key(root: Path, task_id: str) -> Path:
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return keptlogs.folder(common, task_id) / OPTIONS_KEY


def _read_options(path: str) -> dict[str, list[str]]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise KitError(f"cannot read {path}: {exc}") from exc
    try:
        return parse_options(text)
    except KitError as exc:
        raise KitError(f"{path}: {exc}") from exc


def cmd_options(args: argparse.Namespace) -> int:
    root = find_root()
    if not register_module.is_task_id(root, args.task_id):
        raise KitError(f"{args.task_id!r} is not a task id")
    keyfile = _options_key(root, args.task_id)
    if args.reveal:
        if not keyfile.is_file():
            print(f"no options key for {args.task_id}")
        else:
            print(json.dumps(read_json(keyfile), indent=2))
        return 0
    if not (args.author and args.challenger):
        raise KitError("options needs --author FILE and --challenger FILE, or --reveal")
    markdown, key = merge(args.task_id, _read_options(args.author), _read_options(args.challenger))
    write_json(keyfile, key)
    print(markdown)
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    action = getattr(args, "review_action", None)
    if action == "options":
        return cmd_options(args)
    if action != "blind":
        raise KitError("review needs an action: blind, options")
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
    opts = actions.add_parser("options", help="merge the author's and challenger's options, anonymised")
    opts.add_argument("task_id", metavar="ID")
    opts.add_argument("--author", metavar="FILE")
    opts.add_argument("--challenger", metavar="FILE")
    opts.add_argument("--reveal", action="store_true", help="print the key of the last merge")


def register(add_command) -> None:
    add_command("review", cmd_review, help="reviewer helpers: blind, options", configure=_configure)

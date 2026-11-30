#!/usr/bin/env python3
"""The lessons register (0.8.0, KF-81): short, evidence-backed lessons the controller reads into dispatches.

`program/lessons.jsonl` is append-only, one JSON object per line: a lesson (`id`, `at`, `areas`, `roles`, `cue`,
`lesson`, `evidence`, `confidence`) or a retirement (`retire`, `ruling`, `at`). A lesson is active until a
retirement names it. Every lesson cites evidence that exists in this repository: a ruling (R<n>), a follow-up
(F-<n>) or a commit (7 to 40 hex characters), so a lesson is never an opinion without a source.

    pk lesson add --area A[,A] --role R[,R] --cue T --lesson T --evidence E[,E] [--confidence C]
    pk lesson retire L-n --ruling R<n>
    pk lesson list [--all]
    pk lesson for <ID> --role R [--paths P,...]

An area is a path or directory (`kit/scripts` or `kit/scripts/`, matched at a `/` boundary) or `*` for every task; a role is one of `cost.ROLES` or `*`. `for` prints
the active lessons whose area matches a path of the task and whose roles name the role, newest first, at most SHOWN.
A task's paths are the backticked paths of its SPEC's `## Scope In` and `## Module Placement`, else its fast-path
BRIEF's `## Scope`; a task with none gets only the `*` lessons.

The controller is the only writer: every add or retire rewrites the whole file through a temp file and os.replace,
never in place, so two writers at once could lose a line. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import cost
import ctlstate
import rulings
import status
from common import KitError, find_root, git, read_text, utc_now, write_text

LESSON_FILE = "program/lessons.jsonl"
CONFIDENCE = ("high", "medium", "low")
SHOWN = 12
CUE_MAX = 120
LESSON_MAX = 400
ANY = "*"
_RULING = re.compile(r"R(\d+)")
_FOLLOWUP = re.compile(r"F-(\d+)")
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_LESSON_KEYS = ("id", "roles", "areas", "cue", "lesson", "confidence", "evidence")
_RETIRE_KEYS = ("retire", "ruling")
_LESSON_ID = re.compile(r"L-\d{4,}")


def _lines(root: Path) -> list[dict]:
    path = Path(root) / LESSON_FILE
    if not path.exists():
        return []
    found = []
    for number, line in enumerate(read_text(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise KitError(f"{LESSON_FILE} line {number}: not JSON: {exc}") from exc
        if not isinstance(record, dict) or not ("id" in record or "retire" in record):
            raise KitError(f"{LESSON_FILE} line {number}: not a lesson or a retirement")
        keys = _RETIRE_KEYS if "retire" in record else _LESSON_KEYS
        missing = [key for key in keys if key not in record]
        if missing:
            raise KitError(f"{LESSON_FILE} line {number}: missing {', '.join(missing)}")
        found.append(record)
    return found


def _append(root: Path, records: list[dict], record: dict) -> None:
    text = "".join(json.dumps(item, sort_keys=True) + "\n" for item in records + [record])
    write_text(Path(root) / LESSON_FILE, text)


def _text(value: str, what: str, limit: int | None = None) -> str:
    value = str(value)
    if not value.strip() or "\n" in value or "\r" in value:
        raise KitError(f"{what} must be one non-empty line")
    value = " ".join(value.split())
    if limit and len(value) > limit:
        raise KitError(f"{what} is {len(value)} characters; at most {limit}, so it reads in a dispatch")
    return value


def _check_evidence(root: Path, item: str) -> str:
    item = item.strip()
    ruling, followup = _RULING.fullmatch(item), _FOLLOWUP.fullmatch(item)
    if ruling and rulings.block(root, int(ruling.group(1))) is not None:
        return item
    if followup:
        state = ctlstate.load(root)
        if any(entry["id"] == item for entry in state["followups"] + state["closed_followups"]):
            return item
    elif _COMMIT.fullmatch(item):
        try:
            git(root, "cat-file", "-e", f"{item}^{{commit}}")
            return item
        except KitError:
            pass
    raise KitError(f"evidence {item}: not a ruling, follow-up or commit of this repository")


def _role(value: str, lens_ok: bool = True) -> str:
    role = value.strip() if value.strip() == ANY else cost.canonical_role(value)
    if role != ANY and role not in cost.ROLES:
        raise KitError(f"role {value!r} is not one of {', '.join(cost.ROLES)} (or {ANY})")
    if role == "lens" and not lens_ok:
        raise KitError("role lens: a lens reviewer's dispatch carries no Lessons:, so a lesson for it is never read")
    return role


def _roles(values: list[str]) -> list[str]:
    found = []
    for value in values:
        role = _role(value, lens_ok=False)
        if role not in found:
            found.append(role)
    return found


def add(root: Path, *, areas: list[str], roles: list[str], cue: str, lesson: str, evidence: list[str],
        confidence: str = "medium") -> dict:
    """Append one lesson and return it; nothing is written on a refusal."""
    areas = list(dict.fromkeys(a.strip() for a in areas if a.strip()))
    if not areas:
        raise KitError("a lesson needs at least one area (a path prefix, or * for every task)")
    found_roles = _roles([r for r in roles if r.strip()])
    if not found_roles:
        raise KitError("a lesson needs at least one role")
    if confidence not in CONFIDENCE:
        raise KitError(f"confidence {confidence!r} is not one of {', '.join(CONFIDENCE)}")
    cue = _text(cue, "the cue", CUE_MAX)
    lesson = _text(lesson, "the lesson", LESSON_MAX)
    proofs = [_check_evidence(root, item) for item in evidence if item.strip()]
    if not proofs:
        raise KitError("a lesson needs evidence: a ruling (R<n>), a follow-up (F-<n>) or a commit")
    records = _lines(root)
    number = 1 + max((int(r["id"][2:]) for r in records if "id" in r and _LESSON_ID.fullmatch(str(r["id"]))),
                     default=0)
    record = {"id": f"L-{number:04d}", "at": utc_now(), "areas": areas, "roles": found_roles, "cue": cue,
              "lesson": lesson, "evidence": proofs, "confidence": confidence}
    _append(root, records, record)
    return record


def retire(root: Path, lesson_id: str, ruling: str) -> dict:
    """Retire an active lesson by a ruling that exists; returns the retirement record."""
    match = _RULING.fullmatch(ruling.strip())
    if not match or rulings.block(root, int(match.group(1))) is None:
        raise KitError(f"--ruling {ruling}: not a ruling of this repository")
    records = _lines(root)
    if not any(r.get("id") == lesson_id for r in records):
        raise KitError(f"{lesson_id} is not a lesson")
    if any(r.get("retire") == lesson_id for r in records):
        raise KitError(f"{lesson_id} is already retired")
    record = {"retire": lesson_id, "ruling": ruling.strip(), "at": utc_now()}
    _append(root, records, record)
    return record


def _folded(root: Path) -> tuple[list[dict], set[str]]:
    records = _lines(root)
    return [r for r in records if "id" in r], {r["retire"] for r in records if "retire" in r}


def active(root: Path) -> list[dict]:
    """The lessons no retirement names, newest first."""
    lessons, retired = _folded(root)
    return [r for r in reversed(lessons) if r["id"] not in retired]


def _section(text: str, headings: tuple[str, ...]) -> str:
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() in headings
        elif inside:
            lines.append(line)
    return "\n".join(lines)


def task_paths(root: Path, task_id: str) -> list[str]:
    """The backticked paths of the task's SPEC (`## Scope In`, `## Module Placement`), else its BRIEF's `## Scope`."""
    folder = Path(root) / "program" / "tasks" / task_id
    spec, brief = folder / "SPEC.md", folder / "BRIEF.md"
    if spec.is_file():
        body = _section(read_text(spec), ("## Scope In", "## Module Placement"))
        return list(dict.fromkeys(status._SCOPE_PATH.findall(body)))
    if brief.is_file():
        return status.scope_paths(read_text(brief))
    return []


def _under(path: str, area: str) -> bool:
    """`path` is the area itself or below it: a directory area matches only at a `/` boundary."""
    area = area.rstrip("/")
    return path == area or path.startswith(area + "/")


def matching(lessons: list[dict], paths: list[str], role: str) -> list[dict]:
    """The lessons for a task touching `paths`, read by `role`: an area is `*` or a prefix of a path."""
    role = cost.canonical_role(role)
    return [item for item in lessons
            if (ANY in item["roles"] or role in item["roles"])
            and any(area == ANY or any(_under(path, area) for path in paths) for area in item["areas"])]


def _line(item: dict) -> str:
    return (f"{item['id']} [{item['confidence']}] {item['cue']}: {item['lesson']} "
            f"(evidence: {', '.join(item['evidence'])})")


def _split(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def cmd_lesson(args: argparse.Namespace) -> int:
    action = getattr(args, "lesson_action", None)
    root = find_root()
    if action == "add":
        record = add(root, areas=_split(args.area), roles=_split(args.role), cue=args.cue, lesson=args.lesson,
                     evidence=_split(args.evidence), confidence=args.confidence)
        print(f"{record['id']} added")
    elif action == "retire":
        retire(root, args.lesson_id, args.ruling)
        print(f"{args.lesson_id} retired")
    elif action == "list":
        if args.all:
            lessons, retired = _folded(root)
            shown = [(item, item["id"] in retired) for item in reversed(lessons)]
        else:
            shown = [(item, False) for item in active(root)]
        for item, gone in shown:
            print(_line(item) + (" [retired]" if gone else ""))
        if not shown:
            print("no lessons")
    elif action == "for":
        _role(args.role)
        paths = list(dict.fromkeys(task_paths(root, args.task) + _split(args.paths)))
        found = matching(active(root), paths, args.role)
        for item in found[:SHOWN]:
            print(_line(item))
        if len(found) > SHOWN:
            print(f"(+{len(found) - SHOWN} more: pk lesson list)")
        if not found:
            print("none")
    else:
        raise KitError("lesson needs an action: add, retire, list or for")
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="lesson_action", metavar="action", parser_class=type(parser))
    adder = actions.add_parser("add", help="append an evidence-backed lesson to program/lessons.jsonl")
    adder.add_argument("--area", required=True, help="a path or directory, or * for every task (comma-separated)")
    adder.add_argument("--role", required=True, help="the roles that should read it (comma-separated, or *)")
    adder.add_argument("--cue", required=True, help=f"one line, at most {CUE_MAX} characters: when it applies")
    adder.add_argument("--lesson", required=True, help="one line: what to do or avoid")
    adder.add_argument("--evidence", required=True, help="R<n>, F-<n> or a commit (comma-separated)")
    adder.add_argument("--confidence", default="medium", choices=CONFIDENCE)
    retirer = actions.add_parser("retire", help="retire a lesson by a ruling")
    retirer.add_argument("lesson_id", metavar="L-n")
    retirer.add_argument("--ruling", required=True, help="the ruling R<n> that retires it")
    lister = actions.add_parser("list", help="the active lessons, newest first")
    lister.add_argument("--all", action="store_true", help="include retired lessons")
    finder = actions.add_parser("for", help="the lessons for a dispatch: add the output as its Lessons: line")
    finder.add_argument("task", metavar="ID")
    finder.add_argument("--role", required=True)
    finder.add_argument("--paths", help="extra paths, comma-separated, besides the task's own")


def register(add_command) -> None:
    add_command("lesson", cmd_lesson, help="the lessons register: add, retire, list, for", configure=_configure)

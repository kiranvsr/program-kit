#!/usr/bin/env python3
"""Status state machine (spec 4.3). The only writer of program/status/<ID>.json.

A task with no record is `not_started`. Every transition is checked in full
before anything is written, so a refusal leaves no file behind, and only a task
the register lists can be given a status. `done` is terminal and needs the task's
latest acceptance record (through its pointer `program/evidence/<ID>/latest.json`) to accept
(`decision: accepted_development`), to name this task, and to bind by digest the
task's latest results record, which the hand-back gate would pass and whose `head`
is an ancestor of HEAD. The role is a flag the caller passes: the machine checks
which role may make a move, not who is typing.

Every record carries the task's verification tier (`full`, `standard` or `light`; a record written before
tiers existed reads as `full`), whether it runs on the fast path (a brief and a ruling in place of SPEC, PLAN
and spec QA) and the ruling that allowed either. They are set once, by the controller, at dispatch, and
change only through `set_tier`, which needs a ruling. The gates read them from main. The fast path is refused
for the full tier. A light-tier task has no QA, so it is never `done`: after its branch is merged the
controller records it `merged`, a separate terminal status that carries no acceptance and evidences nothing.

A programme's extensions (ext.py, 0.7.0) see every move after these checks pass and before anything is written, and
can only refuse it; every move refuses while PK_EXT_FROM is set. A tier change (`set_tier`) is not a move: it
runs neither.

`merged` is checked as `done` is, when it is set and again by `validate`: the record stores the commit the
controller inspected, main must hold a merge of exactly that commit, the task must have been light-tier on
main when it landed, and the light path's guard (no full-tier path, only light paths) is run again on what
that merge brought in. A merge made by hand around a failed merge check is therefore never recorded `merged`,
and a `merged` record written by hand does not validate.

`adopted` (0.7.0, KA-2) is the status `pk adopt` gives a task the programme finished before it moved onto the kit.
Only `pk adopt` writes it: `pk status set` refuses it as a target and as a source. It is terminal and satisfies a
dependency exactly as `done` does (TERMINAL), but it is never `done`: it carries no kit acceptance and evidences
nothing in a gate claim. The record keeps the source's `legacy_status`, `legacy_actor` and `legacy_updated_at` and the
task's `references` into the legacy evidence, each {path, sha256}; `validate` checks that the frozen source lists the
task as done with those paths, and that each path holds a blob at `adopted_commit` with that sha256. `pk status reopen`
moves an adopted task to `in_progress` (full tier) with the reason as its audit line, so new work on it goes through
the kit's whole loop. A source task that was in flight is imported `not_started` with its `legacy_status`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import evidence as evidence_module
import ext
import register as register_module
import rulings as rulings_module
import store
from common import KitError, PRIMARY_BRANCH, find_root, git, read_json, read_text, run_argv, utc_now, write_json

STATUSES = ("not_started", "in_progress", "review", "done", "blocked", "parked", "merged", "adopted")
ROLES = ("controller", "implementer", "qa")
TIERS = ("full", "standard", "light")  # verification tiers; a record without the field is `full`
TERMINAL = ("done", "merged", "adopted")  # what satisfies a dependency; only `done` is a kit acceptance
ADOPTED = "adopted"  # written by pk adopt alone (0.7.0)
LEGACY_FIELDS = ("legacy_status", "legacy_actor", "legacy_updated_at", "references")  # from pk adopt; kept on every move
LEGACY_STATUSES = ("done", "in_progress", "review", "blocked")  # the source states an imported record names
ADHOC_ID = re.compile(r"AH-\d{4}\Z")  # work outside the register, listed in controller-state.json

# (from, to) -> roles allowed to make that move.
TRANSITIONS: dict[tuple[str, str], set[str]] = {
    ("not_started", "in_progress"): {"controller"},
    ("in_progress", "review"): {"implementer", "controller"},  # 0.7.3 (KF-69): the controller runs the gate
    ("review", "in_progress"): {"qa"},
    ("review", "done"): {"qa"},
    ("not_started", "blocked"): {"controller"},
    ("in_progress", "blocked"): {"controller"},
    ("blocked", "not_started"): {"controller"},
    ("blocked", "in_progress"): {"controller"},
    ("not_started", "parked"): {"controller"},
    ("parked", "not_started"): {"controller"},
    ("in_progress", "merged"): {"controller"},  # light tier only, after the branch is merged into main
}

ACCEPTED = "accepted_development"  # the accepting value of `decision` in acceptance.schema.json
FULL_PLANTED = 3  # the planted bugs of its own a full-tier acceptance must list (kit/briefs/qa.md)

_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_FIELDS = ("task_id", "status", "role", "updated_at", "note", "evidence", "blocked_by", "history")
_OPTIONAL_FIELDS = ("tier", "fast", "ruling", "inspected",  # the first three are absent before 0.3.0: full, not fast
                    *LEGACY_FIELDS)  # 0.7.0: an imported record's
_SHA = re.compile(r"[0-9a-f]{40}\Z")  # `inspected`: on a merged record, the commit the controller read
_TEXT_FIELDS = ("task_id", "role", "updated_at", "note")
_ENTRY_FIELDS = ("status", "role", "at")
_ENTRY_OPTIONAL = ("tier", "ruling", "reason")  # on the dispatch entry and on each entry `set_tier` appends
_RULING = re.compile(r"R(\d+)\Z")
_SCOPE_PATH = re.compile(r"`(?:\./)*([A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]*)+)`")  # a backticked path with a `/`


def tier_of(record) -> str:
    """The verification tier of a status record; a record without the field (or no record at all) is `full`."""
    tier = record.get("tier", "full") if isinstance(record, dict) else "full"
    return tier if tier in TIERS else "full"


def is_fast(record) -> bool:
    return isinstance(record, dict) and record.get("fast") is True


def _check_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not _TASK_ID.match(task_id):
        raise KitError(f"invalid task id {task_id!r}: use letters, digits, '.', '_' and '-'")
    return task_id


def _record_path(root: Path, task_id: str) -> Path:
    return Path(root) / "program" / "status" / f"{_check_id(task_id)}.json"


def _norm(root: Path, path: str) -> str:
    """Evidence path as stored: relative to root, posix separators, no `./` parts.

    A `..` component, an absolute path outside the root and a path that leaves the root through a symbolic
    link are refused. A link that stays inside the root is fine, and the path is stored as it was written.
    """
    base = Path(root).resolve()
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(base)
        except ValueError:
            raise KitError(f"evidence path {path} is outside the project root") from None
    parts = [part for part in candidate.as_posix().split("/") if part not in ("", ".")]
    if ".." in parts:
        raise KitError(f"evidence path {path} must not contain '..'")
    try:
        resolved = base.joinpath(*parts).resolve()
    except (OSError, RuntimeError, ValueError) as exc:  # a link that loops, or a name the system refuses
        raise KitError(f"evidence path {path} cannot be resolved: {getattr(exc, 'strerror', None) or exc}") from exc
    if resolved != base and base not in resolved.parents:
        raise KitError(f"evidence path {path} leaves the project root through a symbolic link")
    return "/".join(parts)


def _blank(task_id: str) -> dict:
    return {"task_id": task_id, "status": "not_started", "role": "", "updated_at": "", "note": "",
            "evidence": [], "blocked_by": [], "history": []}


def _entry_problems(entry) -> list[str]:
    """What is wrong with one history entry, in the terms of status.schema.json (empty when nothing is)."""
    if not isinstance(entry, dict):
        return ["must be an object"]
    problems = []
    missing = [key for key in _ENTRY_FIELDS if key not in entry]
    if missing:
        problems.append(f"missing {', '.join(missing)}")
    for key, known in (("status", STATUSES), ("role", ROLES)):
        if key in entry and (not isinstance(entry[key], str) or entry[key] not in known):
            problems.append(f"unknown {key} {entry[key]!r}")
    if "at" in entry and not isinstance(entry["at"], str):
        problems.append(f"at must be text, not {entry['at']!r}")
    if "tier" in entry and entry["tier"] not in TIERS:
        problems.append(f"unknown tier {entry['tier']!r}")
    if "ruling" in entry and not isinstance(entry["ruling"], str):
        problems.append(f"ruling must be text, not {entry['ruling']!r}")
    if "reason" in entry and not (isinstance(entry["reason"], str) and entry["reason"].strip()):
        problems.append(f"reason must be non-empty text, not {entry['reason']!r}")
    unknown = sorted(str(key) for key in entry if key not in _ENTRY_FIELDS + _ENTRY_OPTIONAL)
    if unknown:
        problems.append(f"unknown field(s) {', '.join(unknown)}")
    return problems


def _shape_problems(record) -> list[str]:
    """Every reason `record` is not the record status.schema.json describes, one line each; empty when it is.

    Shared by read and validate. Nothing stops at the first problem: each field is checked on its own, down to
    the items of `evidence` and `blocked_by` and the entries of `history`.
    """
    if not isinstance(record, dict):
        return ["not a status record (expected a JSON object)"]
    problems = []
    missing = [field for field in _FIELDS if field not in record]
    if missing:
        problems.append(f"missing field(s) {', '.join(missing)}")
    unknown = sorted(str(key) for key in record if key not in _FIELDS + _OPTIONAL_FIELDS)
    if unknown:
        problems.append(f"unknown field(s) {', '.join(unknown)}")
    if "tier" in record and (not isinstance(record["tier"], str) or record["tier"] not in TIERS):
        problems.append(f"unknown tier {record['tier']!r}")
    if "fast" in record and not isinstance(record["fast"], bool):
        problems.append(f"fast must be true or false, not {record['fast']!r}")
    if "ruling" in record and not isinstance(record["ruling"], str):
        problems.append(f"ruling must be text, not {record['ruling']!r}")
    if record.get("fast") is True and record.get("tier", "full") == "full":
        problems.append("the fast path is never available for the full tier")
    if record.get("status") == "merged" and record.get("tier", "full") != "light":
        problems.append("merged is the terminal status of the light tier only")
    if "inspected" in record and not (isinstance(record["inspected"], str) and _SHA.match(record["inspected"])
                                      and record.get("status") == "merged"):
        problems.append("inspected is the full commit a merged record was inspected at, and nothing else")
    if "status" in record and (not isinstance(record["status"], str) or record["status"] not in STATUSES):
        problems.append(f"unknown status {record['status']!r}")
    problems.extend(_legacy_shape_problems(record))
    for field in _TEXT_FIELDS:
        if field in record and not isinstance(record[field], str):
            problems.append(f"{field} must be text, not {record[field]!r}")
    role = record.get("role")
    if isinstance(role, str) and role not in ROLES and not (role == "" and record.get("status") == "not_started"):
        problems.append(f"unknown role {role!r}")  # empty only on a record nobody has set yet
    for field in ("evidence", "blocked_by", "history"):
        if field not in record:
            continue
        if not isinstance(record[field], list):
            problems.append(f"{field} must be a list")
        elif field == "history":
            problems.extend(f"history entry {number}: {problem}" for number, entry in enumerate(record[field], 1)
                            for problem in _entry_problems(entry))
        else:
            problems.extend(f"{field} item {number} must be text, not {item!r}"
                            for number, item in enumerate(record[field], 1) if not isinstance(item, str))
    return problems


def _legacy_shape_problems(record: dict) -> list[str]:
    """The shape of what `pk adopt` writes (0.7.0): an adopted record names the source's done and its references,
    and only a record whose history starts at adoption carries references."""
    problems = []
    for field in ("legacy_actor", "legacy_updated_at"):
        if field in record and not isinstance(record[field], str):
            problems.append(f"{field} must be text, not {record[field]!r}")
    if "legacy_status" in record and record["legacy_status"] not in LEGACY_STATUSES:
        problems.append(f"legacy_status must be one of {', '.join(LEGACY_STATUSES)}, not {record['legacy_status']!r}")
    references = record.get("references")
    if "references" in record and not (isinstance(references, list) and all(
            isinstance(item, dict) and set(item) == {"path", "sha256"} and isinstance(item["path"], str)
            and isinstance(item["sha256"], str) for item in references)):
        problems.append("references must be a list of {path, sha256}")
    history = record.get("history")
    first = history[0].get("status") if isinstance(history, list) and history and isinstance(history[0], dict) \
        else None
    if record.get("status") == ADOPTED:
        if record.get("legacy_status") != "done" or "references" not in record:
            problems.append("adopted is what pk adopt writes for a task the source lists as done: it carries "
                            "legacy_status done and its references")
        if first != ADOPTED or len(history) != 1:
            problems.append("an adopted record's history is the one entry pk adopt wrote")
    elif "references" in record and first != ADOPTED:
        problems.append("references belong to a record pk adopt wrote (its history starts adopted)")
    return problems


def read(root: Path, task_id: str) -> dict:
    path = _record_path(root, task_id)
    if not path.exists():
        return _blank(task_id)
    record = read_json(path)
    problems = _shape_problems(record)
    if problems:
        raise KitError(f"{path}: {'; '.join(problems)}")
    return record


def list_all(root: Path) -> list[dict]:
    folder = Path(root) / "program" / "status"
    if not folder.is_dir():
        return []
    return [read(root, path.stem) for path in sorted(folder.glob("*.json"))]


def _registered(root: Path) -> set[str]:
    """Every task ID in `program/register.yaml`; entries of the wrong shape are skipped, not followed."""
    def children(node, key: str) -> list:
        items = node.get(key) if isinstance(node, dict) else None
        return items if isinstance(items, list) else []

    path = Path(root) / "program" / "register.yaml"
    found = adhoc_ids(root)
    if not path.is_file():
        if found:
            return found
        raise KitError("program/register.yaml does not exist; a status belongs to a task the register lists")
    for phase in register_module.load(root)["phases"]:
        for milestone in children(phase, "milestones"):
            for step in children(milestone, "steps"):
                found.update(task["id"] for task in children(step, "tasks")
                             if isinstance(task, dict) and isinstance(task.get("id"), str))
    return found


def adhoc_ids(root: Path) -> set[str]:
    """The IDs of the ad-hoc tasks `program/controller-state.json` lists (work outside the register)."""
    path = Path(root) / "program" / "controller-state.json"
    if not path.is_file():
        return set()
    data = read_json(path)
    items = data.get("adhoc") if isinstance(data, dict) else None
    return {item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)
            and ADHOC_ID.match(item["id"])} if isinstance(items, list) else set()


def _ruling_number(root: Path, ruling: str, what: str) -> int:
    """The number of ruling `R<n>` after checking `program/rulings.md` holds it; KitError otherwise."""
    match = _RULING.match(ruling or "")
    if not match:
        raise KitError(f"{what} needs --ruling R<n>, the ruling that allows it")
    if int(match.group(1)) not in {entry["number"] for entry in rulings_module.read(root)}:
        raise KitError(f"{what}: {ruling} is not a ruling in program/rulings.md")
    return int(match.group(1))


def tier_config(root: Path) -> dict:
    """The `tiers` mapping of `program/checks.yaml` in the working tree: full_paths, light_paths, light_ruling."""
    import gate  # lazy: gate imports this module's neighbours

    return gate.load_checks(root)["tiers"]


def _tier_problem(root: Path, task_id: str, tier: str, fast: bool, ruling: str) -> None:
    """Refuse (KitError) a tier or fast path the program has not allowed. `full` on the SPEC path needs nothing."""
    if tier not in TIERS:
        raise KitError(f"unknown tier {tier!r}; tiers are {', '.join(TIERS)}")
    if fast and tier == "full":
        raise KitError(f"{task_id}: the fast path is never available for the full tier")
    if tier == "full":
        return
    config = tier_config(root)
    if not config["full_paths"]:
        raise KitError(f"{task_id}: tier {tier} is not switched on: list the paths that are always full-tier "
                       "under tiers.full_paths in program/checks.yaml (until then every task is full)")
    if tier == "light":
        if not config["light_ruling"] or not config["light_paths"]:
            raise KitError(f"{task_id}: the light tier is not switched on: program/checks.yaml needs "
                           "tiers.light_ruling (the ruling that names the kinds of change it covers) and "
                           "tiers.light_paths (where those changes live)")
        _ruling_number(root, config["light_ruling"], f"{task_id}: tiers.light_ruling in program/checks.yaml")
    if fast:
        _ruling_number(root, ruling, f"{task_id}: the fast path")
    elif ruling:
        _ruling_number(root, ruling, f"{task_id}: tier {tier}")


def _on_main(root: Path, what: str) -> None:
    try:
        here = git(root, "symbolic-ref", "HEAD")
    except KitError:
        here = ""
    if here != f"refs/heads/{PRIMARY_BRANCH}":
        raise KitError(f"{what} is recorded on {PRIMARY_BRANCH}: run it in the main checkout")


def _merged_problem(root: Path, task_id: str, inspected: str) -> str | None:
    """Why `task_id` is not a light-tier task that landed on main at the inspected commit, or None.

    Worked out from main's history, so it holds after the branch is deleted: main's first-parent history has
    a merge whose second parent is `inspected`; on main just before that merge the task's status record said
    light; and under the tiers of main's `checks.yaml` at that point the merge brought in (`<merge>^1..<merge>`)
    no full-tier path and nothing outside the light paths. This is the light path's guard of the merge check,
    run again. While `task/<ID>` exists, `inspected` must be its tip; after the branch is deleted nothing ties
    `inspected` to the task (a Known limit of 0.3.0).
    """
    import gate  # lazy: gate imports this module

    if not isinstance(inspected, str) or not _SHA.match(inspected):
        return (f"{task_id}: merged needs the commit the controller inspected (pk merge {task_id} --inspected "
                f"<sha> records it; by hand: pk status set {task_id} merged --role controller --inspected <sha>)")
    code, _ = run_argv(["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
                        f"refs/heads/{PRIMARY_BRANCH}^{{commit}}"], Path(root))
    listing = git(root, "rev-list", "--first-parent", "--merges", "--parents", PRIMARY_BRANCH if code == 0 else "HEAD")
    landed = next((parts for parts in map(str.split, listing.splitlines())
                   if len(parts) == 3 and parts[2] == inspected), None)
    if landed is None:
        return (f"{task_id}: {PRIMARY_BRANCH} has no merge of {inspected}: merged is recorded after "
                f"git merge --no-ff of the inspected commit (pk merge {task_id} --inspected <sha> does both)")
    merge, before = landed[0], landed[1]
    code, tip = run_argv(["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
                          f"refs/heads/task/{task_id}^{{commit}}"], Path(root))
    if code == 0 and tip.strip() != inspected:
        return (f"{task_id}: --inspected {inspected} is not the tip of task/{task_id} ({tip.strip()}): merged "
                f"records the branch tip the controller read")
    try:
        meta = gate.task_meta(root, task_id, ref=before)
        tiers = gate.load_checks_at(root, before)["tiers"]
    except KitError as exc:
        return f"{task_id}: the merge {merge[:12]} cannot be checked: {' '.join(str(exc).split())}"
    if meta["tier"] != "light":
        return (f"{task_id}: it was {meta['tier']}-tier on {PRIMARY_BRANCH} when {merge[:12]} merged it; merged "
                f"is for a task that was light-tier at its merge, and a {meta['tier']}-tier task ends at done")
    if not tiers["full_paths"] or not tiers["light_paths"]:
        return f"{task_id}: the light tier was not switched on in checks.yaml when {merge[:12]} merged it"
    changed = sorted(gate._git_fields(root, "diff", "--name-only", "--no-renames", "-z", f"{before}..{merge}"))
    full = [path for path in changed if gate._under(path, (*gate.BUILTIN_FULL, *tiers["full_paths"]))]
    if full:
        return (f"{task_id}: the merge {merge[:12]} of this light-tier task changed full-tier paths: "
                f"{', '.join(full)}; a light path never applies to the full tier")
    outside = [path for path in changed if not gate._under(path, tiers["light_paths"])]
    if outside:
        return (f"{task_id}: the merge {merge[:12]} of this light-tier task changed paths outside "
                f"tiers.light_paths: {', '.join(outside)}")
    return None


def _brief_tier(root: Path, task_id: str) -> str | None:
    """The `Tier:` value of the task's fast-path brief in the working tree, when it has the brief and one such line."""
    import gate  # lazy: gate imports this module

    path = Path(root) / "program" / "tasks" / task_id / "BRIEF.md"
    try:
        lines = read_text(path).splitlines() if path.is_file() else []
    except KitError:
        return None
    stated = [m.group(1) for m in map(gate._TIER_LINE.match, (line.strip() for line in lines)) if m]
    return stated[0] if len(stated) == 1 else None


def _fast_without_tier(root: Path, task_id: str) -> str:
    """The refusal of `--fast` without `--tier` (0.5.5, KF-25): it never falls back to full, and never guesses."""
    said = _brief_tier(root, task_id)
    hint = f" (program/tasks/{task_id}/BRIEF.md says Tier: {said})" if said else ""
    return (f"{task_id}: --fast needs --tier standard or --tier light{hint}: without --tier a task is full-tier, and "
            f"the fast path is never available for the full tier; dispatch with: pk status set {task_id} in_progress "
            f"--role controller --tier {said if said in ('standard', 'light') else '<standard|light>'} --fast "
            "--ruling R<n>")


def _full_without_spec(root: Path, task_id: str) -> None:
    """Refuse a full-tier dispatch of a task whose definition is a fast-path brief and no SPEC (0.5.5, KF-25).

    That dispatch was meant for the fast path and lost its `--tier` and `--fast` (the program's AH-0065): the gate
    would refuse it for the missing SPEC only after the implementer's work, so it is refused here, with the command.
    """
    folder = Path(root) / "program" / "tasks" / task_id
    if not (folder / "BRIEF.md").is_file() or (folder / "SPEC.md").exists():
        return
    said = _brief_tier(root, task_id)
    if said is None:
        return
    raise KitError(f"{task_id}: program/tasks/{task_id}/BRIEF.md is a fast-path brief (Tier: {said}) and the task "
                   f"has no SPEC.md, so a full-tier dispatch would fail its gate; dispatch with: pk status set "
                   f"{task_id} in_progress --role controller --tier {said} --fast --ruling R<n> (or write the SPEC, "
                   "PLAN and spec-QA review for the full tier)")


def _brief_only(root: Path, task_id: str) -> bool:
    """Whether the task's definition is a fast-path brief alone: `BRIEF.md` in its folder and no `SPEC.md`."""
    folder = Path(root) / "program" / "tasks" / task_id
    return (folder / "BRIEF.md").is_file() and not (folder / "SPEC.md").exists()


def _lower_without_fast(root: Path, task_id: str, tier: str, ruling: str) -> None:
    """Refuse a standard- or light-tier dispatch without `--fast` of a task whose definition is a brief alone (0.16.1).

    Its gate needs SPEC, PLAN and a spec-QA review, so it would refuse only after the work; and the fast path is set
    at dispatch. Unlike `_full_without_spec` it holds whatever the brief's `Tier:` line says, or without one.
    """
    if not _brief_only(root, task_id):
        return
    raise KitError(f"{task_id}: program/tasks/{task_id}/BRIEF.md is a fast-path brief and the task has no SPEC.md, so "
                   f"a {tier}-tier dispatch without --fast would fail its gate; dispatch with: pk status set {task_id} "
                   f"in_progress --role controller --tier {tier} --fast --ruling {ruling or 'R<n>'} (or write the "
                   "SPEC, PLAN and spec-QA review)")


def _brief_problem(root: Path, task_id: str, tier: str, ruling: str) -> None:
    """Refuse (KitError) a fast-path dispatch whose `program/tasks/<ID>/BRIEF.md` the gate would refuse (0.5.5, KF-24).

    The brief goes to main in the dispatch commit, so it is written first; the check is the gate's own
    (`gate.brief_problems`): the four sections, the `Tier:` and `Ruling:` lines, and a standard-tier brief's
    exact commands. Every problem is named, so one edit fixes them all before a gate run is spent on them.
    """
    import gate  # lazy: gate imports this module

    rel = f"program/tasks/{task_id}/BRIEF.md"
    path = Path(root) / rel
    if not path.is_file():
        raise KitError(f"{task_id}: the fast path needs its brief: write {rel} from kit/templates/task_FAST_BRIEF.md "
                       "first (it goes to main in the dispatch commit)")
    problems = gate.brief_problems(read_text(path), tier, ruling, against="the dispatch says", commands=True)
    if problems:
        raise KitError(f"{task_id}: {rel} is not ready for the fast path, and the gate would refuse it: "
                       + "; ".join(problems) + " (fix the brief, then dispatch)")


def scope_paths(text: str) -> list[str]:
    """The backticked path tokens of a brief's `## Scope` section (0.6.0, KF-35): a token with a `/` and only path
    characters, so a command (`pk gate handback`), a placeholder (`<ID>/x`) or a glob is never taken for one."""
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Scope"
        elif inside:
            lines.append(line)
    return list(dict.fromkeys(_SCOPE_PATH.findall("\n".join(lines))))


def _dispatch_paths_problem(root: Path, task_id: str, tier: str) -> None:
    """Refuse (KitError) a fast-path dispatch whose paths the gate's tier check would refuse (0.6.0, KF-35).

    What can be known at dispatch: on the light tier, the paths the brief's `## Scope` names (`scope_paths`) must
    lie under tiers.light_paths and not under a full-tier path (the kit's own and tiers.full_paths); and when the
    branch `task/<ID>` already has commits of its own, its changes are judged as the gate's tier check judges them.
    A directory token (`web/`) counts as everything under it. The tiers are those of the working tree's checks.yaml,
    as for the rest of the dispatch check.
    """
    import gate  # lazy: gate imports this module

    tiers = tier_config(root)
    full = (*gate.BUILTIN_FULL, *tiers["full_paths"])

    def judge(paths: list[str], where: str) -> list[str]:
        probe = {path: path.rstrip("/") + "/-" if path.endswith("/") else path for path in paths}
        hit = [path for path in paths if gate._under(probe[path], full)]
        found = [f"{where} full-tier paths: {', '.join(hit)}"] if hit else []
        outside = [path for path in paths if path not in hit and not gate._under(probe[path], tiers["light_paths"])]
        if tier == "light" and outside:
            found.append(f"{where} paths outside tiers.light_paths: {', '.join(outside)}")
        return found

    problems = []
    if tier == "light":
        brief = Path(root) / "program" / "tasks" / task_id / "BRIEF.md"
        problems += judge(scope_paths(read_text(brief)), "its brief's ## Scope names")
    branch = f"refs/heads/task/{task_id}"
    code, _ = run_argv(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"], Path(root))
    if code == 0:
        base = git(root, "merge-base", PRIMARY_BRANCH, branch)
        changed = sorted(gate._git_fields(root, "diff", "--name-only", "--no-renames", "-z", f"{base}..{branch}"))
        problems += judge(changed, f"task/{task_id} already changes")
    if problems:
        raise KitError(f"{task_id}: the gate would refuse this {tier}-tier fast dispatch: " + "; ".join(problems)
                       + " (narrow the scope or the branch, or dispatch at a tier that covers these paths)")


def _full_tier(root: Path, task_id: str) -> bool:
    """Whether the task's status record in `root` says in so many words that it is full-tier.

    A record written before tiers existed has no tier field: it reads as full, but its acceptance was made
    under the rules of its day and is not held to the full tier's quota afterwards.
    """
    path = _record_path(root, task_id)
    try:
        record = read_json(path) if path.exists() else None
    except KitError:
        return False
    return isinstance(record, dict) and record.get("tier") == "full"


def _history(root: Path) -> frozenset[str]:
    """Every commit HEAD contains, HEAD included, from one git call (0.16.2); empty when git cannot list them."""
    try:
        return frozenset(git(root, "rev-list", "HEAD").split())
    except KitError:
        return frozenset()


def _acceptance_problem(root: Path, task_id: str, full: bool | None = None,
                        history: frozenset[str] = frozenset()) -> str | None:
    """Why the task's evidence does not accept it, or None.

    None only when the task's pointer names a latest acceptance and a latest results record, both present
    with their pointed-at digests; the acceptance has every key acceptance.schema.json requires, accepts
    (`decision` is `accepted_development`), is QA's and this task's, and binds the latest results record by
    digest; that record passes the checks of the hand-back gate (`evidence.gate_problems`); the acceptance's
    `source_commit` is the `head` the record names; that `head` is an ancestor of HEAD; and (0.5.3) every planted-bug
    row the record deferred has a killed verdict in a `plants` record bound to it (`pk gate plants`). Drift since
    `head` does not matter: the record says what was verified there.

    A full-tier task (`full`; when None, a status record in `root` that names the full tier) needs more: its
    acceptance must list the commands QA re-ran and at least FULL_PLANTED planted bugs of QA's own. That is
    what separates the full tier's review from the standard tier's in the record, and it is a statement in
    an immutable record, as `--inspected` is: the script checks that it was made, not that it is true.

    `history` (0.16.2) is `_history(root)` when the caller judges many tasks: a `head` in it is an ancestor of HEAD
    without asking git again. A `head` that is not in it is still put to git, so it only ever saves a call.
    """
    try:
        index = {"tasks": {task_id: store.read_pointer(root, task_id)}}
    except KitError as exc:
        return f"{task_id}: {exc}"
    acceptance = store.latest(index, task_id, "acceptance")
    results = store.latest(index, task_id, "results")
    if acceptance is None:
        return f"{task_id}: done needs an acceptance record in {store.pointer_path(task_id)} (pk evidence accept)"
    if results is None:
        return f"{task_id}: done needs a results record in {store.pointer_path(task_id)}"
    label = f"latest acceptance {acceptance['path']}"
    bound = store.load(root, acceptance["path"], acceptance["digest"])
    missing = [key for key in evidence_module.required_keys("acceptance") if key not in bound]
    if missing:
        return f"{task_id}: {label}: missing {', '.join(missing)}"
    if bound["decision"] != ACCEPTED:
        return f"{task_id}: {label}: decision is {bound['decision']!r}, not {ACCEPTED!r}"
    for key, expected in (("task_id", task_id), ("role", "qa")):
        if bound[key] != expected:
            return f"{task_id}: {label}: {key} is {bound[key]!r}, not {expected!r}"
    claimed = bound["evidence_sha256"]
    if claimed != results["digest"]:
        return (f"{task_id}: acceptance does not bind the latest results record: {label} binds {claimed!r}, "
                f"the latest results record is {results['digest']}")
    record = store.load(root, results["path"], results["digest"])
    problems = evidence_module.gate_problems(record, task_id, root=root)
    if problems:
        more = f" (and {len(problems) - 1} more; run pk evidence validate)" if len(problems) > 1 else ""
        return f"{task_id}: {results['path']}: {problems[0]}{more}"
    if bound["source_commit"] != record["head"]:
        import latework  # late: keeps the module graph flat

        late = latework.source_problem(root, task_id, record["head"], bound["source_commit"])
        if late:
            return (f"{task_id}: {label}: source_commit is {bound['source_commit']!r}, not {record['head']}, "
                    f"the head {results['path']} names, nor a later commit that adds only the task's own late "
                    f"files: {late}")
    if record["head"] not in history and run_argv(["git", "-C", str(root), "merge-base", "--is-ancestor",
                                                   record["head"], "HEAD"], Path(root))[0] != 0:
        return f"{task_id}: {results['path']}: head {record['head']} is not an ancestor of HEAD"
    uncovered = evidence_module.coverage_problem(root, task_id, results, record)
    if uncovered:
        return uncovered
    if _full_tier(root, task_id) if full is None else full:
        commands, planted = bound["commands"], bound["planted_bugs"]
        if not (isinstance(commands, list) and commands and isinstance(planted, list)
                and len(planted) >= FULL_PLANTED):
            return (f"{task_id}: {label}: a full-tier task is accepted only on the full tier's review: the "
                    f"acceptance must list the commands QA re-ran and at least {FULL_PLANTED} planted bugs of "
                    f"its own (it lists {len(commands) if isinstance(commands, list) else 0} and "
                    f"{len(planted) if isinstance(planted, list) else 0})")
    return None


def transition(root: Path, task_id: str, to: str, role: str, note: str = "",
               evidence: list[str] | None = None, blocked_by: list[str] | None = None,
               tier: str | None = None, fast: bool = False, ruling: str = "", inspected: str = "") -> dict:
    root = Path(root)
    _check_id(task_id)
    refusal = ext.development_refusal(f"{task_id}: a status write")  # 0.7.0: judged by main's extensions only
    if refusal:
        raise KitError(refusal)
    if to not in STATUSES:
        raise KitError(f"unknown status {to!r}; statuses are {', '.join(STATUSES)}")
    if role not in ROLES:
        raise KitError(f"unknown role {role!r}; roles are {', '.join(ROLES)}")
    if task_id not in _registered(root):
        raise KitError(f"{task_id}: not a task in program/register.yaml")
    record = read(root, task_id)
    current = record["status"]
    if current == "done":
        raise KitError(f"{task_id} is done and done is terminal; a change request creates a new task")
    if current == "merged":
        raise KitError(f"{task_id} is merged and merged is terminal; new work is a new task")
    if current == ADOPTED:
        raise KitError(f"{task_id} is adopted and adopted is terminal; new work on it starts with: pk status reopen "
                       f"{task_id} --reason TEXT (back to in_progress, through the kit's whole loop)")
    if to == ADOPTED:
        raise KitError(f"{task_id}: adopted is written only by pk adopt, for a task the programme finished before it "
                       "adopted the kit; new work ends at done, set by QA")
    allowed = TRANSITIONS.get((current, to))
    if allowed is None:
        raise KitError(f"{task_id}: {current} -> {to} is not allowed")
    if role not in allowed:
        raise KitError(f"{task_id}: {current} -> {to} is for {' or '.join(sorted(allowed))}, not {role}")
    blockers = list(blocked_by or [])
    if to == "blocked" and not blockers:
        raise KitError(f"{task_id}: blocked needs blocked_by (what it waits on)")
    if to != "blocked" and blockers:
        raise KitError(f"{task_id}: blocked_by only applies when moving to blocked")
    if inspected and to != "merged":
        raise KitError(f"{task_id}: --inspected belongs to merged, the light tier's terminal status")
    if to == "parked" and not note.strip():
        raise KitError(f"{task_id}: parked needs a note naming the user decision it waits on")
    merged = list(record["evidence"])
    for item in evidence or []:
        item = _norm(root, item)
        if item and item not in merged:
            merged.append(item)
    dispatched = any(entry["status"] == "in_progress" for entry in record["history"])
    if tier is not None or fast or ruling:
        if to != "in_progress" or dispatched:
            raise KitError(f"{task_id}: the tier and the fast path are set at dispatch (the first move to "
                           f"in_progress); change the tier with: pk status tier {task_id} <tier> --ruling R<n> "
                           "(add --fast to put a dispatched task whose definition is its BRIEF.md on the fast path)")
        if fast and tier is None:
            raise KitError(_fast_without_tier(root, task_id))
        _tier_problem(root, task_id, tier or "full", fast, ruling)
        if fast:
            _brief_problem(root, task_id, tier, ruling)
            _dispatch_paths_problem(root, task_id, tier)
    if to == "in_progress" and not dispatched and not fast and (tier or "full") == "full":
        _full_without_spec(root, task_id)
    elif to == "in_progress" and not dispatched and not fast:
        _lower_without_fast(root, task_id, tier, ruling)
    if dispatched or to != "in_progress":
        tier, fast, ruling = tier_of(record), is_fast(record), record.get("ruling", "")
    else:
        tier = tier or "full"
    if to == "done":
        if tier == "light":
            raise KitError(f"{task_id}: a light-tier task has no QA and is never done; the controller records it "
                           f"merged, or raises its tier with: pk status tier {task_id} <tier> --ruling R<n>")
        problem = _acceptance_problem(root, task_id, full=tier == "full")
        if problem is None:  # what pk merge would refuse at this tip is reported now (0.5.3)
            import latework  # late: keeps the module graph flat

            head = store.load_latest(root, task_id, "results")[1]["head"]
            problem = latework.early_problem(root, task_id, head, f"pk status set {task_id} done")
        if problem:
            raise KitError(problem)
    if to == "merged":
        if tier != "light":
            raise KitError(f"{task_id}: merged is for the light tier; a {tier}-tier task ends at done, set by QA")
        _on_main(root, f"{task_id}: merged")
        problem = _merged_problem(root, task_id, inspected)
        if problem:
            raise KitError(problem)
    if to == "review" and tier == "light":
        raise KitError(f"{task_id}: a light-tier task has no QA round; hand back with a report and the "
                       "controller merges it")
    now = utc_now()
    entry = {"status": to, "role": role, "at": now}
    if to == "in_progress" and not dispatched:  # the dispatch entry names the tier: validate reads it back
        entry["tier"] = tier
        if ruling:
            entry["ruling"] = ruling
    updated = {"task_id": task_id, "status": to, "role": role, "updated_at": now, "note": note,
               "evidence": merged, "blocked_by": blockers, "history": [*record["history"], entry],
               "tier": tier, "fast": bool(fast), "ruling": ruling}
    if to == "merged":
        updated["inspected"] = inspected
    updated.update({field: record[field] for field in LEGACY_FIELDS if field in record})  # where it came from
    refusal = ext.status_refusal(root, task_id, current, to, updated)  # 0.7.0: after every kit check; can only refuse
    if refusal:
        raise KitError(refusal)
    write_json(_record_path(root, task_id), updated)
    return updated


def _landed(root: Path, task_id: str) -> tuple[str | None, str | None]:
    """(why the task has landed on main, or None; a note for a done record on main that is only a copy, or None).

    From 0.6.0 (KF-37) "landed" is read from git, not from main's status file alone: the branch `task/<ID>` was
    merged into main (its merge base with main is a commit main took in through a merge, or main says done and holds
    the tip), or the branch is gone and main says done. A done record on main while the branch is not merged is a
    copy a controller made by hand (programs did so before 0.6.0, to get round the status file's merge conflict); it
    no longer blocks a reopen, because `pk merge` takes the branch's record.
    """
    code, shown = run_argv(["git", "-C", str(root), "show", f"{PRIMARY_BRANCH}:program/status/{task_id}.json"], root)
    try:
        main_done = code == 0 and json.loads(shown).get("status") == "done"
    except (ValueError, AttributeError):
        main_done = False
    branch = f"refs/heads/task/{task_id}"
    landed = (f"{task_id} is done on {PRIMARY_BRANCH}: it has landed, and new work is a new task (a change request)"
              if main_done else None)
    code, tip = run_argv(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"], root)
    if code != 0:
        return landed, None
    code, base = run_argv(["git", "-C", str(root), "merge-base", PRIMARY_BRANCH, branch], root)
    if code != 0:
        return landed, None  # no main, or no history in common: nothing was merged
    merged_in = base.strip() not in set(git(root, "rev-list", "--first-parent", PRIMARY_BRANCH).split())
    if merged_in:
        import stack  # late: keeps the module graph flat

        # 0.15.0: a stacked task may meet main at a commit of the parent that landed
        merged_in = stack.setting(root) is None or stack.landed_itself(root, task_id)
    holds_tip = run_argv(["git", "-C", str(root), "merge-base", "--is-ancestor", branch, PRIMARY_BRANCH], root)[0] == 0
    if merged_in or (main_done and holds_tip):
        return (f"task/{task_id} is merged into {PRIMARY_BRANCH}: it has landed, and new work is a new task "
                "(a change request)"), None
    if main_done:
        return None, (f"note: {PRIMARY_BRANCH}'s program/status/{task_id}.json says done, but task/{task_id} is not "
                      f"merged into {PRIMARY_BRANCH}: the record there is a copy, and pk merge takes the branch's "
                      "record")
    return None, None


def reopen(root: Path, task_id: str, reason: str, role: str = "controller", reject: bool = False,
           said: list | None = None) -> dict:
    """Move a task that is `done` on its branch back for another round; returns the new record.

    `done` is terminal for `pk status set`. This is the one documented way out, for late work after QA accepted
    (the acceptance binds the reviewed commit, so more work needs a new review) and for a QA rejection of
    something already marked done. The controller or QA moves it back to `review`; QA with `reject` moves it
    to `in_progress` for the implementer to fix. The reason is required and is kept on the history entry as the
    audit line. Refused once the task has landed (`_landed`: its branch is merged into main, or the branch is gone
    and main says done; new work is a new task); a done record on main that is only a copy adds a note to `said`
    instead (0.6.0, KF-37). Reopen changes
    only the status: it appends no record and unbinds nothing. The next `done` needs what `done` always needs,
    an acceptance that binds the latest results record; when the late work changed the task's inputs, the gate
    asks for a new results record and QA for a new acceptance of it, but a reopen with no new record can go
    `done` again on the acceptance that is still bound.
    """
    root = Path(root)
    _check_id(task_id)
    refusal = ext.development_refusal(f"{task_id}: a status write")
    if refusal:
        raise KitError(refusal)
    if role not in ("controller", "qa"):
        raise KitError(f"{task_id}: reopen is for the controller or qa, not {role}")
    if reject and role != "qa":
        raise KitError(f"{task_id}: only qa rejects (--reject)")
    reason = " ".join(str(reason).split())
    if not reason:
        raise KitError(f"{task_id}: reopen needs a reason (--reason TEXT)")
    if task_id not in _registered(root):
        raise KitError(f"{task_id}: not a task in program/register.yaml")
    record = read(root, task_id)
    if record["status"] == ADOPTED:
        return _reopen_adopted(root, task_id, record, reason, role, reject)
    if record["status"] != "done":
        raise KitError(f"{task_id} is {record['status']}, not done; reopen is only for a done task "
                       f"({'a merged task is terminal and new work is a new task' if record['status'] == 'merged' else 'use pk status set'})")
    landed, note = _landed(root, task_id)
    if landed:
        raise KitError(landed)
    if note and said is not None:
        said.append(note)
    to = "in_progress" if reject else "review"
    now = utc_now()
    entry = {"status": to, "role": role, "at": now, "reason": reason}
    updated = dict(record, status=to, role=role, updated_at=now, note=reason,
                   history=[*record["history"], entry])
    refusal = ext.status_refusal(root, task_id, "done", to, updated)
    if refusal:
        raise KitError(refusal)
    write_json(_record_path(root, task_id), updated)
    return updated


def _reopen_adopted(root: Path, task_id: str, record: dict, reason: str, role: str, reject: bool) -> dict:
    """An adopted task back to `in_progress` for new work (0.7.0): the controller's dispatch, at the full tier, with the
    reason as the audit line. The record keeps where it came from (legacy fields, references, the adopted entry)."""
    if role != "controller" or reject:
        raise KitError(f"{task_id}: an adopted task is reopened by the controller (new work is a dispatch), without "
                       "--reject")
    now = utc_now()
    entry = {"status": "in_progress", "role": role, "at": now, "tier": "full", "reason": reason}
    updated = dict(record, status="in_progress", role=role, updated_at=now, note=reason, tier="full", fast=False,
                   ruling="", history=[*record["history"], entry])
    refusal = ext.status_refusal(root, task_id, ADOPTED, "in_progress", updated)
    if refusal:
        raise KitError(refusal)
    write_json(_record_path(root, task_id), updated)
    return updated


def set_tier(root: Path, task_id: str, tier: str, ruling: str, role: str = "controller", spec: bool = False,
             fast: bool = False) -> dict:
    """Change a dispatched task's tier on main; needs a ruling. Returns the new record.

    Refused for a terminal task, for any role but the controller, off main (the gates read main), without an
    existing ruling, for a tier the program has not switched on, and for a fast-path task raised to full
    unless `spec` says its SPEC, PLAN and spec-QA review now exist (the gates then require them).
    `fast` (0.16.1) puts a dispatched task on the fast path instead (`_enter_fast`).
    """
    root = Path(root)
    _check_id(task_id)
    if role != "controller":
        raise KitError(f"{task_id}: only the controller changes a tier, by a ruling")
    if fast and spec:
        raise KitError(f"{task_id}: --fast and --spec together: --fast enters the fast path and --spec leaves it")
    path = _record_path(root, task_id)
    if not path.exists():
        raise KitError(f"{task_id}: no status record yet; the tier is set at dispatch (pk status set ... --tier)")
    record = read(root, task_id)
    if record["status"] in TERMINAL:
        raise KitError(f"{task_id} is {record['status']} and that is terminal")
    if fast:
        return _enter_fast(root, task_id, record, tier, ruling, role)
    _on_main(root, f"{task_id}: a tier change")
    _ruling_number(root, ruling, f"{task_id}: a tier change")
    fast = is_fast(record) and not spec
    if spec and not is_fast(record):
        raise KitError(f"{task_id}: --spec leaves the fast path, and this task is not on it")
    _tier_problem(root, task_id, tier, fast, ruling)
    if tier == tier_of(record) and fast == is_fast(record):
        raise KitError(f"{task_id}: tier is already {tier}")
    now = utc_now()
    updated = dict(record, role=role, updated_at=now, tier=tier, fast=fast, ruling=ruling,
                   history=[*record["history"], {"status": record["status"], "role": role, "at": now,
                                                 "tier": tier, "ruling": ruling}])
    write_json(_record_path(root, task_id), updated)
    return updated


def _enter_fast(root: Path, task_id: str, record: dict, tier: str, ruling: str, role: str) -> dict:
    """Put a dispatched task on the fast path at `tier` by `ruling` (0.16.1); returns the new record.

    For a task dispatched without `--fast` whose definition is its brief alone: its gate would want SPEC, PLAN and a
    spec-QA review. Allowed only when the task could have been dispatched so: dispatched, not already fast, a standard
    or light target, BRIEF.md and no SPEC.md, and the checks of a fast dispatch (`_tier_problem`, `_brief_problem`,
    `_dispatch_paths_problem`). The status stays; an entry with the tier, the ruling and the reason is appended.
    """
    if not any(entry["status"] == "in_progress" for entry in record["history"]):
        raise KitError(f"{task_id}: not dispatched yet; the fast path is set at dispatch: pk status set {task_id} "
                       "in_progress --role controller --tier <standard|light> --fast --ruling R<n>")
    if is_fast(record):
        raise KitError(f"{task_id}: already on the fast path (tier {tier_of(record)}); change its tier with: "
                       f"pk status tier {task_id} <tier> --ruling R<n>")
    if tier not in ("standard", "light"):
        raise KitError(f"{task_id}: the fast path is never available for the full tier; --fast needs standard or light")
    folder = f"program/tasks/{task_id}"
    if (Path(root) / folder / "SPEC.md").exists():
        raise KitError(f"{task_id}: {folder} has a SPEC.md, so the task is defined by its SPEC, PLAN and spec-QA "
                       "review and its gate reads those; the fast path is for a task defined by its BRIEF.md alone")
    if not (Path(root) / folder / "BRIEF.md").is_file():
        raise KitError(f"{task_id}: the fast path needs {folder}/BRIEF.md: write it from "
                       "kit/templates/task_FAST_BRIEF.md first (it goes to main with this change)")
    _on_main(root, f"{task_id}: a tier change")
    _tier_problem(root, task_id, tier, True, ruling)
    _brief_problem(root, task_id, tier, ruling)
    _dispatch_paths_problem(root, task_id, tier)
    now = utc_now()
    entry = {"status": record["status"], "role": role, "at": now, "tier": tier, "ruling": ruling,
             "reason": f"moved onto the fast path after dispatch, at tier {tier}: its definition is "
                       f"{folder}/BRIEF.md and it has no SPEC.md"}
    updated = dict(record, role=role, updated_at=now, tier=tier, fast=True, ruling=ruling,
                   history=[*record["history"], entry])
    write_json(_record_path(root, task_id), updated)
    return updated


def validate(root: Path) -> list[str]:
    """Problems with the stored records, one line each; empty when all is well."""
    root = Path(root)
    folder = root / "program" / "status"
    problems: list[str] = []
    imported = _Imported(root)
    known = _ruling_numbers(root)
    history = None  # read at the first done task
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        name = path.stem
        try:
            record = read_json(path)
        except KitError as exc:
            problems.append(f"{name}: {exc}")
            continue
        shape = _shape_problems(record)
        if shape:
            problems.extend(f"{name}: {problem}" for problem in shape)
            continue
        if record["task_id"] != name:
            problems.append(f"{name}: task_id {record['task_id']!r} does not match the file name")
        state = record["status"]
        evidence = []  # the stored paths that stay inside the project
        for item in record["evidence"]:
            try:
                _norm(root, item)
            except KitError as exc:
                problems.append(f"{name}: {exc}")
                continue
            evidence.append(item)
            if not (root / item).is_file():
                problems.append(f"{name}: evidence file missing: {item}")
        if state == "blocked" and not record["blocked_by"]:
            problems.append(f"{name}: blocked without blocked_by")
        problems.extend(_tier_history_problems(root, name, record, known))
        if "references" in record or state == ADOPTED:
            problems.extend(imported.problems(name, record))
        if state in ("done", "merged"):
            if history is None:
                history = _history(root)
            try:
                problem = (_acceptance_problem(root, name, history=history) if state == "done"
                           else _merged_problem(root, name, record.get("inspected", "")))
            except KitError as exc:
                problem = f"{name}: {exc}"
            if problem:
                problems.append(problem)
    problems.extend(imported.gap_problems())
    return problems


class _Imported:
    """What `pk adopt` recorded, read once per validate: the adoption record and the frozen source's statuses."""

    def __init__(self, root: Path):
        self.root = root
        self._loaded = False
        self.record, self.statuses, self.problem = None, {}, None

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        import adoption  # late: only a programme that adopted has imported records

        try:
            self.record = adoption.load(self.root)
        except KitError as exc:
            self.problem = str(exc)
            return
        if self.record is None:
            self.problem = f"no {adoption.ADOPTION_FILE}: only pk adopt writes adopted records and references"
            return
        try:
            source = read_json(self.root / self.record["source"])
            items = source["statuses"]
            self.statuses = {item["task_id"]: item for item in items if isinstance(item, dict)}
        except (KitError, KeyError, TypeError) as exc:
            self.problem = f"the frozen source {self.record['source']} does not read ({exc}); restore it from git"

    def gap_problems(self) -> list[str]:
        """Why `followup_gaps` of adoption.yaml is not what the frozen source gives (adoption.followup_gap_problems);
        empty without adoption, and when adoption.yaml does not read (each imported record reports that)."""
        import adoption  # late, as above

        if not adoption.adopted(self.root):
            return []
        try:
            record = adoption.load(self.root)
        except KitError:
            return []
        return adoption.followup_gap_problems(self.root, record)

    def problems(self, name: str, record: dict) -> list[str]:
        """Why an imported record is not what pk adopt wrote from the frozen source, or its references do not hold."""
        import adoption  # late, as above

        self._load()
        if self.problem:
            return [f"{name}: {self.problem}"]
        source = self.statuses.get(name)
        if not (isinstance(source, dict) and source.get("status") == "done"):
            return [f"{name}: {record['status']} with references, but the frozen source does not list {name} as "
                    "done: only pk adopt writes adopted, from the source"]
        listed = [item.get("path") for item in source.get("references") or [] if isinstance(item, dict)]
        found = [item["path"] for item in record.get("references", [])]
        if found != listed:
            return [f"{name}: references {found} are not the paths the frozen source lists ({listed})"]
        commit, roots = self.record["adopted_commit"], self.record["legacy_evidence_roots"]
        return [problem for number, item in enumerate(record["references"], 1)
                if (problem := adoption.reference_problem(self.root, item, commit, roots, f"{name}: reference {number}"))]


def _ruling_numbers(root: Path) -> frozenset[int]:
    """The numbers `program/rulings.md` holds; empty when the log does not read."""
    try:
        return frozenset(entry["number"] for entry in rulings_module.read(root))
    except KitError:
        return frozenset()


def _tier_history_problems(root: Path, name: str, record: dict, known: frozenset[int]) -> list[str]:
    """Why the record's tier is not the tier its own history arrives at (a tier edited by hand), one line each.

    The dispatch entry names the tier and every change appends an entry with the new tier and its ruling. A
    record below the full tier, or one whose history names a tier at all, must end on the tier its history
    last named, and each change must name a ruling that `program/rulings.md` holds (`known`, the numbers in it: the
    log is read once for all records, 0.16.2). A record written before tiers existed names none and reads as full.
    """
    named = [entry for entry in record["history"] if "tier" in entry]
    tier = tier_of(record)
    if not named:
        return [] if tier == "full" else [f"{name}: tier {tier} is not in the record's history: the tier is set "
                                          "at dispatch and changed only by pk status tier, never by hand"]
    problems = []
    if named[-1]["tier"] != tier:
        problems.append(f"{name}: tier is {tier} but its history last set {named[-1]['tier']}: a tier changes "
                        f"only through pk status tier {name} <tier> --ruling R<n>, never by hand")
    for entry in named[1:]:
        match = _RULING.match(entry.get("ruling", ""))
        if not match or int(match.group(1)) not in known:
            problems.append(f"{name}: its tier was changed to {entry['tier']} by "
                            f"{entry.get('ruling') or 'no ruling'}, which is not a ruling in program/rulings.md")
    return problems


TIER_NEXT = ("next: change the `Tier:` line of program/tasks/{task}/SPEC.md (or of BRIEF.md, with its `Ruling:` "
             "line) to {tier} and commit it "
             "with program/status/{task}.json on main, as one commit. If the task already has a branch, merge main "
             "into it in its worktree; when program/status/{task}.json conflicts, take main's record (git checkout "
             "--theirs program/status/{task}.json, then git add it and commit the merge): the task is in_progress "
             "again at tier {tier}, and it goes through that tier's hand-back gate and review from the start")
FAST_NEXT = ("next: commit program/tasks/{task}/BRIEF.md (its `Tier:` and `Ruling:` lines say {tier} and {ruling}) "
             "with program/status/{task}.json on main, as one commit. If the task already has a branch, merge main "
             "into it in its worktree; when program/status/{task}.json conflicts, take main's record (git checkout "
             "--theirs program/status/{task}.json, then git add it and commit the merge): the task's gate then reads "
             "its brief on main in place of SPEC, PLAN and the spec-QA review")


def _root() -> Path:
    return find_root()


def cmd_status(args: argparse.Namespace) -> int:
    action = getattr(args, "status_action", None)
    if action == "set":
        record = transition(_root(), args.task_id, args.status, args.role, note=args.note,
                            evidence=args.evidence, blocked_by=args.blocked_by, tier=args.tier, fast=args.fast,
                            ruling=args.ruling, inspected=args.inspected)
        lower = "" if record["tier"] == "full" else f" (tier {record['tier']}{', fast path' if record['fast'] else ''})"
        print(f"{record['task_id']}: {record['status']}{lower}")
    elif action == "reopen":
        said: list[str] = []
        record = reopen(_root(), args.task_id, args.reason, role=args.role, reject=args.reject, said=said)
        print("\n".join([f"{record['task_id']}: {record['status']} (reopened by {record['role']}: {record['note']})",
                         *said]))
    elif action == "tier":
        record = set_tier(_root(), args.task_id, args.tier, args.ruling, role=args.role, spec=args.spec,
                          fast=args.fast)
        print(f"{record['task_id']}: tier {record['tier']}{', fast path' if record['fast'] else ''} "
              f"by {record['ruling']}")
        print((FAST_NEXT if args.fast else TIER_NEXT).format(task=record["task_id"], tier=record["tier"],
                                                             ruling=record["ruling"]))
    elif action == "show":
        print(json.dumps(read(_root(), args.task_id), indent=2))
    elif action == "list":
        for record in list_all(_root()):  # an adopted task has no kit tier: it went through no kit gate
            print("\t".join([record["task_id"], record["status"], record["role"], record["updated_at"],
                             "-" if record["status"] == ADOPTED else tier_of(record) + ("+fast" if is_fast(record)
                                                                                         else "")]))
    elif action == "ready":
        import progress

        found = progress.ready(_root())
        if args.json:
            print(json.dumps(found, indent=2))
        else:
            for line in progress.ready_lines(found):
                print(line)
    elif action == "validate":
        problems = validate(_root())
        for problem in problems:  # each on its own line, like every other check that can find several
            print("error: " + " ".join(problem.split()), file=sys.stderr)
        if problems:
            return 1
        print("status: ok")
    else:
        raise KitError("status needs an action: set, reopen, tier, show, list, ready or validate")
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="status_action", metavar="action", parser_class=type(parser))
    setter = actions.add_parser("set", help="move a task to a new status")
    setter.add_argument("task_id")
    setter.add_argument("status")
    setter.add_argument("--role", required=True, help="who is moving it: " + ", ".join(ROLES))
    setter.add_argument("--note", default="")
    setter.add_argument("--evidence", action="append", default=[], metavar="PATH")
    setter.add_argument("--blocked-by", action="append", default=[], metavar="ID", dest="blocked_by")
    setter.add_argument("--tier", choices=TIERS, help="at dispatch: the verification tier (default full)")
    setter.add_argument("--fast", action="store_true",
                        help="at dispatch: the fast path (BRIEF.md and a ruling replace SPEC, PLAN and spec QA); "
                             "needs --tier standard or --tier light (without --tier it is refused, never full); "
                             "after dispatch: pk status tier <ID> <tier> --fast --ruling R<n>")
    setter.add_argument("--ruling", default="", metavar="R<n>", help="at dispatch: the ruling that allows the "
                                                                   "fast path or the lower tier")
    setter.add_argument("--inspected", default="", metavar="SHA",
                        help="with merged: the full commit whose diff the controller read, now merged into main")
    reopener = actions.add_parser("reopen", help="move a done task back to review (or, for QA, to in_progress), or "
                                                 "an adopted task to in_progress, with a reason kept in its history")
    reopener.add_argument("task_id")
    reopener.add_argument("--reason", required=True, help="why: late work after acceptance, or QA's rejection")
    reopener.add_argument("--role", default="controller", help="controller or qa (default controller)")
    reopener.add_argument("--reject", action="store_true",
                          help="QA rejects the accepted work: back to in_progress for the implementer")
    changer = actions.add_parser("tier", help="change a dispatched task's tier on main, or put it on the fast "
                                               "path, by a ruling")
    changer.add_argument("task_id")
    changer.add_argument("tier", choices=TIERS)
    changer.add_argument("--ruling", required=True, metavar="R<n>")
    changer.add_argument("--role", default="controller", help="only the controller changes a tier")
    changer.add_argument("--spec", action="store_true",
                         help="leave the fast path: the task now has SPEC, PLAN and a spec-QA review on main")
    changer.add_argument("--fast", action="store_true",
                         help="enter the fast path after dispatch (tier standard or light): for a task defined by its "
                              "BRIEF.md alone, with no SPEC.md, dispatched without --fast; the brief must pass the "
                              "checks of a fast dispatch")
    actions.add_parser("show", help="print one record").add_argument("task_id")
    actions.add_parser("list", help="one line per task")
    ready = actions.add_parser("ready", help="not-started tasks whose dependencies are done or merged (ready) or "
                                             "wait on one (near-ready), without a worktree or task/wip branch")
    ready.add_argument("--json", action="store_true", help="print {ready, near_ready} as JSON")
    actions.add_parser("validate", help="check every record")


def register(add_command) -> None:
    add_command("status", cmd_status, help="task status state machine", configure=_configure)

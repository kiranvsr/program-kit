"""The evidence store: committed, append-only, immutable evidence records (standard library only).

Records live in the repository, next to the task's `produce.py`, and are committed like any other file:

    program/evidence/<task_id>/results/<utc-compact>-<sha256[:12]>.json
    program/evidence/<task_id>/acceptance/<utc-compact>-<sha256[:12]>.json
    program/evidence/<task_id>/plants/<utc-compact>-<sha256[:12]>.json      (0.5.3: deferred planted-bug chunks)

`<utc-compact>` is the UTC append time `YYYYMMDDTHHMMSSffffffZ`, so names sort in append order; the digest in the
name is the sha256 of the file's bytes. The kit creates a record once, read-only, through a temporary file that is
hard-linked to its final name (an existing name is never replaced), and never modifies or deletes one.
Immutability is enforced through git, not a file system boundary (`integrity`): a record whose bytes no longer hash
to its name is refused as "immutable record altered", and a commit that modifies or deletes a record file is refused
as "evidence history rewritten", unless HEAD has the record's bytes back (0.7.5, KF-76: a record committed by
mistake, deleted, then restored byte for byte stays the record its name proves).

Each task has one pointer, `program/evidence/<task_id>/latest.json`, the only mutable evidence file: it names the
task's latest `results` and latest `acceptance` record (digest, repository-relative path, and a few fields of the
record) and, from 0.5.3, an optional `plants` list naming every `plants` record of the task (`pk gate plants`: the
verdicts of planted-bug rows a results record deferred, each bound to that record by digest in `part_of`).
An append replaces its own task's pointer atomically and touches no other task's file, so two task
branches never edit the same evidence file. Every check reads the latest record through the pointer; older records
stay as history (`pk evidence history`). In memory the pointers are read together as one mapping
(`read_index`), task id -> {kind: entry}.

Release fingerprint records (`program/evidence/fingerprint/<head12>/`, written by `pk fingerprint run`) are not
task records and have no pointer, but they are immutable in the same way: `rewritten` refuses a commit that modified
or deleted a tracked file under that directory.

Known limits: records are not signed; a record rewritten consistently together with its name and its pointer, in
a history that is itself rewritten, is not detected; a record deleted or changed and later restored byte for byte
(for a digest-named record, bytes that hash to its name; for a fingerprint file, the blob from before the change)
is not reported, although commits between saw it gone or different (a check run there failed on it).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from common import KitError, drop_bom, git, new_file, read_json, sha256_bytes, write_json

SCHEMA_VERSION = 1
KINDS = ("results", "acceptance")  # the kinds whose latest record a pointer names
PLANTS = "plants"  # 0.5.3: chunk records of deferred planted-bug rows; the pointer lists every one of them
RECORD_KINDS = KINDS + (PLANTS,)  # every record folder
BASE = "program/evidence"
POINTER = "latest.json"
FINGERPRINT_BASE = f"{BASE}/fingerprint"  # release fingerprint records (`pk fingerprint run`): immutable like a task record
RECORD_PATHSPECS = (*(f":(glob){BASE}/*/{kind}/**" for kind in RECORD_KINDS), f":(glob){FINGERPRINT_BASE}/**")
_COMPACT = "%Y%m%dT%H%M%S%fZ"
_NAME = re.compile(r"(\d{8}T\d{12}Z)-([0-9a-f]{12})\.json\Z")
_TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
RESULTS_FIELDS = ("digest", "path", "head", "produced_at")
ACCEPTANCE_FIELDS = ("digest", "path", "decision", "accepted_at", "results_digest")
PLANTS_FIELDS = ("digest", "path", "part_of", "head", "produced_at")  # one item of the pointer's `plants` list


def input_digests(inputs) -> dict[str, str] | None:
    """A results record's `inputs` as {path: sha256}, in whichever shape the record holds them; None when neither.

    Kit 0.4.0 and earlier wrote a mapping `{"<path>": "<sha256>"}`. From 0.4.1 the writer stores a list of
    `{"path": ..., "sha256": ...}` objects sorted by path (`input_list`): a path holding a word such as `token`,
    `secret` or `auth` followed by a hex value on the same JSON line is what a secret scanner's generic-key rule
    matches, so a committed record of the old shape could fail every later scan. A record is never rewritten, so
    every reader accepts both shapes through this one function. The digests themselves are checked by
    `evidence.validate_results`, not here; a list with a repeated path, or an item that is not exactly
    {path, sha256} with a string path, is neither shape.
    """
    if isinstance(inputs, dict):
        return dict(inputs)
    if not isinstance(inputs, list):
        return None
    found: dict[str, str] = {}
    for item in inputs:
        if not (isinstance(item, dict) and set(item) == {"path", "sha256"} and isinstance(item["path"], str)) \
                or item["path"] in found:
            return None
        found[item["path"]] = item["sha256"]
    return found


def input_list(digests: dict) -> list[dict]:
    """{path: sha256} as the list a results record stores from 0.4.1 on: `{"path", "sha256"}` objects by path."""
    return [{"path": path, "sha256": digest} for path, digest in sorted(digests.items())]


def check_task(task_id) -> str:
    if not isinstance(task_id, str) or not _TASK.match(task_id):
        raise KitError(f"not a usable task id: {task_id!r}")
    if task_id == "fingerprint":
        raise KitError("not a usable task id: 'fingerprint' names the release fingerprint directory "
                       f"({FINGERPRINT_BASE}/), whose files are never rewritten")
    return task_id


def _kind(kind) -> str:
    if kind not in RECORD_KINDS:
        raise KitError(f"unknown record kind {kind!r}; kinds are {', '.join(RECORD_KINDS)}")
    return kind


def pointer_path(task_id: str) -> str:
    """The repository-relative path of a task's pointer file."""
    return f"{BASE}/{check_task(task_id)}/{POINTER}"


# --- records ------------------------------------------------------------------------

def encode(data) -> bytes:
    """The bytes a record dict is stored as."""
    try:
        return (json.dumps(data, indent=2) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise KitError(f"cannot serialise the record as JSON: {exc}") from exc


def _next_stamp(directory: Path) -> str:
    """Now as `YYYYMMDDTHHMMSSffffffZ`, later than every record already in `directory` (names sort in append order)."""
    now = datetime.now(timezone.utc)
    names = [m.group(1) for m in map(_NAME.match, os.listdir(directory)) if m] if directory.is_dir() else []
    if names:
        last = datetime.strptime(max(names), _COMPACT).replace(tzinfo=timezone.utc)
        if now <= last:
            now = last + timedelta(microseconds=1)
    return now.strftime(_COMPACT)


def append(root, task_id: str, kind: str, data) -> dict:
    """Add one record file (a dict, or its exact bytes); never replaces anything.

    Returns {digest, path (relative to the repository root), file (absolute)}. The file is created read-only
    through a temporary file in the same directory that is hard-linked to its final name, so a half-written record
    never carries a record's name and an existing record can never be overwritten.
    """
    check_task(task_id)
    _kind(kind)
    raw = data if isinstance(data, bytes) else encode(data)
    digest = sha256_bytes(raw)
    directory = Path(root) / BASE / task_id / kind
    name = "?"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        name = f"{_next_stamp(directory)}-{digest[:12]}.json"
        fd, tmp = new_file(directory, f".{name}.")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o444)
            os.link(tmp, directory / name)
        finally:
            os.unlink(tmp)
    except FileExistsError as exc:
        raise KitError(f"refusing to replace the existing record {BASE}/{task_id}/{kind}/{name}") from exc
    except OSError as exc:
        raise KitError(f"cannot append to {directory}: {exc.strerror or exc}") from exc
    return {"digest": digest, "path": f"{BASE}/{task_id}/{kind}/{name}", "file": directory / name}


def check_rel(rel) -> tuple[str, str, str]:
    """(task_id, kind, name) of a repository-relative record path; KitError for anything else."""
    parts = PurePosixPath(rel).parts if isinstance(rel, str) and "\\" not in rel else ()
    if len(parts) != 5 or "/".join(parts[:2]) != BASE or not _TASK.match(parts[2]) or parts[3] not in RECORD_KINDS \
            or not _NAME.match(parts[4]):
        raise KitError(f"not an evidence record path ({BASE}/<ID>/<kind>/<utc>-<digest>.json): {rel!r}")
    return parts[2], parts[3], parts[4]


def altered(rel: str, raw: bytes) -> str | None:
    """Why a record file's bytes no longer match its name, or None."""
    match = _NAME.match(PurePosixPath(rel).name)
    actual = sha256_bytes(raw)
    if match is None or match.group(2) != actual[:12]:
        return f"immutable record altered: {rel} (its bytes hash to {actual})"
    return None


def parse(rel: str, raw: bytes, digest: str | None = None) -> dict:
    """The record `raw` read from `rel`, after checking its bytes still hash to its name (and to `digest`)."""
    check_rel(rel)
    problem = altered(rel, raw)
    if problem is None and digest is not None and sha256_bytes(raw) != digest:
        problem = f"immutable record altered: {rel} hashes to {sha256_bytes(raw)}, not the pointed-at {digest}"
    if problem:
        raise KitError(problem)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise KitError(f"evidence record {rel} is not valid JSON: {' '.join(str(exc).split())}") from exc
    if not isinstance(data, dict):
        raise KitError(f"evidence record {rel} is not a JSON object")
    return data


def load(root, rel: str, digest: str | None = None, ref: str | None = None) -> dict:
    """The record at `rel` in the checkout at `root` (or, with `ref`, committed at that commit of the repository at
    `root`: 0.11.0), checked against its name (and `digest`)."""
    check_rel(rel)
    if ref is not None:
        raw = blob_at(root, ref, rel)
        if raw is None:
            raise KitError(f"evidence record {rel} is missing at {ref}")
        return parse(rel, raw, digest)
    try:
        raw = (Path(root) / rel).read_bytes()
    except OSError as exc:
        raise KitError(f"evidence record {rel} is missing: {exc.strerror or exc}") from exc
    return parse(rel, raw, digest)


def blob_at(root, ref: str, rel: str) -> bytes | None:
    """The exact bytes of the file `rel` committed at `ref` in the repository at `root`, or None when there is none
    (0.11.0: the store's readers take a commit as well as a checkout)."""
    import subprocess

    try:
        proc = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{ref}:{rel}"], capture_output=True)
    except (OSError, ValueError) as exc:
        raise KitError(f"cannot run git: {exc}") from exc
    return proc.stdout if proc.returncode == 0 else None


def _pointer_data(root, task_id: str, ref: str | None):
    """(the parsed JSON of the task's pointer, where it was read) in the checkout at `root` or at `ref`; (None, where)
    when the task has none."""
    rel = pointer_path(task_id)
    if ref is None:
        path = Path(root) / rel
        return (read_json(path) if path.exists() else None), rel
    where = f"{rel} at {ref}"
    raw = blob_at(root, ref, rel)
    if raw is None:
        return None, where
    try:
        return json.loads(drop_bom(raw.decode("utf-8"))), where
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise KitError(f"{where}: invalid JSON: {' '.join(str(exc).split())}") from exc


# --- the pointers ---------------------------------------------------------------------

def _entry_problem(kind: str, entry) -> str | None:
    fields = RESULTS_FIELDS if kind == "results" else ACCEPTANCE_FIELDS
    if not isinstance(entry, dict) or set(entry) != set(fields):
        return f"must hold exactly {', '.join(fields)}"
    if any(not isinstance(entry[key], str) for key in fields):
        return "every field must be a string"
    if not _HEX64.match(entry["digest"]):
        return "digest must be a 64-character lowercase hex sha256"
    try:
        check_rel(entry["path"])
    except KitError as exc:
        return str(exc)
    if not entry["path"].endswith(f"-{entry['digest'][:12]}.json"):
        return "path does not name the record of its digest"
    return None


def _plants_problem(item) -> str | None:
    if not isinstance(item, dict) or set(item) != set(PLANTS_FIELDS):
        return f"each item must hold exactly {', '.join(PLANTS_FIELDS)}"
    if any(not isinstance(item[key], str) for key in PLANTS_FIELDS):
        return "every field must be a string"
    if not _HEX64.match(item["digest"]) or not _HEX64.match(item["part_of"]):
        return "digest and part_of must be 64-character lowercase hex sha256 values"
    try:
        check_rel(item["path"])
    except KitError as exc:
        return str(exc)
    if not item["path"].endswith(f"-{item['digest'][:12]}.json"):
        return "path does not name the record of its digest"
    return None


def _parse_plants(data, task_id: str, where: str) -> list[dict]:
    """The pointer's optional `plants` list (0.5.3), checked; [] for a pointer without one."""
    items = data.get(PLANTS, [])
    if not isinstance(items, list):
        raise KitError(f"{where}: plants: must be a list")
    seen = set()
    for item in items:
        problem = _plants_problem(item)
        if problem is None and check_rel(item["path"])[:2] != (task_id, PLANTS):
            problem = "path names another task or kind"
        if problem is None and item["path"] in seen:
            problem = f"{item['path']} is listed twice"
        if problem:
            raise KitError(f"{where}: plants: {problem}")
        seen.add(item["path"])
    return [dict(item) for item in items]


def parse_pointer(data, task_id: str, where: str) -> dict:
    """{kind: entry} of a checked pointer of `task_id` (results and acceptance; the optional `plants` list is read
    by `read_plants`); KitError naming the first problem."""
    kinds = {key: value for key, value in data.items() if key in KINDS} if isinstance(data, dict) else {}
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION or data.get("task_id") != task_id \
            or set(data) - set(KINDS) - {PLANTS} != {"schema_version", "task_id"} or not kinds:
        raise KitError(f"{where}: not the evidence pointer of {task_id} (schema_version {SCHEMA_VERSION}, task_id, "
                       "and results and/or acceptance, and optionally plants)")
    _parse_plants(data, task_id, where)
    for kind, entry in kinds.items():
        problem = _entry_problem(kind, entry)
        if problem:
            raise KitError(f"{where}: {kind}: {problem}")
        if check_rel(entry["path"])[:2] != (task_id, kind):
            raise KitError(f"{where}: {kind}: path names another task or kind")
    return kinds


def pointer_from_text(text: str, task_id: str, where: str) -> dict:
    try:
        return parse_pointer(json.loads(text), task_id, where)
    except (ValueError, RecursionError) as exc:
        raise KitError(f"{where}: invalid JSON: {exc}") from exc


def read_pointer(root, task_id: str, ref: str | None = None) -> dict:
    """{kind: entry} of the task's pointer in the checkout at `root` (or committed at `ref`); {} when the task has
    none."""
    data, where = _pointer_data(root, task_id, ref)
    if data is None:
        return {}
    return parse_pointer(data, task_id, where)


def read_plants(root, task_id: str, ref: str | None = None) -> list[dict]:
    """The pointer's `plants` list of the task in the checkout at `root` (or committed at `ref`), each {digest, path,
    part_of, head, produced_at}; [] when the pointer has none or the task has no pointer."""
    data, where = _pointer_data(root, task_id, ref)
    if data is None:
        return []
    parse_pointer(data, task_id, where)
    return _parse_plants(data, task_id, where)


def plants_from_text(text: str, task_id: str, where: str) -> list[dict]:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise KitError(f"{where}: invalid JSON: {exc}") from exc
    parse_pointer(data, task_id, where)
    return _parse_plants(data, task_id, where)


def read_index(root) -> dict:
    """Every task pointer of the checkout at `root`, as {schema_version, tasks: {task_id: {kind: entry}}}."""
    tasks = {}
    base = Path(root) / BASE
    for path in sorted(base.glob(f"*/{POINTER}")) if base.is_dir() else []:
        task_id = path.parent.name
        if not _TASK.match(task_id):
            raise KitError(f"{BASE}/{task_id}/{POINTER}: not a usable task directory name")
        tasks[task_id] = read_pointer(root, task_id)
    return {"schema_version": SCHEMA_VERSION, "tasks": tasks}


def _write_pointer(root, task_id: str, kinds: dict, plants: list[dict]) -> None:
    data = {"schema_version": SCHEMA_VERSION, "task_id": task_id,
            **{k: dict(sorted(v.items())) for k, v in sorted(kinds.items())}}
    if plants:  # a pointer without chunk records stays exactly as 0.5.2 wrote it
        data[PLANTS] = [dict(sorted(item.items())) for item in sorted(plants, key=lambda item: item["path"])]
    parse_pointer(data, task_id, pointer_path(task_id))
    write_json(Path(root) / pointer_path(task_id), data)


def set_entry(root, task_id: str, kind: str, entry: dict) -> None:
    """Point the task's pointer at `entry` for `kind`, replacing the file atomically; no other task's file changes.
    The pointer's `plants` list is kept as it is."""
    if kind == PLANTS:
        raise KitError("a plants record is listed, not pointed at: use store.record(root, task_id, 'plants', data)")
    kinds = dict(read_pointer(root, task_id))
    kinds[_kind(kind)] = entry
    _write_pointer(root, task_id, kinds, read_plants(root, task_id))


def add_plants_entry(root, task_id: str, item: dict) -> None:
    """Add one item to the pointer's `plants` list, replacing the file atomically. The task must have a pointer."""
    kinds = dict(read_pointer(root, task_id))
    if not kinds:
        raise KitError(f"{pointer_path(task_id)} names no results record: a plants record is bound to one")
    _write_pointer(root, task_id, kinds, [*read_plants(root, task_id), item])


def latest(index: dict, task_id: str, kind: str) -> dict | None:
    return index["tasks"].get(task_id, {}).get(kind)


def results_entry(appended: dict, data: dict) -> dict:
    return {"digest": appended["digest"], "path": appended["path"], "head": str(data.get("head", "")),
            "produced_at": str(data.get("produced_at", ""))}


def plants_entry(appended: dict, data: dict) -> dict:
    part_of = data.get("part_of") if isinstance(data.get("part_of"), dict) else {}
    return {"digest": appended["digest"], "path": appended["path"], "part_of": str(part_of.get("digest", "")),
            "head": str(data.get("head", "")), "produced_at": str(data.get("produced_at", ""))}


def acceptance_entry(appended: dict, data: dict) -> dict:
    return {"digest": appended["digest"], "path": appended["path"], "decision": str(data.get("decision", "")),
            "accepted_at": str(data.get("accepted_at", "")), "results_digest": str(data.get("evidence_sha256", ""))}


def record(root, task_id: str, kind: str, data) -> dict:
    """Append a record and point its task's pointer at it: the one way the kit adds evidence. Returns the append result.

    `data` is the record dict, or its exact bytes (an import keeps the bytes, so digests bound to them still hold).
    """
    try:
        parsed = json.loads(data.decode("utf-8")) if isinstance(data, bytes) else data
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise KitError(f"an evidence record must be JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise KitError("an evidence record must be a JSON object")
    appended = append(root, task_id, kind, data)
    if kind == PLANTS:
        add_plants_entry(root, task_id, plants_entry(appended, parsed))
        return appended
    entry = results_entry(appended, parsed) if kind == "results" else acceptance_entry(appended, parsed)
    set_entry(root, task_id, kind, entry)
    return appended


def load_latest(root, task_id: str, kind: str, index: dict | None = None) -> tuple[dict, dict] | None:
    """(pointer entry, record) of the latest `kind` record of `task_id`, or None when its pointer names none.

    `index` is the in-memory mapping `read_index` returns (all pointers); by default it is read now."""
    index = read_index(root) if index is None else index
    entry = latest(index, task_id, kind)
    if entry is None:
        return None
    return entry, load(root, entry["path"], entry["digest"])


# --- history ------------------------------------------------------------------------

def _record_files(root) -> list[str]:
    """Repository-relative paths of every file in or under a `results/`, `acceptance/` or `plants/` directory under
    program/evidence.

    Until 0.6.0 only direct children were listed, so a file in `results/sub/` was invisible to every check (a bug,
    KF-36); the kit writes records directly in the folder, so no record a program holds is new to the check. A hidden
    direct child is the temporary file of an append in flight and is left out, as before.
    """
    base = Path(root) / BASE
    found = []
    for kind in RECORD_KINDS:
        for folder in base.glob(f"*/{kind}"):
            for path in folder.rglob("*"):
                if path.is_file() and not (path.parent == folder and path.name.startswith(".")):
                    found.append(path.relative_to(root).as_posix())
    return sorted(found)


def history(root, task_id: str) -> list[dict]:
    """Every record of `task_id`, newest first: {kind, digest, path, head, at, decision, current, altered, references}.

    `current` is true for the record the task's pointer names; `altered` names a record whose bytes no longer match
    its name."""
    check_task(task_id)
    index = read_index(root)
    rows = []
    listed = {item["path"] for item in read_plants(root, task_id)}
    for kind in RECORD_KINDS:
        directory = Path(root) / BASE / task_id / kind
        if not directory.is_dir():
            continue
        current = latest(index, task_id, kind) if kind != PLANTS else None
        for name in os.listdir(directory):
            if not _NAME.match(name):
                continue
            rel = f"{BASE}/{task_id}/{kind}/{name}"
            raw = (directory / name).read_bytes()
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                data = {}
            data = data if isinstance(data, dict) else {}
            digest = sha256_bytes(raw)
            rows.append({"kind": kind, "digest": digest, "path": rel,
                         "head": str(data.get("source_commit" if kind == "acceptance" else "head", "")),
                         "at": str(data.get("accepted_at" if kind == "acceptance" else "produced_at", "")),
                         "decision": str(data.get("decision", "")) if kind == "acceptance" else "",
                         "references": data["references"] if kind == "results" and isinstance(
                             data.get("references"), list) else [],  # 0.7.0: legacy evidence the record cites
                         "current": (rel in listed) if kind == PLANTS else (
                             current is not None and current["path"] == rel and current["digest"] == digest),
                         "altered": altered(rel, raw)})
    rows.sort(key=lambda row: PurePosixPath(row["path"]).name, reverse=True)
    return rows


# --- integrity ------------------------------------------------------------------------

def rewritten(root, base: str | None = None, head: str = "HEAD") -> list[str]:
    """`evidence history rewritten: <path> modified|deleted in <commit>` for every commit in `base..head` (the whole
    history up to `head` when `base` is None) that modified or deleted a record file. Empty without commits.

    A change undone byte for byte by `head` is not reported (0.7.5, KF-76): the path is in `head`'s tree and, for a
    digest-named record, its bytes there hash to its name, else its blob there is the blob from before the change.
    A record deleted and later restored with identical bytes (a mistaken commit, then its revert) is then no
    rewrite; one still gone or different at `head` is."""
    span = f"{base}..{head}" if base else head
    try:
        git(root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}")
    except KitError:
        return []
    # `-m` shows a merge commit's changes against each parent, so a record dropped or edited while resolving a
    # merge (every task reaches main by a merge) is seen; a file that is merely new on one side shows as added.
    listing = git(root, "log", "-m", "--diff-filter=MD", "--no-renames", "--raw", "--no-abbrev", "--format=commit %H",
                  span, "--", *RECORD_PATHSPECS)
    changes, commit = [], "?"
    for line in listing.splitlines():
        if line.startswith("commit "):
            commit = line.split()[1]
        elif line.startswith(":") and "\t" in line:
            meta, path = line.split("\t", 1)  # `:<old mode> <new mode> <old blob> <new blob> <status>`
            fields = meta.split()
            changes.append((commit, path, "modified" if fields[4].startswith("M") else "deleted", fields[2]))
    unchanged = _unchanged_at(root, head, {(path, before) for _, path, _, before in changes}) if changes else set()
    found = []
    for commit, path, how, before in changes:
        message = f"evidence history rewritten: {path} {how} in {commit}"
        # one line per (path, commit), however many parents showed it
        if (path, before) not in unchanged and message not in found:
            found.append(message)
    return found


def _unchanged_at(root, head: str, changed: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """The (path, blob before a change) pairs whose bytes `head` proves unchanged (KF-76): the path is in `head`'s
    tree and, digest-named, its bytes there hash to its name; otherwise its blob there is the blob before.

    Two git processes at most, however many paths: one `ls-tree` of `head` and one `cat-file --batch`."""
    tree = {}
    for line in git(root, "ls-tree", "-r", "--full-tree", head, "--", BASE).splitlines():
        meta, _, path = line.partition("\t")
        mode_, kind, blob = meta.split()
        if kind == "blob" and mode_ != "120000":
            tree[path] = blob
    named = sorted({tree[path] for path, _ in changed if path in tree and _NAME.match(PurePosixPath(path).name)})
    hashed = {}
    if named:
        out, at = _git_raw(root, "cat-file", "--batch", data="".join(f"{blob}\n" for blob in named).encode()), 0
        for blob in named:
            end = out.index(b"\n", at)
            size = int(out[at:end].split()[2])
            hashed[blob] = sha256_bytes(out[end + 1:end + 1 + size])
            at = end + 1 + size + 1
    unchanged = set()
    for path, before in changed:
        now = tree.get(path)
        if now is None:
            continue
        match = _NAME.match(PurePosixPath(path).name)
        if (hashed[now][:12] == match.group(2)) if match else now == before:
            unchanged.add((path, before))
    return unchanged


def integrity(root, base: str | None = None, uncommitted: set[str] | frozenset = frozenset(),
              schema: bool = False) -> list[str]:
    """Every reason the evidence of the checkout at `root` cannot be trusted; empty when it can.

    (1) every record file's sha256 matches the digest in its name; (2) no commit in `base..HEAD` (the whole history
    when `base` is None), merge commits included, modified or deleted a record file; (3) every pointer entry names
    the newest record of its kind and resolves to a record committed at HEAD with its digest (paths in
    `uncommitted` may be new, not yet committed records); every item of a pointer's `plants` list resolves the same
    way, and every file in a task's `plants/` folder is listed there. With `schema`, (4) every record parses as a
    record of the kit's schema for its kind (the name only proves the bytes, not that they are a record).
    """
    problems, pending = check(root, base, schema)
    return problems + [f"{path}: not committed (pointed at by {owner})" for path, owner in pending
                       if path not in uncommitted]


def _schema_problem(rel: str, raw: bytes) -> str | None:
    """Why the record at `rel` (whose bytes match its name) is not a record of the kit's schema, else None.

    A file can be named after its own digest and still be anything; the store keeps only records."""
    from evidence import validate_acceptance, validate_plants, validate_results  # evidence imports this module
    kind = PurePosixPath(rel).parent.name
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return f"{rel}: not a {kind} record: it does not parse as JSON"
    problems = {"acceptance": validate_acceptance, PLANTS: validate_plants}.get(kind, validate_results)(data)
    if problems:
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        return f"{rel}: not a valid {kind} record: {problems[0]}{more}"
    return None


def check(root, base: str | None = None, schema: bool = False) -> tuple[list[str], list[tuple[str, str]]]:
    """(problems, pending) of the checks of `integrity`: `pending` lists (record path, pointer path) for each record a
    pointer names that is present with its digest but not committed yet; that alone is no problem here."""
    root = Path(root)
    problems = []
    for rel in _record_files(root):
        problem = altered(rel, (root / rel).read_bytes()) if _NAME.match(PurePosixPath(rel).name) else \
            f"{rel}: not a record name (<utc>-<sha256[:12]>.json)"
        if len(PurePosixPath(rel).parts) != 5:
            problem = f"{rel}: {_SUBDIRECTORY.format(kind=PurePosixPath(rel).parts[3])}"
        if schema and not problem and _NAME.match(PurePosixPath(rel).name) and len(PurePosixPath(rel).parts) == 5:
            problem = _schema_problem(rel, (root / rel).read_bytes())
        if problem:
            problems.append(problem)
    problems.extend(rewritten(root, base))
    pending: list[tuple[str, str]] = []
    try:
        index = read_index(root)
    except KitError as exc:
        return problems + [str(exc)], pending
    entries = [(task, kind, entry) for task, kinds in sorted(index["tasks"].items()) for kind, entry in kinds.items()]
    try:  # committed means in HEAD's tree; a record that is only staged is still pending
        tracked = set(git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", BASE).split("\0")) \
            if entries else set()
    except KitError:
        tracked = set()
    for task in sorted(index["tasks"]):
        try:
            items = read_plants(root, task)
        except KitError as exc:
            problems.append(str(exc))
            continue
        folder = root / BASE / task / PLANTS
        files = {f"{BASE}/{task}/{PLANTS}/{n}" for n in os.listdir(folder) if _NAME.match(n)} \
            if folder.is_dir() else set()
        for rel in sorted(files - {item["path"] for item in items}):
            problems.append(f"{pointer_path(task)}: plants: {rel} is not listed (every plants record is)")
        entries.extend((task, PLANTS, item) for item in items)  # a pointer always has an entry, so tracked is read
    for task, kind, entry in entries:
        where = f"{pointer_path(task)}: {kind}"
        try:
            raw = (root / entry["path"]).read_bytes()
        except OSError as exc:
            problems.append(f"{where}: evidence record {entry['path']} is missing: {exc.strerror or exc}")
            continue
        if sha256_bytes(raw) != entry["digest"]:
            problems.append(f"{where}: immutable record altered: {entry['path']} hashes to {sha256_bytes(raw)}, not "
                            f"the pointed-at {entry['digest']}")
            continue
        names = [n for n in os.listdir(root / BASE / task / kind) if _NAME.match(n)]
        newest = f"{BASE}/{task}/{kind}/{max(names)}"
        if kind != PLANTS and entry["path"] != newest:
            problems.append(f"{where}: names {entry['path']}, not the newest {kind} record {newest}")
            continue
        if entry["path"] not in tracked:
            pending.append((entry["path"], pointer_path(task)))
    return problems, pending


# --- the reserved folders of a task worktree (0.6.0, KF-36) ----------------------------------------------------

_SUBDIRECTORY = "in a subdirectory of {kind}/ (the kit writes records directly in it)"
RESERVED = "results/, acceptance/ and plants/"
_OUTSIDE = (f"run outputs go outside the repository; program/evidence/<ID>/{RESERVED.replace(' and ', ', ')} and "
            "latest.json are written only by the kit (the gate, pk gate plants, pk evidence accept)")


def _added_problem(rel: str, raw: bytes) -> str | None:
    """Why a file added under a record folder is not a kit record (its place, name, bytes and schema), else None."""
    parts = PurePosixPath(rel).parts
    if len(parts) != 5:
        return _SUBDIRECTORY.format(kind=parts[3])
    if not _NAME.match(parts[4]):
        return "not a record name (<utc>-<sha256[:12]>.json)"
    if altered(rel, raw):
        return f"its bytes hash to {sha256_bytes(raw)}, not the digest its name carries"
    problem = _schema_problem(rel, raw)
    return problem.removeprefix(f"{rel}: ") if problem else None


def _reserved(rel: str, prefix: str) -> str | None:
    """`record` for a path under a task's record folder, `pointer` for a task's latest.json, else None."""
    parts = PurePosixPath(rel).parts
    if not rel.startswith(prefix) or len(parts) < 4 or "/".join(parts[:2]) != BASE or parts[2] == "fingerprint":
        return None
    if len(parts) == 4 and parts[3] == POINTER:
        return "pointer"
    return "record" if len(parts) >= 5 and parts[3] in RECORD_KINDS else None


def _pointer_problem(rel: str, text: str | None) -> str | None:
    if not _TASK.match(PurePosixPath(rel).parts[2]):
        return "not a usable task directory name"
    if text is None:
        return "deleted"
    try:
        pointer_from_text(text, PurePosixPath(rel).parts[2], rel)
        plants_from_text(text, PurePosixPath(rel).parts[2], rel)
    except KitError as exc:
        return " ".join(str(exc).removeprefix(f"{rel}: ").split())
    return None


def tree_base(root) -> str:
    """The default base of `tree_problems`: the merge-base of HEAD with main."""
    from common import PRIMARY_BRANCH

    try:
        return git(root, "merge-base", PRIMARY_BRANCH, "HEAD")
    except KitError as exc:
        raise KitError(f"no merge-base of HEAD with {PRIMARY_BRANCH}: name the base with --base REF") from exc


def tree_problems(root, base: str | None = None, task_id: str | None = None) -> list[str]:
    """Every way the commits `base..HEAD` and the uncommitted state of the worktree `root` break the kit's ownership
    of the reserved evidence files (0.6.0, KF-36); empty when they do not. `task_id` limits it to that task.

    Refused, one line each naming the path, the commit (or the uncommitted state) and the fix: a modification or
    deletion of a file under `results/`, `acceptance/` or `plants/` (committed: the history check `rewritten`); an
    added file there that is not a digest-named record directly in its folder whose bytes match its name and that
    validates for its kind; and a changed `latest.json` that does not read as a pointer. `pk evidence check-tree`
    prints them, and the hand-back gate runs the same check before the build.
    """
    root = Path(root)
    base = base or tree_base(root)
    short = git(root, "rev-parse", "--short=12", base)
    prefix = f"{BASE}/{check_task(task_id)}/" if task_id else f"{BASE}/"
    rebuild = f"rebuild the branch from {short} without it (removing it in a later commit is a deletion too)"
    problems = [f"{line} (the kit never changes a record: rebuild the branch from {short} without that change)"
                for line in rewritten(root, base) if line.split(": ", 1)[1].startswith(prefix)]
    fields = [f for f in git(root, "diff", "--name-status", "--no-renames", "-z", base, "HEAD", "--", BASE).split("\0")
              if f]
    for status, rel in zip(fields[0::2], fields[1::2]):
        what = _reserved(rel, prefix)
        if what is None or (what == "record" and (status != "A" or any(f": {rel} " in line for line in problems))):
            continue  # a committed modification or deletion of a record is the history check's line
        commit = git(root, "log", "-1", "--format=%H", f"--diff-filter={'A' if what == 'record' else 'ADM'}",
                     f"{base}..HEAD", "--", rel) or "a merge commit"
        raw = None if status == "D" else _git_raw(root, "cat-file", "blob", f"HEAD:{rel}")
        if what == "record":
            problem = _added_problem(rel, raw)
            if problem:
                problems.append(f"{rel}: not a kit record ({problem}), added in {commit}: {_OUTSIDE}; {rebuild}")
        else:
            problem = _pointer_problem(rel, None if raw is None else raw.decode("utf-8", "replace"))
            if problem:
                problems.append(f"{rel}: changed in {commit} and does not read as a pointer ({problem}): only the kit "
                                f"writes it; restore it with git checkout {short} -- {rel} and commit")
    listing = _git_raw(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", BASE)
    entries = [e for e in listing.decode("utf-8", "surrogateescape").split("\0") if e]  # raw: a leading space counts
    for entry in entries:
        state, rel = entry[:2], entry[3:]
        what = _reserved(rel, prefix)
        path = root / rel
        if what == "pointer":
            problem = _pointer_problem(rel, path.read_text(encoding="utf-8", errors="replace")
                                       if path.is_file() else None)
            if problem:
                problems.append(f"{rel}: changed in the uncommitted state and does not read as a pointer ({problem}): "
                                f"only the kit writes it; restore it with git checkout -- {rel}")
        elif what == "record" and state[0] not in "A?":
            how = "deleted" if "D" in state else "modified"
            problems.append(f"{rel}: a committed record {how} in the uncommitted state: restore it with "
                            f"git checkout -- {rel}")
        elif what == "record" and path.is_file():
            parts = PurePosixPath(rel).parts
            if len(parts) == 5 and parts[4].startswith("."):
                continue  # the temporary file of an append in flight
            problem = _added_problem(rel, path.read_bytes())
            if problem:
                problems.append(f"{rel}: not a kit record ({problem}), in the uncommitted state: move it out; "
                                f"{_OUTSIDE}")
    return problems


def _git_raw(root: Path, *args: str, data: bytes | None = None) -> bytes:
    """git's stdout as bytes, never stripped (a status line may start with a space, a blob is exact bytes); `data`
    is its stdin."""
    import subprocess

    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, input=data)
    except OSError as exc:
        raise KitError(f"cannot run git: {exc.strerror or exc}") from exc
    if proc.returncode != 0:
        said = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise KitError(f"git {' '.join(args)} failed: {said[0] if said else f'exit {proc.returncode}'}")
    return proc.stdout

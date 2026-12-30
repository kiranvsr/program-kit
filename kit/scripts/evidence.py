#!/usr/bin/env python3
"""The evidence kit: commit-bound evidence records and the planted-bug runner (standard library only).

`Evidence(root, task_id)` records HEAD, the main branch and their merge-base, hashes inputs from
the committed blobs (never the working copy), runs commands as argv lists and records what they
really did, runs planted bugs on a throwaway mirror of HEAD, and appends a results record to the
task's committed, append-only record directory (`store.py`) only when every honesty precondition holds; the
task's pointer `program/evidence/<ID>/latest.json` then names it as the latest record, and the record it replaces
stays as history (`supersedes` names it). A record is a fingerprint: at commit `head` these inputs produced this
outcome. A later change never makes it stale; it only drifts from the tree at the checkout's HEAD (`pk stale`), and
the record carries no stale field. `pk evidence validate <record>` re-checks the invariants;
`gate_problems` adds what the hand-back gate, the binding check and `done` require on top of them.
`results.schema.json` describes the record those three accept: its planted-bug rows require ROW_KEYS
and PLANTED_KEYS, and `validate` refuses a row that lacks any of them.
`lint_record` keeps the evidence graph acyclic: a record binds only inputs that can change its outcome,
never a derived output (another record, an acceptance, a gate result, a status snapshot, a ledger, a claim
document or anything under `program/evidence/` but its tooling); only a gate record binds other records, by
digest (each child row says whether that child had drifted from the tree the gate ran on), and nothing binds a
gate record.
The kit never assumes a language: the caller passes the build and test argv lists.

Known limits:
- A record edited consistently by hand, renamed to its new digest and pointed at, still validates;
  binding it to the commit and re-running its commands is the reviewer's job.
- Gitignored files written by a command are invisible to the clean-tree check.
- `write` accepts zero commands and surviving planted bugs; the hand-back gate rejects them.
- The runner cannot know that a test command is not a test, or that a mutant only failed to import.
  Every planted-bug row therefore records the file, the edit and the build and test argv, so a
  reviewer can see it in the record.
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Iterator

import store
from common import KitError, find_root, git, read_json, run_argv, sha256_bytes, utc_now, write_json
from register import GATE_ID

SELF_TEST_ID = "self-test-noncompiling"
BROKEN_LINE = "def (:"  # cannot parse (Python) or compile (any compiled language)
OUTPUT_TAIL = 2000
KILL_REASONS = ("test failed", "build failed", "not killed")
TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
COMMAND_KEYS = ("label", "argv", "exit", "expected_exit", "as_expected", "derived", "output_sha256",
                "output_tail")
ROW_KEYS = ("id", "builds", "killed", "kill_reason", "test_output_sha256")  # what a planted-bug row found
PLANTED_KEYS = ("path", "find", "replace", "build_argv", "test_argv")  # what a row planted and what judged it
DEFINITION_KEYS = ("path", "find", "replace", "build_argv", "test_argv", "serial")  # what defines a row (0.5.3)
DEFERRED_KEYS = ("id", "deferred", *DEFINITION_KEYS, "definition_sha256")  # a deferred row of a results record
TIMING_KEYS = ("seconds", "rows", "workers")  # a results record's optional `planted_bugs_timing` (0.5.3)
_TIMED_OUT = 124
_NO_RUN = (_TIMED_OUT, 127)  # timeout, program not found: the shell conventions run_argv uses

_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*\Z")
_TOOLING = (".py", ".sh", ".toml")  # what may be bound under program/evidence/: produce.py and its helpers
_DERIVED_DIRS = ("program/evidence/", "program/claims/", "program/status/", "program/approvals/")
_DERIVED_FILES = ("program/controller-state.json", "program/progress.md", "program/HANDOFF.md",
                  "program/changes/register-log.md")
_RECORD_NAMES = ("results.json", "acceptance.json")
DECISIONS = ("accepted_development", "rejected")

# --- the `evidence` section of checks.yaml (0.5.2) ---------------------------------------------------------------
EVIDENCE_KEYS = ("plant_workers", "reuse_unchanged_code", "reuse_ignore", "reuse_compare", "step_timeout",
                 "plan_reuse_test", "plant_row_seconds", "producer_reuse_test", "early_plants")
STEP_TIMEOUT_FLOOR = 3600  # the evidence step's limit is never below this (seconds); evidence.step_timeout raises it
PLANT_WORKERS_ENV = "PK_PLANT_WORKERS"  # overrides evidence.plant_workers; an explicit `workers=` overrides both
GATE_TEST_ENV = "PK_GATE_TEST_RESULTS"  # the hand-back gate's test-step results, for `Evidence.reuse_gate_test`
# 0.10.0: the producer run the gate starts beside its test step writes its planted-bug verdicts to the file this names
# (and writes no record); the gate hands that file to the evidence step's producer through PK_GATE_PLANTS.
EARLY_PLANTS_ENV = "PK_PLANTS_EARLY"
GATE_PLANTS_ENV = "PK_GATE_PLANTS"
MAX_WORKERS = 64
JUDGED = ("parallel", "serial", "serial-recheck")  # a planted-bug row's optional `judged`, written by a parallel run
# A sign that a test failed because of the machine, not the mutant: a pool verdict showing one is judged again alone.
RESOURCE_ERROR = re.compile(
    r"EADDRINUSE|address already in use|port is already allocated"
    r"|ECONNREFUSED[^\n]*(?:127\.\d+\.\d+\.\d+|localhost|::1)"
    r"|out of memory|cannot allocate memory|ENOMEM|ENOSPC|no space left on device|EMFILE|too many open files"
    r"|timed out", re.IGNORECASE)
# A browser test that failed while tearing down, not because of the mutant (0.5.5, KF-30): a routed request answered
# after its page, context or browser closed. Producers that repeat e2e runs once per planted bug meet it often; a kill
# whose output shows it is judged once more, alone.
TEARDOWN_RACE = re.compile(
    r"response has been disposed|request context (?:has been )?disposed"
    r"|(?:target )?(?:page|context|browser)(?:, context or browser)? has been closed|target closed", re.IGNORECASE)


def _config_paths(value, key: str, under_program: bool) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise KitError(f"checks.yaml: evidence.{key} must be a list of paths")
    paths = []
    for item in value:
        while item.startswith("./"):
            item = item[2:]
        pure = PurePosixPath(item)
        if not item or item.startswith("/") or ".." in pure.parts:
            raise KitError(f"checks.yaml: evidence.{key}: {item!r} must be a path relative to the root")
        inside = item.startswith("program/")
        if under_program and not inside:
            raise KitError(f"checks.yaml: evidence.{key}: {item!r} is not under program/ (every path outside "
                           "program/ is compared already)")
        if not under_program and (inside or item.rstrip("/") == "program"):
            raise KitError(f"checks.yaml: evidence.{key}: {item!r} is under program/, which is never compared "
                           "unless evidence.reuse_compare names it")
        if not under_program and (item.rstrip("/") == "kit" or item.startswith("kit/")):
            raise KitError(f"checks.yaml: evidence.{key}: {item!r} is the kit, which is always compared")
        paths.append(item)
    return paths


def parse_config(value) -> dict:
    """The `evidence` section of checks.yaml: {plant_workers, reuse_unchanged_code, reuse_ignore, reuse_compare,
    step_timeout, plan_reuse_test, plant_row_seconds}.

    Absent means one worker, no reuse and no paths, which is how every program ran before 0.5.2, (0.5.5) no
    `step_timeout`: the gate scales the evidence step's limit from the last record (`gate.evidence_limit`), and
    (0.6.0, KF-33) `plan_reuse_test` false: the plan step runs every command of `## Exact Commands` itself.
    From 0.10.0, `producer_reuse_test` (default false) lets the producer's `run_command` take the hand-back gate's
    test-step result for a byte-identical argv run from the root, as `reuse_gate_test` does, and `early_plants`
    (default false) has the gate judge the planted bugs beside its test step (`gate.EarlyPlants`).
    `plant_row_seconds` (0.6.0) is the seconds one row slot of `pk gate plants --chunk-seconds` takes when no
    plants record or results record of the program measured it; absent, the kit's default.
    """
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: evidence must be a mapping of " + ", ".join(EVIDENCE_KEYS))
    unknown = sorted(str(key) for key in value if key not in EVIDENCE_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: evidence: unknown key {', '.join(unknown)} (expected {', '.join(EVIDENCE_KEYS)})")
    workers = value.get("plant_workers", 1)
    if workers is None:
        workers = 1
    if not (isinstance(workers, int) and not isinstance(workers, bool) and 1 <= workers <= MAX_WORKERS):
        raise KitError(f"checks.yaml: evidence.plant_workers must be a whole number from 1 to {MAX_WORKERS}")
    reuse = value.get("reuse_unchanged_code", False)
    if reuse is None:
        reuse = False
    if not isinstance(reuse, bool):
        raise KitError("checks.yaml: evidence.reuse_unchanged_code must be true or false")
    flags = {}
    for key in ("plan_reuse_test", "producer_reuse_test", "early_plants"):  # 0.6.0; the last two 0.10.0
        flag = value.get(key, False)
        if flag is None:
            flag = False
        if not isinstance(flag, bool):
            raise KitError(f"checks.yaml: evidence.{key} must be true or false")
        flags[key] = flag
    limit = value.get("step_timeout")
    if limit is not None and not (isinstance(limit, int) and not isinstance(limit, bool)
                                  and limit >= STEP_TIMEOUT_FLOOR):
        raise KitError(f"checks.yaml: evidence.step_timeout must be a whole number of seconds, at least "
                       f"{STEP_TIMEOUT_FLOOR}")
    row_seconds = value.get("plant_row_seconds")
    if row_seconds is not None and not (isinstance(row_seconds, (int, float)) and not isinstance(row_seconds, bool)
                                        and row_seconds > 0):
        raise KitError("checks.yaml: evidence.plant_row_seconds must be a number of seconds above 0 (one row slot of "
                       "pk gate plants --chunk-seconds)")
    return {"plant_workers": workers, "reuse_unchanged_code": reuse,
            "reuse_ignore": _config_paths(value.get("reuse_ignore"), "reuse_ignore", False),
            "reuse_compare": _config_paths(value.get("reuse_compare"), "reuse_compare", True),
            "step_timeout": limit, "plant_row_seconds": row_seconds, **flags}


def config_at(root, ref: str = "HEAD") -> dict:
    """The `evidence` section of `program/checks.yaml` as committed at `ref`; the defaults without the file."""
    import miniyaml  # late: only a run that reads its configuration needs the parser

    try:
        raw = _git_bytes(Path(root), "show", f"{ref}:program/checks.yaml")
    except KitError:
        return parse_config(None)
    try:
        data = miniyaml.loads(raw.decode("utf-8").removeprefix("\ufeff"))
    except (UnicodeDecodeError, miniyaml.YAMLError) as exc:
        raise KitError(f"program/checks.yaml at {ref} cannot be read: {exc}") from exc
    return parse_config(data.get("evidence") if isinstance(data, dict) else None)


def plant_workers(root, workers: int | None = None) -> int:
    """How many planted-bug rows run at once: `workers` when given, else PK_PLANT_WORKERS, else
    `evidence.plant_workers` of the committed checks.yaml, else 1."""
    if workers is None:
        raw = os.environ.get(PLANT_WORKERS_ENV, "").strip()
        if raw:
            if not raw.isdigit():
                raise KitError(f"{PLANT_WORKERS_ENV} must be a whole number from 1 to {MAX_WORKERS}, not {raw!r}")
            workers = int(raw)
        else:
            workers = config_at(root)["plant_workers"]
    if not (isinstance(workers, int) and not isinstance(workers, bool) and 1 <= workers <= MAX_WORKERS):
        raise KitError(f"planted-bug workers must be a whole number from 1 to {MAX_WORKERS}, not {workers!r}")
    return workers


def definition_digest(row: dict) -> str:
    """The sha256 of a planted-bug row's definition (DEFINITION_KEYS, `serial` false when absent), as canonical JSON.

    A deferred row of a results record carries it, and every row of a `plants` record carries the digest of the
    definition it judged, so a chunk can be checked against the row the gate recorded."""
    import json

    definition = {key: row.get(key) for key in DEFINITION_KEYS}
    definition["serial"] = bool(definition["serial"])
    return sha256_bytes(json.dumps(definition, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def is_deferred(row) -> bool:
    """Whether a planted-bug row of a results record was deferred (0.5.3): recorded with its definition, not judged."""
    return isinstance(row, dict) and row.get("deferred") is True


def required_keys(name: str) -> list[str]:
    """Required top-level keys of kit/templates/<name>.schema.json (`results` or `acceptance`)."""
    if name not in ("results", "acceptance"):
        raise KitError(f"unknown evidence schema: {name}")
    schema = read_json(TEMPLATES / f"{name}.schema.json")
    keys = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        raise KitError(f"{name}.schema.json: 'required' must be a list of key names")
    return keys


def _git_bytes(root: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    except OSError as exc:
        raise KitError(f"cannot run git: {exc.strerror or exc}") from exc
    if proc.returncode != 0:
        lines = [ln.strip() for ln in proc.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
        raise KitError(f"git {' '.join(args)} failed: {lines[0] if lines else f'exit {proc.returncode}'}")
    return proc.stdout


def _argv(value, what: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(part, str) for part in value):
        raise KitError(f"{what} must be a non-empty argv list of strings, not a shell string")
    return list(value)


def _then(body: Callable[[], object], cleanup: Callable[[], str | None], describe: Callable[[object], str]):
    """`body()`, then `cleanup()` whatever happened (it returns why it failed, or None); return the body's result.

    A cleanup failure never replaces or hides what the body did. After a KitError both are raised as one
    KitError, the body's first; any other exception is raised as it is, with the cleanup failure attached as a
    note; after a result the KitError says what the body gave (`describe(result)`), then why the cleanup failed.
    """
    try:
        result = body()
    except BaseException as exc:
        problem = cleanup()
        if problem and isinstance(exc, KitError):
            raise KitError(f"{exc}; {problem}") from exc
        if problem:
            exc.add_note(problem)
        raise
    problem = cleanup()
    if problem:
        raise KitError(f"{describe(result)}; {problem}")
    return result


RUN_TMP_PREFIX = "pk-plant-tmp-"  # each planted-bug run's own temp folder: pk-plant-tmp-<pid>-<random> (0.6.1)


def _remove_tree(path: str) -> None:
    """Remove `path` whatever a test left in it, read-only folders too; what cannot be removed stays, silently."""
    def retry(function, name, *_):
        try:
            os.chmod(os.path.dirname(name) or name, 0o700)
            os.chmod(name, 0o700)
            function(name)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # pragma: no cover - the 3.11 spelling of the same handler
        shutil.rmtree(path, onerror=retry)


def sweep_run_tmp() -> list[str]:
    """Remove the run folders a killed planted-bug run left in the temp folder: those whose pid is not running.

    A run removes its own folder after a timeout or a killed command; only a runner that was itself killed leaves
    one, and the next run of any runner clears it here. A running pid's folders are never touched."""
    parent = tempfile.gettempdir()
    removed = []
    try:
        entries = [entry.name for entry in os.scandir(parent) if entry.name.startswith(RUN_TMP_PREFIX)]
    except OSError:
        return removed
    for name in entries:
        pid = name[len(RUN_TMP_PREFIX):].split("-", 1)[0]
        if not pid.isdigit() or int(pid) == os.getpid() or _pid_runs(int(pid)):
            continue
        _remove_tree(os.path.join(parent, name))
        removed.append(name)
    return removed


def _pid_runs(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@contextmanager
def run_tmp(env: dict) -> Iterator[dict]:
    """`env` with TMPDIR, TMP and TEMP set to a fresh folder for one planted-bug run, removed after it whatever
    happened (0.6.1, KF-49): a test that leaks a temp folder leaks it into this one, not once per run into the
    machine's temp folder."""
    path = os.path.join(tempfile.gettempdir(), f"{RUN_TMP_PREFIX}{os.getpid()}-{secrets.token_hex(6)}")
    os.mkdir(path, 0o700)  # not mkdtemp: callers count the mirrors the runner makes with it
    try:
        yield dict(env, TMPDIR=path, TMP=path, TEMP=path)
    finally:
        _remove_tree(path)


def _clear_bytecode(mirror: Path) -> None:
    """Remove every __pycache__ under the mirror so no stale bytecode outlives an edit."""
    for dirpath, dirnames, _ in os.walk(mirror):
        for name in [n for n in dirnames if n == "__pycache__"]:
            shutil.rmtree(os.path.join(dirpath, name), ignore_errors=True)
            dirnames.remove(name)


class _MirrorCleanup:
    """What every throwaway mirror shares: its restore to the commit it was made at, and its removal.

    `Evidence.planted_bugs` and `PlantJudge` both use it, so a re-judged row runs on exactly the mirror the gate's
    runner uses. A subclass sets `self.root` and `self._mirror`; `_after_restore` runs after every restore.
    """

    root: Path
    _mirror: "Path | None"

    def _remove_mirror(self, mirror: Path, added: bool) -> str | None:
        """Remove the mirror; why that failed, or None."""
        if not added:  # git never registered it: remove the empty directory this call created
            shutil.rmtree(mirror, ignore_errors=True)
            return None
        try:
            git(self.root, "worktree", "remove", "--force", str(mirror))
        except KitError as exc:
            return f"cannot remove mirror {mirror}: {exc}"
        return None

    def _restore(self, mirror: Path) -> None:
        """Return the whole mirror to HEAD: tracked edits undone, untracked and ignored files removed.

        Refuses unless `mirror` is the temp directory this instance created and is its own git top level,
        so `git clean` can never reach the project.
        """
        if self._mirror is None or mirror != self._mirror or mirror == self.root \
                or not mirror.name.startswith("pk-mirror-"):
            raise KitError(f"refusing to clean {mirror}: not the mirror this run created")
        if Path(git(mirror, "rev-parse", "--show-toplevel")).resolve() != mirror.resolve():
            raise KitError(f"refusing to clean {mirror}: it is not its own worktree")
        git(mirror, "checkout", "--", ".")
        git(mirror, "clean", "-fdxq")

    def _restore_problem(self, mirror: Path) -> str | None:
        """Restore the mirror; why that failed, or None."""
        try:
            self._restore(mirror)
            self._after_restore(mirror)
        except (KitError, OSError) as exc:
            return f"the mirror could not be restored: {exc}"
        return None

    def _after_restore(self, mirror: Path) -> None:
        """Hook run after every restore; the evidence runner needs nothing more."""


class Evidence(_MirrorCleanup):
    """One task's evidence run. Construction records the starting state; nothing is written until `write`."""

    def __init__(self, root: Path, task_id: str, main: str = "main"):
        if not isinstance(task_id, str) or not task_id:
            raise KitError("task_id must be a non-empty string")
        if not _REF.match(main):
            raise KitError(f"not a usable branch name: {main}")
        self.root = Path(root).resolve()
        self.task_id = task_id
        self.main = main
        top = Path(git(self.root, "rev-parse", "--show-toplevel")).resolve()
        if top != self.root:  # `HEAD:<path>` is relative to the top level, so the two must agree
            raise KitError(f"root must be the git top level: {self.root} is inside {top}")
        self.head = git(self.root, "rev-parse", "HEAD")
        self.main_sha = git(self.root, "rev-parse", "--verify", main + "^{commit}")
        self.merge_base = git(self.root, "merge-base", "HEAD", main)
        self.start_dirty = self._dirty_paths()
        self.inputs: dict[str, str] = {}
        self.commands: list[dict] = []
        self.planted_bug_rows: list[dict] = []
        self._mirror: Path | None = None  # the mirror this instance created and may restore
        self.blocked_by: list[str] = []
        self.deviations: list[str] = []
        self.children: list[dict] = []  # a gate record's child records, by digest
        self.reused_from: dict | None = None  # {path, digest, head} of the record a reused run copied (0.5.2)
        self.planted_bugs_timing: dict | None = None  # {seconds, rows, workers} of the judged rows (0.5.3)
        self.plants_reused_from: list[dict] | None = None  # plants records of the reused record (0.5.3)
        self.references: list[dict] = []  # {path, sha256} of legacy evidence the work builds on (0.7.0)
        self.gate_run: dict | None = gate_run_context(self.task_id, self.head)  # what the gate says of its run (0.9.0)

    @classmethod
    def judging_at(cls, root, head: str) -> "Evidence":
        """A runner that only judges planted-bug rows in mirrors of `head` (`pk gate plants`): it records nothing,
        hashes nothing and never writes a results record."""
        run = cls.__new__(cls)
        run.root, run.head, run.task_id = Path(root).resolve(), head, ""
        run._mirror = None
        return run

    # --- tree ------------------------------------------------------------------

    def _dirty_paths(self) -> list[str]:
        lines = git(self.root, "status", "--porcelain").splitlines()
        return [ln.split(None, 1)[1] if len(ln.split(None, 1)) == 2 else ln for ln in lines]

    def require_clean_tree(self) -> None:
        """Raise KitError listing the paths if `git status --porcelain` is not empty."""
        dirty = self._dirty_paths()
        if dirty:
            raise KitError("working tree is not clean: " + ", ".join(dirty))

    # --- inputs ----------------------------------------------------------------

    @staticmethod
    def _norm(path) -> str:
        """A root-relative posix path; absolute paths, `..` and the root itself are refused."""
        if not isinstance(path, str) or not path:
            raise KitError("path must be a non-empty string")
        if path.startswith("/") or PureWindowsPath(path).is_absolute():
            raise KitError(f"path must be relative to the root: {path}")
        pure = PurePosixPath(path)
        if ".." in pure.parts:
            raise KitError(f"path must not contain '..': {path}")
        if not pure.parts:
            raise KitError(f"path must name a file or directory: {path}")
        return pure.as_posix()

    def _object_type(self, path: str) -> str | None:
        try:
            return git(self.root, "cat-file", "-t", f"HEAD:{path}")
        except KitError:
            return None

    def _blob(self, path: str) -> bytes:
        return _git_bytes(self.root, "cat-file", "blob", f"HEAD:{path}")

    def hash_inputs(self, paths: list[str]) -> dict[str, str]:
        """sha256 of each path's blob at HEAD, sorted by path; directories expand to their tracked files.

        Hashing goes through `git cat-file blob`, so a dirty working copy cannot change a hash.
        A tracked symlink is hashed as its link text (what git stores), never its target.
        The result is also merged into `self.inputs`.
        """
        found: dict[str, str] = {}
        for raw in paths:
            path = self._norm(raw)
            kind = self._object_type(path)
            if kind is None:
                raise KitError(f"input is not tracked at HEAD: {path}")
            if kind == "tree":
                listing = git(self.root, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", path)
                files = [name for name in listing.split("\0") if name]
            elif kind == "blob":
                files = [path]
            else:
                raise KitError(f"input is neither a file nor a directory at HEAD: {path}")
            for name in files:
                found[name] = sha256_bytes(self._blob(name))
        found = dict(sorted(found.items()))
        self.inputs = dict(sorted({**self.inputs, **found}.items()))
        return found

    # --- references (0.7.0) -----------------------------------------------------

    def reference(self, path: str) -> dict:
        """Cite a file of an adopted programme's legacy evidence: {path, sha256} of its blob at HEAD, kept in the
        record's `references`, never in its inputs.

        A reference says "this builds on that old record" without re-binding it: it never makes the record drift and
        never counts toward its commands or planted bugs. The path must lie under `legacy_evidence_roots` of
        `program/adoption.yaml` and be a regular file committed at HEAD (never a symbolic link, nor a path below
        one); the gate checks it again at the record's head.
        """
        import adoption  # late: only an adopted programme cites legacy evidence

        path = self._norm(path)
        roots = adoption.evidence_roots(self.root)
        if not roots:
            raise KitError(f"reference {path}: only an adopted programme cites legacy evidence "
                           f"(no legacy_evidence_roots: {adoption.ADOPTION_FILE} does not exist)")
        if not adoption.under_roots(path, roots):
            raise KitError(f"reference {path} is not under the legacy evidence roots ({', '.join(roots)}); a file "
                           "of this programme's own work is an input (hash_inputs)")
        data, why = adoption.committed_file(self.root, "HEAD", path, "HEAD")
        if data is None:
            raise KitError(f"reference {path} {why}")
        found = {"path": path, "sha256": sha256_bytes(data)}
        self.references = [item for item in self.references if item["path"] != path] + [found]
        return dict(found)

    # --- commands --------------------------------------------------------------

    def run_command(self, label: str, argv: list[str], expect: int = 0,
                    parse: Callable[[str], dict] | None = None, cwd: Path | None = None,
                    timeout: int | None = None) -> dict:
        """Run `argv` (never through a shell) and record the real result.

        `derived` is `parse(output)` when given. If `parse` raises or returns a non-dict, `derived`
        is `{}` and `as_expected` is false: a field that could not be parsed is never "expected".
        """
        argv = _argv(argv, "command")
        if _early():  # 0.10.0: the run beside the gate's test step judges planted bugs only
            return self._early_row(label, argv, expect)
        if cwd is None:  # 0.10.0: evidence.producer_reuse_test, said by the gate's test-step file
            found = _gate_test_entry(self.root, self.head, argv, producer=True)
            if found is not None:
                return self._gate_row(label, argv, expect, parse, found)
        code, output = run_argv(argv, Path(cwd) if cwd is not None else self.root, timeout=timeout)
        record = self._command_record(label, argv, expect, parse, code, output)
        self.commands.append(record)
        return record

    def _gate_row(self, label: str, argv: list[str], expect: int, parse, found: dict) -> dict:
        """The row of a command the gate's test step ran (0.5.2): `from_gate_step`, the resumed time (0.8.0) and,
        for a gate train's member, the train whose test step ran it on the train's tree (0.13.0)."""
        record = {**self._command_record(label, argv, expect, parse, found["exit"], found["output"]),
                  "from_gate_step": "test"}
        if "resumed_at" in found:  # 0.8.0, KF-80: the gate resumed its test step from an earlier run of this tree
            record["gate_step_resumed_at"] = found["resumed_at"]
        if "train" in found:  # 0.13.0: test_scope.parts.changed found the result to hold for this member's tree
            record["gate_step_train"] = found["train"]
        self.commands.append(record)
        return record

    def _early_row(self, label: str, argv: list[str], expect: int) -> dict:
        """In the run beside the gate's test step (0.10.0) a command is not run: its row says it passed, so the
        producer goes on to its planted bugs. That run never writes a record (`write` refuses), and the evidence step
        runs the producer again for every command."""
        record = {"label": label, "argv": argv, "exit": expect, "expected_exit": expect, "as_expected": True,
                  "derived": {}, "output_sha256": sha256_bytes(b""), "output_tail": ""}
        self.commands.append(record)
        return record

    @staticmethod
    def _command_record(label: str, argv: list[str], expect: int, parse: Callable[[str], dict] | None, code: int,
                        output: str) -> dict:
        """The command row of a command that exited `code` printing `output` (what `run_command` records)."""
        derived: dict = {}
        parsed_ok = True
        if parse is not None:
            try:
                result = parse(output)
            except Exception:  # noqa: BLE001 - any parser failure is "not parsed"
                result = None
            if isinstance(result, dict):
                derived = result
            else:
                parsed_ok = False
        record = {
            "label": label, "argv": argv, "exit": code, "expected_exit": expect,
            "as_expected": code == expect and parsed_ok, "derived": derived,
            "output_sha256": sha256_bytes(output.encode("utf-8")), "output_tail": output[-OUTPUT_TAIL:],
        }
        return record

    def reuse_gate_test(self, label: str, argv: list[str], parse: Callable[[str], dict] | None = None,
                        expect: int = 0, timeout: int | None = None) -> dict:
        """The row `run_command(label, argv, expect, parse)` records, taken from the hand-back gate's own test step
        when that step ran exactly `argv` in this root at this head; otherwise the command is run.

        The gate's test step runs `checks.yaml`'s test commands in the task worktree at the head this run records,
        and hands their exit and full output to produce.py through PK_GATE_TEST_RESULTS. A command whose argv is
        byte-identical to one of them, run from the root (no `cwd`), is not run again: its row is built from that
        output as `run_command` would build it, and carries `from_gate_step: "test"` (and, from 0.8.0,
        `gate_step_resumed_at` when the gate took the step from an earlier run of the same tree). Without the
        variable (a run outside the gate), with a file for another root or head, or for any other command, this is
        `run_command`.
        """
        argv = _argv(argv, "command")
        if _early():
            return self._early_row(label, argv, expect)
        found = _gate_test_entry(self.root, self.head, argv)
        if found is None:
            return self.run_command(label, argv, expect=expect, parse=parse, timeout=timeout)
        return self._gate_row(label, argv, expect, parse, found)

    # --- planted bugs ----------------------------------------------------------

    def _check_table(self, table) -> list[dict]:
        """Validate every row against HEAD before anything runs; a bad row is a table error."""
        if not isinstance(table, list) or not table:
            raise KitError("planted-bug table must be a non-empty list of rows")
        rows, seen = [], set()
        for index, raw in enumerate(table, 1):
            if not isinstance(raw, dict):
                raise KitError(f"planted-bug row {index} must be a mapping")
            rid = raw.get("id")
            if not isinstance(rid, str) or not rid:
                raise KitError(f"planted-bug row {index} needs a string id")
            if rid == SELF_TEST_ID or rid in seen:
                raise KitError(f"planted bug {rid}: id is reserved or repeated")
            seen.add(rid)
            find, replace, args = raw.get("find"), raw.get("replace"), raw.get("test_args", [])
            if not isinstance(find, str) or not find or not isinstance(replace, str):
                raise KitError(f"planted bug {rid}: find must be a non-empty string and replace a string")
            if find == replace:
                raise KitError(f"planted bug {rid}: replace equals find, so nothing is planted")
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise KitError(f"planted bug {rid}: test_args must be a list of strings")
            serial, defer = raw.get("serial", False), raw.get("defer", False)
            if not isinstance(serial, bool):
                raise KitError(f"planted bug {rid}: serial must be true or false")
            if not isinstance(defer, bool):
                raise KitError(f"planted bug {rid}: defer must be true or false")
            path = self._norm(raw.get("path"))
            if self._object_type(path) != "blob":
                raise KitError(f"planted bug {rid}: {path} is not a tracked file at HEAD")
            mode = git(self.root, "ls-tree", "HEAD", "--", path).split(None, 1)[0]
            if mode not in ("100644", "100755"):  # a symlink would let the edit escape the mirror
                raise KitError(f"planted bug {rid}: {path} is not a regular file at HEAD (mode {mode})")
            try:
                text = self._blob(path).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise KitError(f"planted bug {rid}: {path} is not UTF-8 text") from exc
            count = text.count(find)
            if count != 1:
                raise KitError(f"planted bug {rid}: find occurs {count} times in {path} (it must occur exactly "
                               "once); fix the table")
            rows.append({"id": rid, "path": path, "find": find, "replace": replace, "test_args": args,
                         "serial": serial, "defer": defer})
        return rows

    def planted_bugs(self, table: list[dict], build: list[str] | None, test: list[str],
                     timeout: int | None = None, workers: int | None = None) -> list[dict]:
        """Apply each planted bug to a mirror of HEAD, build, run the test; return one row per bug.

        Row: `{id, builds, killed, kill_reason, test_output_sha256, path, find, replace, build_argv,
        test_argv}`: the last five say what was planted (the file and the edit) and which build and test
        argv judged it. The mirror is `git worktree add --detach` of HEAD in a fresh temp dir and is
        always removed; the working tree is never edited. A table row is
        `{id, path, find, replace, test_args}`, and optionally `serial: true` (see below); `test` is the
        base argv and a row's `test_args` are appended. `find` must occur exactly once in `path`.
        A row is killed only when the build passed and the test exited non-zero. The unmutated
        mirror must pass first, once per distinct `test_args`, so a test that already fails cannot
        "kill" anything. Bytecode caches are cleared around every run.

        A test exit of 127 or 124 (program not found, timeout) is never a kill: the row is
        `builds: false, kill_reason: "build failed"`, with or without a build step. The one exception is
        the self-test row when no build step was given: a timeout there raises KitError naming the timeout,
        because a hang is not a build failure and nothing else could tell the two apart.

        Pass a build step (for Python, `["python3", "-m", "compileall", "-q", "."]`). With `build=None`
        a syntax error is indistinguishable from a test failure, so the self-test row raises KitError
        whenever the broken file makes the test exit non-zero, and also when the test still passes. In
        practice `build=None` therefore always raises for a project whose tests load the mutated file.

        For an interpreted language a build step that only parses does not load the file: a mutant that
        parses but cannot be imported (a module-level NameError) passes the build and is recorded as
        killed by the test. Make the build step import the edited module when that difference matters.
        The runner also cannot tell that `test` is not a test; the row records both argv lists so a
        reviewer can.

        The last row is always `self-test-noncompiling`: the first row's file with a line that cannot
        parse or compile appended (its `find` is empty and its `replace` is that line). It must come
        back `builds: false, killed: false`; if it does not, the runner cannot tell a build failure
        from a test failure here and KitError is raised.

        A failure to restore or remove the mirror never replaces or hides what a row did: the error names
        the row's own error or result first, then the failure to clean up.

        Workers (0.5.2). `workers` rows are judged at once; None means PK_PLANT_WORKERS, else
        `evidence.plant_workers` of the committed `program/checks.yaml`, else 1. With one worker the run is
        exactly the one above: one mirror, restored between rows, and rows without a `judged` field. With more,
        every baseline and every row runs in its own fresh mirror (added and removed one at a time, so git's
        index lock never races), `serial: true` rows (and their baselines) and the self-test row run after the
        pool, one at a time, and every row gains `judged`: `parallel`, `serial`, or `serial-recheck` for a pool
        verdict that was judged again alone because it was not a clean kill (any row that did not build or was
        not killed, a kill whose output shows a resource error such as EADDRINUSE, ECONNREFUSED on localhost,
        a timeout, out of memory, ENOSPC or EMFILE, and every kill of a test whose baseline failed in the pool).
        A baseline that fails in the pool is run again alone before it can fail the run. The rows keep the
        table's order. Rows that use a browser or a fixed port must be marked `serial: true`. One line per
        finished baseline and row is printed to standard output.

        Deferred rows (0.5.3). A row marked `defer: true` is not judged here: it is recorded with its full definition
        (`deferred: true`, path, find, replace, build_argv, test_argv, serial and `definition_sha256`) and no
        verdict, in its table position. `pk gate plants` judges deferred rows later, at this record's head, and
        writes `plants` records bound to it; QA's acceptance and the merge need every deferred row killed there.
        `planted_bugs_all_killed` counts the judged rows only. The self-test row still runs, on the first row's file.

        Early verdicts (0.10.0, `evidence.early_plants`). In the run the gate starts beside its test step
        (PK_PLANTS_EARLY set) the rows are judged as above, written to that file with the timing, and the run ends
        (SystemExit 0) before any record. In the evidence step (PK_GATE_PLANTS naming that file) a killed row of the
        same head, file, edit, build and test argv, and a self-test row that did not build, are taken with
        `judged_early: true` (`_from_early`); every other row is judged here, so the verdicts are the serial ones.
        """
        rows = self._check_table(table)
        test = _argv(test, "test")
        build = _argv(build, "build") if build is not None else None
        count = plant_workers(self.root, workers)
        judged = [item for item in rows if not item["defer"]]
        early = _early()
        if early:
            _write_early(Path(early).with_name(Path(early).name + ".started"), {"head": self.head})
        taken, early_timing = self._from_early(rows, judged, build, test)
        left = [item for item in judged if item["id"] not in taken]
        sweep_run_tmp()
        started = time.monotonic()
        if left or SELF_TEST_ID not in taken:
            if count > 1:
                found = _PlantPool(self, left, build, test, timeout, count, first=rows[0]).run()
            else:
                found = self._serial_run(rows[0], left, build, test, timeout)
        else:
            found = []
        by_id = {**taken, **{row["id"]: row for row in found}}
        results = [self._deferred_row(item, build, test) if item["defer"] else by_id[item["id"]] for item in rows]
        results.append(by_id[SELF_TEST_ID])
        seconds = round(time.monotonic() - started, 1)
        if taken and early_timing is not None:  # the rows judged beside the gate's test step took that time too
            seconds = round(seconds + early_timing["seconds"], 1)
        self.planted_bugs_timing = {"seconds": seconds, "rows": len(judged) + 1, "workers": count}
        self.planted_bug_rows = results
        if early:  # 0.10.0: the run beside the gate's test step stops here; its verdicts are all it gives
            _write_early(Path(early), {"head": self.head, "root": str(self.root), "rows": results,
                                       "timing": dict(self.planted_bugs_timing)})
            print(f"plants beside the test step: {len(results)} row(s) judged, written for the evidence step",
                  flush=True)
            raise SystemExit(0)
        return results

    def _from_early(self, rows: list[dict], judged: list[dict], build: list[str] | None,
                    test: list[str]) -> tuple[dict[str, dict], dict | None]:
        """({row id: row}, timing) of the verdicts the gate's run beside its test step gave (0.10.0, PK_GATE_PLANTS)
        that this run takes: a killed row (and a self-test row that did not build) at this head, with the same file,
        edit, build and test argv (the root the two runs had is the only difference allowed in an argv). Any other
        row, a missing or unreadable file, or one of another head, is judged here as before. A taken row is this
        run's row with the verdict of that run and `judged_early: true`."""
        name = os.environ.get(GATE_PLANTS_ENV)
        if not name or _early():
            return {}, None
        try:
            data = read_json(Path(name))
        except KitError:
            return {}, None
        if not isinstance(data, dict) or data.get("head") != self.head or not isinstance(data.get("root"), str) \
                or not isinstance(data.get("rows"), list):
            return {}, None
        there, here = str(Path(data["root"]).resolve()), str(self.root)

        def same(theirs, mine) -> bool:
            if mine is None or theirs is None:
                return mine is None and theirs is None
            return isinstance(theirs, list) and [str(part).replace(there, "{root}") for part in theirs] == \
                [part.replace(here, "{root}") for part in mine]

        found = {row.get("id"): row for row in data["rows"] if isinstance(row, dict) and not is_deferred(row)}
        taken: dict[str, dict] = {}
        for item in judged:
            row = found.get(item["id"])
            if not (isinstance(row, dict) and row.get("killed") is True and row.get("builds") is True
                    and row.get("kill_reason") == "test failed"):
                continue
            argv = test + item["test_args"]
            if (row.get("path"), row.get("find"), row.get("replace")) != (item["path"], item["find"], item["replace"]) \
                    or not same(row.get("build_argv"), build) or not same(row.get("test_argv"), argv):
                continue
            taken[item["id"]] = self._early_taken(row, item, build, argv)
        first, row = rows[0], found.get(SELF_TEST_ID)
        argv = test + first["test_args"]
        if isinstance(row, dict) and row.get("builds") is False and row.get("killed") is False \
                and row.get("kill_reason") == "build failed" and row.get("path") == first["path"] \
                and same(row.get("build_argv"), build) and same(row.get("test_argv"), argv):
            taken[SELF_TEST_ID] = self._early_taken(row, {"id": SELF_TEST_ID, "path": first["path"],
                                                          "find": row.get("find"), "replace": row.get("replace")},
                                                    build, argv)
        if taken:
            print(f"plants: {len(taken)} row(s) taken from the judging beside the gate's test step; "
                  f"{len(judged) + 1 - len(taken)} judged now", flush=True)
        timing = data.get("timing")
        return taken, timing if isinstance(timing, dict) and isinstance(timing.get("seconds"), (int, float)) else None

    def _early_taken(self, row: dict, item: dict, build: list[str] | None, argv: list[str]) -> dict:
        taken = {"id": item["id"], "builds": row["builds"], "killed": row["killed"], "kill_reason": row["kill_reason"],
                 "test_output_sha256": row.get("test_output_sha256", ""),
                 **self._planted(item["path"], item["find"], item["replace"], build, argv)}
        if row.get("judged") in JUDGED:
            taken["judged"] = row["judged"]
        taken["judged_early"] = True
        return taken

    def _deferred_row(self, item: dict, build: list[str] | None, test: list[str]) -> dict:
        row = {"id": item["id"], "deferred": True,
               **self._planted(item["path"], item["find"], item["replace"], build, test + item["test_args"]),
               "serial": item["serial"]}
        row["definition_sha256"] = definition_digest(row)
        return row

    def _serial_run(self, first: dict, rows: list[dict], build: list[str] | None, test: list[str],
                    timeout: int | None) -> list[dict]:
        """One worker: one mirror of HEAD, restored between rows; the rows, then the self-test row on `first`."""
        mirror = Path(tempfile.mkdtemp(prefix="pk-mirror-"))
        added = []  # non-empty once git has registered the mirror
        self._mirror = mirror

        def run() -> list[dict]:
            git(self.root, "worktree", "add", "--detach", str(mirror), "HEAD")
            added.append(mirror)
            return self._run_rows(mirror, rows, build, test, timeout, first)

        try:
            return _then(run, lambda: self._remove_mirror(mirror, bool(added)),
                         lambda found: f"{len(found)} planted-bug rows ran")
        finally:
            self._mirror = None

    def _judge(self, mirror: Path, rid: str, path: str, edit: Callable[[bytes], bytes], build: list[str] | None,
               argv: list[str], timeout: int | None, cleaner: "_MirrorCleanup | None" = None
               ) -> tuple[bool, int | None, str, str]:
        """Edit `path` in the mirror, build, test, restore (through `cleaner`, by default this instance).

        Returns (builds, test exit or None, test output hash, the output of the failing build or of the test).
        """
        target = mirror / path

        def run() -> tuple[bool, int | None, str, str]:
            target.write_bytes(edit(target.read_bytes()))
            _clear_bytecode(mirror)
            with run_tmp(dict(os.environ, PYTHONDONTWRITEBYTECODE="1")) as env:
                if build is not None:
                    code, output = run_argv(build, mirror, env=env, timeout=timeout)
                    if code != 0:
                        return False, None, "", output
                code, output = run_argv(argv, mirror, env=env, timeout=timeout)
            builds = code not in _NO_RUN  # a timeout or a missing program is never a kill
            return builds, code, sha256_bytes(output.encode("utf-8")), output

        def gave(result) -> str:
            return (f"planted bug {rid} gave builds: {str(result[0]).lower()}, "
                    f"test exit: {'not run' if result[1] is None else result[1]}")

        return _then(run, lambda: (cleaner or self)._restore_problem(mirror), gave)

    def _attempt(self, mirror: Path, rid: str, path: str, edit: Callable[[bytes], bytes], build: list[str] | None,
                 argv: list[str], timeout: int | None,
                 cleaner: "_MirrorCleanup | None" = None) -> tuple[bool, int | None, str]:
        """Edit `path` in the mirror, build, test, restore. Returns (builds, test exit or None, test hash)."""
        return self._judge(mirror, rid, path, edit, build, argv, timeout, cleaner)[:3]

    def _baseline_problem(self, mirror: Path, build: list[str] | None, argv: list[str], rid: str,
                          timeout: int | None, cleaner: "_MirrorCleanup | None" = None) -> str | None:
        """Why the unmutated mirror does not build or pass `argv`, or None; the mirror is restored either way."""
        def run() -> str | None:
            with run_tmp(dict(os.environ, PYTHONDONTWRITEBYTECODE="1")) as env:
                if build is not None:
                    code, _ = run_argv(build, mirror, env=env, timeout=timeout)
                    if code != 0:
                        return (f"unmutated mirror does not build (exit {code}); fix the build before planting bugs "
                                f"(row {rid})")
                code, _ = run_argv(argv, mirror, env=env, timeout=timeout)
            if code != 0:
                return f"unmutated mirror fails its own test (exit {code}); a failing test kills nothing (row {rid})"
            return None

        return _then(run, lambda: (cleaner or self)._restore_problem(mirror),
                     lambda found: found or f"unmutated mirror passes its test (row {rid})")

    def _baseline(self, mirror: Path, build: list[str] | None, argv: list[str], rid: str,
                  timeout: int | None, cleaner: "_MirrorCleanup | None" = None) -> None:
        problem = self._baseline_problem(mirror, build, argv, rid, timeout, cleaner)
        if problem:
            raise KitError(problem)

    @staticmethod
    def _planter(item: dict) -> Callable[[bytes], bytes]:
        def plant(data: bytes) -> bytes:
            return data.decode("utf-8").replace(item["find"], item["replace"]).encode("utf-8")

        return plant

    def _row(self, item: dict, builds: bool, code: int | None, digest: str, build: list[str] | None,
             argv: list[str]) -> dict:
        """A planted-bug row from what its attempt gave: killed only when it built and the test exited non-zero."""
        if not builds:
            killed, reason = False, "build failed"
        elif code != 0:
            killed, reason = True, "test failed"
        else:
            killed, reason = False, "not killed"
        return {"id": item["id"], "builds": builds, "killed": killed, "kill_reason": reason,
                "test_output_sha256": digest, **self._planted(item["path"], item["find"], item["replace"], build, argv)}

    def _run_rows(self, mirror: Path, rows: list[dict], build: list[str] | None, test: list[str],
                  timeout: int | None, first: dict | None = None) -> list[dict]:
        results, checked = [], set()
        for item in rows:
            argv = test + item["test_args"]
            if tuple(argv) not in checked:
                self._baseline(mirror, build, argv, item["id"], timeout)
                checked.add(tuple(argv))
            builds, code, digest = self._attempt(mirror, item["id"], item["path"], self._planter(item), build, argv,
                                                 timeout)
            results.append(self._row(item, builds, code, digest, build, argv))
        first = rows[0] if first is None else first
        results.append(self._self_test(mirror, first, build, test + first["test_args"], timeout))
        return results

    @staticmethod
    def _planted(path: str, find: str, replace: str, build: list[str] | None, argv: list[str]) -> dict:
        """The PLANTED_KEYS of a row: the file, the edit, and the build and test argv that judged it."""
        return {"path": path, "find": find, "replace": replace,
                "build_argv": list(build) if build is not None else None, "test_argv": list(argv)}

    def _self_test(self, mirror: Path, first: dict, build: list[str] | None, argv: list[str],
                   timeout: int | None, cleaner: "_MirrorCleanup | None" = None) -> dict:
        def break_file(data: bytes) -> bytes:
            lead = b"" if not data or data.endswith(b"\n") else b"\n"
            return data + lead + BROKEN_LINE.encode() + b"\n"

        builds, code, digest = self._attempt(mirror, SELF_TEST_ID, first["path"], break_file, build, argv, timeout,
                                             cleaner)
        if build is None:
            if code == 0:
                raise KitError(f"self-test cannot be trusted: {first['path']} with an unparseable line still "
                               "passes the test, so a broken file is not detected; pass a build command")
            if code == _TIMED_OUT:  # a hang is not a build failure, and with no build step nothing tells them apart
                limit = f"after {timeout}s" if timeout is not None else f"(exit {code})"
                raise KitError(f"self-test cannot be trusted: the test timed out {limit} on {first['path']} with an "
                               "unparseable line, and without a build step a timeout cannot be told from a build "
                               "failure; pass a build command or a longer timeout")
            if builds:  # failed for some reason other than "program missing or timed out"
                raise KitError("self-test cannot be trusted: without a build step a build failure cannot be "
                               "told from a test failure; pass a build command")
        elif code is not None:  # the build step accepted the broken file
            raise KitError(f"planted-bug results cannot be trusted: the build step accepted an unparseable line "
                           f"in {first['path']} (test exit {code}), so the runner cannot tell a build failure from "
                           "a test failure for this project")
        return {"id": SELF_TEST_ID, "builds": False, "killed": False, "kill_reason": "build failed",
                "test_output_sha256": digest if code is not None else "",
                **self._planted(first["path"], "", BROKEN_LINE, build, argv)}

    # --- child records (gate records only) ----------------------------------------

    def bind_children(self, task_ids: list[str]) -> list[dict]:
        """Bind the latest results and acceptance record of each task by digest (a gate record only).

        Each child must have a results record its pointer names; its acceptance is bound when there is one. A record
        whose bytes no longer match its pointer is refused. Each row records the child's drift at HEAD: `fresh` when
        every input of its results record is unchanged, else `drifted`. Drift is information for the reader, never
        a failure. Returns the rows added to `self.children`.
        """
        import stale as stale_module  # lazy: stale imports nothing from here, but keep the module graph flat

        if not is_gate(self.task_id):
            raise KitError(f"{self.task_id} is not a gate: only a gate record binds other records")
        index = store.read_index(self.root)
        added = []
        for task_id in task_ids:
            if is_gate(task_id):
                raise KitError(f"binds a gate record: {task_id} (nothing may bind a gate record)")
            if store.latest(index, task_id, "results") is None:
                raise KitError(f"{task_id} has no results record in {store.pointer_path(task_id)}")
            entry = store.latest(index, task_id, "results")
            inputs = store.input_digests(store.load(self.root, entry["path"], entry["digest"]).get("inputs"))
            changed = stale_module.changed_inputs(self.root, self.head, inputs or {})
            drift = "drifted" if changed or inputs is None else "fresh"
            for kind in store.KINDS:
                entry = store.latest(index, task_id, kind)
                if entry is not None:
                    store.load(self.root, entry["path"], entry["digest"])
                    added.append({"task_id": task_id, "kind": kind, "digest": entry["digest"], "drift": drift})
        self.children = [*self.children, *added]
        return added

    # --- write -----------------------------------------------------------------

    def write(self, path=None) -> dict:
        """Append the results record to `program/evidence/<task>/results/` and point the task's pointer at it; return
        {digest, path (relative to the root), file}. Raise KitError listing every reason it refused (nothing is
        appended and the pointer is untouched).

        The checks run before anything is written, so the new record and pointer do not count as dirtying the tree.
        The record names the task's previous latest results record as `supersedes` (null for the first one).
        """
        if path is not None:
            raise KitError("Evidence.write takes no path since program-kit 0.2.0: the record is appended to "
                           "program/evidence/<ID>/results/ and program/evidence/<ID>/latest.json points at it")
        if _early():
            raise KitError(f"{EARLY_PLANTS_ENV} is set: the run beside the gate's test step judges planted bugs only "
                           "and writes no record")
        reasons: list[str] = []
        now_dirty = self._dirty_paths()
        head_now = git(self.root, "rev-parse", "HEAD")
        if self.start_dirty:
            reasons.append("tree was not clean at construction: " + ", ".join(self.start_dirty))
        if now_dirty:
            reasons.append("tree is not clean now: " + ", ".join(now_dirty))
        if head_now != self.head:
            reasons.append(f"HEAD moved from {self.head} to {head_now} during the run")
        unexpected = [cmd["label"] for cmd in self.commands if not cmd["as_expected"]]
        if unexpected:
            reasons.append("commands not as expected: " + ", ".join(unexpected))
        bugs = [row for row in self.planted_bug_rows if row["id"] != SELF_TEST_ID]
        judged = [row for row in bugs if not is_deferred(row)]
        if not self.planted_bug_rows:
            reasons.append("no planted-bug rows (run planted_bugs first)")
        else:
            if not bugs:
                reasons.append("no planted-bug rows besides the self-test row")
            if len(bugs) == len(self.planted_bug_rows):
                reasons.append(f"self-test row {SELF_TEST_ID} is missing")
        if not self.inputs:
            reasons.append("no inputs hashed (call hash_inputs)")
        previous = None
        try:
            store.check_task(self.task_id)
            entry = store.read_pointer(self.root, self.task_id).get("results")
            previous = entry["digest"] if entry is not None else None
        except KitError as exc:
            reasons.append(str(exc))
        if reasons:
            raise KitError("; ".join(reasons))
        data = {
            "task_id": self.task_id, "head": self.head, "main": self.main_sha, "merge_base": self.merge_base,
            "produced_at": utc_now(), "inputs": store.input_list(self.inputs), "commands": list(self.commands),
            "planted_bugs": list(self.planted_bug_rows),
            "planted_bugs_all_killed": all(row["killed"] for row in judged),
            "all_commands_as_expected": all(cmd["as_expected"] for cmd in self.commands),
            "tree_unchanged_by_run": True,
            "blocked_by": list(self.blocked_by), "deviations": list(self.deviations),
            "supersedes": previous,
        }
        if self.children:
            data["children"] = [dict(child) for child in self.children]
        if self.reused_from is not None:
            data["reused_from"] = dict(self.reused_from)
        if self.planted_bugs_timing is not None:
            data["planted_bugs_timing"] = dict(self.planted_bugs_timing)
        if self.plants_reused_from is not None:
            data["plants_reused_from"] = [dict(item) for item in self.plants_reused_from]
        if self.references:
            data["references"] = [dict(item) for item in self.references]
        if self.gate_run is not None:
            data["gate_run"] = json_copy(self.gate_run)
        # last line of defence: never append what validate or the lint would refuse
        problems = validate_results(data) + lint_record(data, self.root)
        if problems:
            raise KitError("; ".join(problems))
        appended = store.record(self.root, self.task_id, "results", data)
        return {key: appended[key] for key in ("digest", "path", "file")}


# --- the gate's test-step output (0.5.2) ------------------------------------------

def json_copy(value):
    """A deep copy of a JSON value."""
    return json.loads(json.dumps(value))


def gate_run_context(task_id: str, head: str) -> dict | None:
    """What the hand-back gate (or a gate train) says of the run that is producing this task's record at `head`
    (0.9.0): the `gate_run` of the file PK_GATE_TEST_RESULTS names, when that file is for this task and head; else
    None. `Evidence.write` records it as the record's `gate_run`: the test step's scope (mode, reason, filter, base)
    and, for a train member, the train (id, members in order, position, main and the tree it was tested on)."""
    name = os.environ.get(GATE_TEST_ENV)
    if not name:
        return None
    try:
        data = read_json(Path(name))
    except KitError:
        return None
    if not isinstance(data, dict) or data.get("task_id") != task_id or data.get("task_head") != head:
        return None
    found = data.get("gate_run")
    return json_copy(found) if isinstance(found, dict) and not gate_run_problems(found) else None


GATE_RUN_KINDS = ("handback", "train")
SCOPE_MODES = ("full", "affected", "none")


def gate_run_problems(value) -> list[str]:
    """Why a results record's optional `gate_run` (0.9.0) is malformed: {kind, test_scope?, train?}."""
    if not isinstance(value, dict) or value.get("kind") not in GATE_RUN_KINDS \
            or set(value) - {"kind", "test_scope", "train"}:
        return ["must be {kind: handback or train, test_scope?, train?}"]
    problems = []
    scope = value.get("test_scope")
    if "test_scope" in value and not (
            isinstance(scope, dict) and set(scope) == {"mode", "reason", "filter", "base"}
            and scope["mode"] in SCOPE_MODES and isinstance(scope["reason"], str)
            and (scope["base"] is None or (isinstance(scope["base"], str) and _HEX40.match(scope["base"])))
            and (scope["filter"] is None or (isinstance(scope["filter"], list) and all(
                isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv)
                for argv in scope["filter"])))):
        problems.append("test_scope must be {mode: full, affected or none, reason, filter: argv lists or null, "
                        "base: 40-hex sha or null}")
    train = value.get("train")
    if (value["kind"] == "train") != ("train" in value):
        problems.append("a train's record names its train, and only a train's")
    elif "train" in value and train_problems(train):
        problems.extend(train_problems(train))
    return problems


def train_problems(train) -> list[str]:
    """Why a `gate_run.train` (0.9.0) is malformed: {id, members: [{task_id, head}], position, main, tree}."""
    ok = (isinstance(train, dict) and set(train) == {"id", "members", "position", "main", "tree"}
          and isinstance(train["id"], str) and re.match(r"T-[0-9a-f]{12}\Z", train["id"])
          and isinstance(train["members"], list) and len(train["members"]) >= 2
          and all(isinstance(m, dict) and set(m) == {"task_id", "head"} and isinstance(m["task_id"], str)
                  and _REF.match(m["task_id"]) and isinstance(m["head"], str) and _HEX40.match(m["head"])
                  for m in train["members"])
          and len({m["task_id"] for m in train["members"]}) == len(train["members"])
          and _is_int(train["position"]) and 1 <= train["position"] <= len(train["members"])
          and all(isinstance(train[key], str) and _HEX40.match(train[key]) for key in ("main", "tree")))
    return [] if ok else ["train must be {id: T-<12 hex>, members: at least two distinct {task_id, head: 40-hex}, "
                          "position: 1-based, main: 40-hex, tree: 40-hex}"]


def _early() -> str | None:
    """The verdict file of the run beside the gate's test step (0.10.0), or None for any other run."""
    return os.environ.get(EARLY_PLANTS_ENV) or None


def _write_early(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def gate_test_output(root, head: str, argv: list[str], with_resumed: bool = False,
                     producer: bool = False) -> tuple | None:
    """(exit, full output) of `argv` as the hand-back gate's test step ran it in `root` at `head`, or None.

    Read from the file PK_GATE_TEST_RESULTS names: `{"root", "head", "commands": [{"argv", "exit", "output"}]}`.
    No variable, an unreadable or malformed file, another root or head, or no byte-identical argv gives None, so
    the caller runs the command itself. A command the gate took from a mark of an earlier run (0.8.0, KF-80) carries
    `resumed_at`; with `with_resumed` that time is a third item of the result. With `producer` (0.10.0, a plain
    `run_command`) the file must also say `producer_reuse: true`, which the gate writes when main's checks.yaml has
    `evidence.producer_reuse_test`. From 0.13.0 a gate train's file may also hold a `member` block
    `{"root", "head", "train", "commands"}`: the entries that serve that member's own root and head.
    """
    found = _gate_test_entry(root, head, argv, producer)
    if found is None:
        return None
    return (found["exit"], found["output"]) + ((found["resumed_at"],) if with_resumed and "resumed_at" in found
                                               else ())


_TRAIN_ID = re.compile(r"T-[0-9a-f]{12}\Z")


def _same_root(value, root) -> bool:
    return isinstance(value, str) and Path(value).resolve() == Path(root).resolve()


def _gate_test_entry(root, head: str, argv: list[str], producer: bool = False) -> dict | None:
    """{exit, output, resumed_at?, train?} of `argv` from the gate's test-step file (`gate_test_output`); `train`
    names the gate train whose test step ran it on the train's tree, for a member it serves (0.13.0)."""
    name = os.environ.get(GATE_TEST_ENV)
    if not name:
        return None
    try:
        data = read_json(Path(name))
    except KitError:
        return None
    if not isinstance(data, dict):
        return None
    block, train = data, None
    if data.get("head") != head or not _same_root(data.get("root"), root):
        block = data.get("member")
        if not (isinstance(block, dict) and block.get("head") == head and _same_root(block.get("root"), root)
                and isinstance(block.get("train"), str) and _TRAIN_ID.match(block["train"])):
            return None
        train = block["train"]
    if not isinstance(block.get("commands"), list):
        return None
    if producer and data.get("producer_reuse") is not True:
        return None
    scope = data.get("scope")
    if scope is not None and (not isinstance(scope, dict) or scope.get("mode") != "full"):
        return None  # 0.9.0: an affected (or no) test run is never the full suite a producer asks for
    for command in block["commands"]:
        if isinstance(command, dict) and command.get("argv") == argv and _is_int(command.get("exit")) \
                and isinstance(command.get("output"), str) and command.get("partial") is not True:
            found = {"exit": command["exit"], "output": command["output"]}
            if isinstance(command.get("resumed_at"), str):
                found["resumed_at"] = command["resumed_at"]
            if train is not None:
                found["train"] = train
            return found
    return None


# --- parallel planted-bug judging (0.5.2) -----------------------------------------

class _Slot(_MirrorCleanup):
    """The mirror of one job of a parallel run: its restore guard knows that mirror and no other."""

    def __init__(self, root: Path, mirror: Path):
        self.root = root
        self._mirror = mirror


class _PlantPool:
    """`Evidence.planted_bugs` with more than one worker (its docstring says what a run guarantees).

    Order: the baselines and the rows not marked `serial` in a pool of threads, each job in its own fresh mirror of
    the recorded head; then, one at a time, every baseline that failed in the pool, every pool verdict that is not a
    clean kill (or that a failed pool baseline puts in doubt), the serial rows with their baselines, and last the
    self-test row. A job's mirror is added and removed under one lock; nothing else is shared between jobs.
    """

    def __init__(self, ev: "Evidence", rows: list[dict], build: list[str] | None, test: list[str],
                 timeout: int | None, workers: int, first: dict | None = None, self_test: bool = True):
        self.ev, self.rows, self.build, self.test = ev, rows, build, test
        self.timeout, self.workers = timeout, workers
        self.first = first if first is not None else (rows[0] if rows else None)  # the self-test row's file
        self.self_test = self_test
        self._git_lock = threading.Lock()  # git worktree add and remove, one at a time
        self._print_lock = threading.Lock()
        self._done = 0

    def _argv(self, item: dict) -> list[str]:
        """The row's test argv: its own `test_argv` (a chunk of deferred rows), else the base test and its args."""
        return list(item["test_argv"]) if "test_argv" in item else self.test + item["test_args"]

    def _build(self, item: dict) -> list[str] | None:
        """The row's build argv: its own `build_argv` (a chunk of deferred rows), else the run's build."""
        return (list(item["build_argv"]) if item["build_argv"] is not None else None) if "build_argv" in item \
            else self.build

    def _key(self, item: dict) -> tuple:
        """What a baseline is shared by: the build and the test argv."""
        build = self._build(item)
        return (tuple(build) if build is not None else None, tuple(self._argv(item)))

    def _progress(self, what: str, verdict: str, judged: str, started: float, counts: bool) -> None:
        with self._print_lock:
            if counts:
                self._done += 1
            where = f" [{self._done}/{len(self.rows) + int(self.self_test)}]" if counts else ""
            print(f"{what}: {verdict} ({judged}, {time.monotonic() - started:.0f} s){where}", flush=True)

    def _in_mirror(self, body: Callable[[_Slot, Path], object], describe: Callable[[object], str]):
        """`body(slot, mirror)` in a fresh detached mirror of the recorded head, which is always removed."""
        mirror = Path(tempfile.mkdtemp(prefix="pk-mirror-"))
        slot = _Slot(self.ev.root, mirror)
        added = []

        def run():
            with self._git_lock:
                git(self.ev.root, "worktree", "add", "--detach", str(mirror), self.ev.head)
                added.append(mirror)
            return body(slot, mirror)

        def cleanup() -> str | None:
            with self._git_lock:
                return slot._remove_mirror(mirror, bool(added))

        return _then(run, cleanup, describe)

    def _baseline(self, key: tuple, rid: str, judged: str) -> str | None:
        """Why the unmutated mirror fails the build and test of `key`, or None."""
        started = time.monotonic()
        build, argv = (list(key[0]) if key[0] is not None else None), list(key[1])
        problem = self._in_mirror(
            lambda slot, mirror: self.ev._baseline_problem(mirror, build, argv, rid, self.timeout, slot),
            lambda found: found or f"unmutated mirror passes its test (row {rid})")
        verdict = "passes" if problem is None else ("fails, judged again alone" if judged == "parallel" else "fails")
        self._progress(f"baseline of {rid}", verdict, judged, started, counts=False)
        return problem

    def _judge(self, item: dict, judged: str) -> tuple[dict, str]:
        """(the row, the output that decided it) of one planted bug in its own mirror."""
        started = time.monotonic()
        argv, build = self._argv(item), self._build(item)
        builds, code, digest, output = self._in_mirror(
            lambda slot, mirror: self.ev._judge(mirror, item["id"], item["path"], self.ev._planter(item), build,
                                                argv, self.timeout, slot),
            lambda found: f"planted bug {item['id']} gave builds: {str(found[0]).lower()}, "
                          f"test exit: {'not run' if found[1] is None else found[1]}")
        row = {**self.ev._row(item, builds, code, digest, build, argv), "judged": judged}
        self._progress(f"plant {item['id']}", row["kill_reason"], judged, started, counts=judged != "parallel"
                       or not self._doubtful(row, output))
        return row, output

    @staticmethod
    def _doubtful(row: dict, output: str) -> bool:
        """Whether a pool verdict must be judged again alone: anything but a kill with no sign of a resource error
        or (0.5.5) of a browser-test teardown race."""
        return not row["killed"] or RESOURCE_ERROR.search(output) is not None or TEARDOWN_RACE.search(output) is not None

    def _pool(self, jobs: list[Callable[[], object]]) -> list:
        """Every job's result in job order; the first failure in job order is raised once every running job ended."""
        results: list = [None] * len(jobs)
        errors: dict[int, BaseException] = {}
        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="pk-plant") as pool:
            futures = {pool.submit(job): index for index, job in enumerate(jobs)}
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                index = futures[future]
                try:
                    results[index] = future.result()
                except BaseException as exc:  # noqa: BLE001 - raised below, after the pool drained
                    errors[index] = exc
                    for other in futures:
                        other.cancel()
        if errors:
            raise errors[min(errors)]
        return results

    def run(self) -> list[dict]:
        sweep_run_tmp()
        firsts: dict[tuple, str] = {}  # each distinct build and test argv, with the first row that uses it
        for item in self.rows:
            firsts.setdefault(self._key(item), item["id"])
        serial_keys = {self._key(item) for item in self.rows if item["serial"]}
        pooled_baselines = [(key, rid) for key, rid in firsts.items() if key not in serial_keys]
        pooled = [item for item in self.rows if not item["serial"]]
        jobs: list[Callable[[], object]] = [
            (lambda key=key, rid=rid: self._baseline(key, rid, "parallel")) for key, rid in pooled_baselines]
        jobs += [(lambda item=item: self._judge(item, "parallel")) for item in pooled]
        outcomes = self._pool(jobs)
        doubted = set()
        for (key, rid), problem in zip(pooled_baselines, outcomes[:len(pooled_baselines)]):
            if problem is not None:  # judged again alone before it can fail the run
                again = self._baseline(key, rid, "serial-recheck")
                if again is not None:
                    raise KitError(again)
                doubted.add(key)
        results: dict[str, dict] = {}
        for item, (row, output) in zip(pooled, outcomes[len(pooled_baselines):]):
            if self._doubtful(row, output) or self._key(item) in doubted:
                row, _ = self._judge(item, "serial-recheck")
            results[item["id"]] = row
        checked = {key for key, _ in pooled_baselines}
        for item in self.rows:
            if not item["serial"]:
                continue
            key = self._key(item)
            if key not in checked:
                problem = self._baseline(key, item["id"], "serial")
                if problem is not None:
                    raise KitError(problem)
                checked.add(key)
            row, output = self._judge(item, "serial")
            if row["killed"] and TEARDOWN_RACE.search(output):  # the test may have failed in its teardown only
                row, _ = self._judge(item, "serial-recheck")
            results[item["id"]] = row
        return [results[item["id"]] for item in self.rows] + ([self._self_test()] if self.self_test else [])

    def _self_test(self) -> dict:
        started = time.monotonic()
        first = self.first
        row = self._in_mirror(
            lambda slot, mirror: self.ev._self_test(mirror, first, self.build, self._argv(first), self.timeout, slot),
            lambda found: f"the self-test row gave {found['kill_reason']}")
        self._progress(f"plant {SELF_TEST_ID}", row["kill_reason"], "serial", started, counts=True)
        return {**row, "judged": "serial"}


# --- one row at a time ------------------------------------------------------------

class PlantJudge(_MirrorCleanup):
    """Judges single planted-bug rows on a throwaway mirror the way `Evidence.planted_bugs` does, writing nothing.

    Use it as a context manager: entering adds a detached worktree of `ref` in a fresh temp directory (`pk-mirror-`,
    the evidence runner's own prefix) and runs `prepare(mirror)` when given; leaving removes it. Each `attempt`
    starts from that clean mirror (`git checkout -- .`, `git clean -fdxq`, then `prepare` again), applies one edit,
    runs the row's build commands, then its test, and restores the mirror. The verdict is the runner's: killed only
    when every build command passed and the test exited non-zero; a test exit of 124 or 127 (timeout, program not
    found) is never a kill and reads `build failed`, as in a results record. A row with no test reports only whether
    the edit builds (`kill_reason` `builds`). No record, pointer or status is written: this is feedback between gate
    runs, never evidence. The project's own checkout is never edited.

    A row: `{id, path, find, replace}` with `build_argv` (one argv list, or None) or `build_argvs` (several, run in
    order), and `test_argv` (an argv list, or None for a build-only row). `find` must occur exactly once in `path`;
    otherwise, and for a path that leaves the mirror or is not a file, the result carries a `problem` and no verdict.
    """

    def __init__(self, root, ref: str = "HEAD", prepare: Callable[[Path], None] | None = None,
                 timeout: int | None = None):
        self.root = Path(root).resolve()
        self.ref = ref
        self.timeout = timeout
        self._prepare = prepare
        self._mirror: Path | None = None
        self._added = False
        self._run_env: dict | None = None  # the run's own TMPDIR, TMP and TEMP while a baseline or attempt runs

    def __enter__(self) -> "PlantJudge":
        sweep_run_tmp()
        mirror = Path(tempfile.mkdtemp(prefix="pk-mirror-")).resolve()
        self._mirror = mirror
        try:
            git(self.root, "worktree", "add", "--detach", str(mirror), self.ref)
            self._added = True
            if self._prepare is not None:
                self._prepare(mirror)
        except BaseException as exc:
            problem = self._remove_mirror(mirror, self._added)
            self._mirror, self._added = None, False
            if problem and isinstance(exc, KitError):
                raise KitError(f"{exc}; {problem}") from exc
            raise
        return self

    def __exit__(self, kind, exc, trace) -> None:
        mirror, added = self._mirror, self._added
        self._mirror, self._added = None, False
        problem = self._remove_mirror(mirror, added) if mirror is not None else None
        if problem and exc is None:
            raise KitError(problem)
        if problem:
            exc.add_note(problem)

    @property
    def mirror(self) -> Path:
        if self._mirror is None:
            raise KitError("the plant judge has no mirror: use it in a with block")
        return self._mirror

    def _after_restore(self, mirror: Path) -> None:
        if self._prepare is not None:
            self._prepare(mirror)

    def restore(self) -> None:
        """Return the mirror to `ref` (and `prepare` again) after a caller ran something in it."""
        problem = self._restore_problem(self.mirror)
        if problem:
            raise KitError(problem)

    def _env(self) -> dict:
        return self._run_env if self._run_env is not None else dict(os.environ, PYTHONDONTWRITEBYTECODE="1")

    @contextmanager
    def _own_tmp(self) -> Iterator[None]:
        """One TMPDIR for the commands of one baseline or attempt (`run_tmp`)."""
        with run_tmp(dict(os.environ, PYTHONDONTWRITEBYTECODE="1")) as env:
            self._run_env = env
            try:
                yield
            finally:
                self._run_env = None

    def _builds(self, builds: list[list[str]], mirror: Path) -> tuple[int, list[str] | None, str]:
        """(exit, the failing argv or None, its output) of the build commands, stopping at the first failure."""
        for argv in builds:
            code, output = run_argv(argv, mirror, env=self._env(), timeout=self.timeout)
            if code != 0:
                return code, list(argv), output
        return 0, None, ""

    @staticmethod
    def _build_list(row: dict) -> list[list[str]]:
        if row.get("build_argvs") is not None:
            return [_argv(argv, "build") for argv in row["build_argvs"]]
        if row.get("build_argv") is not None:
            return [_argv(row["build_argv"], "build")]
        return []

    def baseline(self, builds: list[list[str]], test: list[str] | None) -> dict:
        """The unmutated mirror: {ok, step (build or test), argv, exit, tail}. A failing baseline judges nothing."""
        mirror = self.mirror

        def run() -> dict:
            _clear_bytecode(mirror)
            with self._own_tmp():
                code, argv, output = self._builds(builds, mirror)
                if code != 0:
                    return {"ok": False, "step": "build", "argv": argv, "exit": code, "tail": _tail(output)}
                if test is None:
                    return {"ok": True, "step": "build", "argv": None, "exit": 0, "tail": []}
                code, output = run_argv(_argv(test, "test"), mirror, env=self._env(), timeout=self.timeout)
            return {"ok": code == 0, "step": "test", "argv": list(test), "exit": code, "tail": _tail(output)}

        return _then(run, lambda: self._restore_problem(mirror), lambda found: f"the baseline gave {found['exit']}")

    def attempt(self, row: dict) -> dict:
        """One edit on the clean mirror, its build, its test; the result dict described on the class."""
        mirror = self.mirror
        rid, path, find, replace = row.get("id"), row.get("path"), row.get("find"), row.get("replace")
        builds = self._build_list(row)
        test = _argv(row["test_argv"], "test") if row.get("test_argv") is not None else None
        result = {"id": rid, "path": path, "find": find, "replace": replace, "builds": None, "killed": None,
                  "kill_reason": None, "problem": None, "build_argv": None, "build_exit": None, "build_tail": [],
                  "test_argv": test, "test_exit": None, "test_tail": []}
        if not isinstance(find, str) or not find or not isinstance(replace, str):
            return {**result, "problem": "find must be a non-empty string and replace a string"}
        try:
            rel = Evidence._norm(path)
        except KitError as exc:
            return {**result, "problem": str(exc)}
        target = mirror / rel
        if target.is_symlink() or not target.is_file() or not target.resolve().is_relative_to(mirror):
            return {**result, "problem": f"{rel} is not a regular file in the mirror of {self.ref}"}

        def run() -> dict:
            raw = target.read_bytes()  # bytes as they are, as the evidence runner edits them
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                return {**result, "problem": f"{rel} is not UTF-8 text"}
            count = text.count(find)
            if count != 1:
                return {**result, "problem": f"find occurs {count} times in {rel} (it must occur exactly once)"}
            target.write_bytes(text.replace(find, replace).encode("utf-8"))
            _clear_bytecode(mirror)
            with self._own_tmp():
                code, argv, output = self._builds(builds, mirror)
                if code != 0:
                    return {**result, "builds": False, "killed": False, "kill_reason": "build failed",
                            "build_argv": argv, "build_exit": code, "build_tail": _tail(output)}
                done = {**result, "build_exit": 0}
                if test is None:
                    return {**done, "builds": True, "kill_reason": "builds"}
                code, output = run_argv(test, mirror, env=self._env(), timeout=self.timeout)
            done.update(test_exit=code, test_tail=_tail(output))
            if code in _NO_RUN:  # a timeout or a missing program is never a kill
                return {**done, "builds": False, "killed": False, "kill_reason": "build failed"}
            if code != 0:
                return {**done, "builds": True, "killed": True, "kill_reason": "test failed"}
            return {**done, "builds": True, "killed": False, "kill_reason": "not killed"}

        return _then(run, lambda: self._restore_problem(mirror),
                     lambda found: f"planted bug {rid} gave {found.get('kill_reason') or found.get('problem')}")


def _tail(output: str, lines: int = 20) -> list[str]:
    return output.splitlines()[-lines:]


# --- validation ------------------------------------------------------------------

def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _planted_problem(row: dict) -> str | None:
    """The first PLANTED_KEYS field of a row that is present with the wrong type, as `<key> must ...`."""
    for key in ("path", "find", "replace"):
        if key in row and (not isinstance(row[key], str) or (key == "path" and not row[key])):
            return f"{key} must be a {'non-empty ' if key == 'path' else ''}string"
    for key in ("build_argv", "test_argv"):
        if key not in row or (key == "build_argv" and row[key] is None):
            continue
        if not (_str_list(row[key]) and row[key]):
            return (f"{key} must be a non-empty argv list of strings"
                    + (", or null when no build step was given" if key == "build_argv" else ""))
    return None


def validate_results(data) -> list[str]:
    """Every problem found in a results record (empty when valid)."""
    if not isinstance(data, dict):
        return ["results must be a JSON object"]
    problems = [f"missing key: {key}" for key in required_keys("results") if key not in data]
    if problems:
        return problems

    def bad(key: str, why: str) -> None:
        problems.append(f"{key}: {why}")

    if not isinstance(data["task_id"], str) or not data["task_id"]:
        bad("task_id", "must be a non-empty string")
    for key in ("head", "main", "merge_base"):
        if not isinstance(data[key], str) or not _HEX40.match(data[key]):
            bad(key, "must be a 40-character lowercase hex SHA")
    if not isinstance(data["produced_at"], str) or not _STAMP.match(data["produced_at"]):
        bad("produced_at", "must be UTC, YYYY-MM-DDTHH:MM:SSZ")
    inputs = store.input_digests(data["inputs"])
    if not inputs:
        bad("inputs", "must be a non-empty list of {path, sha256} objects with distinct paths (a record written "
                      "before 0.4.1 holds a mapping of path to sha256, which is read the same way)")
    elif not all(isinstance(k, str) and isinstance(v, str) and _HEX64.match(v) for k, v in inputs.items()):
        bad("inputs", "every value must be a 64-character lowercase hex sha256")
    for key in ("planted_bugs_all_killed", "all_commands_as_expected", "tree_unchanged_by_run"):
        if not isinstance(data[key], bool):
            bad(key, "must be true or false")
    for key in ("blocked_by", "deviations"):
        if not _str_list(data[key]):
            bad(key, "must be a list of strings")

    commands = data["commands"]
    if not isinstance(commands, list):
        bad("commands", "must be a list")
        commands = []
    flags = []
    for index, cmd in enumerate(commands):
        where = f"commands[{index}]"
        if not isinstance(cmd, dict):
            bad(where, "must be an object")
            continue
        missing = [k for k in COMMAND_KEYS if k not in cmd]
        if missing:
            bad(where, "missing " + ", ".join(missing))
            continue
        ok = (isinstance(cmd["label"], str) and _str_list(cmd["argv"]) and cmd["argv"]
              and _is_int(cmd["exit"]) and _is_int(cmd["expected_exit"]) and isinstance(cmd["as_expected"], bool)
              and isinstance(cmd["derived"], dict) and isinstance(cmd["output_tail"], str)
              and isinstance(cmd["output_sha256"], str) and _HEX64.match(cmd["output_sha256"]))
        if not ok:
            bad(where, "has a field of the wrong type")
            continue
        if cmd["as_expected"] and cmd["exit"] != cmd["expected_exit"]:
            bad(where, "marked as_expected although exit differs from expected_exit")
        if "from_gate_step" in cmd and cmd["from_gate_step"] != "test":
            bad(where, "from_gate_step must be test, the only gate step whose output a producer reuses")
        if "gate_step_resumed_at" in cmd and not isinstance(cmd["gate_step_resumed_at"], str):
            bad(where, "gate_step_resumed_at must be a string")
        if "gate_step_train" in cmd and not (cmd.get("from_gate_step") == "test" and isinstance(
                cmd["gate_step_train"], str) and _TRAIN_ID.match(cmd["gate_step_train"])):
            bad(where, "gate_step_train must be a train id (T-<12 hex>) on a row with from_gate_step")
        flags.append(cmd["as_expected"])
    if isinstance(data["all_commands_as_expected"], bool) and data["all_commands_as_expected"] != all(flags):
        bad("all_commands_as_expected", f"is {data['all_commands_as_expected']} but the commands give {all(flags)}")

    rows = data["planted_bugs"]
    if not isinstance(rows, list):
        bad("planted_bugs", "must be a list")
        rows = []
    shaped, seen = [], set()
    for index, row in enumerate(rows):
        where = f"planted_bugs[{index}]"
        if is_deferred(row):  # 0.5.3: recorded with its definition, judged later by `pk gate plants`
            problem = _deferred_problem(row)
            if problem:
                bad(where, problem)
            elif row["id"] in seen:
                bad(where, f"repeats id {row['id']}")
            seen.add(row.get("id"))
            continue
        if not (isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("builds"), bool)
                and isinstance(row.get("killed"), bool)):
            bad(where, "needs a string id and boolean builds and killed")
            continue
        if row["id"] in seen:
            bad(where, f"repeats id {row['id']}")
        seen.add(row["id"])
        if row["killed"] and not row["builds"]:
            bad(where, "killed although it does not build")
        expected = "build failed" if not row["builds"] else "test failed" if row["killed"] else "not killed"
        if row.get("kill_reason") != expected:
            bad(where, f"kill_reason must be '{expected}' for builds={str(row['builds']).lower()}, "
                       f"killed={str(row['killed']).lower()} (found {row.get('kill_reason')!r})")
        digest = row.get("test_output_sha256")
        if not isinstance(digest, str) or not (digest == "" or _HEX64.match(digest)):
            bad(where, "test_output_sha256 must be 64 lowercase hex characters, or empty when no test ran")
        absent = [key for key in PLANTED_KEYS if key not in row]
        if absent:
            bad(where, f"does not record {', '.join(absent)} (what was planted and the commands that ran)")
        planted = _planted_problem(row)
        if planted:
            bad(where, planted)
        if "judged" in row and row["judged"] not in JUDGED:
            bad(where, f"judged must be one of {', '.join(JUDGED)} (found {row['judged']!r})")
        if "judged_early" in row and row["judged_early"] is not True:
            bad(where, "judged_early must be true when present (0.10.0: judged beside the gate's test step)")
        shaped.append(row)
    selfs = [row for row in shaped if row["id"] == SELF_TEST_ID]
    bugs = [row for row in shaped if row["id"] != SELF_TEST_ID]
    deferred = [row for row in rows if is_deferred(row)]
    if len(selfs) != 1:
        bad("planted_bugs", f"needs exactly one {SELF_TEST_ID} row (found {len(selfs)})")
    elif selfs[0]["builds"] or selfs[0]["killed"]:
        bad("planted_bugs", f"the {SELF_TEST_ID} row must have builds: false and killed: false")
    if not bugs and not deferred:
        bad("planted_bugs", "needs at least one planted-bug row besides the self-test row")
    if isinstance(data["planted_bugs_all_killed"], bool) and data["planted_bugs_all_killed"] != all(
            row["killed"] for row in bugs):
        bad("planted_bugs_all_killed", "does not match the planted-bug rows (self-test row excluded)")
    if data["tree_unchanged_by_run"] is False:
        bad("tree_unchanged_by_run", "is false: the run changed the tree, so this is not valid evidence")
    supersedes = data.get("supersedes")
    if supersedes is not None and not (isinstance(supersedes, str) and _HEX64.match(supersedes)):
        bad("supersedes", "must be the 64-character sha256 of the record it replaces, or null")
    reused = data.get("reused_from")
    if "reused_from" in data and not (isinstance(reused, dict) and set(reused) == {"path", "digest", "head"}
                                      and isinstance(reused["path"], str) and reused["path"]
                                      and isinstance(reused["digest"], str) and _HEX64.match(reused["digest"])
                                      and isinstance(reused["head"], str) and _HEX40.match(reused["head"])):
        bad("reused_from", "must be {path, digest: sha256, head: 40-hex sha} of the record this one copied")
    timing = data.get("planted_bugs_timing")
    if "planted_bugs_timing" in data and not (
            isinstance(timing, dict) and set(timing) == set(TIMING_KEYS)
            and isinstance(timing["seconds"], (int, float)) and not isinstance(timing["seconds"], bool)
            and timing["seconds"] >= 0 and _is_int(timing["rows"]) and timing["rows"] >= 1
            and _is_int(timing["workers"]) and 1 <= timing["workers"] <= MAX_WORKERS):
        bad("planted_bugs_timing", "must be {seconds: >= 0, rows: >= 1, workers: 1 to 64} of the judged rows")
    reused_plants = data.get("plants_reused_from")
    if "plants_reused_from" in data and not (isinstance(reused_plants, list) and all(
            isinstance(item, dict) and set(item) == {"path", "digest"} and isinstance(item["path"], str)
            and item["path"] and isinstance(item["digest"], str) and _HEX64.match(item["digest"])
            for item in reused_plants)):
        bad("plants_reused_from", "must be a list of {path, digest: sha256} of the plants records of the reused record")
    if "plants_reused_from" in data and "reused_from" not in data:
        bad("plants_reused_from", "belongs to a record that reused another (reused_from)")
    references = data.get("references")
    if "references" in data and not (isinstance(references, list) and references and all(
            isinstance(item, dict) and set(item) == {"path", "sha256"} and isinstance(item["path"], str)
            and item["path"] and isinstance(item["sha256"], str) and _HEX64.match(item["sha256"])
            for item in references) and len({item["path"] for item in references}) == len(references)):
        bad("references", "must be a non-empty list of {path, sha256} with distinct paths (legacy evidence the work "
                          "cites; Evidence.reference writes it)")
    if "gate_run" in data:
        for problem in gate_run_problems(data["gate_run"]):
            bad("gate_run", problem)
        train = data["gate_run"].get("train") if isinstance(data["gate_run"], dict) else None
        if isinstance(train, dict) and not train_problems(train) and \
                train["members"][train["position"] - 1] != {"task_id": data["task_id"], "head": data["head"]}:
            bad("gate_run", "train does not name this record's task and head at its position")
    children = data.get("children", [])
    if not isinstance(children, list) or not all(
            isinstance(child, dict) and set(child) == {"task_id", "kind", "digest", "drift"}
            and isinstance(child["task_id"], str) and child["kind"] in store.KINDS
            and isinstance(child["digest"], str) and _HEX64.match(child["digest"])
            and child["drift"] in ("fresh", "drifted") for child in children):
        bad("children", "must be a list of {task_id, kind: results or acceptance, digest: sha256, "
                        "drift: fresh or drifted}")
    return problems


def _deferred_problem(row: dict) -> str | None:
    """Why a deferred row (`deferred: true`) is not one the runner records, or None."""
    if set(row) != set(DEFERRED_KEYS):
        extra, missing = sorted(set(row) - set(DEFERRED_KEYS)), sorted(set(DEFERRED_KEYS) - set(row))
        return ("a deferred row holds its definition and no verdict: exactly " + ", ".join(DEFERRED_KEYS)
                + (f" (found {', '.join(extra)})" if extra else f" (missing {', '.join(missing)})"))
    if not isinstance(row["id"], str) or not row["id"] or row["id"] == SELF_TEST_ID:
        return "a deferred row needs a string id other than the self-test row's"
    planted = _planted_problem(row)
    if planted:
        return planted
    if not isinstance(row["find"], str) or not row["find"] or row["test_argv"] is None:
        return "a deferred row needs a non-empty find and a test_argv"
    if not isinstance(row["serial"], bool):
        return "serial must be true or false"
    if row["definition_sha256"] != definition_digest(row):
        return "definition_sha256 does not match the row's definition"
    return None


def is_gate(task_id) -> bool:
    """Whether a record of `task_id` is a gate record: its task is a gate (`G-<NAME>`, as in gates.yaml)."""
    return isinstance(task_id, str) and GATE_ID.match(task_id) is not None


@functools.lru_cache(maxsize=1 << 16)  # the records of a programme name the same few thousand paths again and again
def derived_output(path: str) -> bool:
    """Whether a hashed input is a derived output that no record may bind (rule 12)."""
    pure = PurePosixPath(path)
    if path.startswith("program/evidence/"):
        return pure.suffix not in _TOOLING
    return (pure.name in _RECORD_NAMES or path in _DERIVED_FILES
            or any(path.startswith(prefix) for prefix in _DERIVED_DIRS))


def lint_record(data, root=None) -> list[str]:
    """Why a results record makes the evidence graph cyclic (empty when it does not).

    One `binds a derived output: <path>` line per offending input. Only a gate record binds other records,
    by digest (`children`), and no record binds a gate record. `root` is accepted for symmetry with the other
    checks; the rules do not depend on the checkout.
    """
    if not isinstance(data, dict):
        return []
    inputs = store.input_digests(data.get("inputs"))
    problems = [f"binds a derived output: {path}" for path in sorted(inputs)
                if derived_output(path)] if inputs is not None else []
    children = data.get("children") or []
    if not isinstance(children, list):
        return problems
    if children and not is_gate(data.get("task_id")):
        problems.append(f"binds child records but {data.get('task_id')} is not a gate: only a gate record binds "
                        "other records")
    for child in children:
        if isinstance(child, dict) and is_gate(child.get("task_id")):
            problems.append(f"binds a gate record: {child['task_id']} (nothing may bind a gate record)")
    return problems


def validate_acceptance(data) -> list[str]:
    """Every problem found in an acceptance record (empty when valid)."""
    if not isinstance(data, dict):
        return ["acceptance must be a JSON object"]
    problems = [f"missing key: {key}" for key in required_keys("acceptance") if key not in data]
    if problems:
        return problems
    if not isinstance(data["task_id"], str) or not data["task_id"]:
        problems.append("task_id: must be a non-empty string")
    if data["decision"] not in DECISIONS:
        problems.append(f"decision: must be one of {', '.join(DECISIONS)}")
    if not isinstance(data["evidence_sha256"], str) or not _HEX64.match(data["evidence_sha256"]):
        problems.append("evidence_sha256: must be the 64-character digest of the results record it binds")
    if not isinstance(data["source_commit"], str) or not _HEX40.match(data["source_commit"]):
        problems.append("source_commit: must be a 40-character lowercase hex SHA")
    if not isinstance(data["accepted_at"], str) or not _STAMP.match(data["accepted_at"]):
        problems.append("accepted_at: must be UTC, YYYY-MM-DDTHH:MM:SSZ")
    if data["role"] != "qa":
        problems.append("role: must be qa")
    for key in ("commands", "planted_bugs", "findings", "blocked_by"):
        if not isinstance(data[key], list):
            problems.append(f"{key}: must be a list")
    return problems


PLANTS_KEYS = ("task_id", "kind", "part_of", "head", "kit_version", "produced_at", "workers", "seconds", "rejudge",
               "rows", "all_killed")  # a plants record (0.5.3)


def validate_plants(data) -> list[str]:
    """Every problem found in a `plants` record (empty when valid): the verdicts of deferred planted-bug rows that
    `pk gate plants` judged at the head of the results record it names in `part_of`."""
    if not isinstance(data, dict):
        return ["plants must be a JSON object"]
    problems = [f"missing key: {key}" for key in PLANTS_KEYS if key not in data]
    if problems:
        return problems
    extra = sorted(set(data) - set(PLANTS_KEYS))
    if extra:
        problems.append(f"unknown key: {', '.join(extra)}")
    if not isinstance(data["task_id"], str) or not data["task_id"]:
        problems.append("task_id: must be a non-empty string")
    if data["kind"] != store.PLANTS:
        problems.append("kind: must be plants")
    part_of = data["part_of"]
    if not (isinstance(part_of, dict) and set(part_of) == {"path", "digest"} and isinstance(part_of["path"], str)
            and isinstance(part_of["digest"], str) and _HEX64.match(part_of["digest"])):
        problems.append("part_of: must be {path, digest: sha256} of the results record whose deferred rows it judged")
    else:
        try:
            if store.check_rel(part_of["path"])[1] != "results":
                problems.append("part_of: path must name a results record")
        except KitError as exc:
            problems.append(f"part_of: {exc}")
    if not isinstance(data["head"], str) or not _HEX40.match(data["head"]):
        problems.append("head: must be a 40-character lowercase hex SHA")
    if not isinstance(data["kit_version"], str) or not data["kit_version"]:
        problems.append("kit_version: must be a non-empty string")
    if not isinstance(data["produced_at"], str) or not _STAMP.match(data["produced_at"]):
        problems.append("produced_at: must be UTC, YYYY-MM-DDTHH:MM:SSZ")
    if not (_is_int(data["workers"]) and 1 <= data["workers"] <= MAX_WORKERS):
        problems.append(f"workers: must be a whole number from 1 to {MAX_WORKERS}")
    seconds = data["seconds"]
    if not (isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0):
        problems.append("seconds: must be a number >= 0")
    if not isinstance(data["rejudge"], bool):
        problems.append("rejudge: must be true or false")
    rows = data["rows"]
    if not isinstance(rows, list) or not rows:
        problems.append("rows: must be a non-empty list")
        rows = []
    seen, killed = set(), []
    for index, row in enumerate(rows):
        where = f"rows[{index}]"
        if not (isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] and row["id"] != SELF_TEST_ID
                and isinstance(row.get("builds"), bool) and isinstance(row.get("killed"), bool)):
            problems.append(f"{where}: needs a string id (not the self-test row's) and boolean builds and killed")
            continue
        if row["id"] in seen:
            problems.append(f"{where}: repeats id {row['id']}")
        seen.add(row["id"])
        missing = [key for key in (*ROW_KEYS, *PLANTED_KEYS, "serial", "definition_sha256") if key not in row]
        if missing:
            problems.append(f"{where}: missing {', '.join(missing)}")
            continue
        if row["killed"] and not row["builds"]:
            problems.append(f"{where}: killed although it does not build")
        expected = "build failed" if not row["builds"] else "test failed" if row["killed"] else "not killed"
        if row["kill_reason"] != expected:
            problems.append(f"{where}: kill_reason must be '{expected}' (found {row['kill_reason']!r})")
        digest = row["test_output_sha256"]
        if not isinstance(digest, str) or not (digest == "" or _HEX64.match(digest)):
            problems.append(f"{where}: test_output_sha256 must be 64 lowercase hex characters, or empty")
        planted = _planted_problem(row)
        if planted:
            problems.append(f"{where}: {planted}")
        elif not isinstance(row["serial"], bool) or row["definition_sha256"] != definition_digest(row):
            problems.append(f"{where}: definition_sha256 does not match the row's definition")
        if "judged" in row and row["judged"] not in JUDGED:
            problems.append(f"{where}: judged must be one of {', '.join(JUDGED)}")
        killed.append(row["killed"])
    if isinstance(data["all_killed"], bool) and data["all_killed"] != all(killed):
        problems.append("all_killed: does not match the rows")
    return problems


def plants_chain(root, entry: dict, data: dict, ref: str | None = None) -> dict[str, str]:
    """{results digest: head} of the record `entry` names and every record it reused, in turn (`reused_from`).

    A plants record bound to any of them counts for the record: a reuse copies the planted-bug rows of a record
    whose code is byte-identical (0.5.2), so a verdict judged on that code holds for the new record too (0.5.3).
    The records are read from the checkout at `root`, or as committed at `ref` (0.11.0)."""
    chain = {entry["digest"]: data.get("head")}
    current = data
    while isinstance(current.get("reused_from"), dict) and len(chain) < 1000:
        source = current["reused_from"]
        if source.get("digest") in chain:
            break
        current = store.load(root, source["path"], source["digest"], ref)
        chain[source["digest"]] = current.get("head")
    return chain


def plants_coverage(root, task_id: str, entry: dict, data: dict, ref: str | None = None) -> dict:
    """How far the `plants` records of the checkout at `root` (or, with `ref`, committed at that commit: 0.11.0)
    cover the deferred rows of a results record.

    {deferred: [ids], killed: {id: plants path}, survived: {id: (plants path, kill_reason)}, pending: [ids],
    problems: [...]}. A row counts as killed when a plants record listed in the task's pointer, bound by `part_of`
    to the record (or a record it reused), judged at that record's head with the row's definition, says killed.
    `pending` lists the deferred rows with no killed verdict, in table order.
    """
    deferred = {row["id"]: row["definition_sha256"] for row in data.get("planted_bugs", []) if is_deferred(row)}
    found = {"deferred": list(deferred), "killed": {}, "survived": {}, "pending": [], "problems": []}
    if not deferred:
        return found
    try:
        chain = plants_chain(root, entry, data, ref)
        items = store.read_plants(root, task_id, ref)
    except KitError as exc:
        found["problems"].append(" ".join(str(exc).split()))
        items, chain = [], {}
    for item in items:
        if item["part_of"] not in chain:
            continue
        try:
            record = store.load(root, item["path"], item["digest"], ref)
        except KitError as exc:
            found["problems"].append(" ".join(str(exc).split()))
            continue
        problems = validate_plants(record)
        if problems:
            found["problems"].append(f"{item['path']}: not a valid plants record: {problems[0]}")
            continue
        if record["task_id"] != task_id or record["part_of"]["digest"] != item["part_of"]:
            found["problems"].append(f"{item['path']}: the pointer's entry does not match the record")
            continue
        if record["head"] != chain[item["part_of"]]:
            found["problems"].append(f"{item['path']}: judged at {record['head']}, not at {chain[item['part_of']]}, "
                                     "the head of the record it is bound to")
            continue
        for row in record["rows"]:
            if row["id"] not in deferred:
                continue
            if row["definition_sha256"] != deferred[row["id"]]:
                found["problems"].append(f"{item['path']}: row {row['id']} judged another definition than the "
                                         "deferred row")
            elif row["killed"]:
                found["killed"].setdefault(row["id"], item["path"])
            else:
                found["survived"][row["id"]] = (item["path"], row["kill_reason"])
    found["survived"] = {rid: why for rid, why in found["survived"].items() if rid not in found["killed"]}
    found["pending"] = [rid for rid in deferred if rid not in found["killed"]]
    return found


def _listed(ids: list[str], shown: int = 20) -> str:
    return ", ".join(ids[:shown]) + (f" and {len(ids) - shown} more" if len(ids) > shown else "")


def coverage_problem(root, task_id: str, entry: dict, data: dict, ref: str | None = None) -> str | None:
    """Why the deferred planted-bug rows of the results record `entry` are not all killed in `plants` records, naming
    the missing and surviving rows and the command that judges them; None when complete (or none was deferred).
    The plants records are read from the checkout at `root`, or as committed at `ref` (0.11.0)."""
    found = plants_coverage(root, task_id, entry, data, ref)
    if found["problems"]:
        return f"{task_id}: the plants records cannot be read: {found['problems'][0]}"
    if not found["pending"]:
        return None
    survived = [rid for rid in found["pending"] if rid in found["survived"]]
    missing = [rid for rid in found["pending"] if rid not in found["survived"]]
    parts = []
    if missing:
        parts.append(f"not judged yet: {_listed(missing)}")
    if survived:
        parts.append("judged and not killed: " + _listed([f"{rid} ({found['survived'][rid][1]})" for rid in survived]))
    command = f"pk gate plants {task_id} --branch task/{task_id}"
    how = [f"judge them with: {command} --all-pending"] if missing else []
    if survived:
        how.append(f"after a fix, the gate writes a new record; to judge a row again at this head: {command} --rows "
                   f"{','.join(survived[:20])} --rejudge")
    return (f"{task_id}: {len(found['pending'])} of {len(found['deferred'])} deferred planted-bug rows of "
            f"{entry['path']} have no killed verdict in a plants record bound to it ({'; '.join(parts)}); "
            + "; ".join(how))


def gate_problems(data, task_id: str, head: str | None = None, root=None) -> list[str]:
    """Why a results record does not pass the hand-back gate (empty when it does); `head` None skips the head check.

    On top of `validate_results`: the record is this task's, bound to `head`, every command was as expected,
    it holds at least one command, every planted bug was killed, every planted-bug row says what was
    planted and which commands judged it, and the lint finds no derived output among its inputs. The binding
    check and `pk status set ... done` apply the same rules.
    """
    problems = validate_results(data)
    if problems:
        return problems
    problems.extend(lint_record(data, root))
    if data["task_id"] != task_id:
        problems.append(f"task_id: is {data['task_id']}, expected {task_id}")
    if head is not None and data["head"] != head:
        problems.append(f"head: is {data['head']}, expected the worktree HEAD {head}")
    if data["all_commands_as_expected"] is not True:
        problems.append("all_commands_as_expected: is not true")
    if data["planted_bugs_all_killed"] is not True:
        problems.append("planted_bugs_all_killed: is not true (a planted bug survived)")
    if not data["commands"]:
        problems.append("commands: is empty (evidence must record the commands that were run)")
    for index, row in enumerate(data["planted_bugs"]):
        missing = [key for key in PLANTED_KEYS if key not in row]
        if missing:
            problems.append(f"planted_bugs[{index}]: does not record {', '.join(missing)} (what was planted and "
                            "the commands that ran)")
    if data.get("references") and root is not None:
        problems.extend(reference_problems(data, root))
    return problems


def reference_problems(data: dict, root) -> list[str]:
    """Why a results record's `references` (0.7.0) do not hold: each must lie under the adopted programme's
    `legacy_evidence_roots` and name a blob at the record's `head` with the recorded sha256. Never an input: a later
    change to the file does not touch the record."""
    import adoption  # late: only an adopted programme cites legacy evidence

    try:
        roots = adoption.evidence_roots(Path(root))
    except KitError as exc:
        return [f"references: {exc}"]
    return [problem for number, item in enumerate(data["references"], 1)
            if (problem := adoption.reference_problem(Path(root), item, data["head"], roots,
                                                      f"references[{number}]"))]


# --- command -----------------------------------------------------------------------

def _store_kind(path: Path) -> str | None:
    """`results`, `acceptance` or `plants` for a file named like a record in a directory of that kind, else None."""
    if store._NAME.match(path.name) and path.parent.name in store.RECORD_KINDS:
        return path.parent.name
    return None


def _errors(problems: list[str]) -> int:
    print("\n".join("error: " + " ".join(problem.split()) for problem in problems), file=sys.stderr)
    return 1


def _root_or_none():
    try:
        return find_root()
    except KitError:
        return None


def _task_records(argument: str, kinds: tuple[str, ...]) -> tuple[Path, list[dict]] | None:
    """(root, [{kind, path, digest}]) when `argument` is not an existing file but a task ID with a pointer (0.6.0,
    KF-40): the records the pointer names of `kinds`, `plants` meaning each item of its plants list. None when the
    argument is no task ID (a path keeps its own error); KitError naming what was tried for an ID without a pointer.
    """
    if Path(argument).exists() or not store._TASK.match(argument) or argument == "fingerprint":
        return None
    root = find_root()
    rel = store.pointer_path(argument)
    if not (root / rel).is_file():
        raise KitError(f"{argument} is not a file, and {rel} does not exist in {root}: name a record path, or the ID of "
                       "a task with a pointer")
    pointer = store.read_pointer(root, argument)
    found = [dict(pointer[kind], kind=kind) for kind in kinds if kind in store.KINDS and kind in pointer]
    if store.PLANTS in kinds:
        found += [dict(item, kind=store.PLANTS) for item in store.read_plants(root, argument)]
    return root, found


def _validate_task(root: Path, records: list[dict]) -> int:
    """One line per record a task's pointer names: `evidence valid: <path>`, or an error naming its first problem."""
    failed = 0
    for item in records:
        try:
            data = store.load(root, item["path"], item["digest"])
            problems = {"acceptance": validate_acceptance, store.PLANTS: validate_plants}.get(
                item["kind"], validate_results)(data)
        except KitError as exc:
            problems = [str(exc).removeprefix(f"{item['path']}: ")]
        if problems:
            more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
            print(f"error: {item['path']}: {' '.join(problems[0].split())}{more}", file=sys.stderr)
            failed = 1
        else:
            print(f"evidence valid: {item['path']}")
    return failed


def _validate(args) -> int:
    task = _task_records(args.record, (*store.KINDS, store.PLANTS)) if args.record is not None else None
    if task is not None:
        return _validate_task(*task)
    if args.record is None:  # the whole evidence tree: names, history and pointers
        root = find_root()
        problems, pending = store.check(root, args.base, schema=True)
        for path, _ in pending:
            print(f"warning: record pending commit: {path}", file=sys.stderr)
        if problems:
            return _errors(problems)
        print("evidence intact" + (f" since {args.base}" if args.base else ""))
        return 0
    path = Path(args.record)
    kind = _store_kind(path)
    if kind is not None:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise KitError(f"cannot read {path}: {exc.strerror or exc}") from exc
        problem = store.altered(path.name, raw)
        if problem:
            return _errors([problem.replace(path.name, str(path), 1)])
    data = read_json(path)
    problems = {"acceptance": validate_acceptance, store.PLANTS: validate_plants}.get(kind, validate_results)(data)
    if problems:
        return _errors(problems)
    print(f"evidence valid: {path}")
    return 0


def _lint(args) -> int:
    task = _task_records(args.record, ("results",))
    if task is not None:  # 0.6.0 (KF-40): a task ID lints its latest results record
        root, records = task
        if not records:
            raise KitError(f"{store.pointer_path(args.record)} names no results record")
        path = Path(records[0]["path"])
        problems = lint_record(store.load(root, records[0]["path"], records[0]["digest"]), root)
        if problems:
            return _errors(problems)
        print(f"lint: {path} binds only inputs")
        return 0
    path = Path(args.record)
    problems = lint_record(read_json(path), _root_or_none())
    if problems:
        return _errors(problems)
    print(f"lint: {path} binds only inputs")
    return 0


def _check_tree(args) -> int:
    """`pk evidence check-tree [ID] [--base REF]` (0.6.0, KF-36): the reserved evidence files of this worktree."""
    root = find_root()
    base = args.base or store.tree_base(root)
    problems = store.tree_problems(root, base, args.task_id)
    if problems:
        return _errors(problems)
    count = git(root, "rev-list", "--count", f"{base}..HEAD")
    short = git(root, "rev-parse", "--short=12", base)
    print(f"evidence tree{f' of {args.task_id}' if args.task_id else ''} ok: {count} commit(s) since {short} and "
          "the uncommitted state")
    return 0


def _history(args) -> int:
    root = find_root()
    rows = store.history(root, args.task_id)
    if not rows:
        print(f"{args.task_id}: no records under program/evidence/{args.task_id}/")
        return 0
    for row in rows:
        if row["kind"] == store.PLANTS:  # every plants record counts; the pointer lists each one
            state = "listed" if row["current"] else "not listed"
        else:
            state = "current" if row["current"] else "superseded"
        when = ("accepted_at " if row["kind"] == "acceptance" else "produced_at ") + (row["at"] or "-")
        fields = [state, row["kind"], row["digest"], f"head {row['head'] or '-'}", when]
        if row["kind"] == "acceptance":
            fields.append(f"decision {row['decision'] or '-'}")
        if row["altered"]:
            fields.append(row["altered"])
        print("\t".join(fields))
        for line in reference_lines(root, row["references"], row["head"]):
            print(line)
    return 0


def describe_reference(root, path: str, commit: str) -> str:
    """How a `reference_resolver` extension describes the legacy file at `commit` (0.7.0), for display only: ` (kind
    task: summary)`, or '' when none is registered, none answers or the file does not read there."""
    import ext  # late: display only

    try:
        registry = ext.load(Path(root))
    except KitError:
        return ""
    if registry is None or not registry.resolvers:
        return ""
    shown = subprocess.run(["git", "-C", str(root), "cat-file", "blob", f"{commit}:{path}"], capture_output=True)
    if shown.returncode != 0:
        return ""
    said = ext.resolve_reference(root, path, shown.stdout)
    if not said:
        return ""
    who = " ".join(part for part in (said.get("task_id", ""), said.get("decision", "")) if part)
    return f" ({said['kind']}{' ' + who if who else ''}: {' '.join(said['summary'].split())})"


def reference_lines(root, references, commit: str) -> list[str]:
    """`  reference <path> sha256 <digest>` per cited legacy file, with the resolver's description when there is one."""
    return [f"  reference {item.get('path')} sha256 {item.get('sha256')}"
            + (describe_reference(root, str(item.get("path")), commit) if commit else "")
            for item in references if isinstance(item, dict)]


def latest_results(root, task_id: str, ref: str | None = None) -> tuple[dict, dict]:
    """(pointer entry, record) of the task's latest results record, read through the store with its integrity check:
    from the checkout at `root`, or as committed at the commit `ref` (0.11.0, `pk evidence bind`). KitError when the
    pointer names none or the record does not read."""
    if ref is None:
        found = store.load_latest(root, task_id, "results")
    else:
        entry = store.read_pointer(root, task_id, ref).get("results")
        found = None if entry is None else (entry, store.load(root, entry["path"], entry["digest"], ref))
    if found is None:
        raise KitError(f"{task_id} has no results record in {store.pointer_path(task_id)}"
                       + (f" at {ref}" if ref is not None else ""))
    return found


def development_problem(root, task_id: str, entry: dict, record: dict, tip: str, late: Callable[[], str | None],
                        ref: str | None = None) -> tuple[str | None, list[str]]:
    """(why `pk evidence accept` refuses an accepted_development acceptance of the latest results record `entry`
    names, or None; the train notes it prints). The one rule `pk evidence accept` and `pk evidence bind` share
    (0.11.0): every deferred planted-bug row has a killed verdict in a plants record (read from the checkout, or at
    `ref`), `late()` finds no unreviewed work, and the record's train, if any, still holds at the branch tip `tip`."""
    import trains  # late: keeps the module graph flat (0.9.0)

    problem = coverage_problem(root, task_id, entry, record, ref) or late()
    if problem:
        return problem, []
    refusals, notes = trains.problems(root, task_id, record, tip, strict=False)
    return ("; ".join(refusals) if refusals else None), notes


def accept(root, task_id: str, data) -> dict:
    """Append an acceptance record for `task_id` and point the task's pointer at it; refuse one that does not bind the
    latest results record (by digest and by its head). A re-acceptance after a refresh appends again; nothing is
    rewritten. Returns the append result."""
    problems = validate_acceptance(data)
    if problems:
        raise KitError("; ".join(problems))
    if data["task_id"] != task_id:
        raise KitError(f"acceptance names task {data['task_id']}, not {task_id}")
    entry, record = latest_results(root, task_id)
    if data["evidence_sha256"] != entry["digest"]:
        raise KitError(f"acceptance does not bind the latest results record: it binds {data['evidence_sha256']}, "
                       f"the latest is {entry['digest']}")
    if data["source_commit"] != record.get("head"):
        import latework  # late: keeps the module graph flat

        late = latework.source_problem(root, task_id, str(record.get("head")), data["source_commit"])
        if late:
            raise KitError(f"acceptance source_commit {data['source_commit']} is not {record.get('head')}, the head "
                           "the latest results record names, nor a later commit that adds only the task's own late "
                           f"files (its status, latest.json, report.md, results/, acceptance/, plants/): {late}")
    if data["decision"] == "accepted_development":
        import latework  # late: keeps the module graph flat

        problem = latework.early_acceptance_problem(root, task_id, entry["digest"], record)
        if problem:
            raise KitError(problem)
        problem, notes = development_problem(
            root, task_id, entry, record, git(root, "rev-parse", "HEAD"),
            lambda: latework.early_problem(root, task_id, str(record.get("head")), "pk evidence accept"))
        if problem:
            raise KitError(problem)
        for note in notes:
            print(f"note: {note}", file=sys.stderr)
    return store.record(root, task_id, "acceptance", data)


def _inside_repository(root: Path, path: Path) -> Path | None:
    """The checkout of this repository (the main one or any of its worktrees) that holds `path`, or None."""
    listing = git(root, "worktree", "list", "--porcelain")
    trees = [Path(root), *(Path(line[len("worktree "):]) for line in listing.splitlines()
                           if line.startswith("worktree "))]
    target = path.resolve()
    return next((tree for tree in trees if target.is_relative_to(tree.resolve())), None)


def _accept(args) -> int:
    """`pk evidence accept <ID> <file> [--done]`. With --done (0.6.0, the QA record step in one command): the file must
    live outside the repository and its worktrees, and after the append the task is set done as QA, with every check
    of `pk status set <ID> done --role qa`. Without it, exactly as 0.5.5."""
    root = find_root()
    source = Path(args.acceptance)
    if args.done:
        holder = _inside_repository(root, source)
        if holder is not None:
            raise KitError(f"{source} lives inside {holder}, a checkout of this repository: QA's acceptance file is "
                           "its own, so write it outside the repository (your scratch folder) and run this again")
    appended = accept(root, args.task_id, read_json(source))
    print(f"acceptance {appended['digest']} appended: {appended['path']}")
    if args.done:
        import status  # late: status imports this module

        try:
            record = status.transition(root, args.task_id, "done", "qa")
        except KitError as exc:
            raise KitError(f"{exc} (the acceptance is appended; fix that, then run: pk status set {args.task_id} done "
                           "--role qa)") from exc
        print(f"{record['task_id']}: {record['status']}")
    return 0


def _commit(root: Path, rev: str, what: str) -> str:
    """The full SHA of the commit `rev` names; KitError naming `what` when it names none."""
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise KitError(f"{what}: not a usable revision: {rev!r}")
    try:
        return git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    except KitError:
        raise KitError(f"{what}: {rev} names no commit here") from None


def bind(root, task_id: str, data: dict, branch: str | None = None, reviewed: str | None = None,
         clear_blocked: bool = False) -> dict:
    """`data`, QA's acceptance, bound to the latest results record of the task branch (0.11.0): its
    `evidence_sha256` and `source_commit` set to that record's digest and head (and `blocked_by` emptied with
    `clear_blocked`), checked against the acceptance schema. Returns the bound acceptance; writes nothing.

    QA may review before the gate's record lands, or the branch may merge main after the review. The record, read
    from the branch through the store with its integrity check, must be one `pk evidence accept` would take as the
    latest passing record: it passes the hand-back gate's rules (`gate_problems`, as `pk status set <ID> done`
    applies them) and `development_problem`, accept's own rule, holds at the branch tip. The work QA reviewed
    (`reviewed`, by default the acceptance's own `source_commit`) must stand for both the record's head and the
    branch tip by `latework.source_problem`: a clean merge of main, the task's status and evidence files pass; a fix
    commit or a merge resolved by hand does not. With `early_review` on (0.15.0) the acceptance itself must name the
    commit QA read, and that commit must stand for both as well: `reviewed` cannot replace it.
    """
    import latework  # late: keeps the module graph flat

    root = Path(root)
    store.check_task(task_id)
    if not isinstance(data, dict):
        raise KitError("the acceptance must be a JSON object")
    if data.get("task_id") != task_id:
        raise KitError(f"the acceptance names task {data.get('task_id')!r}, not {task_id}")
    branch = branch or f"task/{task_id}"
    tip = _commit(root, branch, "--branch")
    given = reviewed if reviewed is not None else data.get("source_commit")
    if not given:
        raise KitError("name the commit QA reviewed with --reviewed <sha> (the acceptance's source_commit is empty)")
    commits = [_commit(root, given, "--reviewed" if reviewed is not None else "source_commit")]
    if latework.early_review(root):
        if not data.get("source_commit"):
            raise KitError(f"{task_id}: with early_review on, QA writes the commit it read in the acceptance's "
                           "source_commit; it is empty")
        named = _commit(root, data["source_commit"], "source_commit")
        commits += [named] if named not in commits else []
    entry, record = latest_results(root, task_id, tip)
    label = f"{entry['path']} on {branch}"
    problems = gate_problems(record, task_id, root=root)
    if problems:
        more = f" (and {len(problems) - 1} more; run pk evidence validate)" if len(problems) > 1 else ""
        raise KitError(f"{task_id}: the latest results record {label} is not a passing record: {problems[0]}{more}")
    head = record["head"]
    if entry["head"] != head:
        raise KitError(f"{task_id}: {store.pointer_path(task_id)} on {branch} names head {entry['head']}, but {label} "
                       f"names {head}")
    if subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", head, tip],
                      capture_output=True).returncode != 0:
        raise KitError(f"{task_id}: the head {head} of {label} is not an ancestor of {branch} ({tip})")

    def late() -> str | None:
        for read in commits:
            found, seen = [], set()
            for name, rev in (("the record's head", head), ("the branch tip", tip)):
                problem = latework.source_problem(root, task_id, read, rev)
                if problem and problem not in seen:
                    seen.add(problem)
                    found.append(f"to {name} {rev[:12]}: {problem}")
            if found:
                return (f"{task_id}: the reviewed commit {read[:12]} does not stand for the latest results record "
                        f"{entry['digest'][:12]}: work after it needs QA's review first ({'; '.join(found)})")
        return None

    problem, notes = development_problem(root, task_id, entry, record, tip, late, tip)
    if problem:
        raise KitError(problem)
    for note in notes:
        print(f"note: {note}", file=sys.stderr)
    bound = dict(data, evidence_sha256=entry["digest"], source_commit=head)
    if clear_blocked:
        bound["blocked_by"] = []
    problems = validate_acceptance(bound)
    if problems:
        raise KitError("the bound acceptance does not validate against acceptance.schema.json: "
                       + "; ".join(problems))
    return bound


def _bind(args) -> int:
    """`pk evidence bind <ID> <file> [--branch B] [--reviewed SHA] [--clear-blocked]` (0.11.0)."""
    root = find_root()
    source = Path(args.acceptance)
    holder = _inside_repository(root, source)
    if holder is not None:
        raise KitError(f"{source} lives inside {holder}, a checkout of this repository: QA's acceptance file is its "
                       "own, so write it outside the repository (your scratch folder) and run this again")
    bound = bind(root, args.task_id, read_json(source), args.branch, args.reviewed, args.clear_blocked)
    write_json(source, bound)
    print(f"bound {args.task_id} to results record {bound['evidence_sha256'][:12]} at {bound['source_commit'][:12]}: "
          f"{source} sha256 {sha256_bytes(source.read_bytes())}")
    return 0


def import_legacy(root) -> tuple[list[str], list[str]]:
    """Copy every 0.1 `program/evidence/<ID>/results.json` and `acceptance.json` into the append-only layout
    (`program/evidence/<ID>/results/` and `acceptance/`), byte for byte, as the first history entry, and point the
    task's pointer at them; ([lines describing what was imported], [paths to git rm]).

    A record the pointer already names (same digest) is not copied again. Every file is read and checked
    before anything is appended. The originals are never deleted.
    """
    root = Path(root)
    index = store.read_index(root)
    base = root / "program" / "evidence"
    plan, legacy = [], []
    for folder in sorted(base.iterdir()) if base.is_dir() else []:
        if not folder.is_dir():
            continue
        for kind in store.KINDS:
            source = folder / f"{kind}.json"
            if not source.is_file():
                continue
            rel = source.relative_to(root).as_posix()
            legacy.append(rel)
            store.check_task(folder.name)
            raw = source.read_bytes()
            data = read_json(source)
            if not isinstance(data, dict) or data.get("task_id") != folder.name:
                raise KitError(f"{rel}: not a {kind} record of task {folder.name}; nothing was imported")
            current = store.latest(index, folder.name, kind)
            if current is not None and current["digest"] == sha256_bytes(raw):
                continue
            if current is not None:
                raise KitError(f"{rel}: {store.pointer_path(folder.name)} already names another {kind} record; "
                               "nothing was imported")
            plan.append((folder.name, kind, raw, rel))
    done = []
    for task_id, kind, raw, rel in plan:
        appended = store.record(root, task_id, kind, raw)
        done.append(f"imported {rel} as {appended['path']}")
    return done, legacy


def _import(args) -> int:
    root = find_root()
    done, legacy = import_legacy(root)
    for line in done:
        print(line)
    print(f"{len(done)} record(s) imported; commit them with each task's {store.POINTER}")
    if legacy:
        print("the originals stay; remove them from the repository by exact path:")
        for rel in legacy:
            print(f"git rm {rel}")
    return 0


def _init(args) -> int:
    find_root()
    print(f"evidence: nothing to create; program/evidence/<ID>/{store.POINTER} appears with each task's first record")
    return 0


ACTIONS = {"init": _init, "validate": _validate, "lint": _lint, "history": _history, "accept": _accept,
           "bind": _bind, "import": _import, "check-tree": _check_tree}


def cmd_evidence(args: argparse.Namespace) -> int:
    action = ACTIONS.get(getattr(args, "evidence_action", None))
    if action is None:
        raise KitError("evidence needs an action: " + ", ".join(ACTIONS))
    return action(args)


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="evidence_action", metavar="action", parser_class=type(parser))
    actions.add_parser("init", help="nothing to create: a task's pointer appears with its first record")
    checker = actions.add_parser("validate", help="check one record against its schema and invariants (and its "
                                                  "name), or, with no record, every record, the history and the pointers")
    checker.add_argument("record", metavar="record.json|ID", nargs="?",
                         help="path to one record, or a task ID: every record its latest.json names")
    checker.add_argument("--base", metavar="REF", help="check the history from REF only (default: all of it)")
    linter = actions.add_parser("lint", help="refuse a results record that binds a derived output")
    linter.add_argument("record", metavar="results.json|ID",
                        help="path to the results record, or a task ID: its latest results record")
    lister = actions.add_parser("history", help="every record of a task, newest first")
    lister.add_argument("task_id", metavar="ID")
    accepter = actions.add_parser("accept", help="append QA's acceptance record (it must bind the latest results)")
    accepter.add_argument("task_id", metavar="ID")
    accepter.add_argument("acceptance", metavar="acceptance.json", help="the acceptance QA wrote, outside the repo")
    accepter.add_argument("--done", action="store_true",
                          help="then set the task done as QA (pk status set <ID> done --role qa); the acceptance file "
                               "must live outside the repository and its worktrees")
    binder = actions.add_parser(
        "bind", help="fill an acceptance's evidence_sha256 and source_commit from the task branch's latest passing "
                     "results record (QA reviewed before the record landed, or the branch merged main since)",
        description="Bind QA's acceptance file to the latest results record of the task branch: set evidence_sha256 "
                    "to its digest and source_commit to its head, then write the file and print its sha256. Refused "
                    "unless that record is one pk evidence accept takes as the latest passing record (read through "
                    "the store with its integrity check), and unless every commit after the reviewed commit, to the "
                    "record's head and to the branch tip, is the task's own status or evidence file or a clean merge "
                    "of main: a fix commit or a merge resolved by hand goes back to QA. It never runs accept and "
                    "never commits.")
    binder.add_argument("task_id", metavar="ID")
    binder.add_argument("acceptance", metavar="acceptance.json",
                        help="the acceptance QA wrote, outside the repository and its worktrees; rewritten in place")
    binder.add_argument("--branch", metavar="BRANCH", help="the task branch whose record binds (default: task/<ID>)")
    binder.add_argument("--reviewed", metavar="SHA",
                        help="the commit QA reviewed (default: the file's source_commit; required when it is empty)")
    binder.add_argument("--clear-blocked", action="store_true", help="also empty blocked_by")
    actions.add_parser("import", help="copy 0.1 program/evidence/<ID>/*.json into the append-only layout and build "
                                      "the pointers")
    tree = actions.add_parser("check-tree", help="in a task worktree: refuse a commit since BASE or an uncommitted "
                                                 "change that edits the kit's record folders or pointer by hand")
    tree.add_argument("task_id", metavar="ID", nargs="?", help="only this task's folders (default: every task's)")
    tree.add_argument("--base", metavar="REF", help="the first commit not checked (default: the merge-base with main)")


def register(add_command) -> None:
    add_command("evidence", cmd_evidence, help="evidence records: " + ", ".join(ACTIONS), configure=_configure)

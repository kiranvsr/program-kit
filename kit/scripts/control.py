#!/usr/bin/env python3
"""Who controls the program (0.16.0): the claim `pk takeover` writes and the check that keeps a second controller out
(standard library only).

A program has one controller at a time. The claim says which: `<git common dir>/pk-controller.json`, so every worktree
and every session on the machine sees the same one, and nothing of it is ever committed. A program without a claim
works as before 0.16.0: the claim exists only once somebody ran `pk takeover`.

Who is calling. `PK_CONTROLLER` names the caller when it is set; the agent tool's own session id, when the tool puts
one in the environment (hook.SESSION_ENV), identifies it too. The agents a controller starts inherit both, so they
are the same caller. The claim keeps both, and one that matches is enough, except that two different names are always
two controllers.

What is refused. While a claim exists, `pk` runs the commands that change the program's state (GUARDED) only for the
caller that holds it; anyone else, a caller that cannot be identified included, is told who holds it and how to take
over. Reading commands, gates, evidence and `pk agent` are never refused: the agents run those. The holder's own
guarded commands refresh `seen_at`, so a report can say when that controller last did something.

Control never moves by itself and never by age: a controller waiting for a six-hour gate looks exactly like a dead one.
`pk takeover --from HOLDER` names the holder it replaces, which makes the step deliberate.
"""
from __future__ import annotations

import fcntl
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import hook
from common import KitError, git, read_json, utc_now, write_json

CLAIM = "pk-controller.json"
CLAIM_LOCK = "pk-controller.flock"
NAME_ENV = "PK_CONTROLLER"
SEEN_EVERY = 60  # seconds between two refreshes of seen_at
HISTORY = 20  # earlier holders kept
SHORT = 8  # characters of a session id that name it in a message
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

# command: (the attribute that holds its action, or None; the actions that change state, or None for every use)
GUARDED = {
    "record": (None, None),
    "progress": (None, None),
    "merge": (None, None),  # but not `pk merge check`
    "integrate": ("integrate_action", ("start", "close")),
    "followups": ("followups_action", ("add", "close", "dup", "tag")),
    "adhoc": ("adhoc_action", ("add", "set")),
    "status": ("status_action", ("set", "reopen", "tier")),  # with the controller's role only
    "rulings": ("rulings_action", ("add",)),  # with the controller's role only
    "worktree": ("worktree_action", ("new", "finish")),
    "handoff": ("handoff_action", ("update",)),
}


@dataclass(frozen=True)
class Caller:
    name: str = ""
    session: str = ""

    @property
    def known(self) -> bool:
        return bool(self.name or self.session)

    @property
    def label(self) -> str:
        return label({"name": self.name, "session": self.session})


def check_name(name: str) -> str:
    if not _NAME.match(name):
        raise KitError(f"controller name {name!r}: use up to 64 letters, digits, '.', '_' and '-'")
    return name


def caller(env=None) -> Caller:
    """Who runs this command, from the environment."""
    env = os.environ if env is None else env
    name = env.get(NAME_ENV, "").strip()
    session = next((value for key in hook.SESSION_ENV.values() if (value := env.get(key, "").strip())), "")
    return Caller(check_name(name) if name else "", session)


def label(holder: dict) -> str:
    """How messages name a holder: its name, else the start of its session id."""
    return holder.get("name") or holder.get("session", "")[:SHORT] or "unknown"


def common_dir(root) -> Path | None:
    """The git common dir of the repository at `root`, or None outside one."""
    try:
        return Path(git(Path(root), "rev-parse", "--path-format=absolute", "--git-common-dir"))
    except KitError:
        return None


@contextmanager
def exclusive(path: Path):
    """Hold the file lock at `path` for the few milliseconds of a read and a write."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
    except OSError as exc:
        raise KitError(f"cannot write {path}: {exc.strerror or exc}") from exc
    with handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _load(path: Path) -> dict | None:
    if not path.exists():
        return None
    data = read_json(path)
    texts = ("name", "session", "claimed_at", "seen_at")
    if not (isinstance(data, dict) and all(isinstance(data.get(key), str) for key in texts)
            and isinstance(data.get("previous"), list) and all(isinstance(item, dict) for item in data["previous"])):
        raise KitError(f"{path} is not a controller claim; read it, then remove it by hand and run pk takeover")
    return data


def read(root) -> dict | None:
    """The claim, or None when nobody holds control."""
    common = common_dir(root)
    return _load(common / CLAIM) if common is not None else None


def holds(claim: dict, who: Caller) -> bool:
    """Whether `who` is the holder of `claim` (or of an earlier holder's entry)."""
    if who.name and claim.get("name"):
        return who.name == claim["name"]
    return bool(who.session) and who.session == claim.get("session")


def _write(path: Path, who: Caller, previous: list, claimed_at: str | None = None) -> dict:
    now = utc_now()
    data = {"name": who.name, "session": who.session, "claimed_at": claimed_at or now, "seen_at": now,
            "previous": previous[-HISTORY:]}
    write_json(path, data)
    return data


def claim(root, who: Caller, replacing: str | None = None) -> tuple[dict, dict | None]:
    """Give control to `who`; (the claim, the holder it replaced or None).

    Refused while somebody else holds it, unless `replacing` names that holder (its label, or its whole session id)."""
    if not who.known:
        raise KitError(f"pk takeover cannot tell who is calling: name yourself with --as NAME, and set {NAME_ENV}=NAME "
                       "for every later pk command")
    common = common_dir(root)
    if common is None:
        raise KitError("pk takeover needs a git repository")
    with exclusive(common / CLAIM_LOCK):
        held = _load(common / CLAIM)
        if held is None:
            return _write(common / CLAIM, who, []), None
        if holds(held, who):  # keep what is known already: a name given once stays
            mine = Caller(who.name or held["name"], who.session or held["session"])
            return _write(common / CLAIM, mine, held["previous"], held["claimed_at"]), None
        if not replacing:
            raise KitError(f"{label(held)} holds control since {held['claimed_at']} (last active "
                           f"{ago(held['seen_at'])}); make sure that controller has stopped, then run: "
                           f"pk takeover --from {label(held)}")
        if replacing not in (label(held), held["session"]):
            raise KitError(f"--from {replacing}: control is held by {label(held)}")
        gone = {"name": held["name"], "session": held["session"], "claimed_at": held["claimed_at"],
                "seen_at": held["seen_at"], "ended_at": utc_now()}
        return _write(common / CLAIM, who, [*held["previous"], gone]), gone


def release(root, who: Caller) -> None:
    """Give up control: the next controller takes over without --from."""
    common = common_dir(root)
    if common is None:
        raise KitError("pk takeover needs a git repository")
    with exclusive(common / CLAIM_LOCK):
        held = _load(common / CLAIM)
        if held is None:
            raise KitError("nobody holds control: nothing to release")
        if not holds(held, who):
            raise KitError(f"{label(held)} holds control, not you: only the holder releases it")
        (common / CLAIM).unlink()


def _seconds(stamp: str) -> float | None:
    try:
        then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return max(0.0, (datetime.now(timezone.utc) - then).total_seconds())


def span(seconds: float) -> str:
    """A duration in one unit: `40 s`, `12 min`, `5 h`, `3 days`."""
    for size, unit in ((86400 * 2, 86400), (5400, 3600), (90, 60)):
        if seconds >= size:
            return f"{seconds / unit:.0f} " + {86400: "days", 3600: "h", 60: "min"}[unit]
    return f"{seconds:.0f} s"


def ago(stamp: str) -> str:
    seconds = _seconds(stamp)
    return f"{span(seconds)} ago" if seconds is not None else f"at {stamp}"


def refusal(held: dict, who: Caller) -> str:
    """Why a guarded command does not run for `who`."""
    mine = next((item for item in reversed(held["previous"]) if holds(item, who)), None)
    if mine is not None:
        return (f"control passed from you to {label(held)} at {mine.get('ended_at', 'an earlier time')}: stop here, "
                "change nothing more and tell the user; to take it back once that controller has stopped: "
                f"pk takeover --from {label(held)}")
    you = f"you are {who.label}" if who.known else "this command does not say who runs it"
    claimed_name = f"; if that is you, set {NAME_ENV}={held['name']}" if held["name"] and not who.name else ""
    return (f"{label(held)} controls this program (last active {ago(held['seen_at'])}) and {you}{claimed_name}. To "
            f"take over once that controller has stopped: pk takeover --from {label(held)}")


def guarded(args) -> bool:
    """Whether the parsed command changes state only the controller changes."""
    entry = GUARDED.get(getattr(args, "command", None))
    if entry is None:
        return False
    attribute, actions = entry
    if attribute is not None and getattr(args, attribute, None) not in actions:
        return False
    if args.command == "merge":
        return args.task_id != "check"
    if args.command in ("status", "rulings"):
        return args.role == "controller"
    return True


def guard(args) -> None:
    """Called by `pk` before every command: refuse a guarded one while another controller holds the claim."""
    if not guarded(args):
        return
    common = common_dir(Path.cwd())
    if common is None or not (common / CLAIM).exists():
        return
    who = caller()
    held = _load(common / CLAIM)
    if held is None:
        return
    if not holds(held, who):
        raise KitError(refusal(held, who))
    seconds = _seconds(held["seen_at"])
    if seconds is None or seconds >= SEEN_EVERY:
        with exclusive(common / CLAIM_LOCK):
            now = _load(common / CLAIM)
            if now is not None and holds(now, who):
                write_json(common / CLAIM, {**now, "seen_at": utc_now()})


def someone_else(root, session: str = "") -> bool:
    """Whether control is held by another than the caller, whose session id the agent tool may have passed.

    False without a claim and for a caller nothing identifies (the stop hook then works as before)."""
    held = read(root)
    if held is None:
        return False
    who = caller()
    who = Caller(who.name, who.session or session)
    return who.known and not holds(held, who)

#!/usr/bin/env python3
"""The list of running agents and their checkpoints (0.16.0), kept outside any session (standard library only).

An agent tool keeps its agents inside the session that started them. When that session ends, runs into a usage limit
or loses its sign-in, a new session cannot reach them, and what they were doing is known only to the old one. So the
kit keeps its own list, in `<git common dir>/pk-agents/`: one JSON file an agent, next to it the text of its dispatch,
both readable from every worktree and by any session, tool or person on the machine. Nothing of it is committed.

    pk agent start TASK --role ROLE [--brief FILE] [--agent ID] [--model M] [--worktree DIR] [--output FILE]...
                        [--transcript FILE] [--replaces NAME]
    pk agent set NAME [--agent ID] [--model M] [--worktree DIR] [--output FILE]... [--transcript FILE]
    pk agent checkpoint NAME --done TEXT --next TEXT [--failed TEXT] [--output FILE]...
    pk agent end NAME --result done|failed|stopped [--note TEXT]
    pk agent show NAME
    pk agent list [--all] [--json]

`start` prints the entry's name (`<TASK>-<role>-<n>`) and the lines to add to the dispatch, so the agent knows how to
write its checkpoints. The kit starts, messages and stops no agent: that stays with the agent tool.

Two open agents never share a worktree: `start` refuses, and `--replaces` ends the old entry as replaced and hands its
worktree, dispatch and outputs to the new one. A replaced agent that is still alive is told to stop at its next
checkpoint. A checkpoint records the worktree's commit and how many files are uncommitted, so `show` can say what
changed after it. `pk merge` ends the entries of the task it lands.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import time
from pathlib import Path

import control
import status as status_module
import worktree as worktree_module
from common import KitError, find_root, git, read_json, read_text, utc_now, write_json, write_text

FOLDER = "pk-agents"
ENDED = "ended"  # sub-folder: `list` and `pk takeover` read only what is open
RESULTS = ("done", "failed", "stopped")
OWN_WORKTREE = ("implementer", "fixer")  # roles that work on task/<ID> itself
TEXT_CHARS = 600
KEPT = 50  # checkpoints an entry keeps
SHOWN = 5  # checkpoints `show` prints
BRIEF_BYTES = 400_000
QUIET_HOURS = 2  # an agent without a checkpoint for this long is pointed out
_ROLE = re.compile(r"[a-z][a-z0-9_-]{0,30}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*-\d+\Z")
_FIELDS = {"name": str, "task": str, "role": str, "state": str, "started_at": str, "agent": str, "model": str,
           "worktree": str, "transcript": str, "controller": str, "session": str, "outputs": list, "checkpoints": list}


def folder(root) -> Path:
    common = control.common_dir(root)
    if common is None:
        raise KitError("pk agent needs a git repository")
    return common / FOLDER


def _lock(root):
    return control.exclusive(folder(root) / ".flock")


def _read(path: Path) -> dict:
    data = read_json(path)
    if not (isinstance(data, dict) and all(isinstance(data.get(key), kind) for key, kind in _FIELDS.items())
            and all(isinstance(item, dict) for item in data["checkpoints"])
            and all(isinstance(item, str) for item in data["outputs"])):
        raise KitError(f"{path} is not an agent entry; read it, then remove it by hand")
    return data


def _names(path: Path) -> list[str]:
    try:
        return [entry.stem for entry in path.iterdir() if entry.suffix == ".json" and _NAME.match(entry.stem)]
    except FileNotFoundError:
        return []


def open_entries(root) -> list[dict]:
    """Every open agent, oldest first."""
    where = folder(root)
    return sorted((_read(where / f"{name}.json") for name in _names(where)),
                  key=lambda item: (item["started_at"], item["name"]))


def ended_entries(root) -> list[dict]:
    where = folder(root) / ENDED
    return sorted((_read(where / f"{name}.json") for name in _names(where)),
                  key=lambda item: (item["started_at"], item["name"]))


def _find(root, name: str) -> tuple[Path, dict]:
    if _NAME.match(name):
        for where in (folder(root), folder(root) / ENDED):
            if (where / f"{name}.json").is_file():
                return where / f"{name}.json", _read(where / f"{name}.json")
    raise KitError(f"no agent {name!r} (pk agent list --all)")


def _open(root, name: str) -> tuple[Path, dict]:
    path, entry = _find(root, name)
    if entry["state"] == "replaced":
        raise KitError(f"{name} was replaced by {entry.get('replaced_by', 'another agent')}: stop now, change nothing "
                       "more in the worktree and hand back")
    if entry["state"] != "open":
        raise KitError(f"{name} has ended ({entry['state']})")
    return path, entry


def _text(value: str, flag: str) -> str:
    text = " ".join(value.split())
    if not text:
        raise KitError(f"{flag} needs text")
    if len(text) > TEXT_CHARS:
        raise KitError(f"{flag} is {len(text)} characters; keep it under {TEXT_CHARS} and put the rest in a file named "
                       "with --output")
    return text


def _file(value: str) -> str:
    """`value` as an absolute path; the file may not exist yet."""
    if not value.strip():
        raise KitError("a path must not be empty")
    return str(Path(value).expanduser().absolute())


def _worktree(root, value: str) -> str:
    path = Path(value).expanduser().resolve()
    if not path.is_dir() or control.common_dir(path) != control.common_dir(root):
        raise KitError(f"--worktree {value}: not a worktree of this repository")
    return str(Path(git(path, "rev-parse", "--show-toplevel")).resolve())


def _tree_of(root, task: str) -> str:
    """The worktree that has task/<ID> checked out, or ""."""
    for item in worktree_module.list_all(root):
        if item["branch"] == f"task/{task}" and not item["missing"]:
            return str(Path(item["path"]).resolve())
    return ""


def brief_path(root, entry: dict) -> Path | None:
    """The kept dispatch text of `entry`, beside its file."""
    where = folder(root) if entry["state"] == "open" else folder(root) / ENDED
    path = where / f"{entry['name']}.brief.md"
    return path if path.is_file() else None


def _finish(root, path: Path, entry: dict, state: str, note: str = "", **more) -> None:
    """Move an open entry (and its dispatch text) to the ended folder; the caller holds the lock."""
    entry.update(state=state, ended_at=utc_now(), note=note, **more)
    target = folder(root) / ENDED
    write_json(target / path.name, entry)
    brief = path.with_name(f"{entry['name']}.brief.md")
    if brief.is_file():
        brief.replace(target / brief.name)
    path.unlink()


def start(root, task: str, role: str, agent: str = "", model: str = "", tree: str = "", outputs=(),
          transcript: str = "", brief: str = "", replaces: str = "") -> dict:
    """Add an open agent; with `replaces`, end that one and take over its worktree, dispatch and outputs."""
    status_module._check_id(task)
    if not _ROLE.match(role):
        raise KitError(f"role {role!r}: a lower-case word such as implementer, qa or spec-author")
    text = read_text(Path(brief)) if brief else ""
    if len(text.encode("utf-8")) > BRIEF_BYTES:
        raise KitError(f"--brief {brief} is over {BRIEF_BYTES // 1000} KB: name the dispatch text, not a log")
    tree = _worktree(root, tree) if tree else ""
    own = _tree_of(root, task) if not tree and role in OWN_WORKTREE else ""
    who = control.caller()
    where = folder(root)
    with _lock(root):
        old_path = old = None
        if replaces:
            old_path, old = _find(root, replaces)
            if old["state"] == "replaced":
                raise KitError(f"{replaces} was replaced by {old.get('replaced_by')} already")
            if old["task"] != task:
                raise KitError(f"{replaces} worked on {old['task']}, not on {task}")
            tree = tree or (old["worktree"] if Path(old["worktree"] or "/nonexistent").is_dir() else "")
            kept = brief_path(root, old)
            text = text or (read_text(kept) if kept else "")
            outputs = [*old["outputs"], *outputs]
        tree = tree or own
        for other in open_entries(root):
            if tree and other["worktree"] == tree and other["name"] != replaces:
                raise KitError(f"{other['name']} is open in {tree}: two agents never share a worktree. Stop it and "
                               f"add --replaces {other['name']}, or close its entry: pk agent end {other['name']} "
                               "--result stopped")
        prefix = f"{task}-{role}-"
        taken = [int(name[len(prefix):]) for name in [*_names(where), *_names(where / ENDED)]
                 if name.startswith(prefix) and name[len(prefix):].isdigit()]
        entry = {"name": f"{prefix}{max(taken, default=0) + 1}", "task": task, "role": role, "state": "open",
                 "started_at": utc_now(), "agent": agent, "model": model, "worktree": tree,
                 "transcript": _file(transcript) if transcript else "", "controller": who.label if who.known else "",
                 "session": who.session, "outputs": list(dict.fromkeys(_file(item) for item in outputs)),
                 "replaces": replaces, "checkpoints": []}
        if text:
            write_text(where / f"{entry['name']}.brief.md", text)
        write_json(where / f"{entry['name']}.json", entry)
        if old is not None:
            if old["state"] == "open":
                _finish(root, old_path, old, "replaced", replaced_by=entry["name"])
            else:
                write_json(old_path, {**old, "state": "replaced", "replaced_by": entry["name"]})
    return entry


def change(root, name: str, agent=None, model=None, tree=None, outputs=(), transcript=None) -> dict:
    tree = _worktree(root, tree) if tree else None
    with _lock(root):
        path, entry = _open(root, name)
        if tree:
            taken = next((item["name"] for item in open_entries(root)
                          if item["worktree"] == tree and item["name"] != name), None)
            if taken:
                raise KitError(f"{taken} is open in {tree}: two agents never share a worktree")
            entry["worktree"] = tree
        for key, value in (("agent", agent), ("model", model)):
            if value is not None:
                entry[key] = value.strip()
        if transcript is not None:
            entry["transcript"] = _file(transcript)
        entry["outputs"] = list(dict.fromkeys([*entry["outputs"], *(_file(item) for item in outputs)]))
        write_json(path, entry)
    return entry


def tree_state(entry: dict) -> dict | None:
    """{head, dirty} of the entry's worktree; None without one or when it is gone."""
    if not entry["worktree"] or not Path(entry["worktree"]).is_dir():
        return None
    try:
        tree = Path(entry["worktree"])
        changed = git(tree, "status", "--porcelain").splitlines()
        return {"head": git(tree, "rev-parse", "HEAD"), "dirty": len(changed)}
    except KitError:
        return None


def checkpoint(root, name: str, done: str, next_step: str, failed: str = "", outputs=()) -> dict:
    """Append one checkpoint to an open entry."""
    item = {"at": utc_now(), "done": _text(done, "--done"), "next": _text(next_step, "--next"),
            "failed": _text(failed, "--failed") if failed.strip() else ""}
    _, entry = _open(root, name)
    item.update(tree_state(entry) or {"head": "", "dirty": 0})  # outside the lock: a large worktree takes a moment
    with _lock(root):
        path, entry = _open(root, name)
        entry["checkpoints"] = [*entry["checkpoints"], item][-KEPT:]
        entry["outputs"] = list(dict.fromkeys([*entry["outputs"], *(_file(value) for value in outputs)]))
        write_json(path, entry)
    return item


def end(root, name: str, result: str, note: str = "") -> None:
    if result not in RESULTS:
        raise KitError(f"--result is one of {', '.join(RESULTS)}")
    with _lock(root):
        path, entry = _open(root, name)
        _finish(root, path, entry, result, " ".join(note.split()))


def end_task(root, task: str) -> list[str]:
    """End every open agent of a task that has merged; their names."""
    if not folder(root).is_dir():
        return []
    with _lock(root):
        mine = [entry for entry in open_entries(root) if entry["task"] == task]
        for entry in mine:
            _finish(root, folder(root) / f"{entry['name']}.json", entry, "done", "its task was merged")
    return [entry["name"] for entry in mine]


# --- reading an entry -----------------------------------------------------------------

def _written(path: str) -> str:
    """How long ago the file at `path` was last written."""
    try:
        return f"written {control.span(max(0.0, time.time() - Path(path).stat().st_mtime))} ago"
    except OSError:
        return "not there"


def quiet(entry: dict) -> bool:
    """Whether the entry has gone QUIET_HOURS without a checkpoint."""
    last = entry["checkpoints"][-1]["at"] if entry["checkpoints"] else entry["started_at"]
    return (control._seconds(last) or 0) >= QUIET_HOURS * 3600


def tree_line(entry: dict) -> str:
    """The worktree against the last checkpoint, in words."""
    if not entry["worktree"]:
        return "no worktree recorded"
    state = tree_state(entry)
    if state is None:
        return f"{entry['worktree']} is gone"
    line = f"{entry['worktree']} at {state['head'][:9]}, " + (f"{state['dirty']} uncommitted file(s)" if state["dirty"]
                                                              else "nothing uncommitted")
    last = next((item for item in reversed(entry["checkpoints"]) if item.get("head")), None)
    if last is not None and last["head"] != state["head"]:
        try:
            count = git(Path(entry["worktree"]), "rev-list", "--count", f"{last['head']}..HEAD")
            line += f"; {count} commit(s) since the last checkpoint"
        except KitError:
            line += "; the last checkpoint's commit is no longer in the repository"
    return line


def reachable(entry: dict, who: control.Caller) -> bool:
    """Whether the caller's own session started the agent, so its agent tool can still message it."""
    return bool(who.session) and who.session == entry["session"]


def replace_command(entry: dict) -> str:
    return f"pk agent start {entry['task']} --role {entry['role']} --replaces {entry['name']}"


def describe(root, entry: dict, who: control.Caller) -> str:
    """Everything a session needs to resume the agent, or a new agent to go on from it."""
    by = f" by {entry['controller']}" if entry["controller"] else ""
    lines = [f"{entry['name']}: {entry['role']} of {entry['task']}, {entry['state']}, started "
             f"{control.ago(entry['started_at'])}{by}" + (f", model {entry['model']}" if entry["model"] else "")]
    if entry.get("replaces"):
        lines.append(f"Took over from: {entry['replaces']}")
    if entry.get("note"):
        lines.append(f"Ended: {entry['note']}")
    lines.append(f"Worktree: {tree_line(entry)}")
    brief = brief_path(root, entry)
    lines.append(f"Dispatch: {brief}" if brief else "Dispatch: not kept (pk agent start --brief FILE keeps it)")
    lines += [f"Output: {path} ({_written(path)})" for path in entry["outputs"]]
    if entry["transcript"]:
        lines.append(f"Transcript: {entry['transcript']} ({_written(entry['transcript'])})")
    lines.append(f"Checkpoints: {len(entry['checkpoints'])}" + (", newest first" if entry["checkpoints"] else ""))
    for item in entry["checkpoints"][:-SHOWN - 1:-1]:
        where = f", at {item['head'][:9]} with {item['dirty']} uncommitted" if item.get("head") else ""
        lines.append(f"- {control.ago(item['at'])}{where}")
        lines += [f"  {word}: {item[key]}" for word, key in (("done", "done"), ("next", "next"), ("failed", "failed"))
                  if item.get(key)]
    if entry["state"] == "open":
        if reachable(entry, who):
            lines.append("To go on: this session started it, so message it" +
                         (f" ({entry['agent']})" if entry["agent"] else "") + "; if it does not answer, replace it")
        else:
            lines.append("To go on: another session started it, so it cannot be messaged from here. Make sure it has "
                         "stopped, then replace it")
        lines.append(f"To replace it: {replace_command(entry)}, and give the new agent this text and the dispatch. It "
                     "first reads what is uncommitted in the worktree")
    return "\n".join(lines)


def _pk() -> str:
    return f"python3 {shlex.quote(str(Path(__file__).resolve().parent / 'pk.py'))}"


def dispatch_lines(entry: dict) -> str:
    """What the controller adds to the dispatch."""
    return "\n".join([
        "Add to the dispatch:",
        "  Checkpoints: after each step you finish, and before anything that runs longer than ten minutes, run",
        f"  {_pk()} agent checkpoint {entry['name']} --done \"what is finished\" --next \"the next step\"",
        "  with --failed \"what did not work\" and --output FILE for a log or result, when there is one. Write them",
        "  for somebody who knows only the dispatch. If it says you were replaced, stop and hand back.",
        *([f"  You take over from {entry['replaces']}. Before you change anything, read what this prints:",
           f"  {_pk()} agent show {entry['replaces']}",
           "  and then git status and git diff in the worktree."] if entry["replaces"] else [])])


def summary(entry: dict, who: control.Caller) -> str:
    last = entry["checkpoints"][-1] if entry["checkpoints"] else None
    told = f"checkpoint {control.ago(last['at'])}, next: {last['next']}" if last else "no checkpoint yet"
    return (f"{entry['name']}\tstarted {control.ago(entry['started_at'])}\t"
            f"{'this session' if reachable(entry, who) else 'another session'}\t{told}")


# --- command --------------------------------------------------------------------------

def _status_note(root, entry: dict) -> str:
    """A line when the task's status record does not say the work has begun."""
    if entry["role"] not in ("implementer", "qa"):
        return ""
    held = status_module.read(root, entry["task"])["status"]
    if held in ("in_progress", "review", "blocked"):
        return ""
    return (f"note: the status of {entry['task']} is {held}: a successor reading it does not see this work (pk status "
            "set)")


def cmd_agent(args: argparse.Namespace) -> int:
    root = find_root()
    action = getattr(args, "agent_action", None)
    if action == "start":
        entry = start(root, args.task, args.role, agent=args.agent, model=args.model, tree=args.worktree,
                      outputs=args.output, transcript=args.transcript, brief=args.brief, replaces=args.replaces)
        print(entry["name"])
        print(dispatch_lines(entry))
        note = _status_note(root, entry)
        if note:
            print(note)
    elif action == "set":
        change(root, args.name, agent=args.agent, model=args.model, tree=args.worktree, outputs=args.output,
               transcript=args.transcript)
        print(f"{args.name}: updated")
    elif action == "checkpoint":
        item = checkpoint(root, args.name, args.done, args.next, args.failed, args.output)
        print(f"{args.name}: checkpoint" + (f" at {item['head'][:9]}, {item['dirty']} uncommitted" if item["head"]
                                           else " (no worktree recorded)"))
    elif action == "end":
        end(root, args.name, args.result, args.note)
        print(f"{args.name}: {args.result}")
    elif action == "show":
        print(describe(root, _find(root, args.name)[1], control.caller()))
    elif action == "list":
        entries = open_entries(root)
        ended = ended_entries(root) if args.all else []
        if args.json:
            print(json.dumps([*entries, *ended], indent=2))
            return 0
        who = control.caller()
        print(f"{len(entries)} open agent(s)")
        for entry in entries:
            print(summary(entry, who))
        for entry in ended:
            print(f"{entry['name']}\tended {control.ago(entry.get('ended_at', ''))}\t{entry['state']}\t"
                  f"{entry.get('replaced_by') or entry.get('note', '')}".rstrip())
    else:
        raise KitError("agent needs an action: start, set, checkpoint, end, show or list")
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="agent_action", metavar="action", parser_class=type(parser))
    starter = actions.add_parser("start", help="list an agent you are about to start; prints its name and the lines "
                                               "for its dispatch")
    starter.add_argument("task", metavar="TASK")
    starter.add_argument("--role", required=True, help="implementer, qa, spec-author and so on")
    starter.add_argument("--brief", default="", metavar="FILE", help="its dispatch text: a copy is kept")
    starter.add_argument("--replaces", default="", metavar="NAME", help="the agent it takes over from")
    setter = actions.add_parser("set", help="add what was not known at the start, such as the agent tool's id")
    setter.add_argument("name", metavar="NAME")
    for each, default in ((starter, ""), (setter, None)):
        each.add_argument("--agent", default=default, metavar="ID", help="the id your agent tool gives it")
        each.add_argument("--model", default=default)
        each.add_argument("--worktree", default=default, metavar="DIR",
                          help="where it works (an implementer's is found by its branch)")
        each.add_argument("--transcript", default=default, metavar="FILE")
        each.add_argument("--output", action="append", default=[], metavar="FILE", help="a log or result it writes")
    marker = actions.add_parser("checkpoint", help="run by the agent: what is done, what is next, what failed")
    marker.add_argument("name", metavar="NAME")
    marker.add_argument("--done", required=True)
    marker.add_argument("--next", required=True)
    marker.add_argument("--failed", default="")
    marker.add_argument("--output", action="append", default=[], metavar="FILE")
    ender = actions.add_parser("end", help="the agent handed back, failed or was stopped")
    ender.add_argument("name", metavar="NAME")
    ender.add_argument("--result", required=True, choices=RESULTS)
    ender.add_argument("--note", default="")
    actions.add_parser("show", help="what it was doing and how to go on, ready to hand to a new agent") \
        .add_argument("name", metavar="NAME")
    lister = actions.add_parser("list", help="the open agents")
    lister.add_argument("--all", action="store_true", help="the ended ones too")
    lister.add_argument("--json", action="store_true")


def register(add_command) -> None:
    add_command("agent", cmd_agent, help="the running agents and their checkpoints, readable by any session: start, "
                                         "set, checkpoint, end, show, list", configure=_configure)

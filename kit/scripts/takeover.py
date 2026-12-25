#!/usr/bin/env python3
"""`pk takeover` (0.16.0): take control of the program and see what is still open (standard library only).

    pk takeover [--as NAME]               claim control, or renew your own claim, and print the report
    pk takeover --from HOLDER             the same when another controller holds it and has stopped
    pk takeover --show                    the report alone; nothing is claimed
    pk takeover --release                 give control up, for a planned change of session

The claim and what it refuses are in control.py. The report is read live, so it does not depend on how well the last
controller kept its notes: the agents listed as open with their worktree and last checkpoint (agents.py) and whether
this session can still message them, the commands and locks of `pk` that still run on this machine, tasks in flight
that no agent is listed for, worktrees with uncommitted changes that belong to no listed agent, and the notes that no
longer agree with the state (`stale_notes`). It ends with the steps to take. It stops nothing and changes no file of
the project.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import agents
import control
import ctlstate
import drift
import lock as lock_module
import progress
import status as status_module
import sweep
import worktree as worktree_module
from common import KitError, find_root, read_text, read_yaml

IN_FLIGHT = ("in_progress", "review")
FINISHED = status_module.TERMINAL
SHOWN = 15  # lines a section prints before it counts the rest
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]")


def _capped(lines: list[str]) -> list[str]:
    if len(lines) <= SHOWN:
        return lines
    return [*lines[:SHOWN], f"and {len(lines) - SHOWN} more"]


def _tasks(root: Path) -> tuple[dict[str, str], dict[str, dict]]:
    """({task: status}, {ad-hoc task: its tracking entry})."""
    records = {record["task_id"]: record["status"] for record in status_module.list_all(root)}
    return records, {item["id"]: item for item in ctlstate.load(root)["adhoc"]}


def _finished(task: str, records: dict[str, str], adhoc: dict[str, dict]) -> bool:
    return records.get(task) in FINISHED or adhoc.get(task, {}).get("state") == "closed"


def agent_lines(root: Path, entries: list[dict], who: control.Caller, records, adhoc) -> list[str]:
    lines = []
    for entry in entries:
        last = entry["checkpoints"][-1] if entry["checkpoints"] else None
        lines.append(f"{entry['name']}: started {control.ago(entry['started_at'])}, "
                     + (f"last checkpoint {control.ago(last['at'])}" if last else "no checkpoint")
                     + (" (quiet)" if last and agents.quiet(entry) else ""))
        if last:
            lines.append(f"  next: {last['next']}")
        lines.append(f"  {agents.tree_line(entry)}")
        if _finished(entry["task"], records, adhoc):
            lines.append(f"  {entry['task']} is finished: pk agent end {entry['name']} --result done")
        elif agents.reachable(entry, who):
            lines.append("  resume: this session started it" + (f" ({entry['agent']})" if entry["agent"] else ""))
        else:
            lines.append(f"  replace: {agents.replace_command(entry)}")
    return lines


def running_lines(root: Path) -> list[str]:
    """The long commands `pk` started and the locks it holds that are alive on this machine."""
    common = control.common_dir(root)
    if common is None:
        return []
    lines = [f"{data.get('owner', '?')}: pid {data['pid']}, {str(data.get('command', ''))[:120]}"
             for _, data in sweep.entries(common / sweep.REGISTRY) if lock_module._running(data["pid"])]
    for path in sorted(common.glob("*.lock")):
        if path.is_dir() and lock_module.alive(path):
            lines.append(f"lock {path.name[:-len('.lock')]}: " + ", ".join(lock_module.holder(path).splitlines()))
    return lines


def unlisted_lines(entries: list[dict], records, adhoc) -> list[str]:
    """Tasks in flight that no open agent is listed for."""
    listed = {entry["task"] for entry in entries}
    lines = [f"{task} ({state})" for task, state in sorted(records.items()) if state in IN_FLIGHT
             and task not in listed]
    lines += [f"{task} (ad hoc, in progress): {item['title']}" for task, item in sorted(adhoc.items())
              if item["state"] == "progress" and task not in listed and task not in records]
    return lines


def dirty_lines(root: Path, entries: list[dict]) -> list[str]:
    """Worktrees with uncommitted changes, or gone from the disk, that no open agent is listed in."""
    listed = {entry["worktree"] for entry in entries}
    lines = []
    for item in worktree_module.list_all(root):
        path = str(Path(item["path"]).resolve())
        if path in listed or path == str(Path(root).resolve()):
            continue
        if item["missing"] or item["dirty"]:
            lines.append(f"{path} ({item['branch'] or 'detached'}): "
                         + ("gone from the disk" if item["missing"] else "uncommitted changes"))
    return lines


def stale_notes(root: Path) -> list[str]:
    """What the notes a successor reads get wrong, each with its repair."""
    records, adhoc = _tasks(root)
    found = []
    now = ctlstate.load(root)["now"]
    if not now.strip():
        found.append('the Now line is empty: pk record --ruling TEXT --now "what the controller is doing"')
    else:
        named = list(dict.fromkeys(word for word in _WORD.findall(now) if word in records or word in adhoc))
        if named and all(_finished(task, records, adhoc) for task in named):
            found.append(f"the Now line names only finished work ({', '.join(named)}): pk record --now")
    ok, detail = drift._hand_off(root)
    if not ok:
        found.append(f"hand-off: {detail}")
    cfg = progress.config(root)
    docs = progress.behind(root, cfg)
    if not docs["ok"]:
        found.append(f"{docs['detail'].split(':', 1)[0]}: run pk progress")
    wanted = progress.next_followup(root)
    for rel in dict.fromkeys([*(cfg["docs"] if cfg else []), progress.HANDOFF]):
        if not (root / rel).is_file():
            continue
        for number, line in enumerate(read_text(root / rel).splitlines(), 1):
            phrase = progress.FOLLOWUP_PHRASE.search(line)
            if phrase and not progress.DATED.match(line) and f"F-{phrase.group(2)}" != wanted:
                found.append(f"{rel}:{number} says next follow-up F-{phrase.group(2)}, it is {wanted}: pk progress "
                             "corrects it")
    return found


def report(root: Path, who: control.Caller) -> list[str]:
    """The sections of the report."""
    entries = agents.open_entries(root)
    records, adhoc = _tasks(root)
    sections = [
        (f"Open agents ({len(entries)})", agent_lines(root, entries, who, records, adhoc)),
        ("Still running here", running_lines(root)),
        ("In flight, no agent listed", unlisted_lines(entries, records, adhoc)),
        ("Worktrees to look at", dirty_lines(root, entries)),
        ("Notes that are out of date", stale_notes(root))]
    lines = []
    for title, found in sections:
        lines += ["", f"## {title}", *(found if title.startswith("Open agents") else _capped(found) or ["none"])]
        if title.startswith("Open agents") and not found:
            lines.append("none")
    checks = root / "program" / "checks.yaml"
    data = read_yaml(checks) if checks.is_file() else None
    if isinstance(data, dict) and data.get("remote"):
        lines += ["", "Other machines are not read here: pk remote status"]
    return lines


NEXT_STEPS = ("", "## Next",
              "1. Make sure the earlier controller and its agents have stopped. Two agents never work in one worktree.",
              "2. Resume or replace each open agent above; pk agent show NAME prints what a new one needs.",
              "3. Look at each task and worktree without an agent before you give it to one.",
              "4. Correct the notes, then go on as program/HANDOFF.md says.")


def cmd_takeover(args: argparse.Namespace) -> int:
    root = find_root()
    worktree_module._main_checkout(root, "pk takeover")
    if sum((args.show, args.release, args.holder is not None)) > 1:
        raise KitError("--show, --release and --from do not go together")
    who = control.caller()
    if args.name is not None:
        name = control.check_name(args.name)
        if who.name and who.name != name:
            raise KitError(f"--as {name}: {control.NAME_ENV} is set to {who.name}")
        who = control.Caller(name, who.session)
    if args.release:
        left = agents.open_entries(root)
        control.release(root, who)
        print("control released: the next controller runs pk takeover")
        if left:
            print(f"{len(left)} agent(s) are still open: {', '.join(entry['name'] for entry in left)}")
        return 0
    if args.show:
        held = control.read(root)
        print("Control: nobody" if held is None else
              f"Control: {control.label(held)} since {held['claimed_at']}, last active {control.ago(held['seen_at'])}")
    else:
        held, gone = control.claim(root, who, args.holder)
        print(f"Control: you ({control.label(held)}) since {held['claimed_at']}"
              + (f", taken over from {control.label(gone)} (last active {control.ago(gone['seen_at'])})" if gone
                 else ""))
        if held["name"] and not held["session"]:
            print(f"Set {control.NAME_ENV}={held['name']} for every pk command: nothing else identifies you here")
    print("\n".join(report(root, who)))
    if not args.show:
        print("\n".join(NEXT_STEPS))
    return 0


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--as", dest="name", metavar="NAME", help="your name as controller; needed when your agent "
                                                                 "tool gives no session id")
    parser.add_argument("--from", dest="holder", metavar="HOLDER", help="take control from this controller, which has "
                                                                        "stopped")
    parser.add_argument("--show", action="store_true", help="print the report and claim nothing")
    parser.add_argument("--release", action="store_true", help="give control up")


def register(add_command) -> None:
    add_command("takeover", cmd_takeover, help="take control of the program, and see which agents, commands and notes "
                                               "the last controller left", configure=_configure)

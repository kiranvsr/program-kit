#!/usr/bin/env python3
"""The cost log, `program/costs.jsonl`: one line per subagent run, append-only (standard library only).

`pk cost add` refuses a task that is neither in the register nor an ad-hoc task (`unknown_task`) unless
`--allow-unknown` is given. Work that is not a task (research, operations) is logged with `--item <ID> --category
<word>` in place of `--task` (0.6.0, KF-41): the line carries `item` and `category`, and `task` holds the item's ID
so that every reader of a 0.5 log reads it; `pk cost report` lists such lines per category and item after the task
lines, which are printed as before.
`add` appends one JSON object: when, task, role, agent (a label for one agent session,
so its resumes add up), model, tokens, tool calls, seconds and whether the run resumed an earlier one. The model
is required: every dispatch names the model it ran on. Earlier lines are never rewritten. `totals` sums per task;
`flagged` names each agent of a task that has passed the fresh-agent threshold (TOKEN_THRESHOLD tokens in all,
or RESUME_THRESHOLD resumes): past it the controller stops resuming that agent and starts a fresh one with a
tight fix brief, because an agent that has read that much re-reads it on every turn. `pk cost report` lists every
flagged agent; from 0.9.1 (R1557) the hand-off lists only those of open tasks, newest first (`flagged_newest`).

An adopted programme's imported lines (0.7.0, `pk adopt`) carry every key above and `imported: true`. A line whose
task was neither a register task nor an ad-hoc task before adoption also keeps its old name with `legacy_task: true`.
The reader accepts both keys (each, when present, must be true) and the report totals such lines like any other, but
an imported line is never flagged: its agents ran before adoption and are never resumed, so a new line for the same
task counts towards the threshold from zero. `pk cost add` still refuses an unknown task for a new line.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import json
import re
import sys
from pathlib import Path

import transcript
from common import KitError, find_root, read_text, read_yaml, sha256_file, utc_now

COST_FILE = "program/costs.jsonl"
TOKEN_THRESHOLD = 400_000
RESUME_THRESHOLD = 3
_KEYS = ("at", "task", "role", "agent", "model", "tokens", "tool_calls", "seconds", "resume")
_TEXT = ("at", "task", "role", "agent", "model")
_NUMBERS = ("tokens", "tool_calls", "seconds")
ROLES = ("controller", "spec_author", "lens", "challenger", "spec_qa", "implementer", "qa", "fixer", "reviewer")
ALIASES = {"spec": "spec_author", "spec_fixer": "fixer"}
CATEGORY = re.compile(r"[a-z][a-z0-9-]*")  # one lower-case word: research, ops, ...
DEFAULT_EXPECTED = {"full": {"spec_author": 1, "lens": 2, "spec_qa": 1, "implementer": 1, "qa": 1},
                    "standard": {"spec_author": 1, "spec_qa": 1, "implementer": 1, "qa": 1},
                    "fast": {"implementer": 1, "qa": 1}, "light": {"implementer": 1}}  # minimum rows per role (0.8.0)
ITEM = re.compile(r"[A-Za-z0-9][\w.-]*")  # one token: RI-07, W-1, ...
# 0.12.0: the structured log (schema 2)
SCHEMA = 2
CONFIG_KEYS = ("check_since", "expected", "models", "prices", "executor")
CLASSES = ("A", "B", "C", "D")
PARTS = transcript.PARTS
WORD = re.compile(r"[A-Za-z0-9][\w.-]*")
DEFAULT_EXECUTOR = "harness"
PHASES_REWORK = ("fix_round", "recheck", "spec_fold")
RESULTS = ("accept", "reject", "handback", "stop", "partial")
STOPS = ("done", "budget", "usage_limit", "permission", "error")
QUEUE_FILE = "program/.cost-queue.jsonl"
MERGE_LOCK = "pk-merge"  # the lock `pk merge` holds while it lands a task; `pk cost flush` waits for no merge
BUDGET_LINE = re.compile(r"(?im)^[\s>*-]*Budget:\s*(?:about\s+)?(\d[\d,]*)\s*k\s+tokens\b")


def canonical_role(role: str) -> str:
    """`role` as the kit spells it: lower case, dashes as underscores, an alias mapped (0.8.0)."""
    word = " ".join(str(role).split()).lower().replace("-", "_")
    return ALIASES.get(word, word)


def parse_config(value) -> dict:
    """The `cost` section of checks.yaml (0.8.0, KF-82; 0.12.0): {check_since: "YYYY-MM-DD" or None, expected: {tier:
    {role: minimum rows}}, models: {name: {id, class}} or None, prices: {id, as_of, models: {id: {part: USD per
    million}}} or None, executor: word}. `expected` overrides the defaults per tier (full, standard, fast for the
    standard fast path, light); a role outside ROLES, a count below 1 and a malformed date are refused by name.
    `models` and `prices` are read by `parse_models` and `parse_prices`."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise KitError("checks.yaml: cost must be a mapping")
    unknown = sorted(str(key) for key in value if key not in CONFIG_KEYS)
    if unknown:
        raise KitError(f"checks.yaml: cost: unknown key {', '.join(unknown)} (expected {', '.join(CONFIG_KEYS)})")
    since = value.get("check_since")
    if since is not None and not _is_date(since):
        raise KitError(f"checks.yaml: cost.check_since must be a date written YYYY-MM-DD, not {since!r}")
    expected = copy.deepcopy(DEFAULT_EXPECTED)
    given = value.get("expected")
    if given is not None and not isinstance(given, dict):
        raise KitError("checks.yaml: cost.expected must be a mapping of tier to {role: rows}")
    for tier, roles in (given or {}).items():
        if tier not in DEFAULT_EXPECTED:
            raise KitError(f"checks.yaml: cost.expected: unknown tier {str(tier)!r} (expected "
                           f"{', '.join(DEFAULT_EXPECTED)})")
        if not isinstance(roles, dict) or not roles:
            raise KitError(f"checks.yaml: cost.expected.{tier} must be a mapping of role to rows")
        wanted = {}
        for role, count in roles.items():
            name = canonical_role(role)
            if name not in ROLES:
                raise KitError(f"checks.yaml: cost.expected.{tier}: role {str(role)!r} is not one of "
                               f"{', '.join(ROLES)}")
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise KitError(f"checks.yaml: cost.expected.{tier}.{name} must be a whole number, 1 or more")
            wanted[name] = count
        expected[tier] = wanted
    models = parse_models(value.get("models"))
    executor = value.get("executor", DEFAULT_EXECUTOR)
    if not isinstance(executor, str) or not WORD.fullmatch(executor):
        raise KitError(f"checks.yaml: cost.executor must be one word, such as {DEFAULT_EXECUTOR}, not {executor!r}")
    return {"check_since": since, "expected": expected, "models": models,
            "prices": parse_prices(value.get("prices"), models), "executor": executor}


def _is_date(value) -> bool:
    try:
        return bool(isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value)
                    and datetime.date.fromisoformat(value))
    except ValueError:
        return False


def parse_models(value) -> dict | None:
    """`cost.models` (0.12.0): a list of {id, class, aliases}; returns {lower-case name: {id, class}} for each id and
    alias, or None when the section is absent (then any model name is taken as given). A class is A, B, C or D (the
    model classes of rule C4); a name that maps to two ids is refused."""
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise KitError("checks.yaml: cost.models must be a list of {id, class, aliases}")
    found: dict[str, dict] = {}
    for number, entry in enumerate(value, 1):
        where = f"checks.yaml: cost.models entry {number}"
        if not isinstance(entry, dict) or set(entry) - {"id", "class", "aliases"}:
            raise KitError(f"{where} must be a mapping of id, class and aliases")
        model = entry.get("id")
        if not isinstance(model, str) or not model.strip() or model != " ".join(model.split()):
            raise KitError(f"{where}: id must be a model name on one line")
        if entry.get("class") not in CLASSES:
            raise KitError(f"{where} ({model}): class must be one of {', '.join(CLASSES)}")
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
            raise KitError(f"{where} ({model}): aliases must be a list of names")
        for name in [model, *aliases]:
            key = " ".join(name.split()).lower()
            if key in found and found[key]["id"] != model:
                raise KitError(f"{where}: {name!r} already names {found[key]['id']}")
            found[key] = {"id": model, "class": entry["class"]}
    return found


def parse_prices(value, models: dict | None) -> dict | None:
    """`cost.prices` (0.12.0): {as_of: date, id: name (default prices-<as_of>), models: {model id: {input,
    cache_read, cache_write, output}}}, each a price in US dollars per million tokens; None when absent. With a
    `cost.models` table, each priced model must be one of its ids."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"as_of", "id", "models"}:
        raise KitError("checks.yaml: cost.prices must be a mapping of as_of, id and models")
    if not _is_date(value.get("as_of")):
        raise KitError("checks.yaml: cost.prices.as_of must be the date of the prices, written YYYY-MM-DD")
    name = value.get("id", f"prices-{value['as_of']}")
    if not isinstance(name, str) or not WORD.fullmatch(name):
        raise KitError("checks.yaml: cost.prices.id must be one word, such as prices-2026-12-01")
    table = value.get("models")
    if not isinstance(table, dict) or not table:
        raise KitError("checks.yaml: cost.prices.models must map each model id to its four prices")
    known = {row["id"] for row in (models or {}).values()}
    priced = {}
    for model, prices in table.items():
        if models is not None and model not in known:
            raise KitError(f"checks.yaml: cost.prices.models: {model} is not an id of cost.models")
        if not isinstance(prices, dict) or set(prices) != set(PARTS) or not all(
                isinstance(prices[p], (int, float)) and not isinstance(prices[p], bool) and prices[p] >= 0
                for p in PARTS):
            raise KitError(f"checks.yaml: cost.prices.models.{model} must give {', '.join(PARTS)}, each a price "
                           "in dollars per million tokens, zero or more")
        priced[str(model)] = {part: prices[part] for part in PARTS}
    return {"id": name, "as_of": value["as_of"], "models": priced}


def load_config(root: Path) -> dict:
    """`parse_config` of the working tree's `cost` section; off (no check_since) when checks.yaml is absent."""
    path = Path(root) / "program" / "checks.yaml"
    if not path.is_file():
        return parse_config(None)
    data = read_yaml(path)
    return parse_config(data.get("cost") if isinstance(data, dict) else None)


def gaps(root: Path, records: list[dict], config: dict, task_id: str | None = None) -> list[dict]:
    """The cost rows a finished task lacks, as [{task, tier, role, want, have}], by task then in ROLES order.

    Only when `config["check_since"]` is set: tasks whose record is `done` or `merged` and whose first `done` or
    `merged` entry is on or after the date, so work closed before it is never reported. Adopted tasks and imported
    lines are not checked. Report only: nothing is written."""
    import status as status_module  # lazy: status imports the register, which nothing here needs otherwise

    since = config.get("check_since")
    if not since:
        return []
    have: dict[str, dict[str, int]] = {}
    for record in records:
        if record.get("imported") is True or "category" in record:
            continue
        counts = have.setdefault(record["task"], {})
        role = canonical_role(record["role"])
        counts[role] = counts.get(role, 0) + 1
    found = []
    for item in status_module.list_all(root):
        name = item["task_id"]
        if item["status"] not in ("done", "merged") or task_id not in (None, name):
            continue
        closed = [str(e.get("at", ""))[:10] for e in item["history"] if e.get("status") in ("done", "merged")]
        if not closed or min(closed) < since:  # the first close counts: merged after done is not a new close
            continue
        tier = status_module.tier_of(item)
        key = "fast" if tier == "standard" and status_module.is_fast(item) else tier
        for role in ROLES:
            want = config["expected"][key].get(role, 0)
            if want and have.get(name, {}).get(role, 0) < want:
                found.append({"task": name, "tier": tier, "role": role, "want": want,
                              "have": have.get(name, {}).get(role, 0)})
    return found


def gap_lines(rows: list[dict]) -> list[str]:
    """One line per task: `<ID> (<tier>): lens 1 of 2, qa 0 of 1`."""
    by_task: dict[str, list[dict]] = {}
    for row in rows:
        by_task.setdefault(row["task"], []).append(row)
    return [f"{task} ({items[0]['tier']}): " + ", ".join(f"{r['role']} {r['have']} of {r['want']}" for r in items)
            for task, items in by_task.items()]


def missing_lines(root: Path, task_id: str | None = None) -> list[str]:
    return gap_lines(gaps(root, read(root), load_config(root), task_id))


def _word(value: str, what: str) -> str:
    value = " ".join(str(value).split())
    if not value:
        raise KitError(f"a cost record needs {what}")
    return value


def _count(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise KitError(f"{what} must be a whole number, zero or more")
    return value


def read(root: Path) -> list[dict]:
    """Every record of the log, oldest first; a line that is not a record is a KitError naming it."""
    return _read_lines(Path(root) / COST_FILE, COST_FILE)


def record_problem(record) -> str | None:
    """Why `record` is not a line the cost log may hold, or None."""
    if not (isinstance(record, dict) and all(key in record for key in _KEYS)
            and all(isinstance(record[key], str) for key in _TEXT)
            and all(isinstance(record[key], int) and not isinstance(record[key], bool) for key in _NUMBERS)
            and isinstance(record["resume"], bool)):
        return f"not a cost record ({', '.join(_KEYS)})"
    if ("item" in record) != ("category" in record) or not all(
            isinstance(record.get(key, ""), str) for key in ("item", "category")):
        return "item and category go together, each a string (0.6.0)"
    if "legacy_task" in record and record["legacy_task"] is not True:
        return "legacy_task, when present, is true: the line names a task from before adoption (0.7.0)"
    if "imported" in record and record["imported"] is not True:
        return "imported, when present, is true: pk adopt brought the line in from before adoption (0.7.0)"
    if "schema" in record:
        return _schema_2_problem(record)
    return None


def _whole(value, low: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= low


def _text(value) -> bool:
    return isinstance(value, str) and value != ""


_SCHEMA_2_CHECKS = {
    "schema": lambda v: _whole(v) and v == SCHEMA,
    "tier": lambda v: v in ("full", "standard", "light"),
    "class": lambda v: v in CLASSES,
    "model_given": _text,
    "executor": lambda v: isinstance(v, str) and WORD.fullmatch(v) is not None,
    "token_parts": lambda v: isinstance(v, dict) and set(v) == set(PARTS) and all(_whole(v[p]) for p in PARTS),
    "tokens_basis": lambda v: v == transcript.TOKENS_BASIS,
    "transcript": _text,
    "cost_usd": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0,
    "price_table": _text,
    "cost_basis": lambda v: v in ("parts", "total_only"),
    "phase": lambda v: isinstance(v, str) and WORD.fullmatch(v) is not None,
    "round": lambda v: _whole(v, 1),
    "result": lambda v: v in RESULTS,
    "stop_reason": lambda v: v in STOPS,
    "budget": lambda v: _whole(v, 1),
    "over_budget": lambda v: isinstance(v, bool),
    "brief": lambda v: isinstance(v, dict) and set(v) == {"path", "sha256"} and all(_text(v[k]) for k in v),
    "migrated": lambda v: v is True,
    "resume_basis": lambda v: v == "unknown",
}


def _schema_2_problem(record: dict) -> str | None:
    """Why a schema 2 line (0.12.0) is not one, or None. Every key past the 0.4 ones is optional."""
    for key, ok in _SCHEMA_2_CHECKS.items():
        if key in record and not ok(record[key]):
            return f"schema 2: {key} is not valid ({json.dumps(record[key])[:60]})"
    if not ("cost_usd" in record) == ("price_table" in record) == ("cost_basis" in record):
        return "schema 2: cost_usd, price_table and cost_basis go together"
    if ("budget" in record) != ("over_budget" in record):
        return "schema 2: budget and over_budget go together"
    return None


def _read_lines(path: Path, name: str) -> list[dict]:
    if not path.exists():
        return []
    found = []
    for number, line in enumerate(read_text(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise KitError(f"{name} line {number}: not JSON: {exc}") from exc
        problem = record_problem(record)
        if problem:
            raise KitError(f"{name} line {number}: {problem}")
        found.append(record)
    return found


def read_queue(root: Path) -> list[dict]:
    """The rows `pk cost add --queue` holds for `pk cost flush` (0.12.0), oldest first; [] without a queue."""
    return _read_lines(Path(root) / QUEUE_FILE, QUEUE_FILE)


def resolve_model(config: dict, given: str, allow_unknown: bool = False) -> tuple[str, str | None]:
    """(canonical id, class) of the model name `given`: through `cost.models` when the programme has the table (an
    unknown name is refused unless `allow_unknown`, and then kept as given without a class), as given otherwise."""
    table = config.get("models")
    if table is None:
        return given, None
    row = table.get(" ".join(given.split()).lower())
    if row is not None:
        return row["id"], row["class"]
    if allow_unknown:
        return given, None
    raise KitError(f"model {given!r} is not in cost.models of program/checks.yaml (an id or an alias); add it there "
                   f"with its class, or pass --allow-unknown-model to log it as given")


def price(config: dict, model: str, tokens: int, parts: dict | None) -> dict:
    """{cost_usd, price_table, cost_basis} of a run from `cost.prices`, or {} when the model has no price. With only
    the total known, it is priced at the input price and marked `total_only`."""
    prices = config.get("prices")
    row = (prices or {}).get("models", {}).get(model)
    if row is None:
        return {}
    if parts is not None:
        usd, basis = sum(parts[part] * row[part] for part in PARTS) / 1_000_000, "parts"
    else:
        usd, basis = tokens * row["input"] / 1_000_000, "total_only"
    return {"cost_usd": round(usd, 6), "price_table": prices["id"], "cost_basis": basis}


def brief_budget(path: Path) -> int | None:
    """The token budget a brief states on a `Budget: <N>k tokens` or `Budget: about <N>k tokens` line, or None."""
    match = BUDGET_LINE.search(read_text(path))
    return int(match.group(1).replace(",", "")) * 1000 if match else None


def _brief_ref(root: Path, path: Path) -> dict:
    """{path, sha256} of a brief: its path relative to the programme root when inside it, else its file name."""
    if not path.is_file():
        raise KitError(f"--brief {path.name}: no such file")
    try:
        shown = path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        shown = path.name
    return {"path": shown, "sha256": sha256_file(path)}


def _parts(value) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != set(PARTS) or not all(_whole(value[p]) for p in PARTS):
        raise KitError(f"token parts are {', '.join(PARTS)}, each a whole number, zero or more")
    return {part: value[part] for part in PARTS}


def _tier(root: Path, task: str) -> str | None:
    """The tier of the task's status record, or None when the task has none (an item, a task not yet dispatched)."""
    import status as status_module  # lazy: status imports the register

    if not (Path(root) / "program" / "status" / f"{task}.json").is_file():
        return None
    return status_module.tier_of(status_module.read(root, task))


def _difference(task: str, agent: str, same: list[dict], total: int, parts: dict | None) -> tuple[int, dict | None]:
    """This run's tokens and parts: an agent's cumulative count less the lines already logged for it."""
    tokens = total - sum(r["tokens"] for r in same)
    if tokens < 0:
        raise KitError(f"the cumulative count {total} is below the {total - tokens} tokens already logged for "
                       f"{task} {agent}: not the same agent session? give it its own --agent label")
    if parts is None or not same:
        return tokens, parts
    if not all("token_parts" in r for r in same):
        return tokens, None  # earlier lines without parts: this run's parts cannot be told apart
    parts = {p: parts[p] - sum(r["token_parts"][p] for r in same) for p in PARTS}
    if min(parts.values()) < 0:
        raise KitError(f"the cumulative token parts are below those already logged for {task} {agent}: not the "
                       f"same agent session? give it its own --agent label")
    return tokens, parts


def add(root: Path, task: str, role: str, model: str, tokens: int | None = None, tool_calls: int = 0,
        seconds: int = 0, agent: str = "", resume: bool = False, category: str | None = None, *,
        executor: str | None = None, token_parts: dict | None = None, phase: str | None = None,
        result: str | None = None, stop: str | None = None, budget: int | None = None, brief: Path | None = None,
        cumulative: int | None = None, from_transcript: Path | None = None, allow_unknown_model: bool = False,
        queue: bool = False, config: dict | None = None) -> dict:
    """Append one run as a schema 2 line (0.12.0) and return its record; nothing is written on a refusal.

    With `category`, `task` is the ID of an item that is not a task, and the record carries both (KF-41). One source
    of tokens: `tokens` (with `token_parts`, or the parts alone), `cumulative` (the agent's count so far, with
    `token_parts` its parts so far) or `from_transcript`. A cumulative or transcript count becomes this run's
    difference: the earlier lines of the same task and agent label are subtracted and the line is a resume. A
    transcript line leaves out earlier lines that name another transcript (another session under the same label),
    and its seconds count only the transcript's lines after the last of those earlier lines. With `queue`, the line
    goes to the queue file for `pk cost flush`."""
    role = _word(role, "a role")
    extra = {}
    if category is not None:
        if not CATEGORY.fullmatch(category or ""):
            raise KitError(f"--category {category!r} must be one lower-case word, such as research")
        if not ITEM.fullmatch(task or ""):
            raise KitError(f"--item {task!r} must be one ID without spaces, such as RI-07")
        extra = {"item": task, "category": category}
    task = _word(task, "a task")
    agent = _word(agent or role, "an agent label")
    given = _word(model, "the model the agent ran on (every dispatch names its model)")
    config = load_config(root) if config is None else config
    canonical, klass = resolve_model(config, given, allow_unknown_model)
    sources = [name for name, value in (("--tokens", tokens), ("--cumulative", cumulative),
                                        ("--from-transcript", from_transcript)) if value is not None]
    if len(sources) > 1:
        raise KitError(f"give one of --tokens, --cumulative and --from-transcript, not {' and '.join(sources)}")
    parts = _parts(token_parts)
    if not sources and parts is None:
        raise KitError("a cost record needs --tokens, --cumulative, --from-transcript or --token-parts")
    if from_transcript is not None and parts is not None:
        raise KitError("--from-transcript reads the token parts itself; leave out --token-parts")
    for name, value, allowed in (("--result", result, RESULTS), ("--stop", stop, STOPS)):
        if value is not None and value not in allowed:
            raise KitError(f"{name} {value!r} is not one of {', '.join(allowed)}")
    if phase is not None and not WORD.fullmatch(phase):
        raise KitError(f"--phase {phase!r} must be one word, such as build, qa or fix_round")
    if executor is not None and not WORD.fullmatch(executor):
        raise KitError(f"--executor {executor!r} must be one word")
    if budget is not None and not _whole(budget, 1):
        raise KitError("--budget must be a whole number of tokens, 1 or more")
    earlier = read(root) + read_queue(root)  # a log or queue that does not read is repaired first
    source = Path(from_transcript).name if from_transcript is not None else None
    if from_transcript is not None or cumulative is not None:
        same = [r for r in earlier if (r["task"], r["agent"]) == (task, agent)
                and (source is None or r.get("transcript", source) == source)]
        if from_transcript is not None:
            since = max((transcript.parse_time(r["at"]) for r in same), default=None)
            tally = transcript.read(Path(from_transcript), since=since)
            total, parts, seconds = tally.tokens, tally.parts, tally.seconds
            tool_calls = max(0, tally.tool_calls - sum(r["tool_calls"] for r in same))
        else:
            total = _count(cumulative, "--cumulative")
        tokens, parts = _difference(task, agent, same, total, parts)
        resume = resume or bool(same)
    elif tokens is None:
        tokens = sum(parts.values())
    record = {"schema": SCHEMA, "at": utc_now(), "task": task, "role": role, **extra, "agent": agent,
              "model": canonical, "tokens": _count(tokens, "tokens"),
              "tool_calls": _count(tool_calls, "tool calls"), "seconds": _count(seconds, "seconds"),
              "resume": bool(resume)}
    tier = None if category is not None else _tier(root, task)
    optional = {"tier": tier, "class": klass, "model_given": given if canonical != given else None,
                "executor": executor or config.get("executor", DEFAULT_EXECUTOR), "token_parts": parts,
                "tokens_basis": transcript.TOKENS_BASIS if source else None, "transcript": source}
    record.update({key: value for key, value in optional.items() if value is not None})
    record.update(price(config, canonical, record["tokens"], parts))
    record["round"] = 1 + sum(1 for r in earlier if r["task"] == task and r.get("phase") == phase
                              and canonical_role(r["role"]) == canonical_role(role))
    if brief is not None:
        record["brief"] = _brief_ref(root, Path(brief))
        budget = budget if budget is not None else brief_budget(Path(brief))
    optional = {"phase": phase, "result": result, "stop_reason": stop, "budget": budget,
                "over_budget": None if budget is None else record["tokens"] > budget}
    record.update({key: value for key, value in optional.items() if value is not None})
    problem = record_problem(record)
    if problem:
        raise KitError(problem)
    _append(Path(root) / (QUEUE_FILE if queue else COST_FILE), [record])
    return record


def _append(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(json.dumps(record, sort_keys=True) + "\n" for record in records))
    except OSError as exc:
        raise KitError(f"cannot write {path}: {exc.strerror or exc}") from exc


def merge_running(root: Path) -> str | None:
    """Who holds `pk merge`'s lock when a merge is running in this repository, else None."""
    import lock as lock_module

    path = lock_module.lock_path(root, MERGE_LOCK)
    if path.is_dir() and not lock_module.stale(path):
        return " ".join(lock_module.holder(path).splitlines())
    return None


def flush(root: Path) -> int:
    """Append the queued rows to the log in order and empty the queue; refused while a merge runs. Returns the
    number of rows moved."""
    holder = merge_running(root)
    if holder:
        raise KitError(f"a merge is running ({holder}): flush the cost queue after it ends")
    rows = read_queue(root)
    if not rows:
        return 0
    read(root)  # a log that does not read is repaired first, never appended to
    _append(Path(root) / COST_FILE, rows)
    (Path(root) / QUEUE_FILE).write_text("", encoding="utf-8")
    return len(rows)


def unknown_task(root: Path, task: str) -> str | None:
    """Why `task` is not a task a cost line may name, or None: it must be in `program/register.yaml` or be an ad-hoc
    task `program/controller-state.json` lists. `pk cost add` refuses an unknown one unless `--allow-unknown`, so a
    typo, or an ad-hoc ID logged before the task was added, does not leave an orphan line. Lines already in the
    log are never checked: the log is read as it is."""
    import status as status_module  # lazy: status imports the register, which nothing here needs otherwise

    task = " ".join(str(task).split())
    try:
        known = status_module._registered(root)
    except KitError:
        if (Path(root) / "program" / "register.yaml").is_file():
            raise  # a register that does not read is its own error, not an unknown task
        known = set()  # no register yet (discovery): only ad-hoc tasks are known
    if task in known:
        return None
    return (f"--task {task} is not a task in program/register.yaml or an ad-hoc task in program/controller-state.json; "
            "check the ID, add the ad-hoc task first (pk adhoc add, or pk record --adhoc), or pass --allow-unknown "
            "to log it anyway")


def item_totals(records: list[dict]) -> dict[str, dict[str, dict]]:
    """{category: {item: {tokens, tool_calls, seconds, runs}}} of the item lines: categories sorted, items in the
    order first seen."""
    found: dict[str, list[dict]] = {}
    for record in records:
        if "category" in record:
            found.setdefault(record["category"], []).append(dict(record, task=record["item"]))
    return {category: totals(found[category]) for category in sorted(found)}


def _total_line(name: str, row: dict) -> str:
    return f"{name}\t{row['tokens']} tokens\t{row['tool_calls']} tool calls\t{row['seconds']} s\t{row['runs']} run(s)"


def totals(records: list[dict]) -> dict[str, dict]:
    """{task: {tokens, tool_calls, seconds, runs}} in first-seen order."""
    found: dict[str, dict] = {}
    for record in records:
        row = found.setdefault(record["task"], {"tokens": 0, "tool_calls": 0, "seconds": 0, "runs": 0})
        for key in _NUMBERS:
            row[key] += record[key]
        row["runs"] += 1
    return found


def flagged(records: list[dict], tokens: int = TOKEN_THRESHOLD, resumes: int = RESUME_THRESHOLD) -> list[dict]:
    """Each (task, agent) past the threshold: {task, agent, model, tokens, runs, resumes}, in first-seen order."""
    agents: dict[tuple[str, str], dict] = {}
    for record in records:
        if record.get("imported") is True or record.get("legacy_task") is True:  # before adoption: never resumed
            continue
        row = agents.setdefault((record["task"], record["agent"]),
                                {"task": record["task"], "agent": record["agent"], "model": record["model"],
                                 "tokens": 0, "runs": 0, "resumes": 0})
        row["tokens"] += record["tokens"]
        row["runs"] += 1
        row["resumes"] += 1 if record["resume"] else 0
        row["model"] = record["model"]
    return [row for row in agents.values() if row["tokens"] > tokens or row["resumes"] >= resumes]


def _flag_line(row: dict) -> str:
    return (f"{row['task']} {row['agent']} ({row['model']}): {row['tokens']} tokens over {row['runs']} run(s), "
            f"{row['resumes']} resume(s): start a fresh agent with a tight fix brief")


def flagged_lines(root: Path) -> list[str]:
    """The flagged agents at the default threshold, one line each, in first-seen order (the dashboard's list)."""
    return [_flag_line(row) for row in flagged(read(root))]


def flagged_newest(root: Path) -> list[tuple[str, str]]:
    """(task, line) of each flagged agent at the default threshold, the agent with the newest cost line first (0.9.1:
    the hand-off shows only those of open tasks, R1557)."""
    records = read(root)
    last = {(record["task"], record["agent"]): index for index, record in enumerate(records)}
    rows = sorted(flagged(records), key=lambda row: last[(row["task"], row["agent"])], reverse=True)
    return [(row["task"], _flag_line(row)) for row in rows]


# --- schema 2: report and migration (0.12.0) ------------------------------------------

_SUMMARY_KEYS = ("tier", "class", "phase", "result", "budget", "stop_reason", "cost_usd")


def summary(root: Path, records: list[dict]) -> dict | None:
    """The schema 2 figures of `records`, or None when no schema 2 line carries a tier, class, phase, result, budget,
    stop reason or cost: per tier and class the tasks, the merged ones (status done or merged), tokens and cost per
    merged task, the share of tokens in rework phases (fix_round, recheck, spec_fold) and seconds; then the
    over-budget rate, the usage-limit stops and the first-try QA accept rate (the first qa line with a result, per
    task)."""
    import status as status_module  # lazy: status imports the register

    rows = [r for r in records if r.get("schema") == SCHEMA and any(key in r for key in _SUMMARY_KEYS)]
    if not rows:
        return None
    merged = {item["task_id"] for item in status_module.list_all(root) if item["status"] in ("done", "merged")}
    groups: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r.get("tier", "-"), r.get("class", "-"))
        group = groups.setdefault(key, {"tier": key[0], "class": key[1], "rows": 0, "tasks": set(), "merged": set(),
                                        "tokens": 0, "merged_tokens": 0, "cost_usd": 0.0, "merged_cost_usd": 0.0,
                                        "priced_rows": 0, "rework_tokens": 0, "seconds": 0})
        done = "category" not in r and r["task"] in merged
        group["rows"] += 1
        group["tasks"].add(r["task"])
        group["tokens"] += r["tokens"]
        group["seconds"] += r["seconds"]
        group["rework_tokens"] += r["tokens"] if r.get("phase") in PHASES_REWORK else 0
        group["cost_usd"] += r.get("cost_usd", 0)
        group["priced_rows"] += "cost_usd" in r
        if done:
            group["merged"].add(r["task"])
            group["merged_tokens"] += r["tokens"]
            group["merged_cost_usd"] += r.get("cost_usd", 0)
    shown = []
    for key in sorted(groups):
        group = groups[key]
        count = len(group["merged"])
        shown.append({"tier": group["tier"], "class": group["class"], "rows": group["rows"],
                      "tasks": len(group["tasks"]), "merged_tasks": count, "tokens": group["tokens"],
                      "tokens_per_merged_task": group["merged_tokens"] // count if count else None,
                      "cost_usd": round(group["cost_usd"], 6), "priced_rows": group["priced_rows"],
                      "cost_per_merged_task": round(group["merged_cost_usd"] / count, 6) if count else None,
                      "rework_share": round(group["rework_tokens"] / group["tokens"], 4) if group["tokens"] else 0.0,
                      "seconds": group["seconds"]})
    budgeted = [r for r in rows if "budget" in r]
    first_qa: dict[str, str] = {}
    for r in rows:
        if canonical_role(r["role"]) == "qa" and "result" in r:
            first_qa.setdefault(r["task"], r["result"])
    accepted = sum(1 for result in first_qa.values() if result == "accept")
    return {"rows": len(rows), "groups": shown,
            "budget": {"rows": len(budgeted), "over": sum(1 for r in budgeted if r["over_budget"]),
                       "rate": round(sum(1 for r in budgeted if r["over_budget"]) / len(budgeted), 4)
                       if budgeted else None},
            "usage_limit_stops": sum(1 for r in rows if r.get("stop_reason") == "usage_limit"),
            "qa_first_try": {"tasks": len(first_qa), "accepted": accepted,
                             "rate": round(accepted / len(first_qa), 4) if first_qa else None}}


def _share(part: int, whole: int) -> str:
    return f"{part * 100 // whole}%" if whole else "-"


def summary_lines(data: dict | None) -> list[str]:
    """The report's lines for `summary(...)`; [] for None."""
    if not data:
        return []
    lines = [f"schema 2: {data['rows']} line(s), by tier/class: tasks, merged, tokens per merged task, cost per merged "
             f"task, rework share, seconds"]
    for g in data["groups"]:
        per = "-" if g["tokens_per_merged_task"] is None else str(g["tokens_per_merged_task"])
        usd = "-" if g["cost_per_merged_task"] is None or not g["priced_rows"] else f"${g['cost_per_merged_task']:.2f}"
        lines.append(f"{g['tier']}/{g['class']}\t{g['tasks']} task(s)\t{g['merged_tasks']} merged\t{per} tokens per "
                     f"merged task\t{usd} per merged task\t{round(g['rework_share'] * 100)}% rework\t{g['seconds']} s")
    budget, qa = data["budget"], data["qa_first_try"]
    lines.append(f"over budget: {budget['over']} of {budget['rows']} line(s) with a budget "
                 f"({_share(budget['over'], budget['rows'])})")
    lines.append(f"usage-limit stops: {data['usage_limit_stops']}")
    lines.append(f"first-try QA accept: {qa['accepted']} of {qa['tasks']} task(s) "
                 f"({_share(qa['accepted'], qa['tasks'])})")
    return lines


def migrate(root: Path, write: bool = False) -> dict:
    """Bring every line of the log to schema 2 once (0.12.0): canonical model and class through `cost.models`
    (`model_given` kept when it differs), the tier from the task's status record, `migrated: true`, and
    `resume_basis: "unknown"` on each resume line (whether its tokens were a difference cannot be proven now). Nothing
    is dropped, the order is kept and imported or legacy lines keep their keys; a schema 2 line is left as it is, so a
    second run changes nothing. With `write`, the new log is written beside the old one and moved over it, the old
    one kept as `costs.jsonl.bak`. Returns the counts."""
    import os
    import shutil

    path = Path(root) / COST_FILE
    records = read(root)
    config = load_config(root)
    counts = {"rows": len(records), "already": 0, "migrated": 0, "models_mapped": 0, "unknown_models": {},
              "tier_filled": 0, "resume_unknown": 0, "written": False}
    tiers: dict[str, str | None] = {}
    lines = []
    for record in records:
        if record.get("schema") == SCHEMA:
            counts["already"] += 1
            lines.append(record)
            continue
        new = dict(record, schema=SCHEMA, migrated=True)
        if config["models"] is not None:
            row = config["models"].get(" ".join(record["model"].split()).lower())
            if row is None:
                counts["unknown_models"][record["model"]] = counts["unknown_models"].get(record["model"], 0) + 1
            else:
                counts["models_mapped"] += 1
                new.update({"model": row["id"], "class": row["class"]})
                if row["id"] != record["model"]:
                    new["model_given"] = record["model"]
        if "category" not in record:
            if record["task"] not in tiers:
                tiers[record["task"]] = _tier(root, record["task"])
            if tiers[record["task"]] is not None:
                new["tier"] = tiers[record["task"]]
                counts["tier_filled"] += 1
        if record["resume"]:
            new["resume_basis"] = "unknown"
            counts["resume_unknown"] += 1
        problem = record_problem(new)
        if problem:
            raise KitError(f"{COST_FILE}: a migrated line would not read ({problem}); nothing written")
        counts["migrated"] += 1
        lines.append(new)
    if write and counts["migrated"]:
        holder = merge_running(root)
        if holder:
            raise KitError(f"a merge is running ({holder}): migrate the cost log after it ends")
        backup = path.with_name(path.name + ".bak")
        if backup.exists():
            raise KitError(f"{COST_FILE}.bak already exists: move it away first (the migration keeps the old log "
                           "there)")
        temporary = path.with_name(f".{path.name}.migrate.{os.getpid()}")
        try:
            shutil.copy2(path, backup)
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("".join(json.dumps(line, sort_keys=True) + "\n" for line in lines))
            os.replace(temporary, path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise KitError(f"cannot write {path}: {exc.strerror or exc}") from exc
        counts["written"] = True
    return counts


def migrate_lines(counts: dict, write: bool) -> list[str]:
    unknown = counts["unknown_models"]
    lines = [f"migrate: {counts['rows']} line(s); {counts['already']} already schema 2; {counts['migrated']} to "
             f"migrate",
             f"models mapped: {counts['models_mapped']}; unknown models: {sum(unknown.values())} line(s)"
             + (f" ({', '.join(f'{name} {n}' for name, n in sorted(unknown.items()))})" if unknown else ""),
             f"tier filled: {counts['tier_filled']}; resume lines marked resume_basis unknown: "
             f"{counts['resume_unknown']}"]
    if counts["written"]:
        lines.append(f"written: {COST_FILE} (the old log is {COST_FILE}.bak)")
    elif write:
        lines.append("nothing to write: every line is schema 2")
    else:
        lines.append("dry run: nothing written (pass --write to migrate)")
    return lines


# --- command -----------------------------------------------------------------

def _token_parts_arg(value: str | None) -> dict | None:
    if value is None:
        return None
    pieces = value.split(",")
    if len(pieces) != len(PARTS) or not all(piece.strip().isdigit() for piece in pieces):
        raise KitError(f"--token-parts takes four whole numbers, {','.join(PARTS)}, such as 18,386837,61591,8974")
    return dict(zip(PARTS, (int(piece) for piece in pieces)))


def _cmd_add(root: Path, args: argparse.Namespace) -> int:
    if args.item is not None and args.task is not None:
        raise KitError("cost add takes either --task or --item with --category, not both")
    if args.item is not None and args.category is None:
        raise KitError("--item needs --category (a word for the kind of work, such as research)")
    if args.item is None and args.category is not None:
        raise KitError("--category goes with --item (work that is not a task), not with --task")
    if args.item is None and args.task is None:
        raise KitError("cost add needs --task <ID>, or --item <ID> with --category for work that is not a task")
    if args.item is None:
        problem = None if args.allow_unknown else unknown_task(root, args.task)
        if problem:
            raise KitError(problem)
    record = add(root, args.item if args.item is not None else args.task, args.role, args.model, args.tokens,
                 args.tools, args.seconds, agent=args.agent, resume=args.resume, category=args.category,
                 executor=args.executor, token_parts=_token_parts_arg(args.token_parts), phase=args.phase,
                 result=args.result, stop=args.stop, budget=args.budget,
                 brief=Path(args.brief) if args.brief else None, cumulative=args.cumulative,
                 from_transcript=Path(args.from_transcript) if args.from_transcript else None,
                 allow_unknown_model=args.allow_unknown_model, queue=args.queue)
    name = f"{record['category']} {record['item']}" if "category" in record else record["task"]
    print(f"cost{' (queued)' if args.queue else ''}: {name} {record['agent']} ({record['model']}) "
          f"{record['tokens']} tokens")
    if record.get("resume") and (args.cumulative is not None or args.from_transcript):
        print(f"resume: logged the difference, {record['tokens']} tokens")
    if record.get("over_budget"):
        print(f"over budget: {record['tokens']} tokens of {record['budget']}")
    if "category" in record:
        return 0
    if canonical_role(record["role"]) not in ROLES:  # a spelling that counts (spec-qa, spec) needs no note
        print(f"note: role {record['role']} is not one of {', '.join(ROLES)}; checks count it as nothing",
              file=sys.stderr)
    for row in flagged(read(root) + read_queue(root)):
        if (row["task"], row["agent"]) == (record["task"], record["agent"]):
            print("past the threshold: " + _flag_line(row))
    return 0


def _cmd_report(root: Path, args: argparse.Namespace) -> int:
    records = [r for r in read(root) if args.task in (None, r["task"])
               and args.category in (None, r.get("category")) and args.item in (None, r.get("item"))]
    try:
        config = load_config(root)
        note = None
    except KitError as exc:  # the report still prints; `pk cost check` is the one that refuses
        note = (f"note: program/checks.yaml does not read ({' '.join(str(exc).split())}); cost rows not "
                f"checked")
        config = parse_config(None)
    missing = gap_lines(gaps(root, read(root), config, args.task))
    by_task = totals([r for r in records if "category" not in r])
    by_item = item_totals(records)
    over = flagged(records, args.tokens, args.resumes)
    data = summary(root, records)
    if args.json:
        if note:
            print(note, file=sys.stderr)
        print(json.dumps({"tasks": by_task, "items": by_item, "flagged": over, "missing": missing, "summary": data},
                         indent=2, sort_keys=True))
        return 0
    for task, row in by_task.items():
        print(_total_line(task, row))
    for category, items in by_item.items():
        for item, row in items.items():
            print(_total_line(f"{category}/{item}", row))
        if len(items) > 1:
            print(_total_line(f"{category} (all items)", totals([dict(r, task=category) for r in records
                                                                 if r.get("category") == category])[category]))
    for row in over:
        print("past the threshold: " + _flag_line(row))
    if note:
        print(note, file=sys.stderr)
    if missing:
        print("missing cost rows:")
        print("\n".join(missing))
    for line in summary_lines(data):
        print(line)
    return 0


def cmd_cost(args: argparse.Namespace) -> int:
    action = getattr(args, "cost_action", None)
    if action == "watch":  # needs no programme: it follows one file
        return transcript.watch(Path(args.path), args.budget, every=args.every, until_exit=args.until_exit,
                                idle=args.idle)
    root = find_root()
    if action == "add":
        return _cmd_add(root, args)
    if action == "report":
        return _cmd_report(root, args)
    if action == "check":
        missing = missing_lines(root, args.task)
        if missing:
            print("\n".join(missing))
            return 1
        return 0
    if action == "flush":
        moved = flush(root)
        print(f"flushed: {moved} queued line(s) appended to {COST_FILE}" if moved else "the cost queue is empty")
        return 0
    if action == "migrate":
        print("\n".join(migrate_lines(migrate(root, write=args.write), args.write)))
        return 0
    raise KitError("cost needs an action: add, report, check, flush, migrate or watch")


def _configure(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="cost_action", metavar="action", parser_class=type(parser))
    adder = actions.add_parser("add", help="append one subagent run to program/costs.jsonl")
    adder.add_argument("--task", help="task ID (register or ad hoc)")
    adder.add_argument("--item", help="in place of --task: the ID of work that is not a task (with --category)")
    adder.add_argument("--category", help="with --item: one word for the kind of work, such as research")
    adder.add_argument("--role", required=True, help="implementer, qa, spec_qa, ...")
    adder.add_argument("--model", required=True, help="the model the agent ran on (an id or alias of cost.models)")
    adder.add_argument("--tokens", type=int, help="this run's tokens (or use --from-transcript or --cumulative)")
    adder.add_argument("--from-transcript", dest="from_transcript", metavar="PATH",
                       help="read tokens, their parts, tool calls and seconds from the agent's transcript")
    adder.add_argument("--cumulative", type=int, metavar="N",
                       help="the agent's total so far: the kit logs the difference from its earlier lines")
    adder.add_argument("--token-parts", dest="token_parts", metavar="I,CR,CW,O",
                       help="input, cache_read, cache_write and output tokens, when known")
    adder.add_argument("--tools", type=int, default=0, help="tool calls")
    adder.add_argument("--seconds", type=int, default=0)
    adder.add_argument("--agent", default="", help="a label for this agent session (default: the role)")
    adder.add_argument("--resume", action="store_true", help="this run resumed the same agent")
    adder.add_argument("--executor", help="what ran the agent, one word (default: cost.executor, else harness)")
    adder.add_argument("--phase", help="spec, spec_fold, spec_qa, build, fix_round, recheck, qa, research, ops, ...")
    adder.add_argument("--result", help=", ".join(RESULTS))
    adder.add_argument("--stop", help="why the agent stopped: " + ", ".join(STOPS))
    adder.add_argument("--budget", type=int, help="the run's token budget (default: the brief's Budget: line)")
    adder.add_argument("--brief", metavar="PATH", help="the brief the agent was given (path and sha256 recorded)")
    adder.add_argument("--queue", action="store_true",
                       help=f"append to {QUEUE_FILE} instead (while a merge runs); pk cost flush moves it")
    adder.add_argument("--allow-unknown", action="store_true", dest="allow_unknown",
                       help="log a task ID that is neither in the register nor an ad-hoc task")
    adder.add_argument("--allow-unknown-model", action="store_true", dest="allow_unknown_model",
                       help="log a model that is not in cost.models, as given")
    check = actions.add_parser("check", help="the cost rows a finished task lacks (opt-in: cost.check_since)")
    check.add_argument("task", nargs="?", help="only this task")
    report = actions.add_parser("report", help="totals per task, and the agents past the fresh-agent threshold")
    report.add_argument("--task")
    report.add_argument("--category", help="only the item lines of this category")
    report.add_argument("--item", help="only the lines of this item")
    report.add_argument("--tokens", type=int, default=TOKEN_THRESHOLD, help="token threshold per agent")
    report.add_argument("--resumes", type=int, default=RESUME_THRESHOLD, help="resume threshold per agent")
    report.add_argument("--json", action="store_true", help="everything as one JSON object")
    actions.add_parser("flush", help=f"append the queued lines of {QUEUE_FILE} to the log (not while a merge runs)")
    migrate_parser = actions.add_parser("migrate", help="bring every line of the log to schema 2 (dry run first)")
    migrate_parser.add_argument("--write", action="store_true", help="write it (the old log is kept as .bak)")
    watcher = actions.add_parser("watch", help="follow a running transcript against a token budget")
    watcher.add_argument("path", help="the agent's transcript")
    watcher.add_argument("--budget", type=int, required=True, help="tokens")
    watcher.add_argument("--every", type=float, default=5.0, help="seconds between reads (1 or more)")
    watcher.add_argument("--until-exit", type=int, dest="until_exit", metavar="PID",
                         help="stop when this process has ended")
    watcher.add_argument("--idle", type=float, default=300.0,
                         help="stop when the file has not grown for this many seconds")


def register(add_command) -> None:
    add_command("cost", cmd_cost, help="the cost log: add, report, check, flush, migrate, watch", configure=_configure)

#!/usr/bin/env python3
"""Agent transcripts, read for `pk cost add --from-transcript` and followed by `pk cost watch` (0.12.0; standard
library only).

A subagent transcript, as the tool that runs the agents writes it, is a file of JSON lines. Each assistant line
carries `message.usage` with `input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens` and
`output_tokens`. One API response appears on several lines (one per content block) with the same `requestId`,
`message.id` and usage, so each response counts once, keyed on `requestId`, else on `message.id`; a later
line of the same response replaces the earlier one.

The harness's own count of an agent (`subagent_tokens`) is the last response's input, cache-write, cache-read and
output tokens together: the context the agent ended with (measured against real transcripts: the sum over every
response is several times larger, and leaving out cache reads does not match either). `tokens` is that number, so it
equals what the harness reports and, for a resumed agent, is cumulative like the harness's count. `parts` sums each
response's usage once (input, cache_read, cache_write, output): what was billed, which the price table prices.
Tool calls are the assistant `tool_use` blocks; seconds the span from the first timestamp to the last.

The file is read line by line and nothing of its text is kept or printed: only numbers and timestamps.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import time
from pathlib import Path

from common import KitError

PARTS = ("input", "cache_read", "cache_write", "output")
_USAGE = {"input": "input_tokens", "cache_read": "cache_read_input_tokens",
          "cache_write": "cache_creation_input_tokens", "output": "output_tokens"}
TOKENS_BASIS = "last_response"  # the row's `tokens_basis` when tokens came from a transcript
WARN_AT = (80, 100)  # per cent of the budget at which `pk cost watch` prints a line


def parse_time(value) -> datetime.datetime | None:
    """An ISO 8601 UTC time (`2026-12-09T10:25:12.047Z` or the cost log's `...Z`), or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=datetime.timezone.utc)


def _whole(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


class Tally:
    """The running count of one transcript; `feed` one line at a time. `since`: timestamps at or before it are left
    out of `seconds` (the earlier runs of a resumed agent)."""

    def __init__(self, since: datetime.datetime | None = None):
        self.responses: dict[str, tuple[int, ...]] = {}
        self.last = 0
        self.tool_calls = 0
        self.first = self.end = None
        self.since = since
        self.lines = 0

    def feed(self, line: str) -> None:
        self.lines += 1
        try:
            entry = json.loads(line)
        except ValueError:
            return  # a partial or foreign line: never an error, never shown
        if not isinstance(entry, dict):
            return
        stamp = parse_time(entry.get("timestamp"))
        if stamp is not None and (self.since is None or stamp > self.since):
            self.first = stamp if self.first is None or stamp < self.first else self.first
            self.end = stamp if self.end is None or stamp > self.end else self.end
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            return
        content = message.get("content")
        if isinstance(content, list):
            self.tool_calls += sum(1 for block in content
                                   if isinstance(block, dict) and block.get("type") == "tool_use")
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        key = entry.get("requestId") or message.get("id") or f"line-{self.lines}"
        parts = tuple(_whole(usage.get(_USAGE[part])) for part in PARTS)
        self.responses[str(key)] = parts
        self.last = sum(parts)

    @property
    def tokens(self) -> int:
        return self.last

    @property
    def parts(self) -> dict[str, int]:
        return {part: sum(row[index] for row in self.responses.values()) for index, part in enumerate(PARTS)}

    @property
    def seconds(self) -> int:
        if self.first is None or self.end is None:
            return 0
        return max(0, int((self.end - self.first).total_seconds()))


def read(path: Path, since: datetime.datetime | None = None) -> Tally:
    """The tally of the whole transcript at `path`, read streaming; a file that cannot be read is a KitError that
    names the file and the reason, never its content."""
    tally = Tally(since)
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                tally.feed(line)
    except OSError as exc:
        raise KitError(f"cannot read the transcript {Path(path).name}: {exc.strerror or exc}") from exc
    if not tally.responses:
        raise KitError(f"the transcript {Path(path).name} has no assistant line with usage: not an agent transcript")
    return tally


def _running(pid: int) -> bool:
    import lock as lock_module

    return pid > 0 and lock_module._running(pid)


def watch(path: Path, budget: int, every: float = 5.0, until_exit: int | None = None, idle: float = 300.0,
          out=print, clock=time.monotonic, sleep=time.sleep) -> int:
    """Follow a running transcript; print a line when its tokens pass 80% and 100% of `budget`, and the final total
    when the file has not grown for `idle` seconds or process `until_exit` has ended. Returns 0. Never polls faster
    than once a second."""
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
        raise KitError("--budget must be a whole number of tokens, 1 or more")
    if every < 1:
        raise KitError("--every must be 1 second or more (no busy loop)")
    if idle < every:
        raise KitError("--idle must be at least --every")
    tally, offset, rest, told = Tally(), 0, b"", set()
    grown = clock()
    path = Path(path)
    while True:
        ended = until_exit is not None and not _running(until_exit)  # checked before the read: nothing is missed
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                data = handle.read()
        except FileNotFoundError:
            data = b""
        except OSError as exc:
            raise KitError(f"cannot read the transcript {path.name}: {exc.strerror or exc}") from exc
        if data:
            offset += len(data)
            grown = clock()
            *lines, rest = (rest + data).split(b"\n")
            for line in lines:
                tally.feed(line.decode("utf-8", "replace"))
        for share in WARN_AT:
            if share not in told and tally.tokens * 100 >= budget * share:
                told.add(share)
                out(f"watch: {tally.tokens} tokens, past {share}% of the budget of {budget}")
        quiet = clock() - grown >= idle
        if ended or quiet:
            if rest.strip():
                tally.feed(rest.decode("utf-8", "replace"))
            why = f"process {until_exit} ended" if ended else f"no growth for {int(idle)} s"
            out(f"watch: final {tally.tokens} tokens ({tally.tokens * 100 // budget}% of the budget of {budget}; "
                f"{why})")
            return 0
        sleep(every)


def _main(argv: list[str]) -> int:  # pragma: no cover - a manual check: totals of transcripts, numbers only
    for name in argv:
        tally = read(Path(name))
        print(f"{Path(name).name}\t{tally.tokens}\t{json.dumps(tally.parts, sort_keys=True)}\t{tally.tool_calls}\t"
              f"{tally.seconds}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(_main(sys.argv[1:]))

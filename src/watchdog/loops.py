"""Look for a recent, uninterrupted run of failed automatic restarts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise

from watchdog.events import Event

WINDOW = 600
FRESH = 120
MIN_FAILURES = 3


@dataclass(frozen=True)
class Loop:
    unit: str
    failures: tuple[Event, ...]
    count: int
    last_restart: float


def detect(events: list[Event], now: float) -> list[Loop]:
    histories: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        if event.unit not in {"vigreux.service", "ollama.service"}:
            histories[event.unit].append(event)

    loops = []
    for unit, history in histories.items():
        tail = history[-2 * MIN_FAILURES :]
        if len(tail) < 2 * MIN_FAILURES:
            continue
        last = tail[-1]
        if not 0 <= now - last.at <= FRESH or now - tail[0].at > WINDOW:
            continue
        if any(a.at > b.at for a, b in pairwise(tail)):
            continue
        failures = tuple(tail[::2])
        if len({e.invocation for e in failures}) != MIN_FAILURES:
            continue
        if all(
            failed.kind == "failure"
            and scheduled.kind == "restart"
            and failed.invocation == scheduled.invocation
            and failed.boot == scheduled.boot == last.boot
            and scheduled.count == expected
            for failed, scheduled, expected in zip(
                failures,
                tail[1::2],
                range(last.count - MIN_FAILURES + 1, last.count + 1),
                strict=True,
            )
        ):
            loops.append(Loop(unit, failures, last.count, last.at))
    return loops


def candidates(events: list[Event], now: float) -> list[tuple[Loop, Event | None]]:
    # A fourth failure can already be waiting for its scheduled restart.
    last = {event.unit: event for event in events}
    pending = {
        unit: e
        for unit, e in last.items()
        if e.kind == "failure" and 0 <= now - e.at <= FRESH
    }
    complete = [e for e in events if e is not pending.get(e.unit)]
    return [(loop, pending.get(loop.unit)) for loop in detect(complete, now)]

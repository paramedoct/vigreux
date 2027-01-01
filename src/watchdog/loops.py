"""Look for a recent, uninterrupted run of failed automatic restarts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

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
        last = history[-1]
        if not 0 <= now - last.at <= FRESH:
            continue
        # Preserve earlier executions of the same incident. Classification can
        # take longer than several short automatic restarts.
        failures: list[Event] = []
        seen: set[str] = set()
        end = last.at
        for i in range(len(history) - 1, 0, -2):
            failed, scheduled = history[i - 1], history[i]
            if not (
                failed.kind == "failure"
                and scheduled.kind == "restart"
                and scheduled.count == last.count - len(failures)
                and failed.invocation == scheduled.invocation
                and failed.invocation not in seen
                and failed.boot == scheduled.boot == last.boot
                and now - WINDOW <= failed.at <= scheduled.at <= end
            ):
                break
            failures.append(failed)
            seen.add(failed.invocation)
            end = failed.at
        if len(failures) >= MIN_FAILURES:
            loops.append(Loop(unit, tuple(reversed(failures)), last.count, last.at))
    return loops


def candidates(events: list[Event], now: float) -> list[tuple[Loop, Event | None]]:
    # A fourth failure can already be waiting for its scheduled restart.
    last = {event.unit: i for i, event in enumerate(events)}
    pending = {
        unit: events[i]
        for unit, i in last.items()
        if events[i].kind == "failure" and 0 <= now - events[i].at <= FRESH
    }
    complete = [
        e for i, e in enumerate(events) if e.unit not in pending or i != last[e.unit]
    ]
    return [(loop, pending.get(loop.unit)) for loop in detect(complete, now)]

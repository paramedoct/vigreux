"""Keep slow diagnosis out of the journal collector and recheck before acting."""

from __future__ import annotations

import logging
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Event as Stop
from time import monotonic

from ollama_client import Ollama, OllamaError
from watchdog.diagnosis import diagnose, evidence, service_cursors
from watchdog.events import Event, read_events
from watchdog.loops import Loop, candidates
from watchdog.recovery import eligible, inspect, safe_delay, waiting

logger = logging.getLogger(__name__)
ERRORS = (OSError, ValueError, subprocess.SubprocessError, sqlite3.Error, OllamaError)


class Monitor:
    def __init__(
        self, path: Path, client: Ollama, submit: Callable[[Loop], None]
    ) -> None:
        self.path = path
        self.client = client
        self.submit = submit
        self.approved: dict[str, Event] = {}
        self.next_check: dict[str, float] = {}
        self.submitted: set[str] = set()

    def scan(self, events: list[Event], now: float) -> None:
        current = candidates(events, now)
        units = {loop.unit for loop, _ in current}
        self.approved = {k: v for k, v in self.approved.items() if k in units}
        self.next_check = {k: v for k, v in self.next_check.items() if v > now}
        for loop, pending in current:
            if loop.unit in self.submitted:
                continue
            try:
                self.check(loop, pending, now)
            except ERRORS as error:
                self.approved.pop(loop.unit, None)
                self.next_check[loop.unit] = now + 60
                logger.warning(
                    "Watchdog deferred %s (%s)", loop.unit, type(error).__name__
                )

    def check(self, loop: Loop, pending: Event | None, now: float) -> None:
        unit = loop.unit
        if unit in self.approved and (
            self.approved[unit] not in loop.failures
            or now - self.approved[unit].at > 180
        ):
            del self.approved[unit]
        if unit not in self.approved and unit in self.next_check:
            return
        status = inspect(unit)
        if status.get("NRestarts") != str(loop.count) or status.get(
            "ActiveState"
        ) not in {"active", "activating"}:
            self.approved.pop(unit, None)
            return
        if unit in self.approved:
            if (
                pending
                and pending.invocation == status.get("InvocationID")
                and pending.boot == loop.failures[-1].boot
                and waiting(loop, status)
                and eligible(unit, status)
                and safe_delay(status)
            ):
                self.submit(loop)
                self.submitted.add(unit)
                del self.approved[unit]
            return

        records = evidence(self.path, loop, service_cursors(loop))
        if not records:
            return
        outcome = diagnose(self.client, loop, records, status)
        self.next_check[unit] = now + 300
        logger.warning(
            "Watchdog diagnosis %s (%s restarts): %s", unit, loop.count, outcome
        )
        if outcome == "restart_loop" and eligible(unit, status):
            # Never act on the sample taken before the model request.
            self.approved[unit] = loop.failures[-1]

    def run(self, stop: Stop) -> None:
        while not stop.is_set():
            try:
                self.scan(read_events(), monotonic())
            except ERRORS as error:
                logger.warning("Watchdog scan deferred (%s)", type(error).__name__)
            stop.wait(1 if self.approved else 15)

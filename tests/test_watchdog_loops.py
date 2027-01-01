import unittest
from dataclasses import replace

from watchdog.events import Event
from watchdog.loops import detect


def cycles(unit: str = "worker.service", start: int = 0, step: int = 30) -> list[Event]:
    events = []
    for number in range(1, 4):
        failure = Event(
            "a" * 32,
            unit,
            f"{number:032x}",
            f"f{number}",
            start + number * step,
            "failure",
        )
        events.extend(
            [
                failure,
                replace(
                    failure,
                    kind="restart",
                    cursor=f"r{number}",
                    at=failure.at + 1,
                    count=number,
                ),
            ]
        )
    return events


class LoopTest(unittest.TestCase):
    def test_consecutive_failed_invocations_with_automatic_restarts(self) -> None:
        events = cycles()
        events.insert(2, cycles("other.service")[0])
        (loop,) = detect(events, now=100)
        self.assertEqual(loop.unit, "worker.service")
        self.assertEqual([e.cursor for e in loop.failures], ["f1", "f2", "f3"])
        self.assertEqual(loop.count, 3)
        self.assertEqual(loop.last_restart, 91)

    def test_ignore_partial_stale_or_replayed_sequences(self) -> None:
        events = cycles()
        for seq in (
            events[:-1],
            events[1::2],
            events[:2] * 3,
            cycles("vigreux.service"),
            cycles("ollama.service"),
            cycles(step=400),
            cycles(start=200),
        ):
            self.assertEqual(detect(seq, now=100), [])
        self.assertEqual(detect(events, now=400), [])
        self.assertEqual(detect(cycles(step=400), now=1202), [])

    def test_break_on_changes_of_boot_invocation_counter_or_clean_stop(self) -> None:
        events = cycles()
        for changed in (
            replace(events[-1], boot="c" * 32),
            replace(events[-1], invocation="d" * 32),
            replace(events[-1], count=1),
        ):
            self.assertFalse(detect([*events[:-1], changed], now=100))
        for kind in ("stop", "success", "failure"):
            self.assertFalse(
                detect(
                    [*events, replace(events[-1], kind=kind, cursor="exit")], now=100
                )
            )

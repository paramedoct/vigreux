import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ollama_client import Ollama
from tests.test_watchdog_loops import cycles
from tests.test_watchdog_recovery import status
from watchdog.diagnosis import Evidence
from watchdog.events import Event
from watchdog.loops import Loop
from watchdog.monitor import Monitor


class MonitorTest(unittest.TestCase):
    def setUp(self) -> None:
        log = patch("watchdog.monitor.logger")
        log.start()
        self.addCleanup(log.stop)
        self.sent: list[Loop] = []
        self.monitor = Monitor(
            Path("test.db"),
            Ollama("http://localhost", "chat", "embed"),
            self.sent.append,
        )
        self.pending = Event("a" * 32, "worker.service", "4" * 32, "f4", 119, "failure")
        self.running = status(
            ActiveState="active", SubState="running", Result="success"
        )
        for name, value in [
            ("service_cursors", []),
            ("evidence", Evidence(["failed"], ["worker failed"])),
            ("inspect", self.running),
            ("diagnose", "restart_loop"),
        ]:
            patched = patch(f"watchdog.monitor.{name}", return_value=value)
            patched.start()
            self.addCleanup(patched.stop)

    def test_wait_for_new_failure_then_request_only_once(self) -> None:
        with patch("watchdog.monitor.inspect", return_value=status()):
            self.monitor.scan(cycles(), 100)
            self.assertFalse(self.sent)
            self.monitor.scan([*cycles(), self.pending], 120)
            self.monitor.scan([*cycles(), self.pending], 121)
        self.assertEqual([loop.unit for loop in self.sent], ["worker.service"])

    def test_wait_for_summary_and_new_sample_after_diagnosis(self) -> None:
        with (
            patch("watchdog.monitor.evidence", return_value=None),
            patch("watchdog.monitor.diagnose", side_effect=AssertionError),
        ):
            self.monitor.scan(cycles(), 100)
        with patch("watchdog.monitor.inspect", return_value=status()):
            self.monitor.scan([*cycles(), self.pending], 120)
            self.assertFalse(self.sent)
            self.monitor.scan([*cycles(), self.pending], 121)
        self.assertEqual(len(self.sent), 1)

    def test_no_action_on_normal_recovery_or_invalid_evidence(self) -> None:
        for diagnosis in ("normal", "unknown", "recovering"):
            with (
                patch("watchdog.monitor.diagnose", return_value=diagnosis),
                patch("watchdog.monitor.inspect", return_value=status()),
            ):
                monitor = Monitor(
                    self.monitor.path, self.monitor.client, self.sent.append
                )
                monitor.scan(cycles(), 100)
                monitor.scan([*cycles(), self.pending], 120)
        self.assertFalse(self.sent)

    def test_recovery_or_different_execution_invalidates_approval(self) -> None:
        self.monitor.scan(cycles(), 100)
        with patch("watchdog.monitor.inspect", return_value=status()):
            self.monitor.scan(
                [*cycles(), replace(self.pending, invocation="5" * 32)], 120
            )
            self.monitor.scan([*cycles(), replace(self.pending, kind="success")], 121)
            self.monitor.scan([*cycles(), self.pending], 122)
        self.assertFalse(self.sent)

    def test_later_failure_cannot_reuse_old_approval_forever(self) -> None:
        self.monitor.scan(cycles(), 100)
        later = cycles(start=105, step=5)
        later[-2:] = [replace(x, invocation="6" * 32) for x in later[-2:]]
        with patch("watchdog.monitor.inspect", return_value=status()):
            self.monitor.scan([*later, replace(self.pending, at=122)], 123)
        self.assertFalse(self.sent)

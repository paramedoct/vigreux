import json
import unittest

from watchdog.events import Event, parse


def line(**changes: object) -> bytes:
    row = {
        "_PID": "1",
        "_BOOT_ID": "a" * 32,
        "UNIT": "demo.service",
        "INVOCATION_ID": "b" * 32,
        "__CURSOR": "journal-key",
        "__MONOTONIC_TIMESTAMP": "4005000",
        "MESSAGE_ID": "5eb03494b6584870a536b337290809b3",
        "N_RESTARTS": "6",
        **changes,
    }
    return json.dumps(row).encode()


class LifecycleTest(unittest.TestCase):
    def test_uses_manager_identity_and_monotonic_clock(self) -> None:
        self.assertEqual(
            parse(line(_SYSTEMD_UNIT="init.scope", MESSAGE="ignored")),
            Event(
                "a" * 32, "demo.service", "b" * 32, "journal-key", 4.005, "restart", 6
            ),
        )

    def test_failure_and_orderly_exit_are_distinct(self) -> None:
        for code, kind in [
            ("d9b373ed55a64feb8242e02dbe79a49c", "failure"),
            ("7ad2d189f7e94e70a38c781354912448", "success"),
            ("de5b426a63be47a7b6ac3eaac82e2f6f", "stop"),
        ]:
            event = parse(line(MESSAGE_ID=code, N_RESTARTS=None))
            assert event is not None
            self.assertEqual(event.kind, kind)

    def test_untrusted_incomplete_and_non_service_events_are_ignored(self) -> None:
        for data in [
            b"bad json",
            b"[]",
            line(_PID="2"),
            line(UNIT="demo.timer"),
            line(UNIT="--now.service"),
            line(UNIT="x*.service"),
            line(UNIT=["test.service"]),
            line(MESSAGE_ID="unrelated"),
            line(N_RESTARTS="0"),
            line(N_RESTARTS=[]),
            line(INVOCATION_ID=""),
            line(__CURSOR=None),
            line(__MONOTONIC_TIMESTAMP="-1"),
        ]:
            with self.subTest(data=data):
                self.assertIsNone(parse(data))

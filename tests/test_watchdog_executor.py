import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_watchdog_loops import cycles
from tests.test_watchdog_recovery import status
from watchdog.events import Event
from watchdog.executor import authorize, submit
from watchdog.loops import detect


class ExecutorTest(unittest.TestCase):
    def setUp(self) -> None:
        (self.loop,) = detect(cycles(), 100)
        self.pending = Event("a" * 32, "worker.service", "4" * 32, "f4", 119, "failure")
        self.request = b"worker.service " + self.loop.failures[-1].invocation.encode()

    def test_socket_round_trip_and_manager_revalidation(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server,
        ):
            path = str(Path(tmp) / "control.sock")
            server.bind(path)
            server.listen(1)
            server.settimeout(1)
            submit(self.loop, path)
            connection, _ = server.accept()
            with connection, patch("watchdog.executor.inspect", return_value=status()):
                self.assertEqual(
                    authorize(connection, os.getpid(), [*cycles(), self.pending], 120),
                    self.loop,
                )

    def test_reject_web_child_stale_unit_and_forged_requests(self) -> None:
        for req, pid, events in [
            (self.request, os.getpid() + 1, [*cycles(), self.pending]),
            (self.request, os.getpid(), cycles()),
            (self.request, os.getpid(), [*cycles(), self.pending, self.pending]),
            (self.request + b" x", os.getpid(), [*cycles(), self.pending]),
            (b"bad.service x", os.getpid(), [*cycles(), self.pending]),
            (self.request[:-1] + b"1", os.getpid(), [*cycles(), self.pending]),
        ]:
            client, server = socket.socketpair()
            with (
                client,
                server,
                patch("watchdog.executor.inspect", return_value=status()),
            ):
                client.sendall(req)
                client.shutdown(socket.SHUT_WR)
                self.assertIsNone(authorize(server, pid, events, 120))

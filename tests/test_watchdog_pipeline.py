import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memory.journal import entry
from memory.settings import Settings
from memory.topics import Topics
from ollama_client import Ollama, Reply
from tests.test_watchdog_events import line
from tests.test_watchdog_recovery import status
from watchdog.events import read_events
from watchdog.executor import authorize, submit
from watchdog.monitor import Monitor
from watchdog.recovery import recover


class PipelineTest(unittest.TestCase):
    def test_same_cursor_flows_from_journal_to_diagnosis_and_one_verified_attempt(
        self,
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
        ):
            root = Path(directory)
            address = str(root / "test.sock")
            listener.bind(address)
            listener.listen(1)
            listener.settimeout(1)
            path = root / "journal.db"
            client = Ollama("http://localhost", "chat", "embed")
            store = Topics(path, "embed")
            options = Settings(compaction_min_entries=3)
            rows = []
            for i in range(1, 5):
                common = {
                    "INVOCATION_ID": str(i) * 32,
                    "UNIT": "worker.service",
                    "__REALTIME_TIMESTAMP": str(i * 30_000_000),
                    "SYSLOG_IDENTIFIER": "systemd",
                }
                rows.append(
                    line(
                        **common,
                        __CURSOR=f"failed-{i}",
                        __MONOTONIC_TIMESTAMP=str(i * 30_000_000),
                        MESSAGE_ID="d9b373ed55a64feb8242e02dbe79a49c",
                        MESSAGE="worker.service failed",
                    )
                )
                if i < 4:
                    rows.append(
                        line(
                            **common,
                            __CURSOR=f"restart-{i}",
                            __MONOTONIC_TIMESTAMP=str(i * 30_000_000 + 10_000_000),
                            N_RESTARTS=str(i),
                            MESSAGE="worker.service restarting",
                        )
                    )
            with patch("subprocess.check_output", return_value=b"\n".join(rows)):
                events = read_events()
            store.enqueue([entry(row) for row in rows[:-1]])
            with patch.object(Ollama, "embed_many", return_value=[(1.0, 0.0)] * 6):
                store.assign(client, 0.55, options)
            monitor = Monitor(path, client, lambda loop: submit(loop, address))
            with (
                patch("watchdog.monitor.service_cursors", return_value=[]),
                patch("watchdog.monitor.inspect", return_value=status()),
                patch.object(
                    Ollama,
                    "chat",
                    side_effect=[
                        Reply('{"summary":"worker crashed three times"}', 10),
                        Reply('{"state":"restart_loop"}', 10, "stop"),
                    ],
                ) as model,
            ):
                monitor.scan(events[:-1], 110)
                self.assertFalse(model.called)
                store.compact_due(client, options)
                with self.assertLogs("watchdog.monitor"):
                    monitor.scan(events[:-1], 111)
                self.assertIn(
                    "worker crashed three times", model.call_args.args[0][-1]["content"]
                )
                monitor.scan(events, 121)
            connection, _ = listener.accept()
            with connection, patch("watchdog.executor.inspect", return_value=status()):
                loop = authorize(connection, os.getpid(), events, 121)
            assert loop is not None
            stopped = status(ActiveState="inactive", SubState="dead")
            running = status(
                ActiveState="active",
                SubState="running",
                InvocationID="5" * 32,
                Result="success",
            )
            snapshots = iter([status(), stopped, stopped, running, running])
            actions: list[str | int] = []
            result = recover(
                loop,
                root,
                lambda unit: next(snapshots),
                lambda action, unit: actions.append(f"{action} {unit}"),
                actions.append,
            )
            self.assertEqual(result, "stable")
            self.assertEqual(
                actions, ["stop worker.service", 30, "start worker.service", 60]
            )
            self.assertEqual(store.cursor(), "restart-3")

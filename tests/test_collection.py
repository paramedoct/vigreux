import json
import tempfile
import unittest
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from memory.journal import Entry
from memory.settings import Settings
from memory.topics import Topics
from ollama_client import Ollama, OllamaError, OllamaTimeout, Reply
from web.monitor import Monitor


def record(key: str) -> Entry:
    return Entry(key, 1, "boot", "kernel", key)


class CollectionTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "journal.db"
        self.client = Ollama("http://localhost", "chat", "embed")
        self.monitor = Monitor(self.path, self.client, 0.5)
        self.store = self.monitor.store

    def test_summary_completion_reduces_total_with_other_work_pending(self) -> None:
        self.monitor.backlog_entries = 3
        self.store.enqueue([record("a"), record("b")], 0)
        with patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 2):
            self.store.assign(self.client, 0.5, Settings())
        self.store.enqueue([record("c")], 0)

        work = self.monitor.snapshot()["processing"]
        self.assertEqual(work["collection_remaining"], 3)
        self.assertEqual(work["assignment_remaining"], 1)
        self.assertEqual(work["summary_remaining"], 2)
        self.assertEqual(work["total_remaining"], 6)

        with patch.object(Ollama, "chat", return_value=Reply('{"summary":"done"}', 1)):
            self.store.compact_pending(self.client, Settings())
        work = self.monitor.snapshot()["processing"]
        self.assertEqual(work["summary_remaining"], 0)
        self.assertEqual(work["total_remaining"], 4)

    def test_restart_preserves_ollama_entries(self) -> None:
        self.store.enqueue([Entry("a", 1, "boot", "ollama", "warning")])
        restarted = Monitor(self.path, self.client, 0.5)
        self.assertEqual(restarted.store.queued(), 1)

    def test_heartbeat_does_not_commit_anything(self) -> None:
        with self.store.connect() as reader:
            before = reader.execute("PRAGMA data_version").fetchone()[0]
            self.store.mark_checked()
            self.assertEqual(
                reader.execute("PRAGMA data_version").fetchone()[0], before
            )
            self.assertIsNotNone(self.store.snapshot()[1])

    def test_flush_deadline_and_shutdown_use_buffered_cursor(self) -> None:
        self.monitor.set_settings(asdict(Settings(poll_interval=20)))
        clock = 0.0
        polls = []
        waits = []

        def read(cursor, limit, chars):
            polls.append((cursor, limit, chars))
            return [record(str(len(polls)))], 1

        def wait(seconds):
            nonlocal clock
            waits.append((seconds, self.store.cursor()))
            clock += seconds
            if len(waits) == 4:
                self.monitor.shutdown()

        with (
            patch("web.monitor.read_batch", side_effect=read),
            patch("web.monitor.monotonic", side_effect=lambda: clock),
            patch.object(self.monitor._poll, "wait", side_effect=wait),
        ):
            self.monitor.collect()
        self.assertEqual(waits, [(20, None), (10, None), (10, "2"), (20, "2")])
        self.assertEqual(polls, [(None, 128, 512), ("1", 127, 512), ("2", 128, 512)])
        self.assertEqual(Topics(self.path, "embed").cursor(), "3")

    def test_updated_collection_delay_applies_to_first_buffered_entry(self) -> None:
        clock = 0.0
        waits = []

        def wait(seconds):
            nonlocal clock
            waits.append((seconds, self.store.cursor()))
            if len(waits) == 1:
                clock = 1
                self.monitor.set_settings(asdict(Settings(collection_max_delay=4, poll_interval=20)))
            elif len(waits) == 2:
                clock += seconds
            else:
                self.monitor.shutdown()

        with (
            patch("web.monitor.read_batch", side_effect=[([record("a")], 1), ([], 0)]),
            patch("web.monitor.monotonic", side_effect=lambda: clock),
            patch.object(self.monitor._poll, "wait", side_effect=wait),
        ):
            self.monitor.collect()
        self.assertEqual(waits, [(2, None), (3, None), (17, "a")])

    def test_full_batch_persisted_before_inference_and_resumed_after_restart(
        self,
    ) -> None:
        self.monitor.set_settings(asdict(Settings(batch_size=2, message_max_chars=25)))
        reads = []

        def read(cursor, limit, chars):
            reads.append((cursor, limit, chars))
            if cursor:
                self.assertEqual(self.store.cursor(), "b")
                self.monitor.shutdown()
                return [], 0
            return [record("a"), record("b")], 3

        with patch("web.monitor.read_batch", side_effect=read):
            self.monitor.collect()
        self.assertEqual(reads, [(None, 2, 25), ("b", 2, 25)])
        with patch.object(Ollama, "embed_many", side_effect=OllamaError("offline")):
            restart = Monitor(self.path, self.client, 0.5)
            with (
                patch.object(
                    restart.stop, "wait", side_effect=lambda _: restart.shutdown()
                ),
                self.assertLogs("web.monitor", level="WARNING"),
            ):
                restart.process()
        self.assertEqual(self.store.cursor(), "b")
        self.assertEqual(self.store.insights()["topics"], [])
        retry = Monitor(self.path, self.client, 0.5)
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 2),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"ok"}', 1)),
            patch.object(
                retry._changed, "wait", side_effect=retry.shutdown
            ),
        ):
            retry.process()
        topic = self.store.insights()["topics"][0]
        self.assertEqual((topic["count"], topic["pending_entries"]), (2, 0))

    def test_timeout_splits_in_order_and_preserves_committed_prefix(self) -> None:
        self.store.enqueue([record(k) for k in "abcde"], 0)
        with patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 5):
            self.store.assign(self.client, 0.5, Settings())
        requests = []

        def respond(request, timeout):
            content = json.loads(request.data)["messages"][1]["content"]
            payload, _ = json.JSONDecoder().raw_decode(content)
            keys = "".join(o["message"] for o in payload["entries"])
            requests.append((keys, payload["previous"]))
            if keys == "abcde":
                raise URLError(TimeoutError())
            if keys in ("cde", "c"):
                raise TimeoutError()
            return BytesIO(
                json.dumps({"message": {"content": '{"summary":"first"}'}}).encode()
            )

        with (
            patch("ollama_client.urlopen", side_effect=respond),
            self.assertRaises(OllamaError),
        ):
            self.store.compact_pending(self.client, Settings())
        self.assertEqual(
            requests, [("abcde", ""), ("ab", ""), ("cde", "first"), ("c", "first")]
        )
        resumed = Topics(self.path, "embed")
        self.assertEqual(resumed.insights()["topics"][0]["pending_entries"], 3)
        with patch.object(Ollama, "chat", return_value=Reply('{"summary":"done"}', 1)):
            resumed.compact_pending(self.client, Settings())
        with resumed.connect() as db:
            rows = db.execute("SELECT compaction_id FROM entries ORDER BY id")
            self.assertEqual([r[0] for r in rows], [1, 1, 2, 2, 2])

    def test_non_timeout_failure_does_not_split(self) -> None:
        self.store.enqueue([record(k) for k in "abc"], 0)
        with patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 3):
            self.store.assign(self.client, 0.5, Settings())
        with (
            patch("ollama_client.urlopen", side_effect=[URLError("offline")]),
            self.assertRaises(OllamaError),
        ):
            self.store.compact_pending(self.client, Settings())
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 3)

    def test_waiting_then_retrying_does_not_keep_stale_error(self) -> None:
        self.store.enqueue([record("a")], 0)
        snapshots = []

        def wait(seconds):
            snapshots.append(self.monitor.snapshot())
            if len(snapshots) > 1:
                self.monitor.shutdown()

        def respond(request, timeout):
            if not snapshots:
                raise HTTPError(request.full_url, 503, "private response", None, None)
            snapshots.append(self.monitor.snapshot())
            return BytesIO(b'{"embeddings":[[1,0]]}')

        with (
            patch("ollama_client.urlopen", side_effect=respond),
            patch.object(self.monitor.stop, "wait", side_effect=wait),
            patch.object(
                self.monitor._changed,
                "wait",
                side_effect=self.monitor.shutdown,
            ),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"ok"}', 1)),
            self.assertLogs("web.monitor", level="WARNING") as logs,
        ):
            self.monitor.process()
        waiting, retry = snapshots
        self.assertEqual(waiting["error"], "HTTP 503")
        self.assertEqual(waiting["processing"]["retry_in"], 15)
        self.assertIn("HTTP 503", logs.output[0])
        self.assertNotIn("private response", str(logs.output) + str(waiting))
        self.assertEqual(retry["error"], "")
        self.assertIsNone(retry["processing"]["retry_in"])
        self.assertEqual(retry["processing"]["retrying"], "retry")
        self.assertEqual(self.monitor.snapshot()["processing"]["retrying"], "")

    def test_split_retries_are_visible_only_during_recovery(self) -> None:
        self.store.enqueue([record("a"), record("b")], 0)
        states = []

        def chat(*args, **kwargs):
            snapshot = self.monitor.snapshot()
            states.append(snapshot["processing"].get("retrying"))
            if len(states) == 1:
                raise OllamaTimeout("timed out")
            return Reply('{"summary":"ok"}', 1)

        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 2),
            patch.object(Ollama, "chat", side_effect=chat),
            self.assertLogs("web.monitor", level="WARNING"),
            patch.object(
                self.monitor._changed,
                "wait",
                side_effect=self.monitor.shutdown,
            ),
        ):
            self.monitor.process()
        self.assertEqual(states, ["", "split", "split"])
        self.assertEqual(self.monitor.snapshot()["processing"]["retrying"], "")

    def test_summary_retry_ends_before_the_next_topic(self) -> None:
        self.store.enqueue([record("a"), record("b")], 0)
        states = []

        def chat(*args, **kwargs):
            snapshot = self.monitor.snapshot()
            states.append(snapshot["processing"]["retrying"])
            if len(states) == 1:
                raise OllamaTimeout("timed out")
            return Reply('{"summary":"ok"}', 1)

        def wait(seconds):
            snapshot = self.monitor.snapshot()
            self.assertEqual(snapshot["error"], "timeout")
            self.assertEqual(snapshot["processing"]["topic_id"], 1)

        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0), (0, 1)]),
            patch.object(Ollama, "chat", side_effect=chat),
            patch.object(self.monitor.stop, "wait", side_effect=wait),
            patch.object(
                self.monitor._changed,
                "wait",
                side_effect=self.monitor.shutdown,
            ),
            self.assertLogs("web.monitor", level="WARNING"),
        ):
            self.monitor.process()
        self.assertEqual(states, ["", "retry", ""])

    def test_slow_second_summary_does_not_lock_out_collection(self) -> None:
        self.store.enqueue([record("a"), record("b")])
        other = Topics(self.path, "embed")
        calls = 0

        def chat(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                other.enqueue([record("c")])
                self.monitor.shutdown()
            return Reply('{"summary":"done"}', 1)

        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0), (0, 1)]),
            patch.object(Ollama, "chat", side_effect=chat),
            patch.object(
                self.monitor.stop, "wait", side_effect=lambda _: self.monitor.shutdown()
            ),
            patch.object(
                self.monitor._changed,
                "wait",
                side_effect=self.monitor.shutdown,
            ),
        ):
            self.monitor.process()
        self.assertEqual(self.store.cursor(), "c")
        self.assertEqual(len(self.store.insights()["compactions"]), 2)

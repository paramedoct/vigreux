import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from memory.settings import Settings
from memory.topics import Entry, Topics
from ollama_client import Ollama, OllamaError, Reply
from web.monitor import Monitor


class PendingTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "journal.db"
        self.client = Ollama("http://localhost", "chat", "embed")
        self.store = Topics(self.path, "embed")
        self.settings = Settings(compaction_min_entries=3, compaction_max_delay=30)
        clock = patch("memory.topics.time", return_value=100)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        chat = patch.object(Ollama, "chat", return_value=Reply('{"summary":"done"}', 1))
        self.chat = chat.start()
        self.addCleanup(chat.stop)

    def receive(self, keys: str, size: int = 1) -> None:
        records = [Entry(k, 1, "boot", "kernel", k * size) for k in keys]
        vectors = [(0, 1) if k.isupper() else (1, 0) for k in keys]
        with patch.object(Ollama, "embed_many", return_value=vectors):
            self.store.process_entries(
                self.client,
                records,
                0.5,
                compaction_min_entries=3,
                compaction_max_delay=30,
            )

    def test_each_topic_waits_from_first_receipt_across_restart(self) -> None:
        self.receive("a")
        self.clock.return_value = 110
        self.receive("bA")
        self.store = Topics(self.path, "embed")
        self.assertEqual(self.store.migrate_legacy(self.client, 0.5), 0)
        self.assertEqual(self.store.compact_due(self.client, self.settings), 130)
        self.chat.assert_not_called()
        self.clock.return_value = 130
        self.assertEqual(self.store.compact_due(self.client, self.settings), 140)
        self.assertEqual(self.store.insights()["compactions"][0]["input_count"], 2)
        self.clock.return_value = 140
        self.assertIsNone(self.store.compact_due(self.client, self.settings))
        self.assertIsNone(self.store.compact_due(self.client, self.settings))
        self.assertEqual(self.chat.call_count, 2)

    def test_count_across_batches_and_retry(self) -> None:
        self.receive("ab")
        self.chat.side_effect = OllamaError("offline")
        with self.assertRaises(OllamaError):
            self.receive("c")
        self.assertEqual(self.store.cursor(), "b")
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 2)
        self.chat.side_effect = None
        self.receive("c")
        payload, _ = json.JSONDecoder().raw_decode(
            self.chat.call_args.args[0][1]["content"]
        )
        self.assertEqual([e["message"] for e in payload["entries"]], list("abc"))
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 0)
        self.assertEqual(self.store.insights()["compactions"][0]["input_count"], 3)

    def test_merged_pending_entries_do_not_overwrite_history(self) -> None:
        self.receive("aABCb")
        self.assertEqual(self.store.merge_similar_topics(0), 1)
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 2)
        self.clock.return_value = 135
        self.store.compact_due(self.client, self.settings)
        with self.store.connect() as db:
            history = db.execute("SELECT compaction_id FROM entries ORDER BY id")
            self.assertEqual([row[0] for row in history], [2, 1, 1, 1, 2])
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 0)

    def test_large_inputs_are_compacted_in_order_without_loss(self) -> None:
        self.receive("abcdefg", 8192)
        sizes = [item["input_count"] for item in self.store.insights()["compactions"]]
        self.assertEqual(sizes, [1, 3, 3])
        self.assertEqual(self.store.insights()["topics"][0]["pending_entries"], 0)

    def test_worker_wakes_for_summary_before_next_poll(self) -> None:
        monitor = Monitor(self.path, self.client, 0.55)
        monitor.set_settings(
            asdict(
                Settings(
                    batch_size=7,
                    poll_interval=300,
                    message_max_chars=25,
                    compaction_max_delay=30,
                )
            )
        )
        self.receive("a")

        def wake(delay: float) -> None:
            if not self.chat.called:
                self.assertEqual(delay, 30)
                self.clock.return_value = 130
            else:
                monitor.shutdown()

        with (
            patch("web.monitor.time", self.clock),
            patch("web.monitor.read_batch", return_value=([], 0)) as read,
            patch.object(monitor._changed, "wait", side_effect=wake),
        ):
            monitor.process()
        read.assert_called_once_with("a", 7, 25)
        self.chat.assert_called_once()

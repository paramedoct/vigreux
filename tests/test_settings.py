import json
import tempfile
import unittest
from dataclasses import asdict
from http.client import HTTPConnection
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import patch

from memory.settings import Settings
from memory.topics import Entry
from ollama_client import Ollama, Reply
from web.topics import Monitor, TopicServer


class SettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "journal.db"
        self.client = Ollama("http://localhost", "chat", "embed")
        self.monitor = Monitor(self.path, self.client, 0.55)

    def test_save_all_or_none(self) -> None:
        payload = asdict(Settings(min_score=0.6, poll_interval=10))
        self.monitor.set_settings(payload)
        for key, bad in (
            ("min_score", True),
            ("merge_score", float("nan")),
            ("collection_max_delay", 0),
            ("batch_size", 1025),
            ("poll_interval", 1.5),
            ("summary_max_chars", "1"),
            ("collection_max_delay", 86401),
            ("message_max_chars", 8193),
            ("unknown", 1),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.monitor.set_settings({**payload, "merge_score": 0.5, key: bad})
        with self.assertRaises(ValueError):
            self.monitor.set_settings({"batch_size": 1})
        with (
            patch("pathlib.Path.replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.monitor.set_settings(asdict(Settings()))
        self.assertEqual(self.monitor.snapshot()["settings"], payload)
        self.assertEqual(json.loads(self.monitor.settings.read_text()), payload)

    def test_existing_settings_keep_collection_defaults_and_ignore_summary_limits(self) -> None:
        expected = Settings(min_score=0.7, batch_size=64, poll_interval=5)
        old = asdict(expected)
        old.pop("collection_max_delay")
        old.update(compaction_min_entries=5, compaction_max_delay=1)
        self.monitor.settings.write_text(json.dumps(old))
        restarted = Monitor(self.path, self.client, 0.55)
        self.assertEqual(restarted.options, expected)
        self.assertEqual(restarted.options.collection_max_delay, 30)
        self.assertEqual(json.loads(self.monitor.settings.read_text()), old)
        with self.assertRaises(ValueError):
            restarted.set_settings(old)

    def test_api_round_trip_and_restart(self) -> None:
        payload = asdict(Settings(0.65, 0.85, 256, 100, 4, 512, 1024))
        with TopicServer(IPv4Address("127.0.0.1"), 0, self.monitor) as server:
            for body, status in [({**payload, "batch_size": 0}, 400), (payload, 200)]:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    connection.request(
                        "POST",
                        "/api/recall/settings",
                        json.dumps(body, indent=4),
                        {"Content-Type": "application/json"},
                    )
                    server.handle_request()
                    response = connection.getresponse()
                    self.assertEqual(response.status, status)
                    result = json.loads(response.read())
                    if status == 200:
                        self.assertEqual(result, payload)
                finally:
                    connection.close()
        snapshot = Monitor(self.path, self.client, 0.55).snapshot()
        self.assertEqual(snapshot["settings"], payload)
        self.assertEqual(snapshot["defaults"], asdict(Settings()))

    def test_upgrade_never_relaxes_legacy_merge_score(self) -> None:
        self.monitor.settings.write_text('{"min_score": 0.91}')
        upgraded = Monitor(self.path, self.client, 0.55)
        self.assertEqual(upgraded.options, Settings(min_score=0.91, merge_score=0.91))
        upgraded.set_minimum({"min_score": 0.4})
        self.assertEqual(upgraded.options.merge_score, 0.91)

    def test_distinct_scores_for_assignment_and_merge(self) -> None:
        store = self.monitor.store
        entries = [Entry(str(i), i, "boot", "source", "ready") for i in range(2)]
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0), (0.8, 0.6)]),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"ok"}', 1)),
        ):
            store.process_entries(self.client, entries, 0.9, merge_score=0.85)
            self.assertEqual(len(store.insights()["topics"]), 2)
            with patch.object(Ollama, "embed_many", return_value=[(1, 0)]):
                store.process_entries(
                    self.client,
                    [Entry("next", 3, "boot", "source", "ready")],
                    0.9,
                    merge_score=0.75,
                )
        self.assertEqual(len(store.insights()["topics"]), 1)
        self.assertEqual(len(store.insights()["compactions"]), 3)

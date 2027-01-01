import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memory.journal import Entry
from memory.topics import Topics
from ollama_client import Ollama, Reply
from tests.test_watchdog_loops import cycles
from watchdog.diagnosis import diagnose, evidence
from watchdog.events import Event
from watchdog.loops import detect


class DiagnosisTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory db.sqlite3"
        self.client = Ollama("http://localhost", "chat", "embed")
        (self.loop,) = detect(cycles(), 100)
        self.store = Topics(self.path, "embed")
        self.status = {"ActiveState": "active", "SubState": "running", "NRestarts": "3"}

    def populate(self) -> None:
        rows = [
            Entry(e.cursor, i, e.boot, "systemd", "worker: failed")
            for i, e in enumerate(self.loop.failures)
        ]
        rows.append(Entry("unrelated", 4, "a" * 32, "other", "unrelated"))
        with (
            patch.object(
                Ollama, "embed_many", return_value=[(1.0, 0.0)] * 3 + [(0.0, 1.0)]
            ),
            patch.object(
                Ollama,
                "chat",
                side_effect=[
                    Reply('{"summary":"Three failures"}', 1),
                    Reply('{"summary":"Other unit"}', 1),
                ],
            ),
        ):
            self.store.process_entries(self.client, rows, 0.55)

    def test_joins_cursors_to_current_summary_and_does_not_change_progress(
        self,
    ) -> None:
        self.populate()
        with self.store.connect() as db:
            db.execute("UPDATE topics SET summary='Current failures' WHERE id=1")
        records = evidence(self.path, self.loop, [])
        assert records
        with patch.object(
            Ollama, "chat", return_value=Reply('{"state":"restart_loop"}', 5, "stop")
        ) as chat:
            result = diagnose(self.client, self.loop, records, self.status)
        self.assertEqual(result, "restart_loop")
        payload = json.loads(chat.call_args.args[0][1]["content"])
        self.assertEqual(payload["summaries"], ["Current failures"])
        self.assertEqual(payload["intervals_sec"], [30, 30])
        self.assertEqual(payload["unit"], "worker.service")
        self.assertEqual(payload["restarts"], 3)
        self.assertEqual(payload["status"]["SubState"], "running")
        self.assertIn("worker: failed", str(payload["logs"]))
        self.assertEqual(self.store.cursor(), "unrelated")

    def test_defer_without_recent_compacted_evidence(self) -> None:
        self.assertIsNone(evidence(self.path, self.loop, []))
        self.populate()
        for change in ["pending_since=1", "compaction_id=NULL", "boot='old'"]:
            with self.store.connect() as db:
                db.execute(
                    "UPDATE entries SET pending_since=NULL,compaction_id=1,boot=? WHERE id<=3",
                    ("a" * 32,),
                )
                db.execute(f"UPDATE entries SET {change} WHERE id<=3")
            self.assertIsNone(evidence(self.path, self.loop, []))

    def test_never_accept_malformed_truncated_or_extra_model_output(self) -> None:
        self.populate()
        records = evidence(self.path, self.loop, [])
        assert records
        for text, reason in [
            ('{"state":"restart_loop","cmd":"stop"}', "stop"),
            ("oops", "stop"),
            ('{"state":"restart_loop"}', "length"),
            ('{"state":"stop"}', "stop"),
            ('{"state":["restart_loop"]}', "stop"),
            ('{"state":"restart_loop"}', None),
        ]:
            with patch.object(Ollama, "chat", return_value=Reply(text, 5, reason)):
                self.assertEqual(
                    diagnose(self.client, self.loop, records, self.status), "unknown"
                )

    def test_fresh_failure_summary_not_displaced_by_related_topics(self) -> None:
        self.populate()
        with self.store.connect() as db:
            for i in range(3):
                db.execute(
                    "INSERT INTO topics(id,vector_sum,count,updated,summary) VALUES(?, '[]',1,0,?)",
                    (i + 3, f"app-{i}"),
                )
                db.execute(
                    """INSERT INTO entries(cursor,timestamp,boot,source,message,topic,compaction_id)
                            VALUES(?,1,?,'worker','anything',?,1)""",
                    (f"app{i}", "a" * 32, i + 3),
                )
        records = evidence(self.path, self.loop, ["app0", "app1", "app2"])
        assert records
        self.assertIn("Three failures", records.summaries)

    def test_fast_loop_can_use_recent_summary_while_new_failures_queue(self) -> None:
        self.populate()
        events = cycles()
        for i in range(4, 17):
            events.extend(
                [
                    Event(
                        "a" * 32,
                        "worker.service",
                        f"{i:032x}",
                        f"f{i}",
                        90 + (i - 3) * 5,
                        "failure",
                    ),
                    Event(
                        "a" * 32,
                        "worker.service",
                        f"{i:032x}",
                        f"r{i}",
                        91 + (i - 3) * 5,
                        "restart",
                        i,
                    ),
                ]
            )
        (loop,) = detect(events, 160)
        self.assertIsNotNone(evidence(self.path, loop, []))
        self.assertIsNone(evidence(self.path, detect(events[6:], 160)[0], []))

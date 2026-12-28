import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from memory.topics import Entry, Topics
from ollama_client import Ollama, OllamaError, Reply

ECHO = (
    '{ "previous": "", "entries": [ { "time": "2026-12-26T03:01:49.984703+00:00", '
    '"source": "systemd", "message": "Started vigreux.service - VIGREUX web service." '
    "} ] } </parameter> </function> </tool_call>"
)


class TopicTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = Ollama("http://localhost", "chat", "embed")
        self.store = Topics(Path(directory.name) / "journal.db", "embed")

    def test_incremental_ollama_requests(self) -> None:
        model = "hf.co/LiquidAI/LFM2.5-Embedding-350M-GGUF:Q8_0"
        client = Ollama(
            "http://localhost",
            "chat",
            model,
            generation_options={"top_k": 50, "temperature": 0.3},
        )
        store = Topics(self.store.path.with_name("requests.db"), model)
        with store.connect() as db:
            db.execute(
                """INSERT INTO topics(vector_sum,count,updated,summary)
                   VALUES('[1,0]',1,1,'<think>hidden</think> offline')"""
            )
        with patch.object(
            Ollama,
            "_request",
            side_effect=[
                {"embeddings": [[1, 0]]},
                {"message": {"content": '{"summary":"ready"}'}},
            ],
        ) as request:
            store.process_entries(
                client, [Entry("a", 1234567, "boot", "wifi", "online")], 0.5
            )

        embed, chat = request.call_args_list
        self.assertEqual(
            embed.args,
            (
                "/api/embed",
                {"model": model, "input": "document: wifi: online", "truncate": False},
            ),
        )
        path, body = chat.args
        self.assertEqual(path, "/api/chat")
        self.assertFalse(body["stream"])
        self.assertFalse(body["think"])
        self.assertEqual(
            body["options"],
            {
                "seed": 0,
                "top_k": 50,
                "temperature": 0,
                "num_ctx": 4096,
                "num_predict": 1024,
            },
        )
        system, user = body["messages"]
        self.assertEqual((system["role"], user["role"]), ("system", "user"))
        # Pin both prompts byte for byte without duplicating their instructions.
        self.assertEqual(
            hashlib.sha256(system["content"].encode()).hexdigest(),
            "63596daac569c28bd25a490e7a93f1088113d6a465631d8fb14364ebd3584a7b",
        )
        self.assertEqual(
            hashlib.sha256(user["content"].encode()).hexdigest(),
            "00e040e6e702d850b3da82a43ab94131bf8dca99a8515fc4cf0e3b1db268649d",
        )

    def test_failed_second_topic_rolls_back_the_whole_batch(self) -> None:
        entries = [
            Entry("a", 1, "boot", "wifi", "offline"),
            Entry("b", 2, "boot", "disk", "ready"),
        ]
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0), (0, 1)]),
            patch.object(
                Ollama,
                "chat",
                side_effect=[
                    Reply('{"summary":"offline"}', 1),
                    OllamaError("unavailable"),
                ],
            ),
            self.assertRaises(OllamaError),
        ):
            self.store.process_entries(self.client, entries, 0.5)
        self.assertIsNone(self.store.cursor())
        self.assertEqual(self.store.insights(), {"topics": [], "compactions": []})
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM entries").fetchone()[0], 0
            )

    def test_repeated_merges_use_the_first_match_and_updated_centroid(self) -> None:
        with self.store.connect() as db:
            db.executemany(
                """INSERT INTO topics(vector_sum,count,updated,summary,summarized)
                   VALUES(?,1,?,?,?)""",
                [
                    ("[1,0]", 3, "first", 1),
                    ("[0.8,0.6]", 2, "second", 2),
                    ("[0.6,0.8]", 1, "third", 3),
                    ("[0,1]", 4, "fourth", 4),
                ],
            )
        self.assertEqual(self.store.merge_similar_topics(0.79), 2)
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT id,count,updated,summary,summarized FROM topics ORDER BY id"
            )
            self.assertEqual(
                [tuple(row) for row in rows],
                [
                    (1, 3, 3, "first second third", 3),
                    (4, 1, 4, "fourth", 4),
                ],
            )

    def test_replay_and_batch_order(self) -> None:
        entries = [
            Entry(str(i), i, "boot", "source", message)
            for i, message in enumerate(
                ["lost\nconnection", "backup", "lost\nconnection"]
            )
        ]
        self.store.enqueue(entries)
        with (
            patch.object(Ollama, "embed_many", side_effect=OllamaError("offline")),
            self.assertRaises(OllamaError),
        ):
            self.store.assign(self.client, 1)
        restarted = Topics(self.store.path, "embed")
        self.assertEqual(restarted.cursor(), "2")
        with patch.object(
            Ollama, "embed_many", return_value=[(1, 0), (0, 1), (1, 0)]
        ) as embed:
            self.assertEqual(restarted.assign(self.client, 1), 3)
            restarted.enqueue(entries)
            self.assertEqual(restarted.assign(self.client, 1), 0)
            embed.assert_called_once_with(["source: " + e.message for e in entries])
        with restarted.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(vector) FROM entries").fetchone()[0], 3
            )
            self.assertEqual(
                [r[0] for r in db.execute("SELECT count FROM topics ORDER BY id")],
                [2, 1],
            )

    def test_journal_cursor_and_redaction(self) -> None:
        from memory.journal import entry

        item = entry(
            b'{"__CURSOR":"a","__REALTIME_TIMESTAMP":"123","_BOOT_ID":"boot",'
            b'"SYSLOG_IDENTIFIER":"example","MESSAGE":"failed token=private"}'
        )
        self.assertEqual(item.message, "failed")
        self.assertEqual(item.source, "example")
        self.store.enqueue([item])
        self.assertEqual(self.store.cursor(), "a")

    def test_prune_self_generated_sources_requeues_remaining_entries(self) -> None:
        self.store.enqueue(
            [
                Entry("keep", 1, "boot", "kernel", "online"),
                Entry("drop", 2, "boot", "ollama.service", "model trace"),
            ]
        )
        with patch.object(Ollama, "embed_many", return_value=[(1, 0), (0, 1)]):
            self.store.assign(self.client, 0.5)
        self.assertEqual(self.store.prune_sources({"ollama.service"}), 1)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM topics").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT topic FROM entries WHERE cursor='keep'").fetchone()[0],
                None,
            )

    def test_summary_retry_and_incremental_update(self) -> None:
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)]),
            patch.object(Ollama, "chat") as chat,
        ):
            self.store.enqueue([Entry("1", 1, "boot", "wifi", "offline")])
            self.store.assign(self.client, 0.5)
            chat.return_value = Reply("", 1)
            with self.assertRaises(OllamaError):
                self.store.summarize(self.client)
            chat.return_value = Reply('{"summary":"lost connection"}', 1)
            self.assertTrue(self.store.summarize(self.client))
            self.assertFalse(self.store.summarize(self.client))
            self.store.enqueue([Entry("2", 2, "boot", "wifi", "online")])
            self.store.assign(self.client, 0.5)
            self.store.summarize(self.client)
            prompt = chat.call_args.args[0][-1]["content"]
            self.assertIn("lost connection", prompt)
            self.assertIn("online", prompt)
            self.assertNotIn("offline", prompt)
            self.assertFalse(chat.call_args.kwargs["think"])

    def test_summary_removes_model_thinking_tags(self) -> None:
        from memory.compaction import sanitize_journal_summary

        self.assertEqual(
            sanitize_journal_summary("fact </think>```\nnext``` {"),
            "fact next",
        )

    def test_centroid_and_threshold(self) -> None:
        self.store.enqueue(
            [Entry(str(i), i, "boot", "kernel", str(i)) for i in range(3)]
        )
        with patch.object(Ollama, "embed_many", return_value=[(1, 0), (0, 1), (0, 1)]):
            self.store.assign(self.client, 0)
        with self.store.connect() as db:
            rows = db.execute("SELECT topic,score FROM entries ORDER BY id").fetchall()
            self.assertEqual([row["topic"] for row in rows], [1, 1, 1])
            self.assertAlmostEqual(rows[2]["score"], 2**-0.5)
        self.store.enqueue([Entry("four", 4, "boot", "kernel", "four")])
        with patch.object(Ollama, "embed_many", return_value=[(1, 0)]):
            self.store.assign(self.client, 0.9)
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT topic FROM entries WHERE cursor='four'").fetchone()[
                    0
                ],
                2,
            )

    def test_direct_and_legacy_processing_agree_on_ties_and_model_inputs(self) -> None:
        legacy = Topics(self.store.path.with_name("legacy.db"), "embed")
        entries = [
            Entry("a", 1, "boot", "wifi", "down"),
            Entry("b", 2, "boot", "disk", "ready"),
            Entry("c", 3, "boot", "wifi", "up"),
        ]
        diagonal = 2**-0.5
        with (
            patch.object(
                Ollama,
                "embed_many",
                return_value=[(1, 0), (0, 1), (diagonal, diagonal)],
            ) as embed,
            patch.object(
                Ollama, "chat", return_value=Reply('{"summary":"done"}', 1)
            ) as chat,
        ):
            self.store.process_entries(self.client, entries, diagonal)
            legacy.enqueue(entries)
            legacy.migrate_legacy(self.client, diagonal)

        self.assertEqual(embed.call_count, 2)
        self.assertEqual(embed.call_args_list[0], embed.call_args_list[1])
        self.assertEqual(chat.call_count, 4)
        self.assertEqual(chat.call_args_list[:2], chat.call_args_list[2:])
        for store in (self.store, legacy):
            with store.connect() as db:
                rows = db.execute("SELECT topic,score FROM entries ORDER BY id")
                self.assertEqual(
                    [tuple(row) for row in rows], [(1, None), (2, 0), (1, diagonal)]
                )

    def test_legacy_summary_includes_the_entry_crossing_the_byte_limit(self) -> None:
        entries = [Entry(str(i), i, "boot", "wifi", str(i) * 500) for i in range(7)]
        self.store.enqueue(entries)
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)] * len(entries)),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"done"}', 1)),
        ):
            self.store.migrate_legacy(self.client, 0.5)
        batches = self.store.insights()["compactions"]
        self.assertEqual([batch["input_count"] for batch in batches], [1, 6])

    def test_echo_rolls_back_batch_and_allows_retry(self) -> None:
        entries = [Entry("first", 1, "boot", "systemd", "Started vigreux.service")]
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)]),
            patch.object(Ollama, "chat") as chat,
        ):
            chat.return_value = Reply(ECHO, 1)
            with self.assertRaises(OllamaError):
                self.store.process_entries(self.client, entries, 0.5)
            self.assertIsNone(self.store.cursor())
            self.assertEqual(self.store.insights(), {"topics": [], "compactions": []})
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone()[0], 0)
            chat.return_value = Reply('{"summary":"service started"}', 1)
            self.store.process_entries(self.client, entries, 0.5)
        self.assertEqual(self.store.cursor(), "first")
        state = self.store.insights()
        self.assertEqual(state["topics"][0]["summary"], "service started")
        self.assertEqual(state["compactions"][0]["summary"], "service started")

    def test_legacy_echo_is_neither_displayed_nor_sent_back(self) -> None:
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO topics(id,vector_sum,count,updated,summary) VALUES(1,'[1,0]',1,1,?)",
                (ECHO,),
            )
            db.execute(
                "INSERT INTO compactions(topic_id,at,duration_ms,input_count,summary) VALUES(1,1,1,1,?)",
                (ECHO,),
            )
        state = self.store.insights()
        self.assertEqual(state["topics"][0]["summary"], "")
        self.assertEqual(state["compactions"][0]["summary"], "")
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)]),
            patch.object(
                Ollama, "chat", return_value=Reply('{"summary":"ready"}', 1)
            ) as chat,
        ):
            self.store.process_entries(
                self.client, [Entry("next", 2, "boot", "systemd", "ready")], 0.5
            )
        payload, _ = json.JSONDecoder().raw_decode(
            chat.call_args.args[0][-1]["content"]
        )
        self.assertEqual(payload["previous"], "")

    def test_direct_processing_retains_entries_without_replaying_on_restart(self) -> None:
        entries = [
            Entry("first", 1, "boot", "kernel", "online"),
            Entry("second", 2, "boot", "kernel", "ready"),
        ]
        with (
            patch.object(
                Ollama,
                "embed_many",
                return_value=[(1, 0), (1, 0)],
            ),
            patch.object(
                Ollama,
                "chat",
                return_value=Reply('{"summary":"system ready"}', 1),
            ),
        ):
            self.assertEqual(
                self.store.process_entries(self.client, entries, 0.5),
                2,
            )
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT cursor,timestamp,boot,source,message,topic FROM entries ORDER BY id"
            )
            self.assertEqual(
                [tuple(row) for row in rows],
                [
                    ("first", 1, "boot", "kernel", "online", 1),
                    ("second", 2, "boot", "kernel", "ready", 1),
                ],
            )
            self.assertEqual(db.execute("SELECT count(*) FROM topics").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT cursor FROM progress").fetchone()[0], "second")
            self.assertEqual(
                db.execute("SELECT summary FROM topics").fetchone()[0],
                "system ready",
            )
        restarted = Topics(self.store.path, "embed")
        self.assertEqual(restarted.migrate_legacy(self.client, 0.5), 0)
        self.assertEqual(restarted.process_entries(self.client, entries, 0.5), 0)
        topic = restarted.insights()["topics"][0]
        self.assertEqual(topic["pending_entries"], 0)
        self.assertEqual(topic["compactions"], 1)
        self.assertEqual(topic["count"], 2)
        with restarted.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)

    def test_legacy_migration_keeps_completed_entries(self) -> None:
        self.store.enqueue([Entry("a", 1, "boot", "wifi", "disconnected")])
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)]),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"offline"}', 1)),
        ):
            self.assertEqual(self.store.migrate_legacy(self.client, 0.5), 1)
        with self.store.connect() as db:
            row = db.execute("SELECT message,topic FROM entries").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(tuple(row), ("disconnected", 1))
        self.assertEqual(self.store.migrate_legacy(self.client, 0.5), 0)

    def test_overlapping_batches_keep_distinct_cursors_for_repeated_messages(self) -> None:
        first = Entry("a", 1, "boot", "wifi", "retry")
        second = Entry("b", 2, "boot", "wifi", "retry")
        with (
            patch.object(Ollama, "embed_many", return_value=[(1, 0)]),
            patch.object(Ollama, "chat", return_value=Reply('{"summary":"retrying"}', 1)),
        ):
            self.store.process_entries(self.client, [first], 0.5)
            processed = self.store.process_entries(self.client, [first, second, second], 0.5)
        self.assertEqual(processed, 1)
        self.assertEqual(self.store.cursor(), "b")
        self.assertEqual(self.store.insights()["topics"][0]["count"], 2)
        with self.store.connect() as db:
            rows = db.execute("SELECT cursor,compaction_id FROM entries ORDER BY id")
            self.assertEqual([tuple(row) for row in rows], [("a", 1), ("b", 2)])

    def test_topic_insights_include_compaction_and_embedding_neighbors(self) -> None:
        entries = [
            Entry("first", 1, "boot", "kernel", "network online"),
            Entry("related", 2, "boot", "kernel", "network ready"),
            Entry("other", 3, "boot", "kernel", "disk full"),
        ]
        with (
            patch.object(
                Ollama,
                "embed_many",
                return_value=[(1, 0), (0.9, 0.1), (0, 1)],
            ),
            patch.object(
                Ollama,
                "chat",
                return_value=Reply('{"summary":"system status"}', 1),
            ),
        ):
            self.store.process_entries(self.client, entries, 0.8)

        insights = self.store.insights()
        grouped = {topic["count"]: topic for topic in insights["topics"]}
        self.assertEqual(sorted(grouped), [1, 2])
        related = grouped[2]["related"][0]
        self.assertEqual(grouped[2]["compactions"], 1)
        compaction = next(
            item for item in insights["compactions"] if item["input_count"] == 2
        )
        self.assertEqual(compaction["topic_id"], grouped[2]["id"])
        self.assertEqual(related["id"], grouped[1]["id"])
        self.assertGreater(related["score"], 0)

    def test_merge_similar_topics_weights_vector_sum_by_entry_count(self) -> None:
        with self.store.connect() as db:
            db.executemany(
                """INSERT INTO topics(id,vector_sum,count,updated,summary)
                   VALUES(?,?,?,?,?)""",
                [
                    (1, json.dumps([2.0, 0.0]), 2, 1, "older"),
                    (2, json.dumps([0.8, 0.6]), 1, 2, "newer"),
                ],
            )

        self.assertEqual(self.store.merge_similar_topics(0.75), 1)

        with self.store.connect() as db:
            row = db.execute(
                "SELECT vector_sum,count,summary FROM topics"
            ).fetchone()
        self.assertEqual(json.loads(row["vector_sum"]), [2.8, 0.6])
        self.assertEqual(row["count"], 3)
        self.assertEqual(row["summary"], "older newer")

    def test_neighbors_reused_until_vectors_or_membership_change(self) -> None:
        from memory.centroids import neighbors

        with self.store.connect() as db:
            db.executemany(
                "INSERT INTO topics(vector_sum,count,updated) VALUES(?,1,1)",
                [("[1,0]",), ("[0,1]",)],
            )
        other = Topics(self.store.path, "embed")
        with patch("memory.topics.neighbors", wraps=neighbors) as compute:
            first = self.store.insights()["topics"]
            self.assertEqual(first[0]["related"], [{"id": 1, "score": 0}])
            first[0]["related"][0]["score"] = -1
            with other.connect() as db:
                db.execute("UPDATE topics SET summary='new',updated=2 WHERE id=1")
            changed = self.store.insights()["topics"]
            self.assertEqual(changed[0]["summary"], "new")
            self.assertEqual(changed[1]["related"], [{"id": 1, "score": 0}])
            self.assertEqual(compute.call_count, 1)
            with other.connect() as db:
                db.execute("UPDATE topics SET vector_sum='[3,4]' WHERE id=2")
            self.assertEqual(
                self.store.insights()["topics"][0]["related"], [{"id": 2, "score": 0.6}]
            )
            self.assertEqual(other.merge_similar_topics(0.5), 1)
            self.assertEqual(self.store.insights()["topics"][0]["related"], [])
            self.assertEqual(compute.call_count, 3)

    def test_neighbors_skip_zero_vectors_and_break_ties_by_id(self) -> None:
        with self.store.connect() as db:
            db.executemany(
                "INSERT INTO topics(vector_sum,count,updated) VALUES(?,1,1)",
                [("[1,0]",), ("[0,1]",), ("[0,-1]",), ("[0,0]",)],
            )
        topics = self.store.insights()["topics"]
        related = {topic["id"]: topic["related"] for topic in topics}
        self.assertEqual(related[4], [])
        self.assertEqual(related[1], [{"id": 2, "score": 0}, {"id": 3, "score": 0}])
        self.assertEqual(related[2], [{"id": 1, "score": 0}, {"id": 3, "score": -1}])
        self.assertEqual(self.store.merge_similar_topics(0), 1)
        self.assertEqual([t["id"] for t in self.store.insights()["topics"]], [4, 3, 1])

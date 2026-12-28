"""Incremental journal topics. One writer assigns entries in journal order."""

from __future__ import annotations

import json
import sqlite3
import struct
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, local
from time import time
from typing import TypedDict

from memory.batch import CompactionBatch
from memory.centroids import Centroid, closest, neighbors, similarities
from memory.compaction import sanitize_journal_summary
from memory.journal import BATCH_SIZE, IGNORED_SOURCES, Entry
from memory.settings import Settings
from ollama_client import Ollama, OllamaError, OllamaTimeout

__all__ = ["BATCH_SIZE", "IGNORED_SOURCES", "Entry", "Topics"]


class Topic(TypedDict):
    id: int
    summary: str
    count: int
    updated: int
    pending: bool
    pending_entries: int
    compactions: int
    last_compacted_at: int | None
    related: list[dict[str, float]]


class Insights(TypedDict):
    topics: list[Topic]
    compactions: list[dict[str, object]]


def _document_input(model: str, text: str) -> str:
    if model.split(":", 1)[0] == "embeddinggemma":
        return f"title: none | text: {text}"
    if "lfm2.5-embedding-350m" in model.casefold():
        return f"document: {text}"
    return text


def _embed_entries(
    client: Ollama, records: Iterable[tuple[str, str]]
) -> list[tuple[float, ...]]:
    texts = [
        _document_input(client.embedding_model, f"{source}: {message}")
        for source, message in records
    ]
    vectors = client.embed_many(texts)
    if len(vectors) != len(texts):
        raise OllamaError("Missing journal embeddings")
    return vectors


def _centroids(rows: Iterable[sqlite3.Row]) -> dict[int, Centroid]:
    return {row["id"]: Centroid(tuple(json.loads(row["vector_sum"]))) for row in rows}


def _load_centroids(db: sqlite3.Connection) -> dict[int, Centroid]:
    return _centroids(db.execute("SELECT id,vector_sum FROM topics ORDER BY id"))


def _assign_topic(
    db: sqlite3.Connection,
    centroids: dict[int, Centroid],
    vector: Sequence[float],
    timestamp: int,
    threshold: float,
) -> tuple[int, float | None]:
    """Return the assigned topic and the best score before updating centroids."""
    best, score = closest(centroids, vector)
    if best is None or score is None or score < threshold:
        best = db.execute(
            "INSERT INTO topics(vector_sum,count,updated) VALUES(?,1,?)",
            (json.dumps(vector), timestamp),
        ).lastrowid
        assert best is not None
        centroids[best] = Centroid(tuple(vector))
    else:
        centroids[best] = centroids[best].plus(vector)
        db.execute(
            """UPDATE topics SET vector_sum=?, count=count+1,
               updated=max(updated,?) WHERE id=?""",
            (json.dumps(centroids[best].vector_sum), timestamp, best),
        )
    return best, score


class Topics:
    def __init__(self, path: Path, model: str) -> None:
        self.path = path
        self.model = model
        self._checked: int | None = None
        self._worker = local()
        self._neighbor_lock = Lock()
        self._neighbor_vectors: dict[int, str] = {}
        self._neighbors: dict[int, list[dict[str, float]]] = {}
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS progress (
                    id INTEGER PRIMARY KEY CHECK(id=1), cursor TEXT, checked INTEGER, model TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS topics (
                    id INTEGER PRIMARY KEY, vector_sum TEXT NOT NULL,
                    count INTEGER NOT NULL, updated INTEGER NOT NULL,
                    title TEXT DEFAULT '', summary TEXT DEFAULT '',
                    summarized INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS compactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
                    at INTEGER NOT NULL, duration_ms REAL NOT NULL,
                    input_count INTEGER NOT NULL, summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS entries (
                    id INTEGER PRIMARY KEY, cursor TEXT UNIQUE NOT NULL,
                    timestamp INTEGER NOT NULL, boot TEXT NOT NULL,
                    source TEXT NOT NULL, message TEXT NOT NULL,
                    topic INTEGER REFERENCES topics(id), score REAL, threshold REAL, vector BLOB
                );
                CREATE INDEX IF NOT EXISTS topic_entries ON entries(topic, id);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(entries)")}
            if "compaction_id" not in columns:
                db.execute(
                    "ALTER TABLE entries ADD COLUMN compaction_id INTEGER REFERENCES compactions(id)"
                )
            # NULL means complete or unassigned. Zero marks work from the
            # legacy pipeline, which must finish before normal collection.
            if "pending_since" not in columns:
                db.execute("BEGIN IMMEDIATE")
                db.execute("ALTER TABLE entries ADD COLUMN pending_since REAL")
                db.execute(
                    """UPDATE entries SET pending_since=0 WHERE id IN (
                       SELECT e.id FROM topics t JOIN entries e
                       ON e.topic=t.id AND e.id>t.summarized)"""
                )
            db.execute(
                """CREATE INDEX IF NOT EXISTS pending_topic_entries
                   ON entries(topic, id) WHERE pending_since IS NOT NULL"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS compaction_entries ON entries(compaction_id, id)"
            )
            db.execute(
                "INSERT OR IGNORE INTO progress(id, model) VALUES(1, ?)", (model,)
            )
            if db.execute("SELECT model FROM progress").fetchone()[0] != model:
                raise ValueError("Journal vectors require the original embedding model")

    @contextmanager
    def session(self) -> Iterator[None]:
        """Reuse one connection for the life of a background worker."""
        with self.connect() as db:
            self._worker.connection = db
            try:
                yield
            finally:
                del self._worker.connection

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = getattr(
            self._worker, "connection", None
        )
        db = connection if connection is not None else sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            if connection is None:
                db.close()

    def cursor(self) -> str | None:
        with self.connect() as db:
            cursor: str | None = db.execute("SELECT cursor FROM progress").fetchone()[0]
            return cursor

    def mark_checked(self) -> None:
        self._checked = int(time())

    def queued(self) -> int:
        with self.connect() as db:
            return int(
                db.execute(
                    "SELECT count(*) FROM entries WHERE topic IS NULL"
                ).fetchone()[0]
            )

    def migrate_legacy(
        self,
        client: Ollama,
        threshold: float,
        summary_max_chars: int = Settings.summary_max_chars,
    ) -> int:
        """Finish only the outstanding work from the staged pipeline."""
        with self.connect() as db:
            count: int = db.execute(
                """SELECT (SELECT count(*) FROM entries WHERE topic IS NULL)
                          + (SELECT count(*) FROM entries WHERE pending_since=0)"""
            ).fetchone()[0]
        if not count:
            return 0
        while self.assign(client, threshold):
            pass
        while self.summarize(client, summary_max_chars):
            pass
        return count

    @staticmethod
    def _merge_summary(left: str, right: str, max_chars: int) -> str:
        parts = (sanitize_journal_summary(value) for value in (left, right))
        return " ".join(part for part in parts if part)[:max_chars]

    def _merge_similar_topics(
        self,
        db: sqlite3.Connection,
        centroids: dict[int, Centroid],
        threshold: float,
        summary_max_chars: int,
    ) -> int:
        merged = 0
        while True:
            for left, right, score in similarities(centroids):
                if score >= threshold:
                    break
            else:
                return merged

            winner, loser = db.execute(
                """SELECT count,updated,title,summary,summarized FROM topics
                   WHERE id IN (?,?) ORDER BY id""",
                (left, right),
            )
            centroids[left] = centroids[left].plus(centroids.pop(right).vector_sum)
            winner_title = winner["title"] or loser["title"]
            db.execute(
                "UPDATE entries SET topic=? WHERE topic=?",
                (left, right),
            )
            db.execute(
                "UPDATE compactions SET topic_id=? WHERE topic_id=?",
                (left, right),
            )
            db.execute(
                """UPDATE topics
                   SET vector_sum=?, count=?, updated=?, title=?, summary=?,
                       summarized=?
                   WHERE id=?""",
                (
                    json.dumps(centroids[left].vector_sum),
                    winner["count"] + loser["count"],
                    max(winner["updated"], loser["updated"]),
                    winner_title,
                    self._merge_summary(
                        winner["summary"], loser["summary"], summary_max_chars
                    ),
                    max(winner["summarized"], loser["summarized"]),
                    left,
                ),
            )
            db.execute("DELETE FROM topics WHERE id=?", (right,))
            merged += 1

    def merge_similar_topics(
        self, threshold: float, summary_max_chars: int = Settings.summary_max_chars
    ) -> int:
        if not -1 <= threshold <= 1:
            raise ValueError("Invalid topic merge threshold")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._merge_similar_topics(
                db, _load_centroids(db), threshold, summary_max_chars
            )

    def _validate_assignment(self, client: Ollama, threshold: float) -> None:
        if client.embedding_model != self.model or not -1 <= threshold <= 1:
            raise ValueError("Invalid model or threshold")

    def _new_entries(self, entries: Sequence[Entry]) -> list[Entry]:
        if not entries:
            return []
        unique: dict[str, Entry] = {}
        for item in entries:
            unique.setdefault(item.cursor, item)
        placeholders = ",".join("?" for _ in unique)
        with self.connect() as db:
            for row in db.execute(
                f"SELECT cursor FROM entries WHERE cursor IN ({placeholders})",
                tuple(unique),
            ):
                del unique[row["cursor"]]
        return list(unique.values())

    def process_entries(
        self,
        client: Ollama,
        entries: Sequence[Entry],
        threshold: float,
        on_compacting: Callable[[int], None] | None = None,
        *,
        merge_score: float | None = None,
        summary_max_chars: int = Settings.summary_max_chars,
        compaction_min_entries: int = 1,
        compaction_max_delay: int = Settings.compaction_max_delay,
    ) -> int:
        """Commit journal inputs, centroid changes and due summaries together."""
        self._validate_assignment(client, threshold)
        if merge_score is None:
            merge_score = threshold
        if not -1 <= merge_score <= 1:
            raise ValueError("Invalid topic merge threshold")
        entries = self._new_entries(entries)
        if not entries:
            return 0
        received = time()
        vectors = _embed_entries(
            client, ((item.source, item.message) for item in entries)
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            centroids = _load_centroids(db)
            for item, vector in zip(entries, vectors, strict=True):
                topic_id, score = _assign_topic(
                    db, centroids, vector, item.timestamp, threshold
                )
                db.execute(
                    """INSERT INTO entries(cursor,timestamp,boot,source,message,topic,
                                           score,threshold,pending_since)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        item.cursor,
                        item.timestamp,
                        item.boot,
                        item.source,
                        item.message,
                        topic_id,
                        score,
                        threshold,
                        received,
                    ),
                )
            self._merge_similar_topics(db, centroids, merge_score, summary_max_chars)
            self._compact_due(
                db,
                client,
                compaction_min_entries,
                compaction_max_delay,
                summary_max_chars,
                on_compacting,
            )
            db.execute(
                "UPDATE progress SET cursor=?,checked=?",
                (entries[-1].cursor, int(time())),
            )
        return len(entries)

    def compact_due(
        self,
        client: Ollama,
        settings: Settings,
        on_compacting: Callable[[int], None] | None = None,
        on_split: Callable[[bool], None] | None = None,
    ) -> float | None:
        """Flush eligible topics during idle periods and return the next deadline."""
        with self.connect() as db:
            return self._compact_due(
                db,
                client,
                settings.compaction_min_entries,
                settings.compaction_max_delay,
                settings.summary_max_chars,
                on_compacting,
                on_split,
            )

    def _compact_due(
        self,
        db: sqlite3.Connection,
        client: Ollama,
        minimum: int,
        delay: int,
        max_chars: int,
        on_compacting: Callable[[int], None] | None,
        on_split: Callable[[bool], None] | None = None,
    ) -> float | None:
        pending = db.execute(
            """SELECT topic, count(*) AS total, min(pending_since) AS oldest
               FROM entries WHERE pending_since IS NOT NULL AND topic IS NOT NULL
               GROUP BY topic ORDER BY min(id)"""
        ).fetchall()
        deadline = None
        for row in pending:
            due = float(row["oldest"]) + delay
            if row["total"] < minimum and time() < due:
                deadline = due if deadline is None else min(deadline, due)
                continue
            topic_id = row["topic"]
            if on_compacting is not None:
                on_compacting(topic_id)
            previous = db.execute(
                "SELECT summary FROM topics WHERE id=?", (topic_id,)
            ).fetchone()[0]
            batch = CompactionBatch(topic_id, previous)
            entries = db.execute(
                """SELECT id,timestamp,boot,source,message FROM entries
                   WHERE topic=? AND pending_since IS NOT NULL ORDER BY id""",
                (topic_id,),
            ).fetchall()
            for entry in entries:
                if not batch.append(entry):
                    previous = self._finish_batch(db, client, batch, max_chars, on_split)
                    batch = CompactionBatch(topic_id, previous)
                    batch.append(entry)
            self._finish_batch(db, client, batch, max_chars, on_split)
        return deadline

    def _finish_batch(
        self,
        db: sqlite3.Connection,
        client: Ollama,
        batch: CompactionBatch,
        max_chars: int,
        on_split: Callable[[bool], None] | None = None,
    ) -> str:
        # The queue worker must release the writer lock before the next model
        # call. Direct processing already owns an explicit batch transaction.
        standalone = not db.in_transaction
        try:
            summary, duration_ms = batch.compact(client, max_chars)
        except OllamaTimeout:
            if len(batch.entries) == 1:
                raise
            left, right = batch.split()
            # Keep nested splits inside one recovery interval.
            if on_split:
                on_split(True)
            try:
                right.previous = self._finish_batch(db, client, left, max_chars)
                return self._finish_batch(db, client, right, max_chars)
            finally:
                if on_split:
                    on_split(False)
        db.execute(
            """UPDATE topics SET summary=?,summarized=max(summarized,?)
               WHERE id=?""",
            (summary, batch.last_id, batch.topic_id),
        )
        batch.record(db, summary, duration_ms)
        if standalone:
            db.commit()
        return summary

    def enqueue(self, entries: Sequence[Entry], received: float | None = None) -> None:
        if not entries:
            return
        with self.connect() as db:
            db.executemany(
                """INSERT INTO entries(cursor,timestamp,boot,source,message,pending_since)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(cursor) DO NOTHING""",
                [
                    (e.cursor, e.timestamp, e.boot, e.source, e.message, received)
                    for e in entries
                ],
            )
            db.execute("UPDATE progress SET cursor=?", (entries[-1].cursor,))

    def prune_sources(self, sources: Iterable[str] = IGNORED_SOURCES) -> int:
        """Remove self-generated logs and rebuild topic assignments once."""
        values = tuple(dict.fromkeys(sources))
        if not values:
            return 0
        placeholders = ",".join("?" for _ in values)
        with self.connect() as db:
            removed = db.execute(
                f"DELETE FROM entries WHERE source IN ({placeholders})", values
            ).rowcount
            if not removed:
                return 0
            db.execute("DELETE FROM topics")
            db.execute(
                """UPDATE entries SET topic=NULL,score=NULL,threshold=NULL,vector=NULL,
                                      compaction_id=NULL,pending_since=NULL"""
            )
        return removed

    def sanitize_summaries(self) -> None:
        with self.connect() as db:
            rows = db.execute("SELECT id,summary FROM topics").fetchall()
            for row in rows:
                cleaned = sanitize_journal_summary(row["summary"])
                if cleaned and cleaned != row["summary"]:
                    db.execute(
                        "UPDATE topics SET summary=? WHERE id=?",
                        (cleaned, row["id"]),
                    )

    def assign(
        self, client: Ollama, threshold: float, settings: Settings | None = None
    ) -> int:
        self._validate_assignment(client, threshold)
        with self.connect() as db:
            rows = db.execute(
                """SELECT id,timestamp,source,message FROM entries
                   WHERE topic IS NULL ORDER BY id LIMIT ?""",
                (settings.batch_size if settings else BATCH_SIZE,),
            ).fetchall()
            if not rows:
                return 0
            vectors = _embed_entries(
                client, ((row["source"], row["message"]) for row in rows)
            )
            db.execute("BEGIN IMMEDIATE")
            centroids = _load_centroids(db)
            for row, vector in zip(rows, vectors, strict=True):
                if (
                    db.execute(
                        "SELECT topic FROM entries WHERE id=?", (row["id"],)
                    ).fetchone()[0]
                    is not None
                ):
                    continue
                topic_id, score = _assign_topic(
                    db, centroids, vector, row["timestamp"], threshold
                )
                db.execute(
                    "UPDATE entries SET topic=?,score=?,threshold=?,vector=?,pending_since=coalesce(pending_since,?) WHERE id=?",
                    (
                        topic_id,
                        score,
                        threshold,
                        None if settings else struct.pack(f"<{len(vector)}f", *vector),
                        time() if settings else 0,
                        row["id"],
                    ),
                )
            if settings:
                self._merge_similar_topics(
                    db, centroids, settings.merge_score, settings.summary_max_chars
                )
            return len(rows)

    def summarize(
        self, client: Ollama, summary_max_chars: int = Settings.summary_max_chars
    ) -> bool:
        """Advance one topic by a bounded chunk, retaining all original entries."""
        with self.connect() as db:
            topic = db.execute(
                """SELECT t.id,t.summary,t.summarized FROM topics t
                   JOIN entries e ON e.topic=t.id AND e.pending_since=0
                   ORDER BY e.id LIMIT 1"""
            ).fetchone()
            if topic is None:
                return False
            batch = CompactionBatch(topic["id"], topic["summary"])
            for row in db.execute(
                """SELECT id,timestamp,boot,source,message FROM entries
                   WHERE topic=? AND pending_since=0 ORDER BY id LIMIT 32""",
                (topic["id"],),
            ):
                batch.append(row, bounded=False)
                if batch.encoded_size >= 3000:
                    break
        summary, duration_ms = batch.compact(client, summary_max_chars)
        with self.connect() as db:
            db.execute(
                """UPDATE topics SET summary=?,summarized=?
                   WHERE id=? AND summarized=?""",
                (summary, batch.last_id, batch.topic_id, topic["summarized"]),
            )
            batch.record(db, summary, duration_ms)
        return True

    def entries_page(
        self, scope: str, record_id: int, before: int | None = None
    ) -> dict[str, object] | None:
        """Read a bounded page in reverse journal order, without internal metadata."""
        if scope == "topics":
            parent = "SELECT count FROM topics WHERE id=?"
            column = "topic"
        elif scope == "compactions":
            parent = "SELECT input_count FROM compactions WHERE id=?"
            column = "compaction_id"
        else:
            raise ValueError("Invalid entries scope")
        limit = 50
        with self.connect() as db:
            db.execute("BEGIN")
            record = db.execute(parent, (record_id,)).fetchone()
            if record is None:
                return None
            rows = db.execute(
                f"""SELECT id,timestamp,source,message FROM entries
                    WHERE {column}=? AND id<=? ORDER BY id DESC LIMIT ?""",
                (record_id, before - 1 if before is not None else 2**63 - 1, limit + 1),
            ).fetchall()
        return {
            "total": record[0],
            "entries": [
                {
                    "timestamp": row["timestamp"],
                    "source": row["source"],
                    "message": row["message"],
                }
                for row in rows[:limit]
            ],
            "before": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def insights(self, *, compaction_limit: int = 12) -> Insights:
        insights, _, _ = self.snapshot(compaction_limit=compaction_limit)
        return insights

    def _related_topics(
        self, rows: list[sqlite3.Row]
    ) -> dict[int, list[dict[str, float]]]:
        # Compare the stored vectors before parsing them. This also catches
        # changes by other connections without invalidating on summary writes.
        vectors = {row["id"]: row["vector_sum"] for row in rows}
        with self._neighbor_lock:
            if vectors != self._neighbor_vectors:
                self._neighbors = neighbors(_centroids(rows))
                self._neighbor_vectors = vectors
            return self._neighbors

    def snapshot(
        self, *, compaction_limit: int = 12, related_limit: int | None = None
    ) -> tuple[Insights, int | None, int]:
        """Read topics, compactions and collector progress at one point in time."""
        if compaction_limit < 1:
            raise ValueError("compaction_limit must be positive")
        with self.connect() as db:
            db.execute("BEGIN")
            queued = db.execute(
                "SELECT count(*) FROM entries WHERE topic IS NULL"
            ).fetchone()[0]
            checked = self._checked
            if checked is None:
                checked = db.execute("SELECT checked FROM progress").fetchone()[0]
            rows = db.execute(
                """SELECT t.id,t.summary,t.count,t.updated,t.vector_sum,
                          (SELECT count(*) FROM entries e
                           WHERE e.topic=t.id AND e.pending_since IS NOT NULL) AS pending_entries,
                          coalesce(c.total,0) AS compactions,c.last_compacted_at
                   FROM topics t
                   LEFT JOIN (
                       SELECT topic_id,count(*) AS total,max(at) AS last_compacted_at
                       FROM compactions GROUP BY topic_id
                   ) c ON c.topic_id=t.id
                   ORDER BY t.updated DESC,t.id DESC"""
            ).fetchall()
            compacted = db.execute(
                """SELECT id,topic_id,at,duration_ms,input_count,summary
                   FROM compactions ORDER BY id DESC LIMIT ?""",
                (compaction_limit,),
            ).fetchall()

        related = self._related_topics(rows)
        topics: list[Topic] = [
            {
                "id": row["id"],
                "summary": sanitize_journal_summary(row["summary"]),
                "count": row["count"],
                "updated": row["updated"],
                "pending": bool(row["pending_entries"]),
                "pending_entries": row["pending_entries"],
                "compactions": row["compactions"],
                "last_compacted_at": row["last_compacted_at"],
                "related": [
                    match.copy() for match in related[row["id"]][:related_limit]
                ],
            }
            for row in rows
        ]
        insights: Insights = {
            "topics": topics,
            "compactions": [
                {**dict(row), "summary": sanitize_journal_summary(row["summary"])}
                for row in compacted
            ],
        }
        return insights, checked, queued

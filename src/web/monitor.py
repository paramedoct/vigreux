"""Background journal processing and dashboard state."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from time import monotonic, time

from memory.journal import BATCH_SIZE, pending_count, read
from memory.topics import Topics
from ollama_client import Ollama, OllamaError
from web.metrics import host_metrics

logger = logging.getLogger(__name__)


def minimum_score(payload: object) -> float:
    score = payload.get("min_score") if isinstance(payload, dict) else None
    if (
        isinstance(score, bool)
        or not isinstance(score, (int, float))
        or not -1 <= score <= 1
    ):
        raise ValueError("Invalid minimum similarity")
    return float(score)


def save_minimum(path: Path, score: float) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump({"min_score": score}, file)
            file.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class Monitor:
    def __init__(self, path: Path, client: Ollama, minimum: float) -> None:
        self.store = Topics(path, client.embedding_model)
        self.store.prune_sources()
        self.store.sanitize_summaries()
        self.client = client
        self.settings = path.with_suffix(".settings.json")
        legacy = path.with_name("memory.sqlite3.recall.json")
        for settings in (self.settings, legacy):
            if settings.exists():
                minimum = minimum_score(json.loads(settings.read_text()))
                if settings == legacy:
                    save_minimum(self.settings, minimum)
                break
        self.minimum = minimum
        self.store.migrate_legacy(client, self.minimum)
        self.store.merge_similar_topics(self.minimum)
        self.error = ""
        self.stop = Event()
        self.backlog_entries = 0
        self.current_batch = 0
        self.current_topic_id: int | None = None

    def set_minimum(self, payload: object) -> float:
        score = minimum_score(payload)
        save_minimum(self.settings, score)
        self.minimum = score
        self.store.merge_similar_topics(score)
        return score

    def _set_current_topic(self, topic_id: int) -> None:
        self.current_topic_id = topic_id

    def process(self) -> None:
        while not self.stop.is_set():
            try:
                cursor = self.store.cursor()
                entries = read(cursor)
                self.backlog_entries = (
                    pending_count(cursor)
                    if len(entries) == BATCH_SIZE
                    else len(entries)
                )
                if not entries:
                    self.store.mark_checked()
                    self.stop.wait(2)
                    continue
                self.current_batch = len(entries)
                try:
                    self.store.process_entries(
                        self.client,
                        entries,
                        self.minimum,
                        on_compacting=self._set_current_topic,
                    )
                finally:
                    self.current_batch = 0
                    self.current_topic_id = None
                self.error = ""
                self.backlog_entries = max(0, self.backlog_entries - len(entries))
            except (OllamaError, OSError, ValueError, sqlite3.Error) as error:
                self.error = type(error).__name__
                logger.warning("Topic processing paused: %s", self.error)
                self.stop.wait(15)

    def snapshot(self) -> dict[str, object]:
        insights, checked = self.store.snapshot()
        return {
            **insights,
            "error": self.error
            or ("Collector delayed" if checked and time() - checked > 120 else ""),
            "min_score": self.minimum,
            "model": self.client.chat_model,
            "embedding_model": self.client.embedding_model,
            "host_metrics": host_metrics(int(monotonic() // 2)),
            "processing": {
                "batch_entries": self.current_batch,
                "topic_id": self.current_topic_id,
                "consolidation_remaining": self.backlog_entries,
            },
        }

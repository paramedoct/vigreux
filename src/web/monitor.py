"""Background journal processing and dashboard state."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock
from time import monotonic, time

from memory.journal import read_batch
from memory.settings import Settings, load_settings, save_settings
from memory.topics import Topics
from ollama_client import Ollama, OllamaError
from web.metrics import host_metrics

logger = logging.getLogger(__name__)


class Monitor:
    def __init__(self, path: Path, client: Ollama, minimum: float) -> None:
        self.store = Topics(path, client.embedding_model)
        self.store.prune_sources()
        self.store.sanitize_summaries()
        self.client = client
        self.settings = path.with_suffix(".settings.json")
        self.defaults = Settings(min_score=minimum)
        self.options = load_settings(self.settings, self.defaults)
        self._settings_lock = Lock()
        self._changed = Event()
        self.store.migrate_legacy(client, self.minimum, self.options.summary_max_chars)
        self.store.merge_similar_topics(
            self.options.merge_score, self.options.summary_max_chars
        )
        self._merge_score = self.options.merge_score
        self.error = ""
        self.stop = Event()
        self.backlog_entries = 0
        self.current_batch = 0
        self.current_topic_id: int | None = None

    @property
    def minimum(self) -> float:
        return self.options.min_score

    def set_minimum(self, payload: object) -> float:
        return self.set_settings(payload).min_score

    def set_settings(self, payload: object) -> Settings:
        with self._settings_lock:
            options = self.options.updated(payload)
            save_settings(self.settings, asdict(options))
            self.options = options
            self._changed.set()
            return options

    def _set_current_topic(self, topic_id: int) -> None:
        self.current_topic_id = topic_id

    def shutdown(self) -> None:
        self.stop.set()
        self._changed.set()

    def _wait_for_poll(self, options: Settings) -> None:
        next_poll = monotonic() + options.poll_interval
        while not self.stop.is_set() and not self._changed.is_set():
            try:
                deadline = self.store.compact_due(
                    self.client, options, self._set_current_topic
                )
            finally:
                self.current_topic_id = None
            self.error = ""
            remaining = next_poll - monotonic()
            if remaining <= 0:
                return
            if deadline is not None:
                remaining = min(remaining, max(0.0, deadline - time()))
            self._changed.wait(remaining)

    def process(self) -> None:
        while not self.stop.is_set():
            try:
                self._changed.clear()
                options = self.options
                if self._merge_score != options.merge_score:
                    self.store.merge_similar_topics(
                        options.merge_score, options.summary_max_chars
                    )
                    self._merge_score = options.merge_score
                entries, self.backlog_entries = read_batch(
                    self.store.cursor(), options.batch_size, options.message_max_chars
                )
                if not entries:
                    self.store.mark_checked()
                    self._wait_for_poll(options)
                    continue
                self.current_batch = len(entries)
                try:
                    self.store.process_entries(
                        self.client,
                        entries,
                        options.min_score,
                        merge_score=options.merge_score,
                        summary_max_chars=options.summary_max_chars,
                        compaction_min_entries=options.compaction_min_entries,
                        compaction_max_delay=options.compaction_max_delay,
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
        options = self.options
        return {
            **insights,
            "error": self.error
            or (
                "Collector delayed"
                if checked and time() - checked > max(120, options.poll_interval + 30)
                else ""
            ),
            "min_score": options.min_score,
            "settings": asdict(options),
            "defaults": asdict(self.defaults),
            "model": self.client.chat_model,
            "embedding_model": self.client.embedding_model,
            "host_metrics": host_metrics(int(monotonic() // 2)),
            "processing": {
                "batch_entries": self.current_batch,
                "topic_id": self.current_topic_id,
                "consolidation_remaining": self.backlog_entries,
            },
        }

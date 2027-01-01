"""Background journal processing and dashboard state."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict
from math import ceil
from pathlib import Path
from threading import Event, Lock
from time import monotonic, time

from memory.journal import Entry, read_batch
from memory.settings import Settings, load_settings, save_settings
from memory.topics import Topics
from ollama_client import Ollama, OllamaError
from web.feed import TopicFeed
from web.metrics import PmicEnergy, host_metrics

logger = logging.getLogger(__name__)
RETRY_DELAY = 15


class Monitor:
    def __init__(self, path: Path, client: Ollama, minimum: float) -> None:
        self._started_at = monotonic()
        self.store = Topics(path, client.embedding_model)
        self.store.sanitize_summaries()
        self.client = client
        self.settings = path.with_suffix(".settings.json")
        self.defaults = Settings(min_score=minimum)
        self.options = load_settings(self.settings, self.defaults)
        self._settings_lock = Lock()
        self._changed = Event()
        self._poll = Event()
        self.store.merge_similar_topics(
            self.options.merge_score, self.options.summary_max_chars
        )
        self._merge_score = self.options.merge_score
        self.error = ""
        self._failed_topic_id: int | None = None
        self.retry_at: float | None = None
        self.retrying = ""
        self.collection_error = ""
        self.stop = Event()
        self.energy = PmicEnergy()
        self._backlog_lock = Lock()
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
            self._poll.set()
            self._changed.set()
            return options

    def _set_current_topic(self, topic_id: int) -> None:
        self.current_topic_id = topic_id
        self.retrying = "retry" if topic_id == self._failed_topic_id else ""

    def _set_split(self, active: bool) -> None:
        self.retrying = "split" if active else ""
        if active:
            logger.warning(
                "Summary timed out for topic %s, retrying in halves",
                self.current_topic_id,
            )

    def shutdown(self) -> None:
        self.stop.set()
        self._poll.set()
        self._changed.set()

    def collect(self) -> None:
        """Buffer journal records independently of model availability."""
        with self.store.session():
            self._collect()

    def _collect(self) -> None:
        cursor = self.store.cursor()
        buffer: list[Entry] = []
        received = buffer_started = next_poll = 0.0

        def flush() -> None:
            if buffer:
                with self._backlog_lock:
                    self.store.enqueue(buffer, received)
                    self.backlog_entries -= len(buffer)
                buffer.clear()
                self._changed.set()

        try:
            while not self.stop.is_set():
                if self._poll.is_set():
                    self._poll.clear()
                    next_poll = 0.0
                if self.stop.is_set():
                    break
                options = self.options
                try:
                    now = monotonic()
                    if buffer and (
                        now >= buffer_started + options.collection_max_delay
                        or len(buffer) >= options.batch_size
                    ):
                        flush()
                    if now >= next_poll:
                        entries, remaining = read_batch(
                            cursor,
                            options.batch_size - len(buffer),
                            options.message_max_chars,
                        )
                        with self._backlog_lock:
                            self.backlog_entries = len(buffer) + remaining
                        self.store.mark_checked()
                        if entries:
                            if not buffer:
                                received = time()
                                buffer_started = monotonic()
                            buffer.extend(entries)
                            cursor = entries[-1].cursor
                        next_poll = monotonic() + options.poll_interval
                        if len(buffer) >= options.batch_size:
                            flush()
                        if remaining > len(entries):
                            next_poll = 0.0
                            continue
                    self.collection_error = ""
                    wake = next_poll
                    if buffer:
                        wake = min(wake, buffer_started + options.collection_max_delay)
                    self._poll.wait(max(0.0, wake - monotonic()))
                except (OSError, ValueError, sqlite3.Error) as error:
                    self.collection_error = type(error).__name__
                    logger.warning(
                        "Journal collection paused: %s", self.collection_error
                    )
                    self._poll.wait(1)
        finally:
            flush()

    def process(self) -> None:
        """Resume queued work on startup and whenever the collector commits."""
        with self.store.session():
            while not self.stop.is_set():
                self._changed.clear()
                if self.stop.is_set():
                    break
                options = self.options
                if self.error:
                    self.error = ""
                    self.retry_at = None
                    self.retrying = "retry" if self._failed_topic_id is None else ""
                try:
                    if self._merge_score != options.merge_score:
                        self.store.merge_similar_topics(
                            options.merge_score, options.summary_max_chars
                        )
                        self._merge_score = options.merge_score
                    self.current_batch = min(options.batch_size, self.store.queued())
                    if self.current_batch:
                        self.store.assign(self.client, options.min_score, options)
                    self.store.compact_pending(
                        self.client, options, self._set_current_topic, self._set_split
                    )
                    self.retrying = ""
                    self._failed_topic_id = None
                    self.current_topic_id = None
                    if self.current_batch:
                        continue
                    self._changed.wait()
                except (OllamaError, OSError, ValueError, sqlite3.Error) as error:
                    self.retrying = ""
                    self.error = (
                        error.reason
                        if isinstance(error, OllamaError)
                        else type(error).__name__
                    )
                    self._failed_topic_id = self.current_topic_id
                    self.retry_at = monotonic() + RETRY_DELAY
                    logger.warning(
                        "Processing paused (topic=%s, batch=%s, reason=%s), retry in %ss",
                        self.current_topic_id,
                        self.current_batch,
                        self.error,
                        RETRY_DELAY,
                    )
                    self.stop.wait(RETRY_DELAY)
                finally:
                    self.current_batch = 0
                    self.current_topic_id = None

    def snapshot(self, feed: TopicFeed | None = None) -> dict[str, object]:
        # Count buffered records and persisted entries on the same side of a flush.
        with self._backlog_lock:
            collection = self.backlog_entries
            insights, checked, queued = self.store.snapshot(
                related_limit=5 if feed else None
            )
        pending = sum(topic["pending_entries"] for topic in insights["topics"])
        options = self.options
        now = monotonic()
        metrics = host_metrics(int(now // 2))
        retry_at = self.retry_at
        return {
            **(feed.select(insights) if feed else insights),
            "error": self.collection_error
            or self.error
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
            "host_metrics": {
                **metrics,
                **self.energy.metrics,
                "service_uptime_seconds": int(now - self._started_at),
            },
            "processing": {
                "retry_in": None
                if retry_at is None
                else max(0, ceil(retry_at - monotonic())),
                "retrying": self.retrying,
                "batch_entries": self.current_batch,
                "topic_id": self.current_topic_id,
                "collection_remaining": collection,
                "assignment_remaining": queued,
                "summary_remaining": pending,
                "total_remaining": collection + queued + pending,
                "consolidation_remaining": collection + queued,
            },
        }

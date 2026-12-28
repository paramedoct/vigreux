"""Ordered observations and their journal range for a single topic."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic, time

from memory.compaction import compact_journal
from ollama_client import Ollama

# Boot logs averaged ~0.44 tokens/byte. Leave room for the prior summary
# and generation within the 180-second request timeout on the shared CPU.
OBSERVATION_BYTES = 3072


@dataclass
class CompactionBatch:
    topic_id: int
    previous: str
    observations: list[dict[str, str]] = field(default_factory=list, init=False)
    first_id: int = field(default=0, init=False)
    last_id: int = field(default=0, init=False)

    encoded_size: int = field(default=0, init=False)

    def append(
        self,
        entry_id: int,
        timestamp: int,
        source: str,
        message: str,
        *,
        bounded: bool = True,
    ) -> bool:
        observation = {
            "time": datetime.fromtimestamp(timestamp / 1e6, timezone.utc).isoformat(),
            "source": source,
            "message": message,
        }
        # Two bytes for array brackets on the first item, then comma and space.
        size = len(json.dumps(observation, ensure_ascii=False).encode()) + 2
        if (
            bounded
            and self.observations
            and self.encoded_size + size > OBSERVATION_BYTES
        ):
            return False
        self.encoded_size += size
        if not self.observations:
            self.first_id = entry_id
        self.last_id = entry_id
        self.observations.append(observation)
        return True

    def compact(self, client: Ollama, max_chars: int) -> tuple[str, float]:
        started = monotonic()
        summary = compact_journal(client, self.previous, self.observations, max_chars)
        return summary, round((monotonic() - started) * 1000, 1)

    def record(self, db: sqlite3.Connection, summary: str, duration_ms: float) -> None:
        compaction_id = db.execute(
            """INSERT INTO compactions(topic_id,at,duration_ms,input_count,summary)
               VALUES(?,?,?,?,?)""",
            (self.topic_id, int(time()), duration_ms, len(self.observations), summary),
        ).lastrowid
        db.execute(
            """UPDATE entries SET compaction_id=?,pending_since=NULL
               WHERE topic=? AND id BETWEEN ? AND ? AND pending_since IS NOT NULL""",
            (compaction_id, self.topic_id, self.first_id, self.last_id),
        )

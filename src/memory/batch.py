"""Ordered observations and their journal range for a single topic."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic, time

from memory.compaction import Observation, compact_journal
from ollama_client import Ollama

# Boot logs averaged ~0.44 tokens/byte. Leave room for the prior summary
# and generation within the 180-second request timeout on the shared CPU.
OBSERVATION_BYTES = 3072


@dataclass
class CompactionBatch:
    topic_id: int
    previous: str
    observations: list[Observation] = field(default_factory=list, init=False)
    entries: list[sqlite3.Row] = field(default_factory=list, init=False)

    encoded_size: int = field(default=0, init=False)

    @property
    def last_id(self) -> int:
        return int(self.entries[-1]["id"])

    def split(self) -> tuple[CompactionBatch, CompactionBatch]:
        middle = len(self.entries) // 2
        left = CompactionBatch(self.topic_id, self.previous)
        right = CompactionBatch(self.topic_id, "")
        for i, item in enumerate(self.entries):
            (left if i < middle else right).append(item, bounded=False)
        return left, right

    def append(self, row: sqlite3.Row, *, bounded: bool = True) -> bool:
        when = datetime.fromtimestamp(row["timestamp"] / 1e6, timezone.utc).isoformat()
        repeated = bool(self.entries) and all(
            self.entries[-1][key] == row[key] for key in ("boot", "source", "message")
        )
        observation: Observation
        if repeated:
            last = self.observations[-1]
            observation = {
                **last,
                "last_time": when,
                "count": int(last.get("count", 1)) + 1,
            }
        else:
            observation = {
                "time": when,
                "source": row["source"],
                "message": row["message"],
            }

        # Replacing a run changes only its encoded size. Other observations
        # contribute two bytes for the array brackets or the comma and space.
        size = self.encoded_size + len(
            json.dumps(observation, ensure_ascii=False).encode()
        )
        if repeated:
            size -= len(json.dumps(last, ensure_ascii=False).encode())
        else:
            size += 2
        if bounded and self.entries and size > OBSERVATION_BYTES:
            return False
        self.encoded_size = size
        self.entries.append(row)
        if repeated:
            self.observations[-1] = observation
        else:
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
            (self.topic_id, int(time()), duration_ms, len(self.entries), summary),
        ).lastrowid
        db.execute(
            """UPDATE entries SET compaction_id=?,pending_since=NULL
               WHERE topic=? AND id BETWEEN ? AND ? AND pending_since IS NOT NULL""",
            (compaction_id, self.topic_id, self.entries[0]["id"], self.last_id),
        )

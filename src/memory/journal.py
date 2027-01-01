"""Read the local system journal in cursor order."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Generator
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from typing import Literal

from memory.settings import Settings


@dataclass(frozen=True)
class Entry:
    cursor: str
    timestamp: int
    boot: str
    source: str
    message: str


# Keep journal batches below the model context budget while avoiding excessive
# one-topic compaction calls for a large backlog.
BATCH_SIZE = Settings.batch_size
INFO_EXCLUDED_SOURCES = frozenset({"ollama", "kernel", "systemd"})


def redact(message: str, limit: int = Settings.message_max_chars) -> str:
    message = re.sub(r"(?i)https?://\S+", "[url]", message)
    message = re.sub(
        r"""(?ix)(?:authorization|cookie|password|passwd|secret|token|api[_-]?key|bearer|private[ _]key|command\s*=)""",
        "[sensitive]",
        message,
        count=1,
    )
    return message.split("[sensitive]", 1)[0][:limit].strip()


def entry(
    line: bytes, message_max_chars: int = Settings.message_max_chars
) -> Entry | None:
    row = json.loads(line)
    cursor = row["__CURSOR"]
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("Missing journal cursor")
    source = str(row.get("SYSLOG_IDENTIFIER") or row.get("_COMM") or "system")[:128]
    if row.get("PRIORITY") == "6" and source in INFO_EXCLUDED_SOURCES:
        return None
    message = row.get("MESSAGE")
    return Entry(
        cursor,
        int(row["__REALTIME_TIMESTAMP"]),
        str(row["_BOOT_ID"]),
        source,
        redact(
            message if isinstance(message, str) else "[binary or unavailable]",
            message_max_chars,
        ),
    )


def _journal_entries(
    cursor: str | None,
    operation: Literal["read", "count"],
    message_max_chars: int = Settings.message_max_chars,
) -> Generator[Entry, None, None]:
    command = [
        "/usr/bin/journalctl",
        "--system",
        "--priority=6",
        "--no-pager",
        "--output=json",
        "--output-fields=PRIORITY,SYSLOG_IDENTIFIER,_COMM,MESSAGE",
        "--cursor=" + cursor if cursor else "--since=1 hour ago",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                item = entry(line, message_max_chars)
                if item is None:
                    continue
                if cursor:
                    # journalctl includes the starting record when it still exists.
                    matched = item.cursor == cursor
                    cursor = None
                    if matched:
                        continue
                    if operation == "read":
                        print(
                            "Journal cursor filtered or unavailable; possible gap in coverage",
                            flush=True,
                        )
                yield item
        except BaseException:
            # Closing a bounded read also stops journalctl before exiting its context.
            process.kill()
            raise
        if process.wait():
            raise OSError(f"Unable to {operation} the system journal")


def read(cursor: str | None, limit: int = BATCH_SIZE) -> list[Entry]:
    if limit < 1:
        raise ValueError("Journal read limit must be positive")
    with closing(_journal_entries(cursor, "read")) as entries:
        return list(islice(entries, limit))


def pending_count(cursor: str | None) -> int:
    """Count journal entries eligible for collection after a cursor."""
    return sum(1 for _ in _journal_entries(cursor, "count"))


def read_batch(
    cursor: str | None,
    limit: int = BATCH_SIZE,
    message_max_chars: int = Settings.message_max_chars,
) -> tuple[list[Entry], int]:
    """Keep only the next batch while counting the full pending journal."""
    if limit < 1 or message_max_chars < 1:
        raise ValueError("Invalid journal limits")
    entries = _journal_entries(cursor, "read", message_max_chars)
    batch = list(islice(entries, limit))
    return batch, len(batch) + sum(1 for _ in entries)

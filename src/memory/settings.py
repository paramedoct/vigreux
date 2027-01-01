"""Validated settings shared by the dashboard and the journal worker."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

import config


@dataclass(frozen=True)
class Settings:
    min_score: float = config.MIN_SCORE
    merge_score: float = 0.75
    batch_size: int = 128
    collection_max_delay: int = 30
    poll_interval: int = 2
    summary_max_chars: int = 600
    message_max_chars: int = 512

    def __post_init__(self) -> None:
        for score in (self.min_score, self.merge_score):
            if type(score) not in (float, int) or not -1 <= score <= 1:
                raise ValueError("Invalid similarity")
        for value, maximum in (
            (self.batch_size, 1024),
            (self.collection_max_delay, 86400),
            (self.poll_interval, 3600),
            (self.summary_max_chars, 5000),
            (self.message_max_chars, 8192),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("Invalid journal limit")

    def updated(self, payload: object) -> Settings:
        if not isinstance(payload, dict) or not payload:
            raise ValueError("Expected settings object")
        # Older dashboards only submitted the classification threshold.
        if payload.keys() == {"min_score"}:
            return replace(self, min_score=payload["min_score"])
        if payload.keys() != asdict(self).keys():
            raise ValueError("Expected all journal settings")
        return Settings(**payload)


def save_settings(path: Path, payload: dict[str, object]) -> None:
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump(payload, file, allow_nan=False)
            file.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_settings(path: Path, defaults: Settings) -> Settings:
    legacy = path.with_name("memory.sqlite3.recall.json")
    for source in (path, legacy):
        if source.exists():
            payload = json.loads(source.read_text())
            # Older files used two summary limits and a fixed collection delay.
            if isinstance(payload, dict) and {
                "compaction_min_entries", "compaction_max_delay"
            } <= payload.keys():
                del payload["compaction_min_entries"], payload["compaction_max_delay"]
                payload.setdefault("collection_max_delay", defaults.collection_max_delay)
            settings = defaults.updated(payload)
            if len(payload) == 1:
                # Never lower an existing merge threshold during an upgrade.
                settings = replace(
                    settings, merge_score=max(settings.min_score, defaults.merge_score)
                )
            if source == legacy:
                save_settings(path, payload)
            return settings
    return defaults

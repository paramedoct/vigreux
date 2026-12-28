"""Calendar-day pages for the journal dashboard."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from memory.topics import Insights, Topic


class TopicFeed:
    def __init__(self, params: dict[str, list[str]]) -> None:
        self.zone = ZoneInfo(params["tz"][0])
        self.oldest = params.get("order", ["latest"])[0] == "oldest"
        self.term = params.get("q", [""])[0].strip().lower()
        if "after" in params and "through" in params:
            raise ValueError("Conflicting date bounds")
        self.after = (
            date.fromisoformat(params["after"][0]) if "after" in params else None
        )
        self.through = (
            date.fromisoformat(params["through"][0]) if "through" in params else None
        )

    def _day(self, topic: Topic) -> date:
        return datetime.fromtimestamp(topic["updated"] // 1_000_000, self.zone).date()

    def _past(self, day: date, bound: date) -> bool:
        return day > bound if self.oldest else day < bound

    def select(self, insights: Insights) -> dict[str, object]:
        topics = insights["topics"]
        visible: list[Topic] = []
        more = False
        # Scroll past an exclusive cursor, or refresh the whole loaded range.
        through = self.through
        for topic in reversed(topics) if self.oldest else topics:
            if self.term:
                text = f"{topic['summary']} #{topic['id']} {topic['count']}"
                if self.term not in text.lower():
                    continue
            day = self._day(topic)
            if self.after and not self._past(day, self.after):
                continue
            if through is None or self._past(day, through):
                if visible:
                    more = True
                    break
                # The last topic in the previous window may have moved.
                through = day
            visible.append(topic)

        ids = {topic["id"] for topic in visible}
        related = {m["id"] for t in visible for m in t["related"]} - ids
        return {
            "topics": visible,
            "related_summaries": {
                t["id"]: t["summary"] for t in topics if t["id"] in related
            },
            "compactions": [c for c in insights["compactions"] if c["topic_id"] in ids],
            "through": through.isoformat() if through else None,
            "has_more": more,
            "total_topics": len(topics),
            "total_entries": sum(t["count"] for t in topics),
            "pending_topics": [
                {
                    "id": t["id"],
                    "summary": t["summary"],
                    "pending_entries": t["pending_entries"],
                    "day": self._day(t).isoformat(),
                }
                for t in topics
                if t["pending"]
            ],
        }

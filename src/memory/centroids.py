"""Cosine similarity for topic assignment, merging and display."""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cached_property
from itertools import combinations


@dataclass(frozen=True)
class Centroid:
    vector_sum: tuple[float, ...]

    @cached_property
    def norm(self) -> float:
        return math.hypot(*self.vector_sum)

    def plus(self, vector: Sequence[float]) -> Centroid:
        return Centroid(
            tuple(a + b for a, b in zip(self.vector_sum, vector, strict=True))
        )

    def similarity(self, vector: Sequence[float], norm: float = 1.0) -> float:
        dot = math.fsum(a * b for a, b in zip(self.vector_sum, vector, strict=True))
        return dot / (self.norm * norm)


def _clamp(score: float) -> float:
    return max(-1.0, min(1.0, score))


def closest(
    centroids: dict[int, Centroid], vector: Sequence[float]
) -> tuple[int | None, float | None]:
    """Match a normalized embedding, retaining the first topic on ties."""
    best = None
    score = None
    for topic_id, centroid in centroids.items():
        if not centroid.norm:
            continue
        similarity = _clamp(centroid.similarity(vector))
        if score is None or similarity > score:
            best, score = topic_id, similarity
    return best, score


def similarities(
    centroids: dict[int, Centroid],
) -> Iterator[tuple[int, int, float]]:
    """Yield unrounded scores in input order so merges keep the first match."""
    nonzero = ((key, center) for key, center in centroids.items() if center.norm)
    for (left, a), (right, b) in combinations(nonzero, 2):
        yield left, right, a.similarity(b.vector_sum, b.norm)


def neighbors(centroids: dict[int, Centroid]) -> dict[int, list[dict[str, float]]]:
    related: dict[int, list[dict[str, float]]] = {key: [] for key in centroids}
    for left, right, score in similarities(centroids):
        rounded = round(_clamp(score), 4)
        related[left].append({"id": right, "score": rounded})
        related[right].append({"id": left, "score": rounded})
    for matches in related.values():
        matches.sort(key=lambda item: (-item["score"], item["id"]))
    return related

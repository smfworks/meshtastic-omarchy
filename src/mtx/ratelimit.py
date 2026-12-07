"""Sliding-window rate limits keyed by sender, channel or anything else."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import Callable


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        if limit < 1 or window_s <= 0:
            raise ValueError("limit must be >= 1 and window positive")
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._hits: defaultdict[str, deque[float]] = defaultdict(deque)

    def _trim(self, key: str) -> deque[float]:
        hits = self._hits[key]
        cutoff = self._clock() - self.window_s
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return hits

    def would_allow(self, key: str) -> bool:
        return len(self._trim(key)) < self.limit

    def hit(self, key: str) -> None:
        self._trim(key).append(self._clock())

    def try_acquire(self, key: str) -> bool:
        if not self.would_allow(key):
            return False
        self.hit(key)
        return True

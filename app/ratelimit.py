"""In-memory sliding-window rate limits.

Anyone who knows the bot's number can message it, and each bill photo costs an OCR call, so
these limits cap what one number (or everyone together) can make the service spend.

State lives in this process. That is correct for one API instance (this project's setup);
if you ever run several instances, move these counters to Postgres or Redis.
"""
import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, clock=time.monotonic):
        self._hits: dict[object, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._clock = clock

    def allow(self, key, limit: int, window_s: float) -> bool:
        """Record a hit for `key` and return True, or return False if it is over the limit."""
        now = self._clock()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - window_s:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self._hits) > 50_000:  # drop keys idle for a day so memory stays bounded
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= now - 86_400]:
                    del self._hits[k]
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()

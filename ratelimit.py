"""A tiny in-memory rate limiter (sliding window)."""

import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self):
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key, limit, window):
        """Return True and record the hit if fewer than `limit` hits happened in `window` seconds."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def forget(self, prefix):
        """Drop everything recorded for keys starting with `prefix` (e.g. a disconnected user)."""
        with self._lock:
            for key in [k for k in self._hits if k.startswith(prefix)]:
                del self._hits[key]

    def cleanup(self, max_age=3700):
        """Remove keys that have been quiet for a long time."""
        now = time.monotonic()
        with self._lock:
            for key in [k for k, q in self._hits.items() if not q or now - q[-1] > max_age]:
                del self._hits[key]


limiter = RateLimiter()

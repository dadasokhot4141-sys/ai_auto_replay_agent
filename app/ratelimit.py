"""Small in-memory rate limiter (sliding window per client IP and route group).

Good for one server: every web process keeps its own counts. If you ever run several web
servers behind a load balancer, move this to Redis or your proxy."""
import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self):
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window: float = 60.0) -> tuple[bool, int]:
        """Record one request. Returns (allowed, seconds_until_retry)."""
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                return False, max(1, int(q[0] + window - now) + 1)
            q.append(now)
            if len(self._hits) > 50_000:  # drop idle keys so memory stays small
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= now - window]:
                    del self._hits[k]
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


class LoginGuard:
    """Locks an email for 15 minutes after 5 wrong passwords in 15 minutes."""

    MAX_FAILS = 5
    WINDOW = 15 * 60

    def __init__(self):
        self._fails: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, q: deque, now: float) -> None:
        while q and q[0] <= now - self.WINDOW:
            q.popleft()

    def locked(self, email: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._fails.get(email)
            if not q:
                return False
            self._prune(q, now)
            return len(q) >= self.MAX_FAILS

    def failed(self, email: str) -> None:
        with self._lock:
            self._fails[email].append(time.monotonic())

    def succeeded(self, email: str) -> None:
        with self._lock:
            self._fails.pop(email, None)

    def reset(self) -> None:
        with self._lock:
            self._fails.clear()


login_guard = LoginGuard()

"""In-memory sliding-window rate limits for the public server.

State lives in this process only, which matches how main.py runs a single
uvicorn worker. Counts reset when the server restarts.
"""

import math
import threading
import time
from collections import deque
from typing import Callable, Optional

from fastapi import HTTPException, Request, status

from config import settings


class SlidingWindowLimiter:
    """Allow at most ``limit`` events per ``window`` seconds for each key.

    ``limit`` and ``window`` are callables so config changes (and tests that
    patch settings) take effect without rebuilding the limiter. A limit of 0
    or less disables it.
    """

    def __init__(
        self,
        limit: Callable[[], int],
        window: Callable[[], float],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._limit = limit
        self._window = window
        self._clock = clock
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()  # sync dependencies run in a threadpool
        self._last_sweep = clock()

    def _prune(self, events: deque[float], now: float, window: float) -> None:
        while events and events[0] <= now - window:
            events.popleft()

    def _sweep(self, now: float, window: float) -> None:
        # Drop keys with no recent events so the table can't grow without bound.
        if now - self._last_sweep < window:
            return
        self._last_sweep = now
        for key in list(self._events):
            events = self._events[key]
            self._prune(events, now, window)
            if not events:
                del self._events[key]

    def retry_after(self, key: str) -> Optional[int]:
        """Seconds until ``key`` may act again, or None if it is under the limit."""
        limit, window = self._limit(), self._window()
        if limit <= 0:
            return None
        with self._lock:
            now = self._clock()
            events = self._events.get(key)
            if not events:
                return None
            self._prune(events, now, window)
            if len(events) < limit:
                return None
            return max(1, math.ceil(events[0] + window - now))

    def record(self, key: str) -> None:
        limit, window = self._limit(), self._window()
        if limit <= 0:
            return
        with self._lock:
            now = self._clock()
            self._sweep(now, window)
            self._events.setdefault(key, deque()).append(now)

    def hit(self, key: str) -> Optional[int]:
        """Record an event unless over the limit; returns retry_after when refused."""
        wait = self.retry_after(key)
        if wait is None:
            self.record(key)
        return wait

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


auth_failures = SlidingWindowLimiter(
    lambda: settings.rate_limit_auth_failures,
    lambda: settings.rate_limit_auth_failures_window_seconds,
)
uploads = SlidingWindowLimiter(
    lambda: settings.rate_limit_uploads_per_minute,
    lambda: 60,
)
reads = SlidingWindowLimiter(
    lambda: settings.rate_limit_reads_per_minute,
    lambda: 60,
)


def reset_all() -> None:
    for limiter in (auth_failures, uploads, reads):
        limiter.reset()


def client_ip(request: Request) -> str:
    header = settings.client_ip_header
    if header:
        value = request.headers.get(header, "").split(",")[0].strip()
        if value:
            return value
    return request.client.host if request.client else "unknown"


def too_many_requests(retry_after: int, detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


def ensure_auth_allowed(request: Request) -> str:
    """Refuse IPs with too many recent failed key attempts; returns the IP."""
    ip = client_ip(request)
    wait = auth_failures.retry_after(ip)
    if wait is not None:
        raise too_many_requests(
            wait, f"Too many failed API key attempts. Try again in {wait} seconds."
        )
    return ip


def limit_reads(request: Request) -> None:
    """FastAPI dependency for public content routes."""
    wait = reads.hit(client_ip(request))
    if wait is not None:
        raise too_many_requests(wait, f"Too many requests. Try again in {wait} seconds.")

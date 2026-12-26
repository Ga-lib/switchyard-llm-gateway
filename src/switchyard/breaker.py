"""A circuit breaker: stop asking a route that keeps failing, then test it once."""

import time
from collections.abc import Callable

from .config import BreakerConfig

# A provider may say "come back tomorrow". Check at least once an hour anyway.
MAX_RETRY_AFTER = 3600.0


class Breaker:
    def __init__(self, config: BreakerConfig, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._failures = 0
        self._open_until: float | None = None
        self._cooldown = config.cooldown
        self._probing = False

    @property
    def state(self) -> str:
        if self._open_until is None:
            return "closed"
        return "open" if self._clock() < self._open_until else "half_open"

    @property
    def retry_in(self) -> float:
        return max(0.0, (self._open_until or 0.0) - self._clock())

    def allow(self) -> bool:
        """True if a request may go through. After a cooldown, only one may."""
        state = self.state
        if state == "half_open" and not self._probing:
            self._probing = True
            return True
        return state == "closed"

    def success(self) -> None:
        self._failures = 0
        self._open_until = None
        self._cooldown = self._config.cooldown
        self._probing = False

    def failure(self, *, open_now: bool = False, retry_after: float | None = None) -> None:
        self._failures += 1
        if self._probing:
            self._cooldown = min(self._cooldown * 2, self._config.max_cooldown)
        elif not open_now and self._failures < self._config.failures:
            return
        self._probing = False
        wait = max(self._cooldown, min(retry_after or 0.0, MAX_RETRY_AFTER))
        self._open_until = max(self._open_until or 0.0, self._clock() + wait)

    def release(self) -> None:
        """The test request ended without an answer about the route's health."""
        self._probing = False

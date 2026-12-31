"""One process, one event loop. The request never supplies its own limit key."""

import math
import os
import random
import re
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from .providers import Failure


@dataclass(frozen=True)
class Limits:
    rpm: int = 120
    concurrent: int = 32
    attempts: int = 1
    deadline_s: float = 35
    max_backoff_s: float = 5

    def __post_init__(self):
        for value, bound in [(self.rpm, 100000), (self.concurrent, 1000), (self.attempts, 3)]:
            if type(value) is not int or not 1 <= value <= bound:
                raise ValueError("Invalid request or retry limit")
        for value in (self.deadline_s, self.max_backoff_s):
            if type(value) not in (int, float) or not 0 < value <= 600:
                raise ValueError("Invalid deadline or backoff limit")

    @classmethod
    def configured(cls):
        try:
            return cls(
                rpm=int(os.getenv("GATEWAY_RPM", cls.rpm)),
                concurrent=int(os.getenv("GATEWAY_CONCURRENT", cls.concurrent)),
                attempts=int(os.getenv("GATEWAY_ATTEMPTS", cls.attempts)),
                deadline_s=float(os.getenv("GATEWAY_DEADLINE_S", cls.deadline_s)),
            )
        except ValueError:
            raise SystemExit("Invalid gateway limit configuration") from None


class Limiter:
    """Sliding attempt window per tenant and deployment, in-flight cap per deployment."""

    def __init__(self, limits: Limits, clock=time.monotonic):
        self.limits = limits
        self.clock = clock
        self.recent = defaultdict(deque)
        self.active = defaultdict(int)

    @contextmanager
    def slot(self, tenant, deployment):
        target = (deployment.provider, deployment.model)
        window = self.recent[tenant, *target]
        now = self.clock()
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= self.limits.rpm:
            delay = max(1, math.ceil(60 - now + window[0]))
            raise Failure(429, "gateway_rate_limit", str(delay))
        if self.active[target] >= self.limits.concurrent:
            raise Failure(429, "gateway_busy", "1")
        window.append(now)
        self.active[target] += 1
        try:
            yield
        finally:
            self.active[target] -= 1


def retry_after(value, now=None):
    """Allow only a bounded delay or a timezone-aware HTTP date. Never relay raw headers."""
    if not isinstance(value, str) or len(value) > 80:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,6}", value):
        return int(value)
    try:
        target = parsedate_to_datetime(value)
        if target.tzinfo is None:
            return None
        delay = max(0, math.ceil((target - (now or datetime.now(UTC))).total_seconds()))
        return delay if delay <= 999999 else None
    except (TypeError, ValueError, OverflowError):
        return None


def delay_for(attempt, seconds, remaining, limits):
    """Retry only a rejected, pre-stream HTTP 429 with an explicit wait hint."""
    if seconds is None or attempt >= limits.attempts:
        return None
    base = 0.25 * 2 ** (attempt - 1)
    delay = max(seconds, base * random.uniform(0.5, 1.0))
    if delay > limits.max_backoff_s or delay >= remaining:
        return None
    return delay

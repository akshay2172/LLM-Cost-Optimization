"""Exact in-flight sharing on a single event loop. Completed work is never cached."""

import asyncio
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from cache_lab.scope import Scope

Work = Callable[[], Awaitable[UUID]]


class Unavailable(Exception):
    """No caller should silently launch a second attempt after this failure."""


class Capacity(Unavailable):
    pass


class Deadline(Unavailable):
    pass


class LostLease(Unavailable):
    pass


def flight_key(secret: bytes, scope: Scope, space: str, question: str) -> str:
    """Use only after authorization and a server-side decision that sharing is safe."""
    if len(secret) < 32:
        raise ValueError("Use at least 32 random bytes for this run")
    identity = ["flight-v1", scope.owner, scope.context, space, question]
    data = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


@dataclass
class Entry:
    task: asyncio.Task[UUID]
    callers: int = 0


class SingleFlight:
    """One bounded task per active key. Only synthetic completion IDs cross this boundary."""

    def __init__(self, *, keys=128, callers=256, work_s=3.0):
        if keys < 1 or callers < 1 or work_s <= 0:
            raise ValueError("Invalid flight limits")
        self.keys, self.callers, self.work_s = keys, callers, work_s
        self.active: dict[str, Entry] = {}
        self.closed = False
        self.leaders = self.followers = 0

    async def _execute(self, work: Work) -> UUID:
        try:
            async with asyncio.timeout(self.work_s):
                return await work()
        except TimeoutError as exc:
            raise Deadline("shared work expired") from exc

    def _finished(self, key, task):
        current = self.active.get(key)
        if current and current.task is task:
            self.active.pop(key)
        if not task.cancelled():
            task.exception()  # Also observe failures if every waiter has disconnected.

    async def run(self, key: str, work: Work, *, wait_s=3.5) -> UUID:
        if self.closed:
            raise Unavailable("worker is closing")
        if wait_s <= 0:
            raise Deadline("no wait budget")
        # No await between lookup and registration. One instance per event loop.
        entry = self.active.get(key)
        if entry is not None and entry.task.done():
            self.active.pop(key)
            entry = None
        if entry is None:
            if len(self.active) >= self.keys:
                raise Capacity("too many active keys")
            task = asyncio.create_task(self._execute(work))
            self.active[key] = entry = Entry(task)
            task.add_done_callback(lambda t: self._finished(key, t))
            self.leaders += 1
        elif entry.callers >= self.callers:
            raise Capacity("too many waiters on this key")
        else:
            self.followers += 1
        entry.callers += 1
        try:
            async with asyncio.timeout(wait_s):
                # One caller timing out must not cancel work other callers still need.
                return await asyncio.shield(entry.task)
        except TimeoutError as exc:
            raise Deadline("caller wait expired") from exc
        finally:
            entry.callers -= 1

    async def close(self):
        self.closed = True
        tasks = [e.task for e in self.active.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.active.clear()

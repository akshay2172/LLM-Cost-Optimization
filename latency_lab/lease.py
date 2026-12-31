"""One Redis primary, bounded leases, atomic owner checks and flight-specific receipts."""

import asyncio
import random
import re
import secrets
from uuid import UUID

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from .flight import Deadline, LostLease, Unavailable, Work

# A caller joins only an active flight. It never looks for a previous flight's receipt.
CLAIM = """
local active = redis.call('GET', KEYS[1])
if active then return active end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
return ARGV[1]
"""
# Both keys share one Redis hash tag. Only the current owner can publish OR release.
FINISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'PX', ARGV[3])
redis.call('DEL', KEYS[1])
return 1
"""
POLL = """
local result = redis.call('GET', KEYS[2])
if result then return result end
if redis.call('GET', KEYS[1]) == ARGV[1] then return 'wait' end
return 'expired'
"""


def connection(url: str, *, connections=24):
    # Create once per worker and path. Keep optional searches out of the lease pool.
    return Redis.from_url(
        url,
        protocol=2,
        decode_responses=False,
        max_connections=connections,
        socket_connect_timeout=1,
        socket_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )


class Lease:
    def __init__(self, redis, *, ttl_ms=2000, wait_ms=2600, poll_ms=8, command_ms=100):
        values = (ttl_ms, wait_ms, poll_ms, command_ms)
        if any(type(n) is not int or not 1 <= n <= 60_000 for n in values):
            raise ValueError("Bounds must be positive integer milliseconds")
        if poll_ms >= wait_ms:
            raise ValueError("Polling must fit the wait budget")
        self.redis, self.ttl_ms = redis, ttl_ms
        self.wait_s, self.poll_s = wait_ms / 1000, poll_ms / 1000
        self.command_s = command_ms / 1000
        self.receipt_ms = wait_ms + 500
        self.claims = self.joins = self.takeovers = 0

    @staticmethod
    def keys(key, owner=None):
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("Invalid flight ID")
        prefix = "gw5:{" + key + "}"
        if owner is None:
            return (prefix + ":lease",)
        if not re.fullmatch(r"[0-9a-f]{32}", owner):
            raise Unavailable("invalid lease owner")
        return prefix + ":lease", prefix + ":done:" + owner

    async def _eval(self, script, keys, *args):
        try:
            async with asyncio.timeout(self.command_s):
                return await self.redis.eval(script, len(keys), *keys, *args)
        except (RedisError, OSError, TimeoutError) as exc:
            # An ambiguous lease outcome is not permission for another generation.
            raise Unavailable("coordination unavailable") from exc

    async def claim(self, key, token):
        self.keys(key, token)
        owner = await self._eval(CLAIM, self.keys(key), token, self.ttl_ms)
        if not isinstance(owner, bytes) or not re.fullmatch(rb"[0-9a-f]{32}", owner):
            raise Unavailable("invalid lease reply")
        return owner.decode("ascii")

    async def finish(self, key, token, result: UUID | None):
        value = result.hex if result is not None else "failed"
        published = await self._eval(FINISH, self.keys(key, token), token, value, self.receipt_ms)
        if published != 1:
            raise LostLease("ownership changed before publication")

    async def _lead(self, key, token, work):
        self.claims += 1
        try:
            receipt = await work()
            if not isinstance(receipt, UUID):
                raise Unavailable("only synthetic receipts can be shared")
        except Exception:
            # Never share partial content or provider error details.
            await self.finish(key, token, None)
            raise
        # Cancellation or process death leaves a bounded lease. No unconditional DEL.
        await self.finish(key, token, receipt)
        return receipt

    async def _wait(self, key, owner):
        self.joins += 1
        while True:
            state = await self._eval(POLL, self.keys(key, owner), owner)
            if state == b"wait":
                await asyncio.sleep(self.poll_s * random.uniform(0.8, 1.2))
            elif state == b"expired":
                return None
            elif isinstance(state, bytes) and re.fullmatch(rb"[0-9a-f]{32}", state):
                return UUID(hex=state.decode("ascii"))
            else:
                raise Unavailable("flight failed or receipt invalid")

    async def run(self, key: str, work: Work) -> UUID:
        token = secrets.token_hex(16)
        deadline = asyncio.get_running_loop().time() + self.wait_s
        for attempt in range(2):
            try:
                async with asyncio.timeout_at(deadline):
                    owner = await self.claim(key, token)
                    if owner != token:
                        result = await self._wait(key, owner)
                        if result is not None:
                            return result
                        continue
            except TimeoutError as exc:
                raise Deadline("cross-worker wait expired") from exc
            self.takeovers += attempt
            return await self._lead(key, token, work)
        raise LostLease("replacement also lost its lease")

"""Model request limits shared by every worker process, kept in Redis.

Two things are shared: how many requests are in flight at once, and a cool-down after the
provider says "rate limited", so that one worker's 429 stops the others from piling on.

Redis is coordination only. If it is unreachable the gate lets requests through (the
per-process limit still applies) and says so in the log: losing Redis may cost throughput,
never work or correctness.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from factory.domain.errors import TransientProviderError
from factory.domain.llm import LLMRequest, LLMResponse
from factory.llm.provider import LLMProvider

log = structlog.get_logger()

# Takes a slot, or says how many milliseconds to wait. Time comes from the Redis server, so
# workers with skewed clocks agree. A slot carries an expiry: a killed worker frees it.
_ACQUIRE = """
local cooling = redis.call('PTTL', KEYS[2])
if cooling > 0 then return cooling end
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[1]) then
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 0
end
return -1
"""

_DEFAULT_COOL_DOWN_SECONDS = 5.0
MAX_COOL_DOWN_SECONDS = 120.0


class SharedRequestGate:
    def __init__(
        self,
        redis: Redis,
        *,
        limit: int,
        slot_seconds: float,
        key: str = "factory:llm",
        poll_seconds: float = 0.2,
    ) -> None:
        self._redis = redis
        self._limit = limit
        self._slot_ms = int(slot_seconds * 1000)
        self._slots = f"{key}:slots"
        self._cooling = f"{key}:cooldown"
        self._poll = poll_seconds

    async def _acquire(self, token: str) -> bool:
        """True once a slot is held; False if Redis cannot be asked."""
        while True:
            try:
                wait = int(
                    await self._redis.eval(
                        _ACQUIRE,
                        2,
                        self._slots,
                        self._cooling,
                        self._limit,
                        self._slot_ms,
                        token,
                    )
                )
            except (RedisError, OSError) as exc:
                log.warning("llm.shared_limit_unavailable", error=type(exc).__name__)
                return False
            if wait == 0:
                return True
            await asyncio.sleep(self._poll if wait < 0 else min(wait / 1000, 1.0))

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        token = uuid.uuid4().hex
        held = await self._acquire(token)
        try:
            yield
        finally:
            if held:
                try:
                    await self._redis.zrem(self._slots, token)
                except (RedisError, OSError) as exc:
                    # The slot expires by itself.
                    log.warning("llm.shared_limit_release_failed", error=type(exc).__name__)

    async def cool_down(self, seconds: float | None) -> None:
        """Hold back new requests everywhere. Only ever extends a cool-down."""
        wanted = min(seconds or _DEFAULT_COOL_DOWN_SECONDS, MAX_COOL_DOWN_SECONDS)
        milliseconds = max(1, int(wanted * 1000))
        try:
            if await self._redis.pttl(self._cooling) < milliseconds:
                await self._redis.set(self._cooling, "1", px=milliseconds)
        except (RedisError, OSError) as exc:
            log.warning("llm.shared_limit_unavailable", error=type(exc).__name__)


class SharedLimitProvider:
    def __init__(self, inner: LLMProvider, gate: SharedRequestGate) -> None:
        self.name = inner.name
        self._inner = inner
        self._gate = gate

    async def complete(self, request: LLMRequest) -> LLMResponse:
        async with self._gate.slot():
            try:
                return await self._inner.complete(request)
            except TransientProviderError as exc:
                if exc.rate_limited:
                    await self._gate.cool_down(exc.retry_after)
                raise

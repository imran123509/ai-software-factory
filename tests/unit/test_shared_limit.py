import asyncio
from pathlib import Path

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from redis.exceptions import ConnectionError as RedisConnectionError

from factory.domain.errors import TransientProviderError
from factory.domain.llm import LLMRequest, LLMResponse, Message
from factory.llm.fake import FakeProvider, text_response
from factory.llm.shared_limit import MAX_COOL_DOWN_SECONDS, SharedLimitProvider, SharedRequestGate
from factory.sandbox.base import ExecResult, LimitedSandbox


def gates(limit: int, *, slot_seconds: float = 30) -> tuple[SharedRequestGate, SharedRequestGate]:
    """Two gates, as two worker processes would have, on one Redis."""
    server = FakeServer()
    a, b = (
        SharedRequestGate(
            FakeAsyncRedis(server=server),
            limit=limit,
            slot_seconds=slot_seconds,
            poll_seconds=0.01,
        )
        for _ in range(2)
    )
    return a, b


async def enter(gate: SharedRequestGate, entered: asyncio.Event, leave: asyncio.Event) -> None:
    async with gate.slot():
        entered.set()
        await leave.wait()


async def blocked(gate: SharedRequestGate, seconds: float = 0.2) -> bool:
    try:
        async with asyncio.timeout(seconds):
            async with gate.slot():
                return False
    except TimeoutError:
        return True


async def test_the_limit_is_shared_between_processes() -> None:
    a, b = gates(1)
    entered, leave = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(enter(a, entered, leave))
    await entered.wait()
    assert await blocked(b)
    leave.set()
    await holder
    assert not await blocked(b)  # released


async def test_a_dead_workers_slot_expires() -> None:
    a, b = gates(1, slot_seconds=0.15)
    holding = a.slot()
    await holding.__aenter__()  # and never leaves, like a killed process
    assert not await blocked(b, seconds=2)


async def test_a_cool_down_holds_back_everyone_and_is_only_extended() -> None:
    a, b = gates(5)
    await a.cool_down(0.4)
    await a.cool_down(0.01)  # must not cut the longer one short
    assert await blocked(b, seconds=0.2)
    assert not await blocked(b, seconds=2)


async def test_an_absurd_retry_after_is_capped() -> None:
    server = FakeServer()
    redis = FakeAsyncRedis(server=server)
    await SharedRequestGate(redis, limit=1, slot_seconds=1).cool_down(10**6)
    assert await redis.pttl("factory:llm:cooldown") <= MAX_COOL_DOWN_SECONDS * 1000


class _Down:
    async def eval(self, *args: object) -> int:
        raise RedisConnectionError("refused")

    async def pttl(self, *args: object) -> int:
        raise RedisConnectionError("refused")


async def test_losing_redis_does_not_stop_work() -> None:
    gate = SharedRequestGate(_Down(), limit=1, slot_seconds=1)  # type: ignore[arg-type]
    async with asyncio.timeout(1):
        async with gate.slot():
            pass
        await gate.cool_down(5)


def request() -> LLMRequest:
    return LLMRequest(
        model="m", system="s", messages=[Message.user_text("q")], max_tokens=10, effort="low"
    )


class _Failing:
    name = "failing"

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise self.error


@pytest.mark.parametrize("rate_limited", [True, False])
async def test_only_a_rate_limit_starts_a_shared_cool_down(rate_limited: bool) -> None:
    a, b = gates(5)
    error = TransientProviderError("no", 30, rate_limited=rate_limited)
    with pytest.raises(TransientProviderError):
        await SharedLimitProvider(_Failing(error), a).complete(request())
    assert await blocked(b) is rate_limited


async def test_a_successful_request_passes_through_and_frees_its_slot() -> None:
    a, b = gates(1)
    provider = SharedLimitProvider(FakeProvider([text_response("hi")]), a)
    assert (await provider.complete(request())).message.text == "hi"
    assert not await blocked(b)


async def test_the_sandbox_runs_only_so_many_jobs_at_once() -> None:
    running, peak = 0, 0

    class _Slow:
        async def run(self, argv: object, **options: object) -> ExecResult:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return ExecResult(0, "")

        async def check_available(self) -> None:
            return None

    box = LimitedSandbox(_Slow(), 2)
    await asyncio.gather(
        *(box.run(["x"], workdir=Path(), timeout_seconds=1, name=str(i)) for i in range(6))
    )
    assert peak == 2


async def test_a_dead_workers_slot_is_reclaimed_while_others_stay_busy() -> None:
    """Busy workers keep refreshing the key's expiry, so each slot has to expire on its own."""
    a, b = gates(2, slot_seconds=1.2)
    dead, live = a.slot(), a.slot()
    await dead.__aenter__()  # never leaves
    await asyncio.sleep(0.8)
    await live.__aenter__()  # keeps the key alive until about 2.0 seconds
    await asyncio.sleep(0.6)  # the dead slot ran out at 1.2
    assert not await blocked(b, seconds=0.3)
    await live.__aexit__(None, None, None)

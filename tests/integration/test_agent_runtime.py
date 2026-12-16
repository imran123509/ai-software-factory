import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import pytest
from conftest import claim_context, load_run, planned, start_run
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from factory.agents.runtime import AgentRuntime, AgentSpec
from factory.agents.transcript import TranscriptStore
from factory.domain.enums import FailureClass, TaskStatus
from factory.domain.errors import (
    AgentLoopError,
    BudgetExceededError,
    ConfigurationError,
    RefusalError,
    TransientProviderError,
)
from factory.domain.llm import Message, OpaqueBlock, ToolResultBlock
from factory.domain.results import Claim, Failure, StageResult, TaskContext, failure_from_exception
from factory.llm.fake import FakeProvider, refusal_response, text_response, tool_response
from factory.llm.provider import LimitedProvider
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt, LLMCall, Task

# 1000 input and 200 output tokens at the opus-5-5 rate.
CALL_COST = Decimal("0.008")


class EchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


@dataclass
class EchoTool:
    name: str = "echo"
    description: str = "Return the text."
    input_model: type[BaseModel] = EchoArgs
    seen: list[str] = field(default_factory=list)
    delay: float = 0.0

    async def run(self, args: Any, context: TaskContext) -> str:
        await asyncio.sleep(self.delay)
        self.seen.append(args.text)
        return f"echo:{args.text}"


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: str
    score: int


def spec(**overrides: Any) -> AgentSpec:
    options: dict[str, Any] = {
        "role": "developer",
        "model": "claude-opus-5-5",
        "system": "be useful",
        "effort": "medium",
    }
    return AgentSpec(**{**options, **overrides})


@pytest.fixture
def store(sessions: SessionFactory) -> TranscriptStore:
    return TranscriptStore(sessions)


async def calls(sessions: SessionFactory) -> list[LLMCall]:
    async with sessions() as session:
        return list(
            await session.scalars(select(LLMCall).order_by(LLMCall.created_at, LLMCall.seq))
        )


async def context(runs: RunService, scheduler: Scheduler, **run: Any) -> TaskContext:
    await start_run(runs, planned("a", max_attempts=5), **run)
    return await claim_context(scheduler)


async def test_single_reply_is_recorded_and_charged_to_the_run(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider([text_response("done")])

    result = await AgentRuntime(provider, store).run(ctx, spec(), "do it")

    assert (result.text, result.turns, result.resumed, result.cost_usd) == (
        "done",
        1,
        False,
        CALL_COST,
    )
    assert (await load_run(sessions, run)).spent_usd == CALL_COST
    [call] = await calls(sessions)
    assert (call.seq, call.stop_reason, call.cost_usd, call.cost_estimated) == (
        1,
        "end_turn",
        CALL_COST,
        False,
    )
    request = provider.requests[0]
    assert request.effort == "medium"
    assert request.messages == [Message.user_text("do it")]


async def test_tool_loop_runs_tools_in_parallel_and_returns_results_in_order(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    echo = EchoTool(delay=0.2)
    provider = FakeProvider(
        [
            tool_response(("echo", {"text": "one"}), ("echo", {"text": "two"})),
            text_response("all done"),
        ]
    )

    started = asyncio.get_running_loop().time()
    result = await AgentRuntime(provider, store).run(ctx, spec(tools=(echo,)), "go")
    elapsed = asyncio.get_running_loop().time() - started

    assert result.text == "all done"
    assert sorted(echo.seen) == ["one", "two"]
    assert elapsed < 0.35  # concurrent, not 0.4s of back-to-back calls
    reply = provider.requests[1].messages[-1]
    assert reply.role == "user"
    assert reply.blocks == [
        ToolResultBlock(tool_use_id="toolu_0", content="echo:one"),
        ToolResultBlock(tool_use_id="toolu_1", content="echo:two"),
    ]
    assert len(await calls(sessions)) == 2


async def test_bad_tool_calls_become_errors_the_model_can_recover_from(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider(
        [
            tool_response(("nope", {}), ("echo", {"wrong": 1})),
            tool_response(("echo", {"text": "fine"})),
            text_response("recovered"),
        ]
    )
    echo = EchoTool()

    result = await AgentRuntime(provider, store).run(ctx, spec(tools=(echo,)), "go")

    assert result.text == "recovered"
    first_results = provider.requests[1].messages[-1].blocks
    assert all(isinstance(b, ToolResultBlock) and b.is_error for b in first_results)
    assert "unknown tool" in first_results[0].content  # type: ignore[union-attr]
    assert "invalid input" in first_results[1].content  # type: ignore[union-attr]
    assert echo.seen == ["fine"]


async def test_a_slow_or_crashing_tool_does_not_take_the_agent_down(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    class Boom(EchoTool):
        async def run(self, args: Any, context: TaskContext) -> str:
            raise RuntimeError("disk on fire")

    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider([tool_response(("echo", {"text": "x"})), text_response("ok")])
    await AgentRuntime(provider, store).run(ctx, spec(tools=(Boom(),)), "go")
    result_block = provider.requests[1].messages[-1].blocks[0]
    assert isinstance(result_block, ToolResultBlock)
    assert result_block.is_error and "RuntimeError" in result_block.content

    provider = FakeProvider([tool_response(("echo", {"text": "x"})), text_response("ok")])
    ctx2 = await _next_context(runs, scheduler)
    await AgentRuntime(provider, store).run(
        ctx2, spec(tools=(EchoTool(delay=5),), tool_timeout_seconds=0.05), "go"
    )
    timed_out = provider.requests[1].messages[-1].blocks[0]
    assert isinstance(timed_out, ToolResultBlock) and "timed out" in timed_out.content


async def _next_context(runs: RunService, scheduler: Scheduler) -> TaskContext:
    await start_run(runs, planned("a"))
    return await claim_context(scheduler, "w2")


async def test_structured_output_is_validated_and_repaired(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider(
        [text_response("not json"), text_response('{"verdict": "ship", "score": 9}')]
    )

    result = await AgentRuntime(provider, store).run(ctx, spec(output_model=Report), "judge")

    assert result.output == Report(verdict="ship", score=9)
    assert provider.requests[0].output_schema is not None
    assert "did not match" in provider.requests[1].messages[-1].text


async def test_output_that_never_validates_fails_with_a_stable_fingerprint(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider([text_response("x")] * 3)
    with pytest.raises(AgentLoopError) as caught:
        await AgentRuntime(provider, store).run(
            ctx, spec(output_model=Report, max_output_repairs=2), "judge"
        )
    failure = failure_from_exception(caught.value)
    assert failure is not None
    assert (failure.failure_class, failure.fingerprint) == (FailureClass.GATE, "output_invalid")


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ([refusal_response("bio")], RefusalError),
        ([text_response("cut", stop_reason="max_tokens")], AgentLoopError),  # type: ignore[arg-type]
    ],
)
async def test_unusable_stops_raise_typed_errors(
    runs: RunService,
    scheduler: Scheduler,
    store: TranscriptStore,
    script: list[Any],
    expected: type[Exception],
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    with pytest.raises(expected):
        await AgentRuntime(FakeProvider(script), store).run(ctx, spec(), "go")


async def test_runaway_loops_are_stopped(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    script = [tool_response(("echo", {"text": "again"}))] * 10
    with pytest.raises(AgentLoopError, match="3 turns"):
        await AgentRuntime(FakeProvider(script), store).run(
            ctx, spec(tools=(EchoTool(),), max_turns=3), "go"
        )


async def test_run_budget_stops_the_loop_before_the_next_call(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"), budget=Decimal("0.01"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider([tool_response(("echo", {"text": "x"})) for _ in range(5)])
    with pytest.raises(BudgetExceededError, match="run budget"):
        await AgentRuntime(provider, store).run(ctx, spec(tools=(EchoTool(),)), "go")
    assert len(provider.requests) == 2  # 0.008 after one call; 0.016 >= 0.01 after two
    assert (await load_run(sessions, run)).spent_usd == 2 * CALL_COST


async def test_attempt_cost_cap_is_enforced_independently(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    provider = FakeProvider([tool_response(("echo", {"text": "x"})) for _ in range(5)])
    with pytest.raises(BudgetExceededError, match="attempt spent"):
        await AgentRuntime(provider, store).run(
            ctx, spec(tools=(EchoTool(),), max_attempt_cost_usd=Decimal("0.01")), "go"
        )


async def fail_and_requeue(
    scheduler: Scheduler, sessions: SessionFactory, ctx: TaskContext, exc: Exception
) -> TaskContext:
    """What a handler does with an escaping exception, then the retry delay elapsing."""
    failure = failure_from_exception(exc)
    assert failure is not None
    async with sessions() as session:
        task = await session.get_one(Task, ctx.task_id)
    stage = Claim(context=ctx, worker_id="w1", lease_epoch=task.lease_epoch)
    status = await scheduler.finish_stage(stage, TaskStatus.RUNNING, StageResult(failure=failure))
    assert status == TaskStatus.READY
    async with sessions.begin() as session:
        await session.execute(
            update(Task).where(Task.id == ctx.task_id).values(available_at=text("now()"))
        )
    return await claim_context(scheduler, "w2")


async def test_a_retried_attempt_resumes_without_paying_for_finished_turns(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    """The Phase 3 exit test."""
    run = await start_run(runs, planned("a", max_attempts=5))
    ctx = await claim_context(scheduler)
    echo = EchoTool()
    reasoning = [{"type": "thinking", "thinking": "", "signature": "c2ln"}]
    first_turn = tool_response(("echo", {"text": "hello"}))
    first_turn = first_turn.model_copy(
        update={
            "message": first_turn.message.model_copy(
                update={
                    "provider": "fake",
                    "raw": [*reasoning, *[b.model_dump() for b in first_turn.message.blocks]],
                    "blocks": [
                        OpaqueBlock(provider="fake", payload=reasoning[0]),
                        *first_turn.message.blocks,
                    ],
                }
            )
        }
    )

    crashing = FakeProvider([first_turn, TransientProviderError("overloaded")])
    with pytest.raises(TransientProviderError) as caught:
        await AgentRuntime(crashing, store).run(ctx, spec(tools=(echo,)), "build it")
    spent_before = (await load_run(sessions, run)).spent_usd
    assert spent_before == CALL_COST

    retry_ctx = await fail_and_requeue(scheduler, sessions, ctx, caught.value)
    assert retry_ctx.attempt_number == 2
    assert retry_ctx.resumed_from_attempt_id == ctx.attempt_id

    resumed = FakeProvider([text_response("finished")])
    result = await AgentRuntime(resumed, store).run(retry_ctx, spec(tools=(echo,)), "build it")

    assert result.resumed is True
    assert (result.text, result.turns) == ("finished", 2)
    assert len(resumed.requests) == 1  # only the call that had not happened yet
    assert result.cost_usd == CALL_COST  # this attempt paid for one call, not two
    assert (await load_run(sessions, run)).spent_usd == 2 * CALL_COST
    assert echo.seen == ["hello", "hello"]  # the interrupted tool round ran again

    history = resumed.requests[0].messages
    assert [m.role for m in history] == ["user", "assistant", "user"]
    assert history[0] == Message.user_text("build it")  # the prompt is not sent twice
    assert history[1].raw is not None and history[1].raw[0] == reasoning[0]  # reasoning intact
    assert history[2].blocks == [ToolResultBlock(tool_use_id="toolu_0", content="echo:hello")]


async def test_a_finished_conversation_is_not_paid_for_again(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    await AgentRuntime(FakeProvider([text_response("the answer")]), store).run(ctx, spec(), "q")
    # The worker dies before it can report the stage; the lease lapses and the task is reaped.
    async with sessions.begin() as session:
        await session.execute(
            update(Task)
            .where(Task.id == ctx.task_id)
            .values(lease_expires_at=text("now() - interval '1 s'"))
        )
    assert await scheduler.reap_expired() == 1
    retry_ctx = await claim_context(scheduler, "w2")

    silent = FakeProvider([])
    result = await AgentRuntime(silent, store).run(retry_ctx, spec(), "q")

    assert (result.text, result.resumed, result.cost_usd) == ("the answer", True, Decimal(0))
    assert silent.requests == []
    assert (await load_run(sessions, run)).spent_usd == CALL_COST


async def test_a_gate_failure_starts_a_fresh_conversation(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a", max_attempts=5))
    ctx = await claim_context(scheduler)
    await AgentRuntime(FakeProvider([text_response("v1")]), store).run(ctx, spec(), "q")

    async with sessions() as session:
        task = await session.get_one(Task, ctx.task_id)
    await scheduler.finish_stage(
        Claim(ctx, "w1", task.lease_epoch),
        TaskStatus.RUNNING,
        StageResult(failure=Failure(FailureClass.GATE, "tests failed", "t1")),
    )
    retry_ctx = await claim_context(scheduler, "w2")

    assert retry_ctx.resumed_from_attempt_id is None
    fresh = FakeProvider([text_response("v2")])
    result = await AgentRuntime(fresh, store).run(retry_ctx, spec(), "q again")
    assert result.resumed is False
    assert fresh.requests[0].messages == [Message.user_text("q again")]


async def test_provider_concurrency_is_capped() -> None:
    in_flight = peak = 0

    class Slow:
        name = "slow"

        async def complete(self, request: Any) -> Any:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return text_response("x")

    limited = LimitedProvider(Slow(), max_concurrent=2)  # type: ignore[arg-type]
    await asyncio.gather(*(limited.complete(None) for _ in range(6)))  # type: ignore[arg-type]
    assert peak == 2


async def test_saved_calls_cannot_be_rewritten(
    runs: RunService, scheduler: Scheduler, store: TranscriptStore, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    await AgentRuntime(FakeProvider([text_response("x")]), store).run(ctx, spec(), "q")
    for statement in ("UPDATE llm_call SET cost_usd = 0", "DELETE FROM llm_call"):
        with pytest.raises(DBAPIError, match="not allowed"):
            async with sessions.begin() as session:
                await session.execute(text(statement))


async def test_new_failure_class_is_accepted_and_escalates(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    ctx = await claim_context(scheduler)
    failure = failure_from_exception(ConfigurationError("bad key"))
    assert failure is not None

    async with sessions() as session:
        task = await session.get_one(Task, ctx.task_id)
    status = await scheduler.finish_stage(
        Claim(ctx, "w1", task.lease_epoch), TaskStatus.RUNNING, StageResult(failure=failure)
    )
    assert status == TaskStatus.ESCALATED
    async with sessions() as session:
        attempt = await session.get_one(Attempt, ctx.attempt_id)
    assert attempt.failure_class == FailureClass.CONFIGURATION

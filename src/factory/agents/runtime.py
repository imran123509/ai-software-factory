"""The model loop: call, persist, run tools, repeat.

Every model reply is saved before anything acts on it. A worker that dies mid-task therefore
costs nothing to resume: the next attempt rebuilds the conversation from the saved calls and
carries on from the last one. Tools may run twice across a crash, so they must be idempotent.

Cost is charged to the run as each call is saved (see TranscriptStore.record). A handler
built on this runtime must therefore report `cost_usd=0` in its StageResult.
"""

import asyncio
import time
from dataclasses import dataclass, field
from decimal import Decimal

import structlog
from pydantic import BaseModel, ValidationError

from factory.agents.schema import strict_json_schema
from factory.agents.tools import Tool, execute_tool, tool_spec
from factory.agents.transcript import Transcripts
from factory.domain.errors import AgentLoopError, BudgetExceededError, RefusalError
from factory.domain.llm import (
    Effort,
    LLMRequest,
    Message,
    StopReason,
    ToolResultBlock,
    Usage,
)
from factory.domain.pricing import ModelPrice, cost_usd
from factory.domain.results import TaskContext
from factory.llm.provider import LLMProvider

log = structlog.get_logger()


@dataclass(frozen=True)
class AgentSpec:
    role: str
    model: str
    system: str
    effort: Effort
    max_tokens: int = 64_000
    max_turns: int = 60
    tools: tuple[Tool, ...] = ()
    output_model: type[BaseModel] | None = None
    max_output_repairs: int = 2
    max_attempt_cost_usd: Decimal = Decimal(10)
    # Names the saved conversation. Defaults to the role; set it when the same role may be
    # asked about different inputs within one attempt.
    conversation: str = ""

    @property
    def conversation_key(self) -> str:
        return self.conversation or self.role

    tool_timeout_seconds: float = 300
    max_tool_output_chars: int = 50_000

    def __post_init__(self) -> None:
        names = [t.name for t in self.tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names in {names}")


@dataclass(frozen=True)
class AgentResult:
    text: str
    output: BaseModel | None
    turns: int
    resumed: bool
    # Of this attempt's own calls only; resumed turns were paid for earlier.
    usage: Usage = field(default_factory=Usage)
    cost_usd: Decimal = Decimal(0)


@dataclass
class _Previous:
    message: Message
    stop: StopReason
    refusal_category: str | None = None


@dataclass
class _Next:
    """What follows a model reply: more input for the model, or the end of the loop."""

    follow_up: list[Message] = field(default_factory=list)
    finished: bool = False
    output: BaseModel | None = None
    repairs: int = 0


class AgentRuntime:
    def __init__(
        self,
        provider: LLMProvider,
        store: Transcripts,
        *,
        prices: dict[str, ModelPrice] | None = None,
    ) -> None:
        self._provider = provider
        self._store = store
        self._prices = prices

    async def run(self, context: TaskContext, spec: AgentSpec, prompt: str) -> AgentResult:
        transcript = await self._store.load(context.attempt_id, spec.conversation_key)
        messages = list(transcript.messages)
        resumed = bool(messages)
        tools = {t.name: t for t in spec.tools}
        tool_specs = [tool_spec(t) for t in spec.tools]
        schema = strict_json_schema(spec.output_model) if spec.output_model else None

        previous = (
            _Previous(messages[-1], transcript.last_stop or StopReason.OTHER) if messages else None
        )
        pending: list[Message] = [] if messages else [Message.user_text(prompt)]
        seq, turns = transcript.own_calls, transcript.turns
        usage, spent, repairs = Usage(), Decimal(0), 0

        while True:
            if previous is not None:
                step = await self._after(previous, spec, tools, context, repairs)
                if step.finished:
                    return AgentResult(
                        text=previous.message.text,
                        output=step.output,
                        turns=turns,
                        resumed=resumed,
                        usage=usage,
                        cost_usd=spent,
                    )
                pending, repairs = step.follow_up, step.repairs

            if turns >= spec.max_turns:
                raise AgentLoopError(f"stopped after {spec.max_turns} turns", "max_turns")
            await self._check_budget(context, spec)

            request = LLMRequest(
                model=spec.model,
                system=spec.system,
                messages=[*messages, *pending],
                tools=tool_specs,
                max_tokens=spec.max_tokens,
                effort=spec.effort,
                output_schema=schema,
            )
            started = time.monotonic()
            response = await self._provider.complete(request)
            latency_ms = int((time.monotonic() - started) * 1000)

            cost, estimated = cost_usd(response.model, response.usage, self._prices)
            seq += 1
            await self._store.record(
                run_id=context.run_id,
                attempt_id=context.attempt_id,
                agent=spec.conversation_key,
                seq=seq,
                provider=self._provider.name,
                request_hash=request.fingerprint(),
                input_messages=pending,
                response=response,
                cost_usd=cost,
                cost_estimated=estimated,
                latency_ms=latency_ms,
            )
            log.info(
                "llm.call",
                seq=seq,
                model=response.model,
                stop=response.stop_reason,
                cost_usd=str(cost),
                estimated=estimated,
                dropped_reasoning=len(response.input_transformations),
            )
            messages += [*pending, response.message]
            pending = []
            turns += 1
            usage, spent = usage + response.usage, spent + cost
            previous = _Previous(response.message, response.stop_reason, response.refusal_category)

    async def _after(
        self,
        previous: _Previous,
        spec: AgentSpec,
        tools: dict[str, Tool],
        context: TaskContext,
        repairs: int,
    ) -> _Next:
        match previous.stop:
            case StopReason.TOOL_USE:
                calls = previous.message.tool_uses
                if not calls:
                    raise AgentLoopError("stop_reason was tool_use but no call was made", "no_call")
                results: list[ToolResultBlock] = list(
                    await asyncio.gather(
                        *(
                            execute_tool(
                                tools,
                                call,
                                context,
                                timeout=spec.tool_timeout_seconds,
                                max_chars=spec.max_tool_output_chars,
                            )
                            for call in calls
                        )
                    )
                )
                return _Next([Message(role="user", blocks=list(results))], repairs=repairs)
            case StopReason.PAUSE_TURN:
                return _Next(repairs=repairs)
            case StopReason.END_TURN:
                if spec.output_model is None:
                    return _Next(finished=True)
                try:
                    parsed = spec.output_model.model_validate_json(previous.message.text)
                    return _Next(finished=True, output=parsed)
                except ValidationError as exc:
                    if repairs >= spec.max_output_repairs:
                        raise AgentLoopError(
                            "the model never produced valid structured output", "output_invalid"
                        ) from exc
                    problems = exc.errors(include_url=False, include_input=False)
                    reply = f"Your reply did not match the required format: {problems}. Try again."
                    return _Next([Message.user_text(reply[:4000])], repairs=repairs + 1)
            case StopReason.MAX_TOKENS:
                raise AgentLoopError("the reply was cut off at max_tokens", "max_tokens")
            case StopReason.REFUSAL:
                raise RefusalError(previous.refusal_category)
            case _:
                raise AgentLoopError(f"unexpected stop reason {previous.stop}", "stop_other")

    async def _check_budget(self, context: TaskContext, spec: AgentSpec) -> None:
        budget, spent = await self._store.run_budget(context.run_id)
        if spent >= budget:
            raise BudgetExceededError(f"run budget of ${budget} is used up (spent ${spent})")
        attempt_spent = await self._store.attempt_cost(context.attempt_id, spec.conversation_key)
        if attempt_spent >= spec.max_attempt_cost_usd:
            raise BudgetExceededError(
                f"attempt spent ${attempt_spent}, over its ${spec.max_attempt_cost_usd} limit"
            )

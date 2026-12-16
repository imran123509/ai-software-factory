from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select, update

from factory.domain.llm import LLMResponse, Message, StopReason
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt, LLMCall, Run

# A conversation is identified by (attempt, agent): one attempt can hold several agents'
# conversations (a developer and the reviewer of its work), each with its own spending cap.


@dataclass
class Transcript:
    """The conversation so far, including turns completed by attempts this one resumed."""

    messages: list[Message] = field(default_factory=list)
    last_stop: StopReason | None = None
    turns: int = 0
    # Calls already made by this attempt itself; the next one is numbered after them.
    own_calls: int = 0


class Transcripts(Protocol):
    """Where an agent's conversation and spend are kept."""

    async def load(self, attempt_id: UUID, agent: str) -> Transcript: ...

    async def record(
        self,
        *,
        run_id: UUID,
        attempt_id: UUID,
        agent: str,
        seq: int,
        provider: str,
        request_hash: str,
        input_messages: list[Message],
        response: LLMResponse,
        cost_usd: Decimal,
        cost_estimated: bool,
        latency_ms: int,
    ) -> None: ...

    async def run_budget(self, run_id: UUID) -> tuple[Decimal, Decimal]: ...

    async def attempt_cost(self, attempt_id: UUID, agent: str) -> Decimal: ...


class InMemoryTranscripts:
    """For evaluations and tests that need no database. One budget covers every run."""

    def __init__(self, budget_usd: Decimal) -> None:
        self.budget_usd = budget_usd
        self.spent_usd = Decimal(0)
        self._calls: dict[tuple[UUID, str], list[tuple[list[Message], Message, StopReason]]] = {}
        self._cost: dict[tuple[UUID, str], Decimal] = {}

    async def load(self, attempt_id: UUID, agent: str) -> Transcript:
        transcript = Transcript()
        for inputs, reply, stop in self._calls.get((attempt_id, agent), []):
            transcript.messages += [*inputs, reply]
            transcript.last_stop = stop
            transcript.turns += 1
            transcript.own_calls += 1
        return transcript

    async def record(
        self,
        *,
        run_id: UUID,
        attempt_id: UUID,
        agent: str,
        seq: int,
        provider: str,
        request_hash: str,
        input_messages: list[Message],
        response: LLMResponse,
        cost_usd: Decimal,
        cost_estimated: bool,
        latency_ms: int,
    ) -> None:
        self._calls.setdefault((attempt_id, agent), []).append(
            (input_messages, response.message, response.stop_reason)
        )
        key = (attempt_id, agent)
        self._cost[key] = self._cost.get(key, Decimal(0)) + cost_usd
        self.spent_usd += cost_usd

    async def run_budget(self, run_id: UUID) -> tuple[Decimal, Decimal]:
        return self.budget_usd, self.spent_usd

    async def attempt_cost(self, attempt_id: UUID, agent: str) -> Decimal:
        return self._cost.get((attempt_id, agent), Decimal(0))


class TranscriptStore:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def load(self, attempt_id: UUID, agent: str) -> Transcript:
        async with self._sessions() as session:
            chain: list[UUID] = []
            cursor: UUID | None = attempt_id
            while cursor is not None and cursor not in chain:
                chain.append(cursor)
                cursor = await session.scalar(
                    select(Attempt.resumed_from_id).where(Attempt.id == cursor)
                )
            transcript = Transcript()
            for attempt in reversed(chain):
                calls = await session.scalars(
                    select(LLMCall)
                    .where(LLMCall.attempt_id == attempt, LLMCall.agent == agent)
                    .order_by(LLMCall.seq)
                )
                for call in calls:
                    transcript.messages.extend(
                        Message.model_validate(m) for m in call.input_messages
                    )
                    transcript.messages.append(Message.model_validate(call.response_message))
                    transcript.last_stop = StopReason(call.stop_reason)
                    transcript.turns += 1
                    if attempt == attempt_id:
                        transcript.own_calls += 1
            return transcript

    async def record(
        self,
        *,
        run_id: UUID,
        attempt_id: UUID,
        agent: str,
        seq: int,
        provider: str,
        request_hash: str,
        input_messages: list[Message],
        response: LLMResponse,
        cost_usd: Decimal,
        cost_estimated: bool,
        latency_ms: int,
    ) -> None:
        """Persist the call and charge the run in one transaction, so a crash cannot leave
        money spent but not counted against the budget."""
        usage = response.usage
        async with self._sessions.begin() as session:
            session.add(
                LLMCall(
                    attempt_id=attempt_id,
                    agent=agent,
                    seq=seq,
                    provider=provider,
                    model=response.model,
                    request_hash=request_hash,
                    input_messages=[m.model_dump(mode="json") for m in input_messages],
                    response_message=response.message.model_dump(mode="json"),
                    stop_reason=response.stop_reason.value,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_5m_tokens + usage.cache_write_1h_tokens,
                    cost_usd=cost_usd,
                    cost_estimated=cost_estimated,
                    latency_ms=latency_ms,
                    provider_request_id=response.request_id,
                    input_transformations=response.input_transformations,
                )
            )
            await session.execute(
                update(Run).where(Run.id == run_id).values(spent_usd=Run.spent_usd + cost_usd)
            )

    async def run_budget(self, run_id: UUID) -> tuple[Decimal, Decimal]:
        async with self._sessions() as session:
            row = (
                await session.execute(select(Run.budget_usd, Run.spent_usd).where(Run.id == run_id))
            ).one()
        return row.budget_usd, row.spent_usd

    async def attempt_cost(self, attempt_id: UUID, agent: str) -> Decimal:
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.coalesce(func.sum(LLMCall.cost_usd), 0)).where(
                    LLMCall.attempt_id == attempt_id, LLMCall.agent == agent
                )
            )
        return Decimal(total or 0)

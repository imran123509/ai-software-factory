from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from factory.agents.runtime import AgentSpec
from factory.persistence.db import SessionFactory
from factory.persistence.models import AgentDefinition, Attempt


async def register_agent(
    sessions: SessionFactory, spec: AgentSpec, prompt_sha256: str, attempt_id: UUID | None
) -> None:
    """Record exactly which prompt and model settings were used. With an attempt id, also link
    it to the attempt; a second agent in the same attempt passes None."""
    values = {
        "role": spec.role,
        "model": spec.model,
        "effort": spec.effort,
        "prompt_sha256": prompt_sha256,
    }
    async with sessions.begin() as session:
        await session.execute(insert(AgentDefinition).values(values).on_conflict_do_nothing())
        definition_id = await session.scalar(select(AgentDefinition.id).filter_by(**values))
        if attempt_id is not None:
            await session.execute(
                update(Attempt)
                .where(Attempt.id == attempt_id)
                .values(agent_definition_id=definition_id)
            )

import asyncio
from typing import Protocol

from factory.domain.llm import LLMRequest, LLMResponse


class LLMProvider(Protocol):
    """One round trip to a model.

    Implementations raise `TransientProviderError` for failures worth retrying later and
    `ConfigurationError` for failures that retrying cannot fix. They never loop over tool
    calls; that is the agent runtime's job.
    """

    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...


class LimitedProvider:
    """Caps in-flight requests from this process; `shared_limit` caps them across processes."""

    def __init__(self, inner: LLMProvider, max_concurrent: int) -> None:
        self.name = inner.name
        self._inner = inner
        self._slots = asyncio.Semaphore(max_concurrent)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        async with self._slots:
            return await self._inner.complete(request)

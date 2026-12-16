"""A scripted provider so workflows and agents are testable without spending money."""

from collections.abc import Callable, Iterable
from typing import Any

from factory.domain.llm import (
    LLMRequest,
    LLMResponse,
    Message,
    StopReason,
    TextBlock,
    ToolUseBlock,
    Usage,
)

Step = LLMResponse | Exception | Callable[[LLMRequest], LLMResponse]

# Priced like the real model so cost accounting is exercised realistically.
FAKE_MODEL = "claude-opus-5-5"
DEFAULT_USAGE = Usage(input_tokens=1000, output_tokens=200)


def text_response(
    text: str, *, usage: Usage = DEFAULT_USAGE, stop_reason: StopReason = StopReason.END_TURN
) -> LLMResponse:
    return LLMResponse(
        message=Message(role="assistant", blocks=[TextBlock(text=text)]),
        stop_reason=stop_reason,
        usage=usage,
        model=FAKE_MODEL,
    )


def tool_response(*calls: tuple[str, dict[str, Any]], usage: Usage = DEFAULT_USAGE) -> LLMResponse:
    blocks = [
        ToolUseBlock(id=f"toolu_{i}", name=name, input=args) for i, (name, args) in enumerate(calls)
    ]
    return LLMResponse(
        message=Message(role="assistant", blocks=list(blocks)),
        stop_reason=StopReason.TOOL_USE,
        usage=usage,
        model=FAKE_MODEL,
    )


def refusal_response(category: str | None = "cyber") -> LLMResponse:
    return LLMResponse(
        message=Message(role="assistant", blocks=[]),
        stop_reason=StopReason.REFUSAL,
        usage=Usage(input_tokens=500),
        model=FAKE_MODEL,
        refusal_category=category,
    )


class FakeProvider:
    name = "fake"

    def __init__(self, script: Iterable[Step]) -> None:
        self._script = iter(script)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        try:
            step = next(self._script)
        except StopIteration:
            raise AssertionError("the script ran out: the agent made an unexpected call") from None
        if isinstance(step, Exception):
            raise step
        return step(request) if callable(step) else step

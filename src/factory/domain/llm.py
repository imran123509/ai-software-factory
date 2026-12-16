"""Provider-independent types for talking to a language model."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    PAUSE_TURN = "pause_turn"
    REFUSAL = "refusal"
    OTHER = "other"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextBlock(_Frozen):
    type: Literal["text"] = "text"
    text: str


class ToolUseBlock(_Frozen):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any]


class ToolResultBlock(_Frozen):
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: str
    is_error: bool = False


class OpaqueBlock(_Frozen):
    """Something only the provider that produced it understands, such as reasoning."""

    type: Literal["opaque"] = "opaque"
    provider: str
    payload: dict[str, Any]


Block = Annotated[
    TextBlock | ToolUseBlock | ToolResultBlock | OpaqueBlock, Field(discriminator="type")
]


class Message(_Frozen):
    """One conversation turn.

    `raw` holds the provider's own representation of an assistant turn. It is replayed
    byte-for-byte to the same provider, because reasoning blocks are cryptographically bound
    to the exact conversation that produced them. `blocks` is the portable view.
    """

    role: Literal["user", "assistant"]
    blocks: list[Block]
    provider: str | None = None
    raw: list[dict[str, Any]] | None = None

    @classmethod
    def user_text(cls, text: str) -> Message:
        return cls(role="user", blocks=[TextBlock(text=text)])

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.blocks if isinstance(b, TextBlock))

    @property
    def tool_uses(self) -> list[ToolUseBlock]:
        return [b for b in self.blocks if isinstance(b, ToolUseBlock)]


class ToolSpec(_Frozen):
    name: str
    description: str
    input_schema: dict[str, Any]


class Usage(_Frozen):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(**{k: getattr(self, k) + getattr(other, k) for k in Usage.model_fields})


class LLMRequest(_Frozen):
    model: str
    system: str
    messages: list[Message]
    tools: list[ToolSpec] = Field(default_factory=list)
    max_tokens: int = Field(gt=0)
    effort: Effort | None = None
    output_schema: dict[str, Any] | None = None

    def fingerprint(self) -> str:
        """Hash of everything that must stay stable for the prompt cache and for reasoning."""
        body = self.model_dump(mode="json", exclude={"max_tokens", "effort"})
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()


class LLMResponse(_Frozen):
    message: Message
    stop_reason: StopReason
    usage: Usage
    model: str
    refusal_category: str | None = None
    request_id: str | None = None
    # Reasoning the provider dropped before the model saw it (history edited or model changed).
    input_transformations: list[dict[str, Any]] = Field(default_factory=list)

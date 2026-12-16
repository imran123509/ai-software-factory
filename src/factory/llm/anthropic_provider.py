"""Claude through the official SDK.

Notes that are easy to get wrong:
- Streaming is used for every call: large `max_tokens` values are rejected otherwise.
- No sampling parameters are sent; current models and API versions reject them.
- `tool_choice` is never forced; this model family returns a 400 for it.
- Reasoning blocks are replayed from `Message.raw`, byte for byte.
"""

from typing import Any, Literal

import anthropic
import structlog

from factory.domain.errors import ConfigurationError, TransientProviderError
from factory.domain.llm import (
    Block,
    LLMRequest,
    LLMResponse,
    Message,
    OpaqueBlock,
    StopReason,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)

log = structlog.get_logger()

PROVIDER_NAME = "anthropic"
BINDING_BETA = "thinking-binding-controls-2026-08-01"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

BindingMode = Literal["error", "drop_block", "off"]

_STOP_REASONS = {
    "end_turn": StopReason.END_TURN,
    "stop_sequence": StopReason.END_TURN,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "pause_turn": StopReason.PAUSE_TURN,
    "refusal": StopReason.REFUSAL,
}


class AnthropicProvider:
    name = PROVIDER_NAME

    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        *,
        strict_tools: bool = True,
        binding: BindingMode = "drop_block",
        server_side_fallbacks: bool = True,
    ) -> None:
        self._client = client
        self._strict_tools = strict_tools
        self._binding = binding
        self._fallbacks = server_side_fallbacks

    # -- request ---------------------------------------------------------------------------

    def build_params(self, request: LLMRequest) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "system": request.system,
            "messages": [self._message(m) for m in request.messages],
            # Marks the last cacheable block, so every turn of a loop reuses the one before.
            "cache_control": {"type": "ephemeral"},
        }
        if request.tools:
            # Sorted: tool order is part of the cached prefix and of reasoning binding.
            params["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                    **({"strict": True} if self._strict_tools else {}),
                }
                for t in sorted(request.tools, key=lambda t: t.name)
            ]
        output_config: dict[str, Any] = {}
        if request.effort:
            output_config["effort"] = request.effort
        if request.output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": request.output_schema}
        if output_config:
            params["output_config"] = output_config

        betas: list[str] = []
        if self._binding != "off":
            params["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": self._binding},
            }
            betas.append(BINDING_BETA)
        if self._fallbacks:
            params["fallbacks"] = "default"
            betas.append(FALLBACK_BETA)
        if betas:
            params["betas"] = betas
        return params

    def _message(self, message: Message) -> dict[str, Any]:
        if (
            message.role == "assistant"
            and message.raw is not None
            and message.provider == self.name
        ):
            return {"role": "assistant", "content": message.raw}
        content = [c for c in (self._block(b) for b in message.blocks) if c is not None]
        return {"role": message.role, "content": content}

    def _block(self, block: Block) -> dict[str, Any] | None:
        match block:
            case TextBlock():
                return {"type": "text", "text": block.text}
            case ToolUseBlock():
                return {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": block.input,
                }
            case ToolResultBlock():
                return {
                    "type": "tool_result",
                    "tool_use_id": block.tool_use_id,
                    "content": block.content,
                    "is_error": block.is_error,
                }
            case OpaqueBlock():
                # Another provider's reasoning means nothing here; the model re-plans.
                return None

    # -- call ------------------------------------------------------------------------------

    async def complete(self, request: LLMRequest) -> LLMResponse:
        params = self.build_params(request)
        try:
            async with self._client.beta.messages.stream(**params) as stream:
                message = await stream.get_final_message()
        except anthropic.RateLimitError as exc:
            raise TransientProviderError(
                f"rate limited: {exc.message}", _retry_after(exc), rate_limited=True
            ) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500 or exc.status_code in (408, 409):
                raise TransientProviderError(
                    f"provider error {exc.status_code}: {exc.message}",
                    _retry_after(exc),
                    rate_limited=exc.status_code == 529,  # overloaded
                ) from exc
            raise ConfigurationError(
                f"request rejected ({exc.status_code}): {exc.message}"
            ) from exc
        except (anthropic.APIConnectionError, anthropic.APITimeoutError) as exc:
            raise TransientProviderError(f"network failure: {exc}") from exc
        except TypeError as exc:
            # The SDK raises a bare TypeError when it finds no credential at all.
            if "authentication method" not in str(exc):
                raise
            raise ConfigurationError(
                "no Claude credential found: run `ant auth login` or set ANTHROPIC_API_KEY"
            ) from exc
        return self._response(message)

    def _response(self, message: Any) -> LLMResponse:
        raw = [block.to_dict() for block in message.content]
        blocks: list[Block] = []
        for block, payload in zip(message.content, raw, strict=True):
            if block.type == "text":
                blocks.append(TextBlock(text=block.text))
            elif block.type == "tool_use":
                blocks.append(ToolUseBlock(id=block.id, name=block.name, input=dict(block.input)))
            else:
                blocks.append(OpaqueBlock(provider=PROVIDER_NAME, payload=payload))

        stop_reason = _STOP_REASONS.get(message.stop_reason or "", StopReason.OTHER)
        details = getattr(message, "stop_details", None)
        transformations = [
            t.to_dict() for t in (getattr(message, "input_transformations", None) or [])
        ]
        if transformations:
            log.warning("llm.reasoning_dropped", count=len(transformations), model=message.model)
        return LLMResponse(
            message=Message(role="assistant", blocks=blocks, provider=PROVIDER_NAME, raw=raw),
            stop_reason=stop_reason,
            usage=_usage(message.usage),
            model=message.model,
            refusal_category=getattr(details, "category", None) if details else None,
            request_id=getattr(message, "_request_id", None),
            input_transformations=transformations,
        )


def _usage(usage: Any) -> Usage:
    written = usage.cache_creation_input_tokens or 0
    breakdown = getattr(usage, "cache_creation", None)
    five = getattr(breakdown, "ephemeral_5m_input_tokens", None)
    one = getattr(breakdown, "ephemeral_1h_input_tokens", None)
    if five is None and one is None:
        five, one = written, 0
    return Usage(
        input_tokens=usage.input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        cache_write_5m_tokens=five or 0,
        cache_write_1h_tokens=one or 0,
    )


def _retry_after(exc: anthropic.APIStatusError) -> float | None:
    value = exc.response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def create_anthropic_provider(
    *,
    strict_tools: bool,
    binding: BindingMode,
    server_side_fallbacks: bool,
    timeout_seconds: float,
    max_retries: int,
) -> AnthropicProvider:
    """Credentials come from the environment: ANTHROPIC_API_KEY or an `ant auth login` profile."""
    client = anthropic.AsyncAnthropic(timeout=timeout_seconds, max_retries=max_retries)
    return AnthropicProvider(
        client,
        strict_tools=strict_tools,
        binding=binding,
        server_side_fallbacks=server_side_fallbacks,
    )

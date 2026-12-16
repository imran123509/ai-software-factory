"""The Claude adapter, driven through the real SDK against a fake HTTP server."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest
from sse import api_message, sse_stream

from factory.domain.errors import ConfigurationError, TransientProviderError
from factory.domain.llm import (
    LLMRequest,
    Message,
    OpaqueBlock,
    StopReason,
    TextBlock,
    ToolSpec,
    ToolUseBlock,
)
from factory.llm.anthropic_provider import BINDING_BETA, FALLBACK_BETA, AnthropicProvider

Handler = Callable[[httpx2.Request], httpx2.Response]


def make_provider(handler: Handler, **options: Any) -> AnthropicProvider:
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicProvider(client, **options)


def serve(message: dict[str, Any], captured: list[httpx2.Request]) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(
            200, content=sse_stream(message), headers={"content-type": "text/event-stream"}
        )

    return handler


def request(**changes: Any) -> LLMRequest:
    base: dict[str, Any] = {
        "model": "claude-opus-5-5",
        "system": "You are terse.",
        "messages": [Message.user_text("hello")],
        "max_tokens": 4000,
        "effort": "low",
    }
    return LLMRequest.model_validate({**base, **changes})


def tool(name: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=name,
        input_schema={
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "required": ["x"],
            "additionalProperties": False,
        },
    )


async def test_request_follows_the_current_api_rules() -> None:
    captured: list[httpx2.Request] = []
    provider = make_provider(serve(api_message([{"type": "text", "text": "ok"}]), captured))
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    await provider.complete(request(tools=[tool("zeta"), tool("alpha")], output_schema=schema))

    sent = captured[0]
    body = json.loads(sent.content)
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & body.keys()
    assert body["stream"] is True
    assert body["model"] == "claude-opus-5-5"
    assert [t["name"] for t in body["tools"]] == ["alpha", "zeta"]
    assert all(t["strict"] is True for t in body["tools"])
    assert body["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": schema},
    }
    assert body["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert body["fallbacks"] == "default"
    assert body["cache_control"] == {"type": "ephemeral"}
    betas = set(sent.headers["anthropic-beta"].split(","))
    assert {BINDING_BETA, FALLBACK_BETA} <= betas
    assert sent.headers["anthropic-version"] == "2026-10-21"


async def test_optional_features_can_be_turned_off() -> None:
    captured: list[httpx2.Request] = []
    provider = make_provider(
        serve(api_message([{"type": "text", "text": "ok"}]), captured),
        binding="off",
        server_side_fallbacks=False,
        strict_tools=False,
    )
    await provider.complete(request(tools=[tool("a")]))
    body = json.loads(captured[0].content)
    assert "thinking" not in body
    assert "fallbacks" not in body
    assert "strict" not in body["tools"][0]
    assert BINDING_BETA not in captured[0].headers.get("anthropic-beta", "")


async def test_reasoning_blocks_survive_a_round_trip_unaltered() -> None:
    thinking = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
    content = [
        thinking,
        {"type": "text", "text": "I will look."},
        {"type": "tool_use", "id": "toolu_1", "name": "alpha", "input": {"x": "a b"}},
    ]
    captured: list[httpx2.Request] = []
    provider = make_provider(serve(api_message(content, stop_reason="tool_use"), captured))

    first = await provider.complete(request(tools=[tool("alpha")]))

    assert first.stop_reason == StopReason.TOOL_USE
    assert first.message.raw == content
    assert isinstance(first.message.blocks[0], OpaqueBlock)
    assert first.message.text == "I will look."
    assert first.message.tool_uses == [ToolUseBlock(id="toolu_1", name="alpha", input={"x": "a b"})]

    # Feed the assistant turn back: the saved raw blocks must be what goes on the wire.
    follow_up = Message.model_validate(first.message.model_dump(mode="json"))
    captured.clear()
    await provider.complete(
        request(messages=[Message.user_text("hello"), follow_up], tools=[tool("alpha")])
    )
    sent = json.loads(captured[0].content)["messages"]
    assert sent[1] == {"role": "assistant", "content": content}


async def test_another_providers_reasoning_is_not_sent() -> None:
    captured: list[httpx2.Request] = []
    provider = make_provider(serve(api_message([{"type": "text", "text": "ok"}]), captured))
    foreign = Message(
        role="assistant",
        blocks=[OpaqueBlock(provider="other", payload={"secret": 1}), TextBlock(text="earlier")],
        provider="other",
        raw=[{"anything": True}],
    )
    await provider.complete(request(messages=[Message.user_text("q"), foreign]))
    sent = json.loads(captured[0].content)["messages"][1]
    assert sent == {"role": "assistant", "content": [{"type": "text", "text": "earlier"}]}


async def test_usage_is_read_with_cache_breakdown() -> None:
    usage = {
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 400,
        "cache_creation": {"ephemeral_5m_input_tokens": 150, "ephemeral_1h_input_tokens": 250},
    }
    provider = make_provider(serve(api_message([{"type": "text", "text": "ok"}], usage=usage), []))
    response = await provider.complete(request())
    assert response.usage.model_dump() == {
        "input_tokens": 10,
        "output_tokens": 20,
        "cache_read_tokens": 300,
        "cache_write_5m_tokens": 150,
        "cache_write_1h_tokens": 250,
    }


async def test_a_refusal_is_a_normal_response_with_its_category() -> None:
    message = api_message([], stop_reason="refusal")
    message["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": "no"}
    response = await make_provider(serve(message, [])).complete(request())
    assert response.stop_reason == StopReason.REFUSAL
    assert response.refusal_category == "cyber"


async def test_dropped_reasoning_is_reported() -> None:
    message = api_message([{"type": "text", "text": "ok"}])
    message["input_transformations"] = [
        {
            "type": "thinking_dropped",
            "path": "messages.1.content.0",
            "reason": "model_binding_mismatch",
        }
    ]
    response = await make_provider(serve(message, [])).complete(request())
    assert response.input_transformations[0]["reason"] == "model_binding_mismatch"


def failing(status: int, error_type: str, headers: dict[str, str] | None = None) -> Handler:
    def handler(_: httpx2.Request) -> httpx2.Response:
        body = {"type": "error", "error": {"type": error_type, "message": "boom"}}
        return httpx2.Response(status, json=body, headers=headers or {})

    return handler


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(429, "rate_limit_error"), (500, "api_error"), (529, "overloaded_error")],
)
async def test_capacity_errors_are_transient(status: int, error_type: str) -> None:
    provider = make_provider(failing(status, error_type, {"retry-after": "12"}))
    with pytest.raises(TransientProviderError) as caught:
        await provider.complete(request())
    assert caught.value.retry_after == 12.0
    assert caught.value.rate_limited is (status in (429, 529))


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(400, "invalid_request_error"), (401, "authentication_error"), (404, "not_found_error")],
)
async def test_caller_errors_are_not_retryable(status: int, error_type: str) -> None:
    with pytest.raises(ConfigurationError, match=str(status)):
        await make_provider(failing(status, error_type)).complete(request())


async def test_network_failure_is_transient() -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route")

    with pytest.raises(TransientProviderError, match="network"):
        await make_provider(handler).complete(request())


async def test_missing_credentials_are_a_configuration_error_not_a_crash() -> None:
    class NoCredentials:
        class beta:
            class messages:
                @staticmethod
                def stream(**_: Any) -> Any:
                    raise TypeError(
                        '"Could not resolve authentication method. Expected one of ..."'
                    )

    provider = AnthropicProvider(NoCredentials())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="ant auth login"):
        await provider.complete(request())

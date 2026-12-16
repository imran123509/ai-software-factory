from decimal import Decimal

import pytest
from pydantic import BaseModel, ConfigDict

from factory.agents.schema import strict_json_schema
from factory.domain.enums import FailureClass
from factory.domain.errors import (
    AgentLoopError,
    BudgetExceededError,
    ConfigurationError,
    RefusalError,
    TransientProviderError,
)
from factory.domain.llm import LLMRequest, Message, OpaqueBlock, TextBlock, ToolUseBlock, Usage
from factory.domain.pricing import PRICES, cost_usd
from factory.domain.results import failure_from_exception


def test_opus_cost_uses_every_published_rate() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read_tokens=1_000_000,
        cache_write_5m_tokens=1_000_000,
        cache_write_1h_tokens=1_000_000,
    )
    cost, estimated = cost_usd("claude-opus-5-5", usage)
    assert (cost, estimated) == (Decimal("37.20"), False)  # 4 + 20 + 0.20 + 5 + 8


def test_unknown_model_is_billed_at_the_dearest_known_rate() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    cost, estimated = cost_usd("some-future-model", usage)
    assert estimated is True
    assert cost == max(p.input + p.output for p in PRICES.values())


def test_message_round_trips_through_json_with_raw_reasoning_intact() -> None:
    raw = [
        {"type": "thinking", "thinking": "", "signature": "sig=="},
        {"type": "text", "text": "hi"},
    ]
    message = Message(
        role="assistant",
        blocks=[OpaqueBlock(provider="anthropic", payload=raw[0]), TextBlock(text="hi")],
        provider="anthropic",
        raw=raw,
    )
    restored = Message.model_validate(message.model_dump(mode="json"))
    assert restored == message
    assert restored.raw == raw
    assert restored.text == "hi"


def test_request_fingerprint_tracks_the_cached_prefix_only() -> None:
    def request(**changes: object) -> LLMRequest:
        base = {
            "model": "m",
            "system": "s",
            "messages": [Message.user_text("q")],
            "max_tokens": 10,
        }
        return LLMRequest.model_validate({**base, **changes})

    base = request()
    assert request(max_tokens=99, effort="high").fingerprint() == base.fingerprint()
    assert request(system="other").fingerprint() != base.fingerprint()
    assert request(messages=[Message.user_text("x")]).fingerprint() != base.fingerprint()


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TransientProviderError("x"), FailureClass.TRANSIENT),
        (ConfigurationError("x"), FailureClass.CONFIGURATION),
        (BudgetExceededError("x"), FailureClass.BUDGET),
        (RefusalError("cyber"), FailureClass.REFUSAL),
        (AgentLoopError("x", "fp"), FailureClass.GATE),
    ],
)
def test_exceptions_map_to_failure_classes(exc: Exception, expected: FailureClass) -> None:
    failure = failure_from_exception(exc)
    assert failure is not None
    assert failure.failure_class == expected


def test_unrecognised_exceptions_are_not_classified() -> None:
    assert failure_from_exception(RuntimeError("bug")) is None


class Inner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str


class Good(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    items: list[Inner]
    mode: str | None


def test_strict_schema_inlines_references_and_drops_noise() -> None:
    schema = strict_json_schema(Good)
    assert "$defs" not in str(schema)
    assert "$ref" not in str(schema)
    assert "title" not in str(schema)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"name", "items", "mode"}
    assert schema["properties"]["items"]["items"]["additionalProperties"] is False


def test_strict_schema_rejects_models_the_api_would_reject() -> None:
    class WithDefault(BaseModel):
        model_config = ConfigDict(extra="forbid")
        x: int = 1

    class Loose(BaseModel):
        x: int

    class Tree(BaseModel):
        model_config = ConfigDict(extra="forbid")
        children: list["Tree"]

    with pytest.raises(ValueError, match="has a default"):
        strict_json_schema(WithDefault)
    with pytest.raises(ValueError, match="forbid extra"):
        strict_json_schema(Loose)
    with pytest.raises(ValueError, match="recursive"):
        strict_json_schema(Tree)


def test_tool_use_block_keeps_input_shape() -> None:
    block = ToolUseBlock(id="t", name="n", input={"b": 1, "a": [1, 2]})
    assert list(block.model_dump()["input"]) == ["b", "a"]

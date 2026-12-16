"""Renders a Messages API response as the server-sent events the SDK expects."""

import json
from typing import Any


def sse_stream(message: dict[str, Any]) -> bytes:
    events: list[str] = []

    def emit(name: str, data: dict[str, Any]) -> None:
        events.append(f"event: {name}\ndata: {json.dumps(data)}\n\n")

    usage = dict(message["usage"])
    emit(
        "message_start",
        {
            "type": "message_start",
            "message": {
                **message,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "stop_details": None,
                "usage": {**usage, "output_tokens": 1},
            },
        },
    )
    for index, block in enumerate(message["content"]):
        kind = block["type"]
        if kind == "text":
            start: dict[str, Any] = {"type": "text", "text": ""}
        elif kind == "tool_use":
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
        elif kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
        else:
            raise ValueError(f"unsupported block type {kind}")
        emit(
            "content_block_start",
            {"type": "content_block_start", "index": index, "content_block": start},
        )

        def delta(payload: dict[str, Any], i: int = index) -> None:
            emit(
                "content_block_delta",
                {"type": "content_block_delta", "index": i, "delta": payload},
            )

        if kind == "text":
            text = block["text"]
            half = len(text) // 2
            delta({"type": "text_delta", "text": text[:half]})
            delta({"type": "text_delta", "text": text[half:]})
        elif kind == "tool_use":
            encoded = json.dumps(block["input"])
            half = len(encoded) // 2
            delta({"type": "input_json_delta", "partial_json": encoded[:half]})
            delta({"type": "input_json_delta", "partial_json": encoded[half:]})
        else:
            if block.get("thinking"):
                delta({"type": "thinking_delta", "thinking": block["thinking"]})
            delta({"type": "signature_delta", "signature": block["signature"]})
        emit("content_block_stop", {"type": "content_block_stop", "index": index})

    emit(
        "message_delta",
        {
            "type": "message_delta",
            # On the wire, the reason and its details arrive only in the final delta.
            "delta": {
                "stop_reason": message["stop_reason"],
                "stop_sequence": None,
                "stop_details": message.get("stop_details"),
            },
            "usage": {"output_tokens": usage["output_tokens"]},
        },
    )
    emit("message_stop", {"type": "message_stop"})
    return "".join(events).encode()


def api_message(
    content: list[dict[str, Any]],
    *,
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5-5",
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 1000, "output_tokens": 200},
    }

import asyncio
import json
from typing import Any, Protocol

import structlog
from pydantic import BaseModel, ValidationError

from factory.agents.schema import strict_json_schema
from factory.domain.llm import ToolResultBlock, ToolSpec, ToolUseBlock
from factory.domain.results import TaskContext

log = structlog.get_logger()


class Tool(Protocol):
    """A capability offered to the model. Inputs are validated before `run` is called."""

    name: str
    description: str
    input_model: type[BaseModel]

    async def run(self, args: Any, context: TaskContext) -> str: ...


def tool_spec(tool: Tool) -> ToolSpec:
    return ToolSpec(
        name=tool.name,
        description=tool.description,
        input_schema=strict_json_schema(tool.input_model),
    )


async def execute_tool(
    tools: dict[str, Tool],
    call: ToolUseBlock,
    context: TaskContext,
    *,
    timeout: float,  # noqa: ASYNC109 - a per-tool limit, enforced below with asyncio.timeout
    max_chars: int,
) -> ToolResultBlock:
    """Run one model-requested call. Every failure becomes a result the model can react to."""

    def error(message: str) -> ToolResultBlock:
        return ToolResultBlock(tool_use_id=call.id, content=message, is_error=True)

    tool = tools.get(call.name)
    if tool is None:
        return error(f"unknown tool {call.name!r}; available: {sorted(tools)}")
    try:
        args = tool.input_model.model_validate(call.input)
    except ValidationError as exc:
        problems = exc.errors(include_url=False, include_context=False, include_input=False)
        return error(f"invalid input: {json.dumps(problems, default=str)[:2000]}")
    try:
        async with asyncio.timeout(timeout):
            output = await tool.run(args, context)
    except TimeoutError:
        return error(f"{call.name} timed out after {timeout:g}s")
    except Exception as exc:
        log.exception("tool.failed", tool=call.name)
        return error(f"{call.name} failed: {type(exc).__name__}: {exc}"[:2000])
    if len(output) > max_chars:
        output = output[:max_chars] + f"\n[truncated {len(output) - max_chars} characters]"
    return ToolResultBlock(tool_use_id=call.id, content=output)

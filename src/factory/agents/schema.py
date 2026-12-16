"""JSON Schemas for strict tool input and structured output.

The API's strict modes accept only a subset of JSON Schema. This module builds a plain schema
from a Pydantic model and refuses, when the agent is defined, anything outside that subset,
so a bad model fails in a unit test rather than as a 400 on the first live call.
"""

from typing import Any

from pydantic import BaseModel

_DROPPED = {"title", "$defs"}


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    schema: dict[str, Any] = _clean(_inline(raw, raw.get("$defs", {}), ()), model.__name__)
    if schema.get("type") != "object":
        raise ValueError(f"{model.__name__}: the top level must be an object")
    return schema


def _inline(node: Any, defs: dict[str, Any], seen: tuple[str, ...]) -> Any:
    if isinstance(node, list):
        return [_inline(item, defs, seen) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[-1]
        if name in seen:
            raise ValueError(f"recursive model {name} cannot be used as a strict schema")
        return _inline(defs[name], defs, (*seen, name))
    return {k: _inline(v, defs, seen) for k, v in node.items()}


def _clean(node: Any, where: str) -> Any:
    if isinstance(node, list):
        return [_clean(item, where) for item in node]
    if not isinstance(node, dict):
        return node
    if "default" in node:
        raise ValueError(f"{where}: fields must not have defaults (strict schemas require all)")
    if node.get("type") == "object":
        properties = node.get("properties", {})
        for name, prop in properties.items():
            if isinstance(prop, dict) and "default" in prop:
                raise ValueError(f"{where}: {name} has a default; strict schemas require none")
        if node.get("additionalProperties") is not False:
            raise ValueError(f"{where}: objects must forbid extra fields (extra='forbid')")
        if set(node.get("required", [])) != set(properties):
            raise ValueError(f"{where}: every property must be required")
    return {k: _clean(v, where) for k, v in node.items() if k not in _DROPPED}

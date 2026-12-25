"""Safe MCP tool argument normalization before schema validation.

Some model/adapter combinations serialize a JSON object/array argument as a
JSON string (e.g. ``constraints`` or ``observations``) while the tool schema
declares an object/array. This wrapper parses ONLY strings that are valid JSON
and whose parsed value matches the declared schema type; scalar/string fields
(``js``, ``text``, ``query``, ...) are never touched, and ambiguous/non-JSON
strings are left for the normal strict validation error.

The ZCode built-in ``DeferredToolCall`` wrapper validates its outer ``input``
before any MCP server is called, so a string passed there cannot be normalized
server-side; the server instructions/tool schemas therefore avoid encouraging
that wrapper and the browser tool surface reduces the number of ad-hoc eval
calls where such serialization mistakes appear most often.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("work_researcher")


def _schema_types(schema: Any) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    types: set[str] = set()
    t = schema.get("type")
    if isinstance(t, str):
        types.add(t)
    elif isinstance(t, list):
        types.update(str(x) for x in t)
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(key) or []:
            types.update(_schema_types(branch))
    if "properties" in schema or "additionalProperties" in schema:
        types.add("object")
    if "items" in schema:
        types.add("array")
    return types


def _schema_branches(schema: Any) -> list[dict[str, Any]]:
    if not isinstance(schema, dict):
        return []
    branches = [schema]
    for key in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(key) or []:
            if isinstance(branch, dict):
                branches.extend(_schema_branches(branch))
    return branches


def _matches_parsed(parsed: Any, schema: Any) -> bool:
    types = _schema_types(schema)
    if not types:
        return True
    if isinstance(parsed, dict):
        return "object" in types
    if isinstance(parsed, list):
        return "array" in types
    if isinstance(parsed, bool):
        return "boolean" in types
    if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
        return bool(types & {"number", "integer"})
    if isinstance(parsed, str):
        return "string" in types
    return False


def normalize_value(value: Any, schema: Any, path: str, notes: list[str]) -> Any:
    schema = schema if isinstance(schema, dict) else {}
    if isinstance(value, str):
        types = _schema_types(schema)
        if types & {"object", "array"}:
            text = value.strip()
            if (text.startswith("{") and text.endswith("}")) or (
                text.startswith("[") and text.endswith("]")
            ):
                try:
                    parsed = json.loads(text)
                except (TypeError, ValueError):
                    return value
                if _matches_parsed(parsed, schema):
                    notes.append(f"parsed JSON-string {path} -> {type(parsed).__name__}")
                    return normalize_value(parsed, schema, path, notes)
                return value
        return value

    if isinstance(value, dict):
        branches = [b for b in _schema_branches(schema) if "object" in _schema_types(b)]
        props: dict[str, Any] = {}
        addl: Any = None
        for branch in branches:
            if isinstance(branch.get("properties"), dict):
                props.update(branch["properties"])
            if isinstance(branch.get("additionalProperties"), dict):
                addl = branch["additionalProperties"]
        out = {}
        for k, v in value.items():
            sub_schema = props.get(k, addl) if isinstance(props, dict) else addl
            out[k] = normalize_value(v, sub_schema, f"{path}.{k}", notes)
        return out

    if isinstance(value, list):
        item_schema = None
        for branch in _schema_branches(schema):
            if isinstance(branch.get("items"), dict):
                item_schema = branch["items"]
                break
        return [
            normalize_value(v, item_schema, f"{path}[{i}]", notes)
            for i, v in enumerate(value)
        ]
    return value


def normalize_tool_arguments(tool: Any, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Return a normalized copy of tool arguments using the tool's JSON schema."""
    if not isinstance(arguments, dict):
        return arguments if isinstance(arguments, dict) else {}
    schema = getattr(tool, "parameters", None)
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return dict(arguments)
    notes: list[str] = []
    out = {}
    for key, value in arguments.items():
        sub_schema = props.get(key)
        out[key] = normalize_value(value, sub_schema, key, notes) if sub_schema else value
    if notes:
        logger.info("Normalized tool arguments for %s: %s",
                    getattr(tool, "name", "?"), "; ".join(notes[:4]))
    return out


def install_argument_normalization(mcp: Any) -> None:
    """Wrap ToolManager.call_tool so normalization happens before validation."""
    manager = getattr(mcp, "_tool_manager", None)
    if manager is None or getattr(manager, "_wr_normalized", False):
        return
    original_call = manager.call_tool

    async def _normalized_call_tool(name, arguments, context, convert_result=False):
        tool = manager.get_tool(name)
        normalized = normalize_tool_arguments(tool, arguments) if tool is not None else arguments
        return await original_call(name, normalized, context, convert_result=convert_result)

    manager.call_tool = _normalized_call_tool
    manager._wr_normalized = True

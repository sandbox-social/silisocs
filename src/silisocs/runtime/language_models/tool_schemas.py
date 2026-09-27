"""Reading the offered tool schemas (OpenAI function format) without a model.

Scripted callers — the scripted model, ``FixedAgent``, the fake harness — answer a
tool-call spec deterministically. They ask the tools the GM actually offered what a
call needs instead of hard-coding any backend's tool or parameter names.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def tool_schema_name(schema: Mapping[str, Any]) -> str:
    """The tool name of one schema (``{"function": {"name": ...}}`` or a bare ``name``)."""
    function = schema.get("function")
    source = function if isinstance(function, Mapping) else schema
    return str(source.get("name") or "").strip()


def find_tool_schema(tools: Iterable[Mapping[str, Any]], name: str) -> Mapping[str, Any] | None:
    """The offered schema named ``name`` (exact match first, then case-insensitive)."""
    offered = [schema for schema in tools if isinstance(schema, Mapping)]
    wanted = str(name or "").strip()
    exact = next((s for s in offered if tool_schema_name(s) == wanted), None)
    return exact or next(
        (s for s in offered if tool_schema_name(s).lower() == wanted.lower()), None
    )


def required_parameters(schema: Mapping[str, Any]) -> dict[str, str | None]:
    """Required parameter name -> its declared JSON type (``None`` when untyped)."""
    function = schema.get("function")
    params = (function if isinstance(function, Mapping) else schema).get("parameters") or {}
    properties = params.get("properties") or {}
    return {
        str(name): (properties.get(name) or {}).get("type") for name in params.get("required") or []
    }


def fill_required_args(schema: Mapping[str, Any], *, text: str, target: str = "") -> dict[str, str]:
    """Arguments for every required parameter of ``schema`` a scripted caller can supply.

    A parameter NAMED like a reference (``id``, ``*_id``, ``target*`` — e.g.
    ``toot_id: str``, ``target_user``) takes ``target``, whatever its type; any
    other string (or untyped) parameter takes ``text`` (``target`` when ``text`` is
    empty); any other typed parameter takes ``target``. Parameters left without a
    value are omitted, so the backend reports the call as incomplete rather than
    receiving an invented argument.
    """
    args: dict[str, str] = {}
    for name, json_type in required_parameters(schema).items():
        if _names_a_reference(name) or json_type not in (None, "string"):
            value = target
        else:
            value = text or target
        if value:
            args[name] = value
    return args


def _names_a_reference(name: str) -> bool:
    """Whether a parameter name says it takes an id or a target, not free text."""
    lowered = name.lower()
    return lowered == "id" or lowered.endswith("_id") or lowered.startswith("target")


def first_text_call(
    tools: Iterable[Mapping[str, Any]], *, text: str
) -> tuple[str, dict[str, str]] | None:
    """The first offered tool ``text`` alone completes, with its filled arguments.

    Every required parameter must take free text (see :func:`fill_required_args`),
    so a tool needing an id or a target is skipped rather than called with an
    invented one; a tool that takes the text wins over one with no arguments.
    Which tool that is follows the catalog's order: a plumbing default, not a
    meaningful choice.
    """
    complete = [
        (tool_schema_name(schema), args)
        for schema in tools
        if len(args := fill_required_args(schema, text=text)) == len(required_parameters(schema))
    ]
    if not complete:
        return None
    return next((call for call in complete if call[1]), complete[0])

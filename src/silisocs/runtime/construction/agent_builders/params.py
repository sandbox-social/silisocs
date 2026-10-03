"""Agent parameter mapping for persona-pipeline records."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from silisocs.runtime.construction.agent_builders.common import (
    coerce_text,
    derive_name,
    extract_path,
    normalize_memories,
    resolve_source,
)

# Spec-params directive naming the params a class receives only if its constructor
# declares them: what the builder fills in for EVERY class (persona defaults, shared
# field maps, framework fields). Keys a class's own ``params``/``field_map`` name are
# not listed, so the class must accept them and a typo fails at build. Stripped before
# construction, like ``model``.
LENIENT_PARAMS_KEY = "lenient_params"

# Every record must supply a ``context``, so naming it in a class's own config meets the
# builder's requirement rather than choosing a constructor param: a class with no use
# for a persona (``FixedAgent``) must still be buildable from the pipeline.
_REQUIRED_RECORD_FIELDS = frozenset({"context"})


def mark_lenient_params(params: dict[str, Any], own_keys: set[str]) -> None:
    """Record every param except ``name`` and the class's ``own_keys`` as lenient."""
    strict = own_keys - _REQUIRED_RECORD_FIELDS
    lenient = set(params) - strict - {"name", "model", LENIENT_PARAMS_KEY}
    params[LENIENT_PARAMS_KEY] = sorted(lenient)


def build_agent_params(
    record: dict,
    idx: int,
    class_name: str,
    field_map: dict,
    default_params: dict,
    class_params: dict,
    mem_field: str | None,
    sim_role: str,
    class_path: str,
    shared: list[str],
    news_posts: dict[str, str] | None,
    class_model: Any,
    *,
    resolve_file_path: Callable[[str], Path],
    derive_name_from_context: bool = False,
    name_words: int = 2,
    name_suffix_index: int = 0,
) -> dict[str, Any]:
    """Build one runtime agent params dict from one persona record."""
    mapped = _map_record_fields(record, field_map)

    params: dict[str, Any] = {}
    params.update(default_params)
    params.update(class_params)
    params.update({k: v for k, v in mapped.items() if v is not None})

    context = coerce_text(params.get("context"))
    if not context:
        raise ValueError(
            f"Class `{class_name}` record {idx} missing `context` "
            f"(field_map.context={field_map.get('context')!r}). "
            f"Fields: {_record_fields(record)}"
        )

    name = coerce_text(params.get("name"), joiner=" ")
    if not name and derive_name_from_context:
        name = derive_name(context, words=name_words)
    if not name:
        raise ValueError(
            f"Class `{class_name}` record {idx} missing `name` "
            "(map one with field_map.name, or set derive_name_from_context: true to take "
            "it from the persona text) "
            f"(field_map.name={field_map.get('name')!r}). Fields: {_record_fields(record)}"
        )
    if name_suffix_index > 0:
        # Recycled persona pass: disambiguate the repeated name (`Alex` -> `Alex 2`).
        name = f"{name} {name_suffix_index + 1}"

    if "specific_memories" not in params and mem_field:
        params["specific_memories"] = extract_path(record, mem_field)
    params["specific_memories"] = normalize_memories(params.get("specific_memories", []))

    if news_posts is not None:
        params["posts"] = news_posts

    params["name"] = name
    params["context"] = context
    params["sim_role"] = {"name": sim_role, "module_path": class_path}
    params["style"] = coerce_text(params.get("style", ""))
    params["seed_post"] = coerce_text(params.get("seed_post", ""))
    params["bio"] = coerce_text(params.get("bio", ""))

    plan_file = str(params.get("fixed_action_plan_file", "") or "").strip()
    if plan_file:
        params["fixed_action_plan_file"] = str(resolve_file_path(plan_file))

    goal = params.get("goal")
    params["goal"] = coerce_text(goal) if goal is not None else None
    if shared:
        params["shared_memories"] = shared

    model = _agent_model(mapped.get("model"), class_model)
    if model is not None:
        params["model"] = model

    return params


# Mapped fields coerced to text; ``name`` joins list parts with spaces, the rest
# with newlines.
_TEXT_FIELDS = frozenset({"name", "context", "style", "goal", "bio", "seed_post"})


def _map_record_fields(record: dict, field_map: dict) -> dict[str, Any]:
    """Resolve each ``field_map`` target from ``record``, coercing text fields."""
    mapped: dict[str, Any] = {}
    for target, source in field_map.items():
        value = resolve_source(record, source)
        if target in _TEXT_FIELDS:
            value = coerce_text(value, joiner=" " if target == "name" else "\n")
        mapped[target] = value
    return mapped


def _record_fields(record: Any) -> str:
    """Name the record's fields for an error message (its type if not a mapping)."""
    if isinstance(record, Mapping):
        return ", ".join(sorted(str(k) for k in record))
    return type(record).__name__


def _agent_model(mapped_model: Any, class_model: Any) -> dict[str, Any] | None:
    """Return the agent's ``model`` block, or ``None`` to leave an inherited one as is.

    Per-class `model` may be a scalar name (today) or a full LLM block (dict).
    A per-agent field_map name (``mapped_model``) wins for the name but keeps the
    class block's other override fields when present.
    """
    if isinstance(class_model, dict):
        if mapped_model:
            return {**class_model, "name": str(mapped_model)}
        return dict(class_model)
    model_name = mapped_model or class_model
    return {"name": str(model_name)} if model_name else None

"""Tests for normalized runtime projection."""

from __future__ import annotations

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.configuration.projection import (
    RuntimeProjection,
    validate_resolve_tool_calling,
)


def _cfg(*, action_mode: str = "custom", tool_mode: str = "single", resolve: str = "tool_calling"):
    return OmegaConf.create(
        {
            "sim": {
                "action_mode": action_mode,
                "tool_calling": {"mode": tool_mode},
                "engine": {"step": {"built_in": "base"}},
            },
            "env": {
                "gm": {
                    "components": {"resolve": {"built_in": resolve}},
                },
            },
        }
    )


def test_runtime_projection_normalizes_modes() -> None:
    """Projection should normalize string modes to lowercase values."""
    cfg = _cfg(action_mode="Custom", tool_mode="Multi", resolve="tool_calling")
    projection = RuntimeProjection.from_cfg(cfg)
    assert projection.action_mode == "custom"
    assert projection.tool_calling_mode == "multi"
    assert projection.resolve_built_in == "tool_calling"


def test_runtime_projection_rejects_mismatched_resolver() -> None:
    """Tool-calling mode and resolver selection must stay aligned."""
    with pytest.raises(ValueError, match="Tool-calling mode must match"):
        RuntimeProjection.from_cfg(_cfg(tool_mode="single", resolve="parsed_action"))


def test_validate_resolve_tool_calling_helper() -> None:
    """The shared helper raises on mismatch and passes on aligned pairs."""
    with pytest.raises(ValueError, match="Tool-calling mode must match"):
        validate_resolve_tool_calling(
            tool_calling_mode="single", resolve_built_in="parsed_action", resolve_path="p"
        )
    with pytest.raises(ValueError, match="Tool-calling mode must match"):
        validate_resolve_tool_calling(
            tool_calling_mode="none", resolve_built_in="tool_calling", resolve_path="p"
        )
    validate_resolve_tool_calling(
        tool_calling_mode="single", resolve_built_in="tool_calling", resolve_path="p"
    )
    validate_resolve_tool_calling(
        tool_calling_mode="none", resolve_built_in="parsed_action", resolve_path="p"
    )


def test_custom_resolve_class_path_is_not_checked_against_built_in() -> None:
    """``class_path`` wins over ``built_in``: a custom resolve owns its tool-call handling."""
    cfg = _cfg(tool_mode="single", resolve="parsed_action")
    cfg.env.gm.components.resolve.class_path = "mypkg.MyToolResolve"
    assert RuntimeProjection.from_cfg(cfg).tool_calling_mode == "single"
    validate_resolve_tool_calling(
        tool_calling_mode="single",
        resolve_built_in="parsed_action",
        resolve_path="p",
        resolve_class_path="mypkg.MyToolResolve",
    )

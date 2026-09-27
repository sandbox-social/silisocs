"""Tests for normalized runtime projection."""

from __future__ import annotations

import pytest
from omegaconf import OmegaConf

from silisocs.environments.gm.components.base import ResolveComponent
from silisocs.environments.gm.components.resolve import ToolCallingResolveComponent
from silisocs.environments.gm.components.social_media.resolve import (
    ParsedActionResolveComponent,
)
from silisocs.runtime.configuration.projection import (
    RuntimeProjection,
    validate_resolve_tool_calling,
)
from silisocs.runtime.types import ActionOutput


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
            tool_calling_mode="single", resolve_class=ParsedActionResolveComponent, resolve_path="p"
        )
    with pytest.raises(ValueError, match="Tool-calling mode must match"):
        validate_resolve_tool_calling(
            tool_calling_mode="none", resolve_class=ToolCallingResolveComponent, resolve_path="p"
        )
    validate_resolve_tool_calling(
        tool_calling_mode="single", resolve_class=ToolCallingResolveComponent, resolve_path="p"
    )
    validate_resolve_tool_calling(
        tool_calling_mode="none", resolve_class=ParsedActionResolveComponent, resolve_path="p"
    )


class TextResolve(ResolveComponent):
    """A custom text resolver: declares no tool-call consumption."""

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        return ""


class ToolResolve(TextResolve):
    """A custom resolver that declares it consumes tool calls."""

    consumes_tool_calls = True


class SubclassedToolCalling(ToolCallingResolveComponent):
    """Inherits ``consumes_tool_calls`` from the built-in."""


def _custom(cfg, class_path: str):
    cfg.env.gm.components.resolve.class_path = class_path
    return cfg


def test_custom_resolve_class_path_is_checked_by_declared_capability() -> None:
    """A class_path resolve is checked by ``consumes_tool_calls``, never by its name."""
    here = __name__
    # class_path wins over built_in: a tool resolver with a text built_in named passes.
    cfg = _custom(_cfg(tool_mode="single", resolve="parsed_action"), f"{here}.ToolResolve")
    assert RuntimeProjection.from_cfg(cfg).resolve_built_in == ""
    RuntimeProjection.from_cfg(_custom(_cfg(tool_mode="multi"), f"{here}.SubclassedToolCalling"))
    RuntimeProjection.from_cfg(_custom(_cfg(tool_mode="none"), f"{here}.TextResolve"))
    with pytest.raises(ValueError, match=r"TextResolve \(consumes_tool_calls = False\)"):
        RuntimeProjection.from_cfg(_custom(_cfg(tool_mode="single"), f"{here}.TextResolve"))
    with pytest.raises(ValueError, match="ToolResolve, which consumes tool calls"):
        RuntimeProjection.from_cfg(_custom(_cfg(tool_mode="none"), f"{here}.ToolResolve"))


def test_unset_resolve_slot_uses_factory_default_for_backend() -> None:
    """An unset slot is validated as the factory default for its backend class."""
    cfg = _cfg(tool_mode="single")
    cfg.env.gm.components.resolve = {}
    cfg.env.gm.backend = {"type": "resource_market"}
    with pytest.raises(ValueError, match="GenericActionResolveComponent"):
        RuntimeProjection.from_cfg(cfg)
    cfg.env.gm.backend = {"type": "twitter_like"}
    with pytest.raises(ValueError, match="ParsedActionResolveComponent"):
        RuntimeProjection.from_cfg(cfg)
    cfg.sim.tool_calling.mode = "none"
    assert RuntimeProjection.from_cfg(cfg).resolve_built_in == "parsed_action"
    cfg.sim.action_mode = "generic"
    assert RuntimeProjection.from_cfg(cfg).resolve_built_in == "generic_action"

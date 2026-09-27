"""FixedAgent builds its own plan from the persona pipeline's ``fixed_action`` block.

The builder passes the rendered block to every class unchanged (no class-path
compare), so a FixedAgent subclass inherits the handling by construction.
"""

from __future__ import annotations

from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.agents.fixed import FixedAgent
from silisocs.runtime.class_loading import instantiate_with_supported_kwargs
from silisocs.runtime.construction.agent_builders.params import LENIENT_PARAMS_KEY
from silisocs.runtime.construction.agent_configs import build_agent_configs
from silisocs.runtime.types import ActionSpec, OutputType


class ScriptedNewsDesk(FixedAgent):
    """A FixedAgent subclass selected by class_path."""


def _tool_spec() -> ActionSpec:
    return ActionSpec(
        prompt="act",
        output_type=OutputType.TOOL_CALLS,
        extra_args={"tools": [], "tool_mode": "single"},
    )


_BLOCK: dict[str, Any] = {
    "enabled": True,
    "action_set_ref": "opening",
    "on_exhaustion": "finish",
    "actions": [{"action": "announce", "args": {"headline": "hello"}}],
}


def test_fixed_agent_builds_plan_from_the_rendered_block() -> None:
    agent = FixedAgent(name="Bot", fixed_action=_BLOCK)
    first = agent.act(_tool_spec())
    assert [(c.name, dict(c.arguments)) for c in first.tool_calls] == [
        ("announce", {"headline": "hello"})
    ]
    # on_exhaustion: finish -> FINISHED once the episode's actions run out.
    assert agent.act(_tool_spec()).tool_calls[0].name == "FINISHED"


def test_plan_sources_are_mutually_exclusive() -> None:
    with pytest.raises(ValueError, match="Provide only one of"):
        FixedAgent(
            name="Bot",
            fixed_action=_BLOCK,
            fixed_action_plan={0: [{"action_type": "announce"}]},
        )


def test_fixed_agent_subclass_gets_the_plan_through_the_pipeline() -> None:
    # Regression: the builder compared class_path to FixedAgent's exact path, so a
    # subclass received the raw block while FixedAgent got a pre-normalised plan.
    class_path = f"{__name__}.ScriptedNewsDesk"
    cfg = OmegaConf.create(
        {
            "scenario_name": "default",
            "agents": {
                "fixed_action_sets": {"inline": {"opening": {"actions": list(_BLOCK["actions"])}}},
                "persona_pipeline": {
                    "classes": {
                        "desk": {
                            "count": 1,
                            "class_path": class_path,
                            "params": {"name": "Desk", "context": "Scripted."},
                            "fixed_action": {
                                "enabled": True,
                                "action_set_ref": "opening",
                                "on_exhaustion": "finish",
                            },
                        }
                    }
                },
            },
        }
    )
    [spec] = build_agent_configs(cfg)
    assert spec.class_path == class_path
    params = {k: v for k, v in spec.params.items() if k not in {"model", LENIENT_PARAMS_KEY}}
    lenient = set(spec.params.get(LENIENT_PARAMS_KEY) or ())
    agent = instantiate_with_supported_kwargs(
        ScriptedNewsDesk, params, strict_keys=set(params) - lenient
    )
    assert agent.act(_tool_spec()).tool_calls[0].name == "announce"
    assert agent.act(_tool_spec()).tool_calls[0].name == "FINISHED"


def test_fixed_agent_has_no_unread_last_log() -> None:
    # No runtime reader existed; the bookkeeping was removed with NativeAgent's.
    assert not hasattr(FixedAgent, "get_last_log")

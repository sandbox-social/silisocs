"""Tests for GM and engine preset matrix behavior."""

from __future__ import annotations

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.construction.engines import build_engine
from silisocs.simulation_engines.base_engines import RuntimeEngine
from silisocs.simulation_engines.policies.steps import BaseStepStrategy, FlowStepStrategy


def _cfg(engine_preset: str):
    step_built_in = "base"
    if engine_preset == "flow":
        step_built_in = "flow"
    if engine_preset == "multi_gm":
        step_built_in = "multi_gm"
    return OmegaConf.create(
        {
            "sim": {
                "engine": {
                    "step": {
                        "built_in": step_built_in,
                        "params": {"flow_order": ["fixed_pre", "default"]},
                    },
                    "turn_policy": {"built_in": "single_action"},
                },
            },
            "env": {
                "gm": {"class_path": "silisocs.environments.gm.game_master.ComponentGameMaster"}
            },
        }
    )


_FLOW_GM = "silisocs.environments.gm.game_master.MultiFlowGameMaster"


@pytest.mark.parametrize(
    ("preset", "gm_class_path", "strategy"),
    [
        ("base", None, BaseStepStrategy),
        ("flow", None, FlowStepStrategy),
        ("base", _FLOW_GM, BaseStepStrategy),  # flow-routed GM chosen via env.gm.class_path
    ],
    ids=["base", "flow", "flow_gm_with_base_step"],
)
def test_gm_class_and_step_preset_build_the_matching_strategy(
    preset: str, gm_class_path: str | None, strategy: type
) -> None:
    cfg = _cfg(preset)
    if gm_class_path:
        cfg.env.gm.class_path = gm_class_path

    engine = build_engine(cfg)

    assert isinstance(engine, RuntimeEngine)
    assert isinstance(engine.step_strategy, strategy)

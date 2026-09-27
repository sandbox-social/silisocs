"""A ``class_path`` step strategy is built exactly like a built-in one.

Engine-owned step params are stripped, ``flow_turn_policies`` arrives as built
``TurnPolicy`` objects, and ``flow_chains``/``seed``/``flow_order`` are injected only
where the class declares them; the user's own keys stay strict.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.exceptions import ConfigurationError
from silisocs.runtime.construction.engines import build_engine
from silisocs.simulation_engines.policies.routers import BranchSpec
from silisocs.simulation_engines.policies.steps import MultiGMStepStrategy, SequentialStepStrategy
from silisocs.simulation_engines.policies.turns import SingleActionTurnPolicy


@dataclass
class CustomMultiGM(MultiGMStepStrategy):
    label: str = "unset"


class PlainStrategy(SequentialStepStrategy):
    """Declares no constructor kwargs at all."""


def _cfg(class_path: str, params: dict) -> Any:
    base_params = {
        "flow_order": ["fixed_pre", "default"],
        "agent_to_flow": {},
        "gm_turn_policies": {"gm_a": {"built_in": "single_action"}},
        "gm_concurrency_caps": {"gm_a": 1},
    }
    return OmegaConf.create(
        {
            "seed": 7,
            "sim": {
                "engine": {
                    "turn_policy": {"built_in": "single_action"},
                    "step": {"class_path": class_path, "params": {**base_params, **params}},
                }
            },
        }
    )


def test_multi_gm_subclass_via_class_path_gets_built_policies_and_chains() -> None:
    cfg = _cfg(
        f"{__name__}.CustomMultiGM",
        {"label": "mine", "flow_turn_policies": {"review": {"built_in": "single_action"}}},
    )
    chains = {"review": ["gm_a", "gm_b"]}
    engine = build_engine(cfg, flow_chains=chains)

    strategy = engine.step_strategy
    assert isinstance(strategy, CustomMultiGM)
    assert strategy.label == "mine"
    assert isinstance(strategy.flow_turn_policies["review"], SingleActionTurnPolicy)
    assert strategy.flow_chains == chains
    assert strategy.flow_order == ("fixed_pre", "default")
    assert strategy.seed == 7
    assert engine.gm_concurrency_caps == {"gm_a": 1}


def test_class_path_strategy_without_kwargs_ignores_framework_keys() -> None:
    engine = build_engine(_cfg(f"{__name__}.PlainStrategy", {}), flow_chains={"f": ["gm_a"]})
    assert isinstance(engine.step_strategy, PlainStrategy)


def test_class_path_user_keys_stay_strict() -> None:
    with pytest.raises(ConfigurationError, match="labl"):
        build_engine(_cfg(f"{__name__}.CustomMultiGM", {"labl": "typo"}))


def test_flow_turn_policies_on_strategy_that_cannot_take_them_fails() -> None:
    cfg = _cfg(
        f"{__name__}.PlainStrategy",
        {"flow_turn_policies": {"review": {"built_in": "single_action"}}},
    )
    with pytest.raises(ValueError, match="does not take flow_turn_policies"):
        build_engine(cfg)


def test_branch_chain_needs_a_strategy_that_routes_chains() -> None:
    chains = {"f": [BranchSpec(choices=("gm_a",), router_slot={"built_in": "random"})]}
    with pytest.raises(ValueError, match="does not route by flow chain"):
        build_engine(_cfg(f"{__name__}.PlainStrategy", {}), flow_chains=chains)


def test_user_key_on_strategy_without_kwargs_fails_loudly() -> None:
    with pytest.raises(ConfigurationError, match="bogus"):
        build_engine(_cfg(f"{__name__}.PlainStrategy", {"bogus": 1}))

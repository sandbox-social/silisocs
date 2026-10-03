"""Regression tests for game-master component routing, ordering, and state.

Covers: candidate/step-aware next_acting (``fixed_order`` under per-flow selection,
mixed-flow batches, the legacy zero-argument surface), a hash-seed-independent
component order, checkpoint compatibility (legacy backend payloads, the component
no-op ``set_state`` guard, the legacy ``fixed_order`` cursor), pruning of unrouted
components, per-GM FINISHED retention for open_ended policies, and per-flow action
filters reaching harness Tool Bridges.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.environments.gm.components.base import NextActingComponent, UpdateComponent
from silisocs.environments.gm.game_master import ComponentGameMaster, MultiFlowGameMaster
from silisocs.runtime.construction.game_masters import _may_use_finish_action

_COMPONENTS = {
    "initialize": {"built_in": "none"},
    "next_acting": {"built_in": "fixed_order"},
    "action_prompt": {"built_in": "default"},
    "observe": {"built_in": "app_observation"},
    "resolve": {"built_in": "generic_action"},
    "update": {"built_in": "none"},
}


class _Agent:
    def __init__(self, name: str) -> None:
        self.name = name


def _gm(tmp_path: Any, *, cls: type = ComponentGameMaster, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "name": "g",
        "backend_config": {"backend_type": "messaging", "output_dir": str(tmp_path)},
        "components": dict(_COMPONENTS),
        "action_mode": "generic",
    }
    kwargs.update(overrides)
    return cls(**kwargs)


def _select_per_flow(gm: Any, agents: list[_Agent], tags: dict[str, str], steps: int) -> list:
    """Drive selection the way the flow/multi-GM strategies do: one call per flow."""
    acted = []
    for step in range(steps):
        gm.update(step=step, agents=agents)
        for flow in sorted(set(tags.values())):
            acted += gm.acting_agents([a for a in agents if tags[a.name] == flow])
    return acted


def test_fixed_order_visits_every_agent_under_per_flow_selection(tmp_path: Any) -> None:
    agents = [_Agent(name) for name in "abcd"]
    tags = {"a": "x", "b": "x", "c": "y", "d": "y"}
    gm = _gm(tmp_path, agents=agents, agent_flow_tags=tags)
    # One agent per step in sequence order, whichever flow's batch it is in.
    assert _select_per_flow(gm, agents, tags, steps=4) == ["a", "b", "c", "d"]


def test_fixed_order_is_absent_when_filtered_and_state_free(tmp_path: Any) -> None:
    agents = [_Agent(name) for name in "ab"]
    gm = _gm(tmp_path, agents=agents)
    gm.update(step=1, agents=agents)
    assert gm.acting_agents([agents[0]]) == []  # step 1 belongs to "b"
    assert gm.acting_agents(agents) == ["b"]
    assert gm.next_acting.get_state() == {}
    gm.set_state({"components": {"next_acting": {"idx": 7}}})  # legacy cursor accepted
    assert gm.next_acting.acting_agent_names() == ["b"]  # legacy surface agrees


def test_fixed_order_without_an_announced_step_fails_clearly(tmp_path: Any) -> None:
    # A custom engine that never calls update(step=...) must not silently select
    # sequence[0] forever.
    agents = [_Agent(name) for name in "ab"]
    with pytest.raises(RuntimeError, match=r"update\(step=\.\.\.\)"):
        _gm(tmp_path, agents=agents).acting_agents(agents)
    step_free = dict(_COMPONENTS, next_acting={"built_in": "all_agents"})
    assert _gm(tmp_path, agents=agents, components=step_free).acting_agents(agents) == [
        "a",
        "b",
    ]


class _LegacyNext(NextActingComponent):
    """A component written against the original zero-argument surface."""

    def __init__(self, **_: Any) -> None:
        super().__init__()

    def acting_agent_names(self) -> list[str]:
        return ["b", "a"]


def test_legacy_zero_argument_next_acting_still_selects(tmp_path: Any) -> None:
    components = dict(_COMPONENTS, next_acting={"class_path": f"{__name__}._LegacyNext"})
    agents = [_Agent("a"), _Agent("b")]
    gm = _gm(tmp_path, agents=agents, components=components)
    assert gm.acting_agents(agents) == ["b", "a"]


def test_mixed_flow_batch_honors_each_flows_next_acting(tmp_path: Any) -> None:
    agents = [_Agent(name) for name in "abc"]
    tags = {"a": "x", "b": "y", "c": "y"}
    components = dict(
        _COMPONENTS,
        next_acting={
            "built_in": "all_agents",
            "instances": {"order": {"built_in": "fixed_order"}},
            "flow_map": {"y": "order"},
        },
    )
    gm = _gm(
        tmp_path,
        cls=MultiFlowGameMaster,
        agents=agents,
        agent_flow_tags=tags,
        components=components,
    )
    gm.update(step=0, agents=agents)
    # "a" via all_agents (flow x); flow y's fixed_order picks step 0's agent "a",
    # which is not a y-candidate, so no y agent acts this step.
    assert gm.acting_agents(agents) == ["a"]


def test_multiflow_drops_components_no_flow_routes_to(tmp_path: Any) -> None:
    components = dict(
        _COMPONENTS,
        next_acting={
            "built_in": "all_agents",
            "instances": {"order": {"built_in": "fixed_order"}},
            "flow_map": {"default": "order"},
        },
    )
    gm = _gm(tmp_path, cls=MultiFlowGameMaster, components=components)
    assert "next_acting__order" in gm.components
    assert "next_acting" not in gm.components  # unrouted default instance


def test_component_order_does_not_depend_on_hash_seed() -> None:
    script = (
        "from silisocs.environments.gm.routing import build_flow_to_component_map\n"
        "from silisocs.environments.gm.components.roles import COMPONENT_ROLES\n"
        "comps = {r: {r: 0} for r in COMPONENT_ROLES}\n"
        "comps['update'].update({f'update__{f}': 0 for f in 'abcdef'})\n"
        "cfg = {'update': {'flow_map': {f: f'update__{f}' for f in 'abcdef'}}}\n"
        "m = build_flow_to_component_map({}, comps, cfg)\n"
        "print([rm['update'] for rm in m.values()])\n"
    )
    outputs = {
        subprocess.run(
            [sys.executable, "-c", script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(outputs) == 1


# ------------------------------------------------------------------ checkpoints


def _backend_payload(gm: Any, **extra: Any) -> dict[str, Any]:
    return {"backend_type": gm.backend_type, "state": gm.backend.get_state(), **extra}


def test_checkpoint_without_backend_class_still_resumes(tmp_path: Any) -> None:
    gm = _gm(tmp_path)
    gm.set_state({"backend": _backend_payload(gm)})  # pre-backend_class checkpoint
    with pytest.raises(ValueError, match="backend class"):
        gm.set_state({"backend": _backend_payload(gm, backend_class="x.Other")})


class _StateWithoutRestore(UpdateComponent):
    def __init__(self, **_: Any) -> None:
        super().__init__()

    def update(self, *, step: int, agents: Any, context: Any = None) -> None:
        del step, agents, context

    def get_state(self) -> dict[str, Any]:
        return {"seen": 1}


def test_component_state_without_set_state_fails_restore(tmp_path: Any) -> None:
    components = dict(_COMPONENTS, update={"class_path": f"{__name__}._StateWithoutRestore"})
    gm = _gm(tmp_path, components=components)
    with pytest.raises(ValueError, match="only inherits the no-op set_state"):
        gm.set_state(gm.get_state())


# ------------------------------------------------------------------ FINISHED


def test_open_ended_detection_covers_per_gm_flow_and_intervention_policies() -> None:
    def cfg(**extra: Any) -> Any:
        base: dict[str, Any] = {"sim": {"engine": {"turn_policy": {"built_in": "single_action"}}}}
        base["sim"]["engine"].update(extra.pop("engine", {}))
        return OmegaConf.create({**base, **extra})

    open_ended = {"built_in": "open_ended"}
    assert not _may_use_finish_action(cfg(), "g1")
    per_gm = cfg(engine={"step": {"params": {"gm_turn_policies": {"g1": open_ended}}}})
    assert _may_use_finish_action(per_gm, "g1") and not _may_use_finish_action(per_gm, "g2")
    per_flow = cfg(engine={"step": {"params": {"flow_turn_policies": {"f": open_ended}}}})
    assert _may_use_finish_action(per_flow, "g2")
    swap = {"kind": "set_turn_policy", "gm": "g2", "slot": open_ended}
    scheduled = cfg(interventions=[{"at_step": 3, "actions": [swap]}])
    assert _may_use_finish_action(scheduled, "g2") and not _may_use_finish_action(scheduled, "g1")


class _CustomFinishingPolicy:
    """A class_path multi-action policy that ends turns on FINISHED."""

    name = "custom_finishing"
    uses_finish_action = True

    def run(self, **kwargs: Any) -> str:
        return ""


class _PlainCustomPolicy:
    """A class_path policy declaring nothing: FINISHED is not kept for it."""

    name = "plain"

    def run(self, **kwargs: Any) -> str:
        return ""


def test_finish_action_detection_asks_the_policy_class() -> None:
    # Regression: only a bare built_in open_ended counted, so a custom multi-action
    # policy had FINISHED filtered out of its catalog.
    def cfg(slot: dict[str, Any]) -> Any:
        return OmegaConf.create({"sim": {"engine": {"turn_policy": slot}}})

    assert _may_use_finish_action(cfg({"class_path": f"{__name__}._CustomFinishingPolicy"}), "g")
    assert not _may_use_finish_action(cfg({"class_path": f"{__name__}._PlainCustomPolicy"}), "g")
    # class_path wins over a built_in name.
    both = {"built_in": "open_ended", "class_path": f"{__name__}._PlainCustomPolicy"}
    assert not _may_use_finish_action(cfg(both), "g")


def test_keep_finished_retains_finished_in_an_allow_list(tmp_path: Any) -> None:
    backend_config = {
        "backend_type": "messaging",
        "output_dir": str(tmp_path),
        "enabled_actions": ["SEND_MESSAGE"],
        "keep_finished": True,
    }
    gm = _gm(tmp_path, backend_config=backend_config)
    assert "FINISHED" in {action.selectable_name for action in gm.backend.actions()}


# ------------------------------------------------------------------ harness filters


class _HarnessAgent(_Agent):
    wants_tool_surface = True


@pytest.mark.parametrize("cls", [ComponentGameMaster, MultiFlowGameMaster])
def test_flow_action_filters_reach_harness_tool_bridges(tmp_path: Any, cls: type) -> None:
    agents = [_HarnessAgent("quiet"), _HarnessAgent("loud")]
    tags = {"quiet": "x", "loud": "y"}
    no_broadcast = {"x": {"excluded_actions": ["BROADCAST"]}}
    resolve: dict[str, Any] = {"built_in": "tool_calling", "params": {}}
    if cls is MultiFlowGameMaster:
        # Flow x is served by its own resolve instance; the filter must follow it.
        resolve["instances"] = {
            "strict": {"built_in": "tool_calling", "params": {"flow_action_filters": no_broadcast}}
        }
        resolve["flow_map"] = {"x": "strict"}
    else:
        resolve["params"] = {"flow_action_filters": no_broadcast}
    gm = _gm(
        tmp_path,
        cls=cls,
        agents=agents,
        agent_flow_tags=tags,
        components=dict(_COMPONENTS, resolve=resolve),
        tool_calling_mode="single",
    )

    quiet = gm.action_prompt("quiet").extra_args["tool_surface"]
    assert "BROADCAST" not in quiet.tool_names()
    assert not quiet.execute("BROADCAST", {"content": "hi"}).ok
    loud = gm.action_prompt("loud").extra_args["tool_surface"]
    assert "BROADCAST" in loud.tool_names()


class _ConstructionCountingPolicy:
    """A class_path policy whose constructor must not run at GM-config build."""

    name = "counting"
    uses_finish_action = True
    constructed = 0

    def __init__(self, *, required: int) -> None:
        type(self).constructed += 1

    def run(self, **kwargs: Any) -> str:
        return ""


def test_finish_action_detection_does_not_construct_the_policy() -> None:
    # Regression: every turn-policy slot was BUILT just to read a class-level flag,
    # running custom constructors (and their side effects) at GM-config build.
    slot = {"class_path": f"{__name__}._ConstructionCountingPolicy", "params": {"required": 1}}
    cfg = OmegaConf.create({"sim": {"engine": {"turn_policy": slot}}})
    assert _may_use_finish_action(cfg, "g")
    assert _ConstructionCountingPolicy.constructed == 0

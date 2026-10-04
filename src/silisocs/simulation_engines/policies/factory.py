"""Factories for YAML-selectable engine policies."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Mapping
from typing import Any

from omegaconf import DictConfig, OmegaConf

from silisocs.exceptions import ConfigurationError
from silisocs.runtime.class_loading import (
    build_slot,
    instantiate_with_supported_kwargs,
    load_attr,
    reject_unsupported_kwargs,
    slot_class,
    slot_parts,
    supported_kwargs,
)
from silisocs.simulation_engines.policies.autonomous import AutonomousStepStrategy
from silisocs.simulation_engines.policies.participation import (
    ActivityMarkovParticipation,
    ActivityProbabilityParticipation,
    AllParticipation,
)
from silisocs.simulation_engines.policies.probe_schedule import (
    DisabledProbeSchedulePolicy,
    FixedIntervalProbeSchedulePolicy,
    StepProbeSchedulePolicy,
)
from silisocs.simulation_engines.policies.routers import AgentChoiceRouter, RandomChoiceRouter
from silisocs.simulation_engines.policies.steps import (
    BaseStepStrategy,
    FlowStepStrategy,
    MultiGMSerialStepStrategy,
    MultiGMStagedStepStrategy,
    MultiGMStepStrategy,
    SequentialStepStrategy,
)
from silisocs.simulation_engines.policies.turns import (
    FixedCountTurnPolicy,
    OpenEndedTurnPolicy,
    SingleActionTurnPolicy,
)
from silisocs.simulation_engines.runtime_base import ProbeSchedulePolicy

_TURN_BUILT_INS = {
    "single_action": SingleActionTurnPolicy,
    "fixed_count": FixedCountTurnPolicy,
    "open_ended": OpenEndedTurnPolicy,
}

# Step built-ins (``sim.engine.step.built_in``). The multi-GM ones route by flow
# chain: ``multi_gm`` is the concurrent (independent-pipeline) traversal,
# ``multi_gm_serial`` the legacy row-major one and ``multi_gm_staged`` runs a global
# per-stage barrier. ``autonomous`` drops lockstep turns: agents free-run until an
# action budget or deadline ends the episode.
STEP_STRATEGY_BUILT_INS: Mapping[str, type[Any]] = {
    str(strategy.name): strategy
    for strategy in (
        BaseStepStrategy,
        SequentialStepStrategy,
        FlowStepStrategy,
        MultiGMStepStrategy,
        MultiGMSerialStepStrategy,
        MultiGMStagedStepStrategy,
        AutonomousStepStrategy,
    )
}


def step_strategy_class(
    slot_cfg: Mapping[str, Any] | None = None, *, config_path: str = "sim.engine.step"
) -> type[Any]:
    """Return the step-strategy class a slot selects, WITHOUT constructing it."""
    return slot_class(
        slot_cfg,
        built_ins=STEP_STRATEGY_BUILT_INS,
        base=None,
        config_path=config_path,
        default="base",
    )


_ROUTER_BUILT_INS = {
    "random": RandomChoiceRouter,
    "agent_choice": AgentChoiceRouter,
}

_PARTICIPATION_BUILT_INS = {
    "all": AllParticipation,
    "activity_probability": ActivityProbabilityParticipation,
    "activity_markov": ActivityMarkovParticipation,
}

_PROBE_BUILT_INS = {
    "step_schedule": StepProbeSchedulePolicy,
    "fixed_interval": FixedIntervalProbeSchedulePolicy,
    "disabled": DisabledProbeSchedulePolicy,
}


def policy_built_ins() -> dict[str, tuple[str, ...]]:
    """Return canonical built-in names for policy authoring surfaces."""
    catalogs: dict[str, Mapping[str, type[Any]]] = {
        "turn": _TURN_BUILT_INS,
        "router": _ROUTER_BUILT_INS,
        "participation": _PARTICIPATION_BUILT_INS,
        "probe": _PROBE_BUILT_INS,
    }
    return {role: tuple(sorted(values)) for role, values in catalogs.items()}


def turn_policy_class(
    slot_cfg: Mapping[str, Any] | None = None, *, config_path: str = "sim.engine.turn_policy"
) -> type[Any]:
    """Return the turn-policy class a slot selects, WITHOUT constructing it.

    For reading class-level declarations (e.g. ``uses_finish_action``) at config
    build time, before the engine builds the policy with its params.
    """
    return slot_class(
        slot_cfg,
        built_ins=_TURN_BUILT_INS,
        base=None,
        config_path=config_path,
        default="single_action",
    )


def build_turn_policy(
    slot_cfg: Mapping[str, Any] | None = None, *, config_path: str = "sim.engine.turn_policy"
) -> Any:
    """Build a turn policy from its slot (``config_path`` names it in errors)."""
    return build_slot(
        slot_cfg,
        built_ins=_TURN_BUILT_INS,
        base=None,
        config_path=config_path,
        default="single_action",
    )


# A router is called as ``route(agents, gms, ctx)``: those three leading parameters
# (whatever the function names them) are the engine's, never ``params``.
_ROUTE_CALL_ARITY = 3


def _check_function_router_params(
    target: Any, params: Mapping[str, Any], *, config_path: str
) -> None:
    """Refuse ``params`` a plain-function router does not declare (strict like every slot)."""
    try:
        parameters = list(inspect.signature(target).parameters.values())
    except (TypeError, ValueError):
        return  # not introspectable: the call itself validates
    positional = [
        p
        for p in parameters
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    route_args = {p.name for p in positional[:_ROUTE_CALL_ARITY]}
    shadowed = sorted(route_args & set(params))
    if shadowed:
        raise ConfigurationError(
            f"Router params at {config_path} may not set {shadowed}: the engine passes "
            "the route(agents, gms, ctx) arguments itself."
        )
    supported = supported_kwargs(target)
    reject_unsupported_kwargs(
        target,
        params,
        config_path=config_path,
        supported=None if supported is None else supported - route_args,
    )


def build_router(
    slot_cfg: Mapping[str, Any] | None = None, *, config_path: str = "flow_to_gms branch router"
) -> Any:
    """Build a branch router from a slot config (``{built_in|class_path, params}``).

    A router is any callable ``(agents, gms, ctx) -> {agent name: gm name}`` (see
    ``policies/routers.py``). ``class_path`` — the "a custom function chooses" seam —
    may point at a class (instantiated with ``params``) or a plain function (``params``,
    if any, bound as keyword arguments).
    """
    _, class_path, params = slot_parts(slot_cfg or {})
    if class_path:
        target = load_attr(class_path)
        if inspect.isclass(target):
            router: Any = instantiate_with_supported_kwargs(
                target, params, config_path=f"{config_path}.params"
            )
        elif params:
            _check_function_router_params(target, params, config_path=f"{config_path}.params")
            router = functools.partial(target, **params)
        else:
            router = target
        if not callable(router):
            raise TypeError(
                f"Router '{class_path}' must be callable "
                "((agents, gms, ctx) -> {agent name: gm name})."
            )
        return router
    return build_slot(
        slot_cfg, built_ins=_ROUTER_BUILT_INS, base=None, config_path=config_path, default="random"
    )


def build_participation_policy(
    slot_cfg: Mapping[str, Any] | None = None,
    *,
    sim_roles: Mapping[str, str] | None = None,
) -> Any:
    """Build the sim-level :class:`ParticipationPolicy` from ``sim.engine.participation``.

    ``sim_roles`` (agent name -> sim role) is a runtime kwarg: injected only when the
    resolved policy's constructor accepts it, so a custom ``class_path`` policy
    without role logic needs no extra parameters (and ``params.sim_roles`` is refused). ``null`` params are dropped before
    instantiation: switching ``built_in`` merges over the base slot's params
    (Hydra never clears sibling keys), and an explicitly-nulled leftover such as
    ``active_probability: null`` must read as "unset" for every policy.
    """
    cfg = dict(slot_cfg or {})
    cfg["params"] = {k: v for k, v in dict(cfg.get("params") or {}).items() if v is not None}
    return build_slot(
        cfg,
        built_ins=_PARTICIPATION_BUILT_INS,
        base=None,
        config_path="sim.engine.participation",
        default="all",
        runtime_kwargs={"sim_roles": dict(sim_roles or {})},
    )


def build_named_turn_policies(raw: Any, *, config_key: str, key_noun: str) -> dict[str, Any]:
    """Resolve a ``{name: turn_policy_slot}`` mapping into per-name turn policies.

    Shared by the per-flow (``flow_turn_policies``) and per-GM (``gm_turn_policies``)
    maps: each value mirrors the ``sim.engine.turn_policy`` slot shape
    (``{built_in|class_path, params}``). ``config_key``/``key_noun`` only shape the
    error text so it names the map and key kind actually being parsed. Names absent
    from the returned map fall back to the global turn policy, so an empty or
    omitted config is a pure no-op.
    """
    if raw is None:
        return {}
    if isinstance(raw, DictConfig):
        raw = OmegaConf.to_container(raw, resolve=True)
    if not isinstance(raw, Mapping):
        raise ValueError(f"sim.engine.step.params.{config_key} must be a mapping.")
    resolved: dict[str, Any] = {}
    for name, slot in raw.items():
        key = str(name).strip()
        if not key:
            raise ValueError(f"{config_key} contains an empty {key_noun} name.")
        if slot is not None and not isinstance(slot, Mapping):
            raise ValueError(
                f"{config_key}['{key}'] must be a mapping of {{built_in|class_path, params}}."
            )
        resolved[key] = build_turn_policy(
            dict(slot or {}),
            config_path=f"sim.engine.step.params.{config_key}['{key}']",
        )
    return resolved


def build_flow_turn_policies(raw: Any) -> dict[str, Any]:
    """Per-flow turn policies (``{flow_tag: slot}``); see :func:`build_named_turn_policies`."""
    return build_named_turn_policies(raw, config_key="flow_turn_policies", key_noun="flow")


def build_gm_turn_policies(raw: Any) -> dict[str, Any]:
    """Per-GM turn policies (``{gm_name: slot}``); see :func:`build_named_turn_policies`."""
    return build_named_turn_policies(raw, config_key="gm_turn_policies", key_noun="GM")


def build_gm_concurrency_caps(raw: Any) -> dict[str, int]:
    """Resolve a ``{gm_name: int}`` mapping into per-GM concurrency caps.

    Each value caps how many of that GM's agent turns run concurrently. An empty or
    omitted config is a pure no-op (the global worker limit governs everything).
    """
    if raw is None:
        return {}
    if isinstance(raw, DictConfig):
        raw = OmegaConf.to_container(raw, resolve=True)
    if not isinstance(raw, Mapping):
        raise ValueError("sim.engine.step.params.gm_concurrency_caps must be a mapping.")
    resolved: dict[str, int] = {}
    for gm, cap in raw.items():
        gm_name = str(gm).strip()
        if not gm_name:
            raise ValueError("gm_concurrency_caps contains an empty GM name.")
        try:
            value = int(cap)
        except (TypeError, ValueError):
            raise ValueError(f"gm_concurrency_caps['{gm_name}'] must be an integer >= 1") from None
        if value < 1:
            raise ValueError(f"gm_concurrency_caps['{gm_name}'] must be an integer >= 1")
        resolved[gm_name] = value
    return resolved


def build_probe_schedule_policy(slot_cfg: Mapping[str, Any] | None = None) -> ProbeSchedulePolicy:
    """Build a :class:`ProbeSchedulePolicy` from ``eval.probes.schedule`` config."""
    policy: ProbeSchedulePolicy = build_slot(
        slot_cfg,
        built_ins=_PROBE_BUILT_INS,
        base=None,
        config_path="eval.probes.schedule",
        default="step_schedule",
    )
    return policy

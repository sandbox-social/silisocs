"""Factory helpers for runtime components."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from omegaconf import DictConfig, ListConfig, OmegaConf

from silisocs.runtime.class_loading import (
    instantiate_with_supported_kwargs,
    load_class,
    reject_unsupported_kwargs,
    slot_parts,
    supported_kwargs,
)
from silisocs.runtime.configuration.validation import ENGINE_STEP_PARAM_KEYS
from silisocs.simulation_engines.base_engines import RuntimeEngine
from silisocs.simulation_engines.interventions import InterventionSchedule
from silisocs.simulation_engines.policies.factory import (
    build_flow_turn_policies,
    build_gm_concurrency_caps,
    build_gm_turn_policies,
    build_participation_policy,
    build_router,
    build_turn_policy,
)
from silisocs.simulation_engines.policies.loops import FixedStepsLoopStrategy
from silisocs.simulation_engines.policies.routers import BranchSpec
from silisocs.simulation_engines.policies.steps import (
    BaseStepStrategy,
    FlowStepStrategy,
    MultiGMSerialStepStrategy,
    MultiGMStagedStepStrategy,
    MultiGMStepStrategy,
    SequentialStepStrategy,
)

_LOGGER = logging.getLogger(__name__)


def _engine_slot(engine_cfg: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """``sim.engine.<name>`` as a slot mapping (``{}`` when unset: the built-in default)."""
    slot = engine_cfg.get(name)
    if slot is None:
        return {}
    if not isinstance(slot, Mapping):
        raise ValueError(f"sim.engine.{name} must be a mapping.")
    return slot


def _build_loop_strategy(loop_cfg: Mapping[str, Any]) -> Any:
    built_in, class_path, params = slot_parts(loop_cfg)
    built_in = built_in or "fixed_steps"
    strategy_cls = load_class(class_path) if class_path else _LOOP_STRATEGIES.get(built_in)
    if strategy_cls is None:
        raise ValueError(f"Unknown sim.engine.loop.built_in='{built_in}'.")
    return instantiate_with_supported_kwargs(
        strategy_cls, params, config_path="sim.engine.loop.params"
    )


_LOOP_STRATEGIES: dict[str, type[Any]] = {
    str(FixedStepsLoopStrategy.name): FixedStepsLoopStrategy,
}


# Step built-ins. The multi-GM ones route by flow chain: the default ``multi_gm``
# is the concurrent (independent-pipeline) traversal; ``multi_gm_serial`` is the
# legacy row-major one and ``multi_gm_staged`` runs a global per-stage barrier
# (column-major, supports empty/idle slots).
_STEP_STRATEGY_TYPES: tuple[type[Any], ...] = (
    BaseStepStrategy,
    SequentialStepStrategy,
    FlowStepStrategy,
    MultiGMStepStrategy,
    MultiGMSerialStepStrategy,
    MultiGMStagedStepStrategy,
)
_STEP_STRATEGIES: dict[str, type[Any]] = {
    str(strategy.name): strategy for strategy in _STEP_STRATEGY_TYPES
}


def engine_strategy_built_ins() -> dict[str, tuple[str, ...]]:
    """Return canonical loop and step strategy names for visual composers."""
    return {
        "loop": tuple(_LOOP_STRATEGIES),
        "step": tuple(_STEP_STRATEGIES),
    }


def _chains_have_branch(chains: Mapping[str, Any]) -> bool:
    return any(isinstance(entry, BranchSpec) for chain in chains.values() for entry in chain)


def _prepare_branch_chains(
    chains: Mapping[str, Any], *, flow_order: tuple[str, ...], allow_branches: bool
) -> dict[str, list[Any]]:
    """Build each branch node's router and validate its placement.

    A branch is only meaningful under a multi-GM step strategy, so a branch reached
    with ``allow_branches=False`` is rejected. A branch may not sit in a ``flow_order``
    (serial-prefix) flow — the prefix must stay deterministic. The router slot (config)
    is turned into a callable here; the step strategy runs it when the flow's chain
    reaches the branch stage.
    """
    listed = {str(flow).strip() for flow in flow_order}
    prepared: dict[str, list[Any]] = {}
    for flow, chain in chains.items():
        new_chain: list[Any] = []
        for entry in chain:
            if isinstance(entry, BranchSpec):
                if not allow_branches:
                    raise ValueError(
                        f"flow_to_gms['{flow}'] uses a branch node, which requires a "
                        "multi_gm* step strategy (sim.engine.step.built_in)."
                    )
                if flow in listed:
                    raise ValueError(
                        f"flow '{flow}' is listed in flow_order and cannot contain a branch; "
                        "the serial prefix must be deterministic."
                    )
                # Config -> callable router; the step strategy runs it at the branch
                # stage (after earlier hops drain) under any multi_gm* traversal.
                router = build_router(entry.router_slot)
                new_chain.append(replace(entry, router=router))
            else:
                new_chain.append(entry)
        prepared[flow] = new_chain
    return prepared


def _step_strategy_class(built_in: str, class_path: str) -> type[Any]:
    if class_path:
        return load_class(class_path, what="step strategy")
    strategy_cls = _STEP_STRATEGIES.get(built_in or "base")
    if strategy_cls is None:
        raise ValueError(f"Unknown sim.engine.step.built_in='{built_in}'.")
    return strategy_cls


def _build_step_strategy(
    step_cfg: Mapping[str, Any],
    flow_chains: Mapping[str, Any] | None = None,
    seed: int = 0,
) -> Any:
    """Build the step strategy; built-in and ``class_path`` strategies share one path.

    The engine-level step params (``agent_to_flow``, ``gm_turn_policies``,
    ``gm_concurrency_caps``) are consumed by :func:`build_engine`, never passed here.
    ``flow_order`` is resolved and ``flow_turn_policies`` built; they, the resolved
    ``flow_chains``, and the run ``seed`` are injected only where the strategy's
    constructor declares them. Every other ``params`` key is the user's and strict.
    """
    built_in, class_path, params = slot_parts(step_cfg)
    _reject_retired_chain_execution(params)
    strategy_cls = _step_strategy_class(built_in, class_path)
    declared = supported_kwargs(strategy_cls)
    routes_chains = declared is None or "flow_chains" in declared
    chains = dict(flow_chains or {})
    name = class_path or built_in or "base"
    if _chains_have_branch(chains) and not routes_chains:
        raise ValueError(
            "A branch node in env.gm_orchestration.flow_bindings.flow_to_gms requires a "
            f"multi_gm* step strategy; sim.engine.step {name!r} does not route by flow chain."
        )
    takes_policies = declared is None or "flow_turn_policies" in declared
    if params.get("flow_turn_policies") and not takes_policies:
        raise ValueError(
            "sim.engine.step.params.flow_turn_policies is set but the step strategy "
            f"{name!r} does not take flow_turn_policies (it does not group agents by flow), "
            "so it would be ignored. Use built_in 'flow' or a 'multi_gm' strategy."
        )
    if strategy_cls is BaseStepStrategy:
        return None  # the engine's own default
    if routes_chains and declared is not None and not chains:
        _LOGGER.warning(
            "sim.engine.step %r is a multi-GM routing strategy but no flow chains were "
            "resolved (env.gm_orchestration.flow_bindings.flow_to_gms is empty/unset); "
            "every flow will route to the default game master only.",
            name,
        )
    flow_order = _resolve_flow_order(params)
    user_params = {key: value for key, value in params.items() if key not in ENGINE_STEP_PARAM_KEYS}
    injected = {
        "flow_order": flow_order,
        "flow_turn_policies": build_flow_turn_policies(params.get("flow_turn_policies")),
        "flow_chains": _prepare_branch_chains(chains, flow_order=flow_order, allow_branches=True),
        "seed": seed,
    }
    kwargs = {**injected, **user_params}
    if declared is not None:
        config_path = "sim.engine.step.params"
        reject_unsupported_kwargs(
            strategy_cls, user_params, config_path=config_path, supported=declared
        )
        kwargs = {key: value for key, value in kwargs.items() if key in declared}
    return instantiate_with_supported_kwargs(
        strategy_cls,
        kwargs,
        strict_keys=user_params.keys(),
        config_path="sim.engine.step.params",
    )


_DEFAULT_FLOW_ORDER: tuple[str, ...] = ("fixed_pre", "default")


def _resolve_flow_order(params: Mapping[str, Any]) -> tuple[str, ...]:
    """Resolve ``sim.engine.step.params.flow_order``, honoring an explicit ``[]``.

    An ABSENT ``flow_order`` gets the documented default serial prefix. An
    explicitly empty list means "no serial prefix" (docs/configuration.md) and must
    be preserved: collapsing it back to the default silently reintroduces a
    barrier the scenario deliberately removed.
    """
    if params.get("flow_order") is None:
        return _DEFAULT_FLOW_ORDER
    flow_order = params["flow_order"]
    if isinstance(flow_order, str) or not isinstance(flow_order, (list, tuple, ListConfig)):
        raise ValueError(
            "sim.engine.step.params.flow_order must be a list of flow names "
            f"(use [] for no serial prefix); got {type(flow_order).__name__}."
        )
    return tuple(str(item) for item in flow_order)


def _reject_retired_chain_execution(params: Mapping[str, Any]) -> None:
    """Fail loudly if a config still sets the removed ``chain_execution`` knob.

    ``chain_execution`` was replaced by dedicated step strategies; a stale config
    that still sets it would otherwise be silently ignored and change scheduling.
    """
    if "chain_execution" in params:
        raise ValueError(
            "sim.engine.step.params.chain_execution has been removed. Select the "
            "traversal via sim.engine.step.built_in instead: 'multi_gm' (concurrent, "
            "the default), 'multi_gm_serial' (legacy flow-by-flow), or 'multi_gm_staged' "
            "(global per-stage barrier)."
        )


def build_engine(
    cfg: DictConfig,
    flow_chains: Mapping[str, Any] | None = None,
    sim_roles: Mapping[str, str] | None = None,
):
    """Build runtime engine from strategy-based config.

    ``flow_chains`` is the resolved flow -> GM-sequence routing topology (engine
    config) handed to a multi-GM step strategy; callers source it via
    ``game_masters.resolve_flow_chains(cfg)``. When omitted it defaults to empty,
    which is correct for base/sequential/flow modes; a ``multi_gm*`` strategy built
    without chains logs a warning and routes every flow to the default game master.

    ``sim_roles`` (agent name -> sim role) parameterizes role-conditioned
    participation policies (``sim.engine.participation``); it is injected only when
    the resolved policy's constructor accepts it.
    """
    raw_engine_cfg = getattr(cfg.sim, "engine", object())
    if isinstance(raw_engine_cfg, DictConfig):
        materialized = OmegaConf.to_container(raw_engine_cfg, resolve=True)
        if not isinstance(materialized, Mapping):
            raise ValueError("`sim.engine` must resolve to a mapping.")
        engine_cfg = dict(cast(Mapping[str, Any], materialized))
    elif isinstance(raw_engine_cfg, Mapping):
        engine_cfg = dict(cast(Mapping[str, Any], raw_engine_cfg))
    else:
        raise ValueError("`sim.engine` must be a mapping.")

    class_path = str(engine_cfg.get("class_path") or "").strip()
    loop_cfg = _engine_slot(engine_cfg, "loop")
    step_cfg = _engine_slot(engine_cfg, "step")
    _, _, step_params = slot_parts(step_cfg)
    turn_policy = build_turn_policy(_engine_slot(engine_cfg, "turn_policy"))
    # Turn executor: threads (default) or asyncio; value validated by the engine.
    executor = str(engine_cfg.get("executor") or "threads")
    # Branch routers and participation policies derive replay-stable per-agent
    # decisions from the run seed.
    seed = int(OmegaConf.select(cfg, "seed", default=0) or 0)
    participation = build_participation_policy(
        _engine_slot(engine_cfg, "participation"), sim_roles=sim_roles
    )
    # Optional top-level ``interventions`` schedule (empty/absent = no-op).
    interventions = InterventionSchedule.parse(cfg, sim_roles=sim_roles)

    engine_params = dict(engine_cfg.get("params") or {})
    if class_path:
        cls = load_class(class_path)
        # User params are strict (an unknown key fails at build); the standard
        # kwargs are injected only where the custom engine declares them.
        return instantiate_with_supported_kwargs(
            cls,
            {
                **engine_params,
                "config": cfg,
                "loop_strategy": _build_loop_strategy(loop_cfg),
                "step_strategy": _build_step_strategy(step_cfg, flow_chains, seed),
                "turn_policy": turn_policy,
                "gm_turn_policies": build_gm_turn_policies(step_params.get("gm_turn_policies")),
                "gm_concurrency_caps": build_gm_concurrency_caps(
                    step_params.get("gm_concurrency_caps")
                ),
                "participation": participation,
                "interventions": interventions,
                "seed": seed,
                "executor": executor,
            },
            strict_keys=engine_params.keys(),
            config_path="sim.engine.params",
        )
    if engine_params:
        raise ValueError(
            f"sim.engine.params {sorted(engine_params)} is only for a custom engine "
            "(sim.engine.class_path); the built-in engine takes no params."
        )

    # One engine; the traversal is chosen entirely by the step strategy.
    # ``_build_step_strategy`` resolves base/sequential/flow/multi_gm* (and any custom
    # ``class_path``) and rejects the retired ``chain_execution`` knob; ``base`` yields
    # None, so the engine falls back to its default ``BaseStepStrategy``.
    return RuntimeEngine(
        config=cfg,
        loop_strategy=_build_loop_strategy(loop_cfg),
        step_strategy=_build_step_strategy(step_cfg, flow_chains, seed),
        turn_policy=turn_policy,
        gm_turn_policies=build_gm_turn_policies(step_params.get("gm_turn_policies")),
        gm_concurrency_caps=build_gm_concurrency_caps(step_params.get("gm_concurrency_caps")),
        participation=participation,
        interventions=interventions,
        seed=seed,
        executor=executor,
    )

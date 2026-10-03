"""Scheduling interventions: retune a flow's turn policy or a branch router."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    register_intervention,
    resolve_gm,
    step_strategy_setter,
    validate_flow_target,
    validate_gm_target,
)
from silisocs.simulation_engines.policies.factory import build_router, build_turn_policy


@register_intervention
class _SetTurnPolicy(InterventionHandler):
    """Swap a turn policy mid-run: global, per-flow, or per-GM.

    Turn policies are config-only objects (no episodic state, no checkpoint
    footprint), so rebuilding one from its ``slot`` and re-pointing the map the
    scheduler reads per batch is replay-safe — the same move ``set_participation``
    makes. Scope is at most one of ``flow`` or ``gm``; with neither, the global
    default is swapped. Batch-time precedence is unchanged: per-flow > per-GM >
    global.
    """

    kind = "set_turn_policy"
    persistent = True
    allowed_keys = frozenset({"slot", "flow", "gm"})

    def turn_policy_slot(self, action: Mapping[str, Any], gm_name: str) -> Any:
        return action.get("slot") if action.get("gm") in (None, gm_name) else None

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not isinstance(action.get("slot"), Mapping):
            raise ValueError(
                "set_turn_policy requires a 'slot' mapping ({built_in|class_path, params})."
            )
        if action.get("flow") is not None and action.get("gm") is not None:
            raise ValueError("set_turn_policy accepts at most one of 'flow' or 'gm'.")
        if action.get("gm") is not None:
            validate_gm_target(action, gm_names)
        validate_flow_target(action, flow_names)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        policy = build_turn_policy(dict(action["slot"]), config_path=f"{ctx.config_path}.slot")
        flow = action.get("flow")
        if flow is not None:
            set_flow_turn_policy = step_strategy_setter(
                ctx,
                "set_flow_turn_policy",
                kind=self.kind,
                needs="'flow' scope needs a flow-aware step strategy: flow or multi_gm*",
            )
            set_flow_turn_policy(str(flow).strip(), policy)
        elif action.get("gm") is not None:
            ctx.engine.gm_turn_policies[str(resolve_gm(action, ctx).name)] = policy
        else:
            ctx.engine.turn_policy = policy


@register_intervention
class _SetRouter(InterventionHandler):
    """Swap the router at a flow's branch node mid-run.

    A branch router is a stateless plain callable built from a ``{built_in|
    class_path, params}`` slot (see ``policies/routers.py``), so rebuilding it and
    re-pointing the frozen ``BranchSpec`` in the step strategy's ``flow_chains`` is
    replay-safe — the same move ``set_turn_policy`` makes for turn policies. Only
    meaningful under a ``multi_gm*`` step strategy whose chain for ``flow`` contains
    a branch (there is at most one, so ``flow`` identifies it unambiguously). The
    swap re-reads at the next step's branch stage (``_branch_hop``).
    """

    kind = "set_router"
    persistent = True
    allowed_keys = frozenset({"slot", "flow"})

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not isinstance(action.get("slot"), Mapping):
            raise ValueError(
                "set_router requires a 'slot' mapping ({built_in|class_path, params})."
            )
        if not str(action.get("flow") or "").strip():
            raise ValueError(
                "set_router requires a non-empty 'flow' (the branch flow to re-point)."
            )
        validate_flow_target(action, flow_names)

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        set_branch_router = step_strategy_setter(
            ctx, "set_branch_router", kind=self.kind, needs="branches need a multi_gm* strategy"
        )
        router = build_router(dict(action["slot"]), config_path=f"{ctx.config_path}.slot")
        set_branch_router(str(action["flow"]).strip(), router)

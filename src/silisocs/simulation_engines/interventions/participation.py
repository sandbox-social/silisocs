"""Participation interventions: swap the activity policy, ban and unban agents.

Bans are a participation wrapper, not a roster mutation: a banned agent still
exists in the world, it just stops being scheduled.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    register_intervention,
    require_name_list,
)
from silisocs.simulation_engines.policies.factory import build_participation_policy
from silisocs.simulation_engines.policies.participation import ParticipationPolicy


class BanFilterParticipation(ParticipationPolicy):
    """Wraps a participation policy, additionally excluding a fixed ban set.

    Composing (rather than replacing) the underlying policy is what lets
    ``set_participation`` and ``ban_agents`` interventions coexist: a ban keeps
    whatever activity model is active and just removes the banned names from its
    output. An emptied ban set is unwrapped back to the inner policy.
    """

    name = "ban_filter"

    def __init__(self, inner: Any, banned: Collection[str] = ()) -> None:
        self.inner = inner
        self.banned: set[str] = {str(n) for n in banned}

    def participating_agents(
        self, *, agent_names: Sequence[str], step_index: int, seed: int
    ) -> list[str]:
        base = (
            self.inner.participating_agents(
                agent_names=agent_names, step_index=step_index, seed=seed
            )
            if self.inner is not None
            else list(agent_names)
        )
        if not self.banned:
            return base
        return [name for name in base if name not in self.banned]


def _ensure_ban_wrapper(engine: Any) -> BanFilterParticipation:
    current = engine.participation
    if isinstance(current, BanFilterParticipation):
        return current
    wrapper = BanFilterParticipation(current)
    engine.participation = wrapper
    return wrapper


@register_intervention
class _SetParticipation(InterventionHandler):
    kind = "set_participation"
    persistent = True
    allowed_keys = frozenset({"slot"})

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        if not isinstance(action.get("slot"), Mapping):
            raise ValueError(
                "set_participation requires a 'slot' mapping ({built_in|class_path, params})."
            )

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        policy = build_participation_policy(dict(action["slot"]), sim_roles=ctx.sim_roles)
        current = ctx.engine.participation
        if isinstance(current, BanFilterParticipation):
            current.inner = policy  # keep the ban wrapper on top of the new policy
        else:
            ctx.engine.participation = policy


@register_intervention
class _BanAgents(InterventionHandler):
    kind = "ban_agents"
    persistent = True
    agent_keys = ("agents",)

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        require_name_list(action, "agents", "ban_agents")

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        _ensure_ban_wrapper(ctx.engine).banned.update(str(n) for n in action["agents"])


@register_intervention
class _UnbanAgents(InterventionHandler):
    kind = "unban_agents"
    persistent = True
    agent_keys = ("agents",)

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        require_name_list(action, "agents", "unban_agents")

    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        current = ctx.engine.participation
        if isinstance(current, BanFilterParticipation):
            current.banned.difference_update(str(n) for n in action["agents"])
            if not current.banned:
                ctx.engine.participation = current.inner  # unwrap when empty

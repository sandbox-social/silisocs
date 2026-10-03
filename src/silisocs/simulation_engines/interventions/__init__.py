"""Declarative mid-run interventions.

An optional top-level ``interventions`` schedule fires actions at step
boundaries (after probes, before the step runs), so a config can express a
controlled experiment — swap the participation policy or recommender, ban
agents, inject a post or broadcast an observation — without a manual
checkpoint / edit / resume cycle.

Two action classes, distinguished by ``persistent``:

* **Persistent state-setters** (``set_participation`` / ``ban_agents`` /
  ``unban_agents`` / ``set_component_params`` / ``set_recsys`` /
  ``set_turn_policy`` / ``set_router`` / ``swap_component``) mutate live
  engine/component state that checkpoints do NOT capture, so on resume they are
  REPLAYED for every ``at_step < start_step``.
* **One-shot events** (``inject_action`` / ``inject_post`` /
  ``broadcast_observation``) land in checkpointed backend/agent state, so they
  fire only when ``step == at_step`` during the live loop and are never
  replayed.

Fired-ness is therefore a pure function of ``(schedule, step)`` — no per-run
"fired set" to persist and no checkpoint schema change. Custom kinds
(``kind: custom``, ``class_path`` to an :class:`InterventionHandler` subclass)
declare their own ``persistent`` flag and follow the same rules.
"""

from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    apply_component_params,
    register_intervention,
    registered_intervention_kinds,
    require_name_list,
    resolve_gm,
    step_strategy_setter,
    validate_flow_target,
    validate_gm_target,
)
from silisocs.simulation_engines.interventions.participation import BanFilterParticipation
from silisocs.simulation_engines.interventions.schedule import (
    InterventionSchedule,
    validate_interventions,
)

__all__ = [
    "BanFilterParticipation",
    "InterventionContext",
    "InterventionHandler",
    "InterventionSchedule",
    "apply_component_params",
    "register_intervention",
    "registered_intervention_kinds",
    "require_name_list",
    "resolve_gm",
    "step_strategy_setter",
    "validate_flow_target",
    "validate_gm_target",
    "validate_interventions",
]

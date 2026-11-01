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

A run under the ``control_file`` controller also takes live requests (one action
each, sent with ``control.write_intervention_request``), applied at its next
episode boundary and recorded in ``live_interventions.jsonl``; the record joins the
schedule, so a resume replays them like configured actions.

Fired-ness is therefore a pure function of ``(schedule + record, step)`` — no per-run
"fired set" to persist and no checkpoint schema change. Custom kinds
(``kind: custom``, ``class_path`` to an :class:`InterventionHandler` subclass)
declare their own ``persistent`` flag and follow the same rules.
"""

from typing import Any

from silisocs.simulation_engines.interventions.base import (
    InterventionContext,
    InterventionHandler,
    apply_component_params,
    register_intervention,
    registered_handler,
    registered_intervention_kinds,
    require_name_list,
    resolve_gm,
    step_strategy_setter,
    validate_flow_target,
    validate_gm_target,
)
from silisocs.simulation_engines.interventions.participation import BanFilterParticipation
from silisocs.simulation_engines.interventions.schedule import (
    LIVE_REJECTED_COUNTER,
    InterventionSchedule,
    validate_intervention_action,
    validate_interventions,
)


def intervention_templates() -> dict[str, dict[str, Any]]:
    """Per registered kind: a skeleton action, whether it persists, and a one-line summary.

    The skeleton names every key the kind reads (``None`` to fill in), so a form
    can offer it without knowing any kind.
    """
    templates: dict[str, dict[str, Any]] = {}
    for kind in registered_intervention_kinds():
        handler = registered_handler(kind)
        assert handler is not None
        keys = sorted({*handler.allowed_keys, *handler.agent_keys, *handler.account_keys})
        doc = (type(handler).__doc__ or "").strip()
        templates[kind] = {
            "action": {"kind": kind, **dict.fromkeys(keys)},
            "persistent": bool(handler.persistent),
            "summary": doc.splitlines()[0] if doc else "",
        }
    return templates


__all__ = [
    "LIVE_REJECTED_COUNTER",
    "BanFilterParticipation",
    "InterventionContext",
    "InterventionHandler",
    "InterventionSchedule",
    "apply_component_params",
    "intervention_templates",
    "register_intervention",
    "registered_intervention_kinds",
    "require_name_list",
    "resolve_gm",
    "step_strategy_setter",
    "validate_flow_target",
    "validate_gm_target",
    "validate_intervention_action",
    "validate_interventions",
]

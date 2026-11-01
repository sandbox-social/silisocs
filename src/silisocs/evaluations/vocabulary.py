"""Run-health counters and run statuses, plus the import home of event semantics.

Event semantics — the open action tags and semantic fields a backend uses to
describe its own actions — live in the environments layer
(:mod:`silisocs.environments.backends.event_semantics`) because backends DECLARE
them; they are re-exported here for readers above that layer, so the dependency
stays one-directional (evaluations/analysis -> environments).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from silisocs.environments.backends.event_semantics import (
    EventSemantics,
    declared_event_semantics,
    derive_event_semantics,
    event_semantics_for,
    merge_event_semantics,
    parse_event_semantics,
    register_event_semantics,
    resolve_event_semantics,
)


class RunStatus(StrEnum):
    """The ``status`` a run records in ``run_manifest.json`` (and ``run_events.jsonl``).

    ``RUNNING`` is the provisional status written at launch; the others are the
    terminal outcomes the session records on exit. ``STOPPED`` is a run ended early
    at an episode boundary by interactive control (Studio, the control file): it
    ended cleanly but did not run its configured steps, so it is not ``SUCCESS``.
    Readers compare against these members (``RunArtifact.is_complete``) instead of
    guessing string spellings.
    """

    RUNNING = "running"
    SUCCESS = "success"
    STOPPED = "stopped"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


# Degraded-run counters, in one place: incremented during the run through
# ``SimMetricsCollector.increment_counter``, warned about at run end
# (``run_record.warn_degraded_health``), written to ``run_manifest.json`` under
# ``health``, and read back by ``RunArtifact.health``. Registering a counter here is
# what makes it visible on all of those surfaces.
#
# A counter records something the run SURVIVED — an isolated agent turn, one failed
# tool call, one routing call that fell back. Anything a run cannot legitimately
# continue past raises instead of being counted.
_HEALTH_COUNTER_REGISTRY: dict[str, str] = {
    "agent_turn_failures": "agent turns raised an exception",
    "action_parse_failures": "agent actions were dropped as unparseable",
    "action_argument_coercion_failures": (
        "action arguments did not match their declared parameter type and were "
        "passed through as raw strings (the action still ran)"
    ),
    "action_flow_filtered": "agent actions were refused by their flow's action filter",
    "action_invalid_targets": "agent actions referenced invalid target ids",
    "backend_action_errors": "backend actions raised unexpected exceptions",
    "exposure_log_failures": "exposure rows could not be written to exposure_events.jsonl",
    "harness_tool_failures": "harness tool calls failed",
    "live_interventions_rejected": (
        "live intervention requests were refused or discarded (the run continued)"
    ),
    "probe_failures": "probe questions raised and were logged without an answer",
    "recsys_update_failures": "scheduled recommendation updates failed",
    "routing_fallbacks": "branch routing calls fell back to a default choice",
    "structured_output_downgrades": (
        "models whose provider rejected json_schema structured output and fell back "
        "to json_object mode"
    ),
}
# A LIVE read-only view: registrations made before a run's end are visible to
# every consumer (degraded warning, manifest health block, RunArtifact.health)
# without any of them re-importing. Consumers must iterate this at use time,
# never snapshot it at import.
HEALTH_COUNTERS: Mapping[str, str] = MappingProxyType(_HEALTH_COUNTER_REGISTRY)


def register_health_counter(name: str, description: str) -> None:
    """Register a custom degraded-run counter (mirrors ``register_event_semantics``).

    A registered counter joins the built-ins on every health surface: increment
    it with ``SimMetricsCollector.get().increment_counter(name)`` and it shows
    up in the run-end degraded warning, ``run_manifest.json``'s ``health``
    block, and ``RunArtifact.health``. Re-registering an existing name with a
    different description is a conflict and raises.
    """
    key = str(name).strip()
    if not key:
        raise ValueError("Health counter name must be a non-empty string.")
    existing = _HEALTH_COUNTER_REGISTRY.get(key)
    if existing is not None and existing != description:
        raise ValueError(
            f"Health counter {key!r} is already registered as {existing!r}; "
            "pick a distinct name for a distinct signal."
        )
    _HEALTH_COUNTER_REGISTRY[key] = str(description)


__all__ = [
    "HEALTH_COUNTERS",
    "EventSemantics",
    "RunStatus",
    "declared_event_semantics",
    "derive_event_semantics",
    "event_semantics_for",
    "merge_event_semantics",
    "parse_event_semantics",
    "register_event_semantics",
    "register_health_counter",
    "resolve_event_semantics",
]

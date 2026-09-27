"""Helpers shared by the built-in panel modules."""

from __future__ import annotations

from typing import Any

from silisocs.evaluations.run_artifact import RunArtifact
from silisocs.evaluations.vocabulary import EventSemantics


def _artifact_cache(artifact: Any) -> dict[Any, Any]:
    """Return a per-artifact memo dict for run-constant derived tables.

    Falls back to a throwaway dict if the artifact rejects the attribute.
    """
    cache = getattr(artifact, "_panel_capability_cache", None)
    if isinstance(cache, dict):
        return cache
    cache = {}
    try:
        object.__setattr__(artifact, "_panel_capability_cache", cache)
    except (AttributeError, TypeError):
        return {}
    return cache


def episode_of(row: dict[str, Any]) -> int:
    """Return an event row's episode index, or zero when invalid."""
    value = row.get("episode", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def backend_types(artifact: Any) -> list[str]:
    """Return the run's distinct backend types (see ``RunArtifact.backend_types``)."""
    return list(artifact.backend_types) if isinstance(artifact, RunArtifact) else []


def backend_type_for_event(row: dict[str, Any], artifact: Any) -> str:
    """Return the backend type stamped on an event row."""
    del artifact
    return str(row.get("backend_type") or "").strip()


def semantics_for_backend(artifact: Any, backend_type: str) -> EventSemantics:
    """Resolve one backend type's semantics through ``RunArtifact.semantics_for``."""
    if not backend_type or not isinstance(artifact, RunArtifact):
        return EventSemantics()
    return artifact.semantics_for("", backend_type=backend_type)


def event_semantics_for_event(row: dict[str, Any], artifact: Any) -> EventSemantics:
    """Resolve an event row's semantics (by its GM) through ``RunArtifact.semantics_for``."""
    if not isinstance(artifact, RunArtifact):
        return EventSemantics()
    return artifact.semantics_for_event(row)


def run_semantic_roles(artifact: Any) -> frozenset[str]:
    """Every semantic role the run's backends can actually populate.

    This is the run's capability set: a panel names the roles it needs and is
    shown only when some backend here declares one of them, which is how a market
    run never renders a follow graph and a social run never renders a ledger.
    """
    if not isinstance(artifact, RunArtifact):
        return frozenset()
    roles: set[str] = set()
    for game_master in artifact.game_masters:
        semantics = artifact.semantics_for(game_master.name)
        roles.update(role for role, labels in semantics.roles.items() if labels)
    return frozenset(roles)


def run_has_tags(artifact: Any) -> bool:
    """Whether any backend in the run declares action tags or semantic roles."""
    return bool(run_semantic_roles(artifact))

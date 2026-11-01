"""Helpers shared by the built-in panel modules."""

from __future__ import annotations

from typing import Any

from silisocs.analysis.inputs import backend_choices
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


def in_backend(backend_type: str, space: str, wanted: str) -> bool:
    """Whether an event of ``backend_type`` in id space ``space`` is in Environment ``wanted``.

    ``wanted`` is a backend type or a run-record name (see :func:`backend_choices`);
    empty means every backend.
    """
    return not wanted or wanted in (backend_type, space)


def environment_of(artifact: Any, backend_type: str, space: str) -> str:
    """Return the Environment an event belongs to, as :func:`backend_choices` names it."""
    cache = _artifact_cache(artifact)
    by_name = cache.get("environments_by_name")
    if by_name is None:
        by_name = cache["environments_by_name"] = bool(
            set(backend_choices(artifact)) - set(backend_types(artifact))
        )
    return space if by_name and space else backend_type


def backend_type_for_event(row: dict[str, Any], artifact: Any) -> str:
    """Return the backend type stamped on an event row."""
    del artifact
    return str(row.get("backend_type") or "").strip()


def semantics_for_backend(artifact: Any, backend: str) -> EventSemantics:
    """Resolve one backend's semantics (a type, or a run-record name) via ``semantics_for``."""
    if not backend or not isinstance(artifact, RunArtifact):
        return EventSemantics()
    if artifact.game_master(backend) is not None:
        return artifact.semantics_for(backend)
    return artifact.semantics_for("", backend_type=backend)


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

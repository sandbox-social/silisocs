"""Capability documents describing what an artifact can be explored with."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from silisocs.analysis.exploration.cache import (
    _artifact_fingerprint,
    _paths_fingerprint,
    _recorded_streams,
)
from silisocs.analysis.exploration.queries import has_relationships
from silisocs.analysis.exploration.scenes import _panel_json, _scene_json, list_scenes
from silisocs.analysis.panel import list_panels
from silisocs.analysis.panels._shared import (
    backend_choices,
    backend_types,
    run_semantic_roles,
)
from silisocs.analysis.views import declared_skip_reason
from silisocs.evaluations.run_artifact import RunArtifact, StudyArtifact


def _viewer_backends(artifact: RunArtifact) -> tuple[str, ...]:
    """Viewer route keys: the backend type, or the GM name when several GMs share it."""
    viewable = [
        gm
        for gm in artifact.game_masters
        if gm.backend_type and gm.visualizer is not None and gm.database and gm.database.is_file()
    ]
    counts = Counter(gm.backend_type for gm in viewable)
    found = [
        gm.name if counts[gm.backend_type] > 1 and gm.name else gm.backend_type for gm in viewable
    ]
    return tuple(dict.fromkeys(found))


def run_capability_document(artifact: RunArtifact, artifact_id: str) -> dict[str, Any]:
    """Build the lightweight capability/index document for one run."""
    streams = _recorded_streams(artifact)
    roles = run_semantic_roles(artifact)
    viewers = _viewer_backends(artifact)
    features = {"events"} if streams else set()
    features.update(f"event_stream.{stream}" for stream in streams)
    if artifact.num_agents or {"action", "probe"} & set(streams):
        features.add("entities")
    if artifact.metrics is not None:
        features.add("metrics")
    if viewers:
        features.add("viewer")
    if has_relationships(roles):
        features.add("relationships")

    panels = []
    for panel in list_panels():
        if panel.scope != "run":
            continue
        # Declaration-level availability from the SAME predicate `build_view`
        # renders with (its lazy tier): no hand-rolled copy to drift. The
        # capability request must not parse logs, so a panel's data-based
        # `applicable()` override resolves at render time — such a panel may
        # still render as "nothing in this run to show".
        panels.append(_panel_json(panel, reason=declared_skip_reason(panel, artifact)))
    if any(panel["available"] for panel in panels):
        features.add("panels")

    scenes = list_scenes("run", features)
    return {
        "artifact": {
            "id": artifact_id,
            "kind": "run",
            "scenario": artifact.scenario,
            "status": artifact.status,
            "episodes": artifact.num_steps,
            "entities": artifact.num_agents,
            "fingerprint": _artifact_fingerprint(artifact),
        },
        "features": sorted(features),
        "streams": list(streams),
        "backend_types": backend_types(artifact),
        # The Environment filter's choices (record names when two share a type).
        "environments": backend_choices(artifact),
        "semantic_roles": sorted(roles),
        "viewer_backends": list(viewers),
        "scenes": [_scene_json(scene) for scene in scenes],
        "panels": panels,
        "evidence": {
            "health": artifact.health,
            "provenance": artifact.provenance,
            "has_probes": "probe" in streams,
            "has_story": bool(streams),
            "has_relationships": has_relationships(roles),
        },
    }


def study_capability_document(artifact: StudyArtifact, artifact_id: str) -> dict[str, Any]:
    """Build the capability document for a study without opening its run logs."""
    definition = artifact.definition or {}
    study = definition.get("study")
    study = study if isinstance(study, Mapping) else {}
    hypotheses = definition.get("hypotheses")
    hypotheses = hypotheses if isinstance(hypotheses, Mapping) else {}
    progress = artifact.progress
    status_counts = Counter(str(row.get("status") or "unknown") for row in progress)
    features = {"study.comparison", "panels"}
    scenes = list_scenes("study", features)
    panels = [_panel_json(panel) for panel in list_panels() if panel.scope == "study"]
    fingerprint_paths = [
        artifact.study_dir / "study.yaml",
        artifact.study_dir / "generated" / "organized" / "study_summary.yaml",
    ]
    return {
        "artifact": {
            "id": artifact_id,
            "kind": "study",
            "name": study.get("name") or artifact_id,
            "question": study.get("question") or "",
            "runs": len(progress),
            "hypotheses": len(hypotheses),
            "fingerprint": _paths_fingerprint(fingerprint_paths),
        },
        "features": sorted(features),
        "scenes": [_scene_json(scene) for scene in scenes],
        "panels": panels,
        "evidence": {
            "progress": dict(status_counts),
            "has_summary": artifact.summary is not None,
            "has_plan": artifact.plan is not None,
        },
    }

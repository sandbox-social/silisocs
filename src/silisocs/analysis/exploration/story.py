"""The run story and run comparison."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from itertools import pairwise
from typing import Any

from silisocs.analysis.exploration.cache import _cached_query, _recorded_streams
from silisocs.analysis.exploration.queries import (
    _actor,
    _direct_edges,
    _episode,
    _iter_events,
    query_series,
)
from silisocs.analysis.exploration.state import ExplorationQuery
from silisocs.evaluations.run_artifact import RunArtifact


def run_story(artifact: RunArtifact) -> dict[str, Any]:
    """Build a deterministic, evidence-linked narrative of a completed run.

    Every beat is derived from recorded counts (episode volume, open labels,
    actors, declared relationships, health, probes) and carries ``refs`` that
    deep-link to the evidence behind it. Nothing here is model-generated.
    """
    return _cached_query(artifact, "story", ExplorationQuery(), lambda: _run_story(artifact))


def _episode_beat(kind: str, title: str, detail: str, episode: int) -> dict[str, Any]:
    return _beat(
        kind,
        title,
        detail,
        episode=episode,
        refs=[{"label": f"Open episode {episode}", "params": {"start": episode, "end": episode}}],
    )


def _volume_beats(per_episode: Counter[int]) -> list[dict[str, Any]]:
    peak = max(per_episode, key=lambda episode: (per_episode[episode], -episode))
    beats = [
        _episode_beat(
            "peak",
            f"Activity peaked at episode {peak}",
            f"{per_episode[peak]} events — the run's busiest step",
            peak,
        )
    ]
    ordered = sorted(per_episode)
    if len(ordered) > 1:
        jump, delta = max(
            (
                (episode, per_episode[episode] - per_episode[prev])
                for prev, episode in pairwise(ordered)
            ),
            key=lambda item: (abs(item[1]), -item[0]),
        )
        if delta:
            direction = "surged" if delta > 0 else "fell"
            beats.append(
                _episode_beat(
                    "turn",
                    f"Activity {direction} into episode {jump}",
                    f"{'+' if delta > 0 else ''}{delta} events versus the previous step",
                    jump,
                )
            )
    return beats


def _run_story(artifact: RunArtifact) -> dict[str, Any]:
    per_episode: Counter[int] = Counter()
    labels: Counter[str] = Counter()
    actors: Counter[str] = Counter()
    total = 0
    for stream, _, row in _iter_events(artifact, ExplorationQuery()):
        per_episode[_episode(row)] += 1
        labels[str(row.get("label") or stream)] += 1
        if _actor(row):
            actors[_actor(row)] += 1
        total += 1
    beats: list[dict[str, Any]] = []
    if total:
        beats.extend(_volume_beats(per_episode))
        label, label_count = labels.most_common(1)[0]
        beats.append(
            _beat(
                "behavior",
                f"“{label}” dominated behavior",
                f"{label_count} of {total} events ({round(100 * label_count / total)}%)",
                refs=[{"label": f"Filter to {label}", "params": {"label": [label]}}],
            )
        )
        if actors:
            actor, actor_count = actors.most_common(1)[0]
            beats.append(
                _beat(
                    "actor",
                    f"{actor} was the most active agent",
                    f"{actor_count} attributed events",
                    refs=[{"label": f"Focus {actor}", "params": {"actor": [actor]}}],
                )
            )
        _, edges = _direct_edges(artifact, ExplorationQuery())
        if edges:
            connected = {name for name, _, _ in edges} | {target for _, target, _ in edges}
            beats.append(
                _beat(
                    "network",
                    "A relationship structure emerged",
                    f"{sum(edges.values())} directed connections among {len(connected)} agents",
                    refs=[],
                )
            )
    issues = {name: value for name, value in (artifact.health or {}).items() if value}
    if issues:
        beats.append(
            _beat(
                "health",
                "The run reported degraded health",
                ", ".join(f"{name.replace('_', ' ')}: {value}" for name, value in issues.items()),
                refs=[],
                tone="warning",
            )
        )
    if "probe" in _recorded_streams(artifact):
        probe_labels = {str(row.get("label") or "") for row in artifact.iter_probes()}
        if probe_labels:
            beats.append(
                _beat(
                    "probes",
                    f"{len(probe_labels)} evaluation probes were measured",
                    ", ".join(sorted(probe_labels))[:200],
                    refs=[],
                )
            )
    return {
        "beats": beats,
        "totals": {"events": total, "episodes": len(per_episode), "actors": len(actors)},
    }


def _beat(
    beat_id: str,
    title: str,
    detail: str,
    *,
    episode: int | None = None,
    refs: list[dict[str, Any]] | None = None,
    tone: str = "neutral",
) -> dict[str, Any]:
    return {
        "id": beat_id,
        "title": title,
        "detail": detail,
        "episode": episode,
        "tone": tone,
        "refs": refs or [],
    }


def compare_runs(
    artifacts: Sequence[tuple[str, RunArtifact]], query: ExplorationQuery
) -> dict[str, Any]:
    """Align per-episode event volume across runs on one shared episode axis.

    Backend-neutral: each run contributes its own ``query_series`` totals, so any
    mix of backends compares on the same 'events per episode' axis without the
    shell knowing what those events are.
    """
    per_run: list[dict[str, Any]] = []
    domain: set[int] = set()
    for run_id, artifact in artifacts:
        series = query_series(artifact, query)
        totals = dict.fromkeys(series["episodes"], 0)
        for signal in series["series"]:
            for episode, value in zip(series["episodes"], signal["values"], strict=False):
                totals[episode] += value
        per_run.append({"id": run_id, "totals": totals, "events": sum(totals.values())})
        domain.update(series["episodes"])
    axis = sorted(domain)
    return {
        "episodes": axis,
        "runs": [
            {
                "id": run["id"],
                "values": [run["totals"].get(episode, 0) for episode in axis],
                "events": run["events"],
            }
            for run in per_run
        ],
    }

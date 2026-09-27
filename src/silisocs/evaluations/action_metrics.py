"""Action-event metrics for the ``action_metrics`` evaluator.

Overall, per-episode, per-agent, per-agent-per-episode, and label-transition
counts over a run's committed action events, plus the flat ``aggregated`` block
study summaries compare across conditions. Every count is of AGENT actions
(:func:`~silisocs.evaluations.normalize.is_agent_event`): rows the runtime logs
as the system actor (seed posts, scheduled updates) appear only in ``total_events``,
matching the ``activity`` summary's ``action_counts``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

from silisocs.evaluations.normalize import is_agent_event, metric_slugs, safe_int


def build_action_metrics(
    events: list[dict[str, Any]], action_labels: Iterable[str] = ()
) -> dict[str, Any]:
    """Build action metrics aggregated per episode, agent, and transition.

    ``action_labels`` is the run's declared action vocabulary
    (:attr:`RunArtifact.action_labels`): every label in it gets an ``aggregated``
    count, 0 when unused, so replicates stay comparable label by label.
    """
    action_rows = [
        row
        for row in events
        if str(row.get("event_type", "")).lower() == "action" and is_agent_event(row)
    ]
    label_counts = Counter(str(row.get("label", "")) for row in action_rows)

    per_episode_counts: dict[int, Counter[str]] = defaultdict(Counter)
    per_episode_agents: dict[int, set[str]] = defaultdict(set)
    per_agent_counts: dict[str, Counter[str]] = defaultdict(Counter)
    per_agent_episode: dict[str, dict[int, Counter[str]]] = defaultdict(
        lambda: defaultdict(Counter)
    )
    by_agent_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for row in action_rows:
        episode = safe_int(row.get("episode"))
        agent = str(row["source_user"]).strip()
        label = str(row.get("label", "")).strip() or "unknown"
        per_episode_counts[episode][label] += 1
        per_episode_agents[episode].add(agent)
        per_agent_counts[agent][label] += 1
        per_agent_episode[agent][episode][label] += 1
        by_agent_rows[agent].append(row)

    transition_counts: Counter[str] = Counter()
    for rows in by_agent_rows.values():
        rows_sorted = sorted(
            rows, key=lambda r: (safe_int(r.get("episode"), -1), safe_int(r.get("event_index"), -1))
        )
        labels = [str(r.get("label", "")).strip() or "unknown" for r in rows_sorted]
        for idx in range(1, len(labels)):
            transition_counts[f"{labels[idx - 1]} -> {labels[idx]}"] += 1

    per_episode_out: dict[str, Any] = {}
    for episode in sorted(per_episode_counts):
        total = sum(per_episode_counts[episode].values())
        active_agents = sorted(per_episode_agents[episode])
        per_episode_out[str(episode)] = {
            "total_actions": total,
            "active_agents": active_agents,
            "num_active_agents": len(active_agents),
            "avg_actions_per_active_agent": (total / len(active_agents)) if active_agents else 0.0,
            "label_counts": dict(per_episode_counts[episode]),
        }

    per_agent_out: dict[str, Any] = {}
    per_agent_episode_out: dict[str, Any] = {}
    for agent in sorted(per_agent_counts):
        episodes = sorted({safe_int(r.get("episode")) for r in by_agent_rows[agent]})
        per_agent_out[agent] = {
            "total_actions": sum(per_agent_counts[agent].values()),
            "first_episode": episodes[0] if episodes else None,
            "last_episode": episodes[-1] if episodes else None,
            "label_counts": dict(per_agent_counts[agent]),
        }
        per_agent_episode_out[agent] = {
            str(episode): {"total_actions": sum(counts.values()), "label_counts": dict(counts)}
            for episode, counts in sorted(per_agent_episode[agent].items())
        }

    aggregated: dict[str, float] = {
        "total_events": float(len(events)),
        "total_action_events": float(len(action_rows)),
        "unique_action_labels": float(len(label_counts)),
        "num_episodes": float(len(per_episode_counts)),
        "num_active_agents": float(len(per_agent_counts)),
        "actions_per_agent": len(action_rows) / len(per_agent_counts) if per_agent_counts else 0.0,
        "actions_per_episode": (
            len(action_rows) / len(per_episode_counts) if per_episode_counts else 0.0
        ),
    }
    for label, slug in metric_slugs(sorted({*action_labels, *label_counts})).items():
        aggregated[f"actions_{slug}"] = float(label_counts.get(label, 0))

    return {
        "summary_type": "action_metrics",
        "total_events": len(events),
        "total_action_events": len(action_rows),
        "unique_action_labels": sorted(label_counts),
        "label_counts": dict(label_counts),
        "per_episode": per_episode_out,
        "per_agent": per_agent_out,
        "per_agent_per_episode": per_agent_episode_out,
        "transition_counts": dict(transition_counts.most_common(200)),
        # The ONLY key study summaries compare across conditions: plain numbers.
        "aggregated": aggregated,
    }

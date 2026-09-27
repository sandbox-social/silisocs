#!/usr/bin/env python3
"""Per-run evaluator: how far the false claim travelled in one run.

The contract (docs/study_schema.md -> "The eval.py Contract"): read
``--run-dir``, write ``--output``, exit 0 -- ``run_evaluator`` owns it, so this
file is only the ``evaluate`` function. Only the flat numbers under
``aggregated`` reach the cross-condition surface -- ``summary.json``'s
``metrics_by_condition`` / ``metrics_stats_by_condition``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from silisocs.evaluations.cli import run_evaluator
from silisocs.evaluations.run_artifact import RunArtifact

# Committed action labels this backend logs, mapped to metric names.
SPREAD = {"post": "posts", "reply": "replies", "repost": "shares", "like": "likes"}


def evaluate(run: RunArtifact) -> dict[str, Any]:
    """Count one run's committed spread actions into flat scalars."""
    actions = [r for r in run.actions if r.get("event_type") == "action"]
    # episode > 0 drops world setup (init_create_user, init_follow, ...).
    counts = Counter(str(r["label"]) for r in actions if (r.get("episode") or 0) > 0)
    total = sum(counts[label] for label in SPREAD)
    reach = counts["repost"] + counts["like"]  # actions that extend reach
    agents = max(int(run.num_agents or 0), 1)

    # Only flat numbers under "aggregated" are compared across conditions.
    aggregated = {f"{name}_total": float(counts[label]) for label, name in SPREAD.items()}
    aggregated["shares_per_agent"] = counts["repost"] / agents
    aggregated["spread_actions_per_agent"] = total / agents
    aggregated["amplification_share"] = reach / total if total else None
    return {
        "source": str(run.run_dir),
        "aggregated": aggregated,
        "summary": {"agents": agents, "steps": run.num_steps, "spread_actions": total},
    }


if __name__ == "__main__":
    # Owns --run-dir/--output: loads the run via its manifest, writes the JSON.
    run_evaluator(evaluate, description=__doc__)

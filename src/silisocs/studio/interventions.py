"""A run's live interventions, as Studio lists and exports them.

The run records each live intervention it applied (``RunArtifact.live_interventions``,
one row per action with the step it fired at). Because every row carries an exact
step, the configured schedule plus those rows is an ``interventions:`` schedule
that reproduces the run.
"""

from __future__ import annotations

from typing import Any

import yaml


def applied_live_interventions(artifact: Any) -> list[dict[str, Any]]:
    """The live interventions a run applied, in the order it applied them."""
    rows = getattr(artifact, "live_interventions", None)
    return [dict(row) for row in rows()] if callable(rows) else []


def exported_schedule(artifact: Any) -> list[dict[str, Any]]:
    """The run's configured ``interventions:`` plus its live ones, as one schedule.

    Sorted by step; at one step the configured entries come first, then the live
    actions in the order applied — the order the run fired them.
    """
    configured = (artifact.effective_config or {}).get("interventions") or []
    entries: list[tuple[int, int, dict[str, Any]]] = [
        (int(entry["at_step"]), 0, {"at_step": int(entry["at_step"]), "actions": entry["actions"]})
        for entry in configured
        if isinstance(entry, dict) and isinstance(entry.get("at_step"), int)
    ]
    entries += [
        (int(row["at_step"]), 1, {"at_step": int(row["at_step"]), "actions": [row["action"]]})
        for row in applied_live_interventions(artifact)
    ]
    return [entry for _, _, entry in sorted(entries, key=lambda item: (item[0], item[1]))]


def exported_schedule_yaml(artifact: Any) -> str:
    """:func:`exported_schedule` as the YAML a scenario's world config takes."""
    return yaml.safe_dump(
        {"interventions": exported_schedule(artifact)}, sort_keys=False, allow_unicode=True
    )

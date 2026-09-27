"""Compute lightweight per-run summaries.

Modes:
- activity: action label counts and basic run coverage (the run's action events)
- probes: probe label coverage and response counts (the run's probe events)

Runs are loaded and payloads written by :func:`~silisocs.evaluations.cli.run_evaluator`.
"""

from __future__ import annotations

import argparse
from collections import Counter
from typing import Any

from silisocs.evaluations.cli import evaluator_parser, required_event_files, run_evaluator
from silisocs.evaluations.normalize import is_agent_event, safe_int
from silisocs.evaluations.probe_scoring import has_probe_response
from silisocs.evaluations.run_artifact import RunArtifact

VALID_MODES = {"activity", "probes"}


def _episodes(events: list[dict[str, Any]]) -> list[int]:
    """The distinct step indices the events cover (0-based; step 0 counts)."""
    return sorted({safe_int(e["episode"]) for e in events if e.get("episode") is not None})


def _summarize_activity(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a summary of action labels, users, and episodes from action events."""
    labels = Counter(str(e.get("label", "")) for e in events if e.get("label") is not None)

    # Count every label an agent committed. Matching against a fixed vocabulary
    # would report an empty breakdown for any backend that isn't social.
    action_counts = {
        label: int(count)
        for label, count in Counter(
            str(e.get("label", ""))
            for e in events
            if e.get("label") is not None and is_agent_event(e)
        ).most_common()
    }

    users = sorted({str(e.get("source_user", "")).strip() for e in events if is_agent_event(e)})

    episodes = _episodes(events)

    return {
        "summary_type": "activity",
        "total_events": len(events),
        "unique_users": users,
        "num_unique_users": len(users),
        "episodes_seen": episodes,
        "num_episodes_seen": len(episodes),
        "action_counts": action_counts,
        "top_labels": labels.most_common(20),
    }


def _summarize_probes(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a summary of probe labels and responses from probe events."""
    probe_rows = [e for e in events if str(e.get("event_type", "")).strip() == "probe"]
    probe_labels = Counter(str(e.get("label", "")) for e in probe_rows)

    # "Answered" means what the detailed probe evaluators count: a non-empty answer
    # (a failed probe logs ``probe_return: None`` and is not a response).
    responses_present = sum(1 for row in probe_rows if has_probe_response(row))

    return {
        "summary_type": "probes",
        "total_probe_events": len(probe_rows),
        "probe_labels": dict(probe_labels),
        "probe_episodes": _episodes(probe_rows),
        "responses_present": responses_present,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = evaluator_parser("Summarize one run directory's action events")
    parser.add_argument(
        "--mode",
        default="activity",
        choices=sorted(VALID_MODES),
        help="Summary mode",
    )
    return parser.parse_args(argv)


def summarize(run: RunArtifact, mode: str = "activity") -> dict[str, Any]:
    """Summarize a run's action (``activity``) or probe (``probes``) events."""
    stream = "probe_events" if mode == "probes" else "action_events"
    event_files = required_event_files(run, stream)
    events = list(run.iter_events(stream))
    payload = _summarize_probes(events) if mode == "probes" else _summarize_activity(events)
    payload["source_file"] = ", ".join(str(path) for path in event_files)
    return payload


def main(argv: list[str] | None = None) -> None:
    """Run evaluator and write summary JSON."""
    args = parse_args(argv)
    run_evaluator(lambda run: summarize(run, args.mode), args=args)


if __name__ == "__main__":
    main()

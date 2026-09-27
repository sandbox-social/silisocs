#!/usr/bin/env python3
"""Default run evaluators for study orchestration.

This module is the CLI over:
- action events (:mod:`silisocs.evaluations.action_metrics`)
- probe events (:mod:`silisocs.evaluations.probe_scoring`, plots and
  postprocessors in :mod:`silisocs.evaluations.plots`)

Every mode also emits a flat ``aggregated`` block of plain numbers: that is the
only key study summaries compare across conditions (``metrics_by_condition`` /
``metrics_stats_by_condition``), so a builtin-preset-only study still produces a
comparable summary.

CLI usage (studies invoke this with the interpreter running the study):
  python -m silisocs.evaluations.default_evaluators \
    --run-dir <run_dir> --output <out.json> --mode action_metrics
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from silisocs.evaluations.action_metrics import build_action_metrics
from silisocs.evaluations.cli import evaluator_parser, required_event_files, run_evaluator
from silisocs.evaluations.plots import build_probe_plots
from silisocs.evaluations.probe_scoring import (
    PROBE_FILTER_BY_MODE,
    build_probe_metrics_with_context,
)
from silisocs.evaluations.run_artifact import RunArtifact

VALID_MODES = {"action_metrics", *PROBE_FILTER_BY_MODE}


def _build_payload(
    mode: str, events: list[dict[str, Any]], run_dir: Path, action_labels: Iterable[str] = ()
) -> dict[str, Any]:
    """Dispatch to the evaluator for the given mode and return its payload."""
    if mode == "action_metrics":
        return build_action_metrics(events, action_labels)
    if mode in PROBE_FILTER_BY_MODE:
        return build_probe_metrics_with_context(events, run_dir, PROBE_FILTER_BY_MODE[mode])
    raise ValueError(f"Unsupported mode: {mode}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for default evaluators."""
    parser = evaluator_parser("Run default detailed evaluators")
    parser.add_argument(
        "--mode",
        required=True,
        choices=sorted(VALID_MODES),
        help="Evaluator mode",
    )
    parser.add_argument(
        "--postprocessor",
        action="append",
        default=[],
        help=(
            "Optional probe postprocessor in module:function format. "
            "Called only for probe_* modes with arguments "
            "(probe_records_by_type, plot_dir, context)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run selected evaluator and write JSON payload."""
    args = parse_args(argv)
    output = Path(args.output).expanduser().resolve()
    stream = "probe_events" if args.mode in PROBE_FILTER_BY_MODE else "action_events"

    def evaluate(run: RunArtifact) -> dict[str, Any]:
        event_files = required_event_files(run, stream)
        events = list(run.iter_events(stream))
        payload = _build_payload(args.mode, events, run.run_dir, run.action_labels)
        payload["mode"] = args.mode
        payload["source_file"] = ", ".join(str(path) for path in event_files)
        payload["plots"] = build_probe_plots(
            args.mode, events, run.run_dir, output, postprocessors=list(args.postprocessor or [])
        )
        return payload

    run_evaluator(evaluate, args=args)


if __name__ == "__main__":
    main()

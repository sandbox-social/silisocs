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
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from silisocs.evaluations.action_metrics import build_action_metrics
from silisocs.evaluations.plots import build_probe_plots
from silisocs.evaluations.probe_scoring import (
    PROBE_FILTER_BY_MODE,
    build_probe_metrics_with_context,
)
from silisocs.evaluations.run_artifact import load_run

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


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for default evaluators."""
    parser = argparse.ArgumentParser(description="Run default detailed evaluators")
    parser.add_argument("--run-dir", required=True, help="Path to simulation output run directory")
    parser.add_argument("--output", required=True, help="Path to write evaluator output JSON")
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
    return parser.parse_args()


def main() -> None:
    """Run selected evaluator and write JSON payload."""
    args = parse_args()
    run = load_run(Path(args.run_dir).expanduser().resolve())
    output = Path(args.output).expanduser().resolve()

    probe_mode = args.mode in PROBE_FILTER_BY_MODE
    event_files = run.probe_event_files() if probe_mode else run.action_event_files()
    if not event_files:
        raise FileNotFoundError(
            f"Run manifest lists no events for mode {args.mode!r}: {run.run_dir}"
        )
    events = list(run.iter_probes() if probe_mode else run.iter_actions())
    payload = _build_payload(args.mode, events, run.run_dir, run.action_labels)
    payload["mode"] = args.mode
    payload["run_dir"] = str(run.run_dir)
    payload["source_file"] = ", ".join(str(path) for path in event_files)
    payload["plots"] = build_probe_plots(
        args.mode, events, run.run_dir, output, postprocessors=list(args.postprocessor or [])
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

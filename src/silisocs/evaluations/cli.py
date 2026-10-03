"""The study-runner evaluator contract, owned once: ``--run-dir`` in, JSON ``--output`` out.

A study evaluator is any command the runner invokes as
``<command> --run-dir <run> --output <file.json>``. Everything but the
evaluation itself — argument parsing, loading the run through its manifest,
writing the payload — lives here, so an evaluator script is one function::

    from silisocs.evaluations.cli import run_evaluator
    from silisocs.evaluations.run_artifact import RunArtifact

    def evaluate(run: RunArtifact) -> dict:
        # Ask the backend's declared semantics which labels create content,
        # rather than hard-coding a backend's action names.
        created = sum(
            1
            for row in run.iter_actions()
            if row.get("label") in run.semantics_for_event(row).labels("creates_content")
        )
        return {"aggregated": {"content_created": created}}

    if __name__ == "__main__":
        run_evaluator(evaluate)

The payload's ``aggregated`` block (flat name -> number) is what study summaries
compare across conditions; see docs/study_schema.md.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from silisocs.evaluations.run_artifact import RunArtifact, load_run
from silisocs.runtime.io.atomic import write_json_atomic

Evaluator = Callable[[RunArtifact], Mapping[str, Any]]


def evaluator_parser(description: str | None = None) -> argparse.ArgumentParser:
    """Return a parser holding the runner contract's ``--run-dir`` and ``--output``.

    Add evaluator-specific options to it, parse, and pass the namespace to
    :func:`run_evaluator` as ``args``.
    """
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--run-dir", required=True, help="Path to the run's output directory")
    parser.add_argument("--output", "-o", required=True, help="Path to write the JSON payload")
    return parser


def required_event_files(run: RunArtifact, stream: str) -> list[Path]:
    """Return a stream's log files, raising when the run recorded none of it."""
    files = run.event_files(stream)
    if not files:
        raise FileNotFoundError(f"Run manifest lists no {stream}: {run.run_dir}")
    return files


def run_evaluator(
    evaluate: Evaluator,
    *,
    description: str | None = None,
    args: argparse.Namespace | None = None,
    argv: Sequence[str] | None = None,
) -> Path:
    """Run ``evaluate`` on the ``--run-dir`` run and write its payload to ``--output``.

    ``args`` is an already-parsed :func:`evaluator_parser` namespace (for
    evaluators with their own options); otherwise ``argv`` (default:
    ``sys.argv``) is parsed with the plain contract. The run is loaded with
    :func:`~silisocs.evaluations.run_artifact.load_run`, the payload gets
    ``run_dir`` when it names none, and it is written atomically as JSON
    (non-JSON values via ``str``). Returns the output path.
    """
    if args is None:
        args = evaluator_parser(description).parse_args(argv)
    run = load_run(Path(args.run_dir).expanduser().resolve())
    output = Path(args.output).expanduser().resolve()
    payload = {"run_dir": str(run.run_dir), **evaluate(run)}
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(output, payload, indent=2, default=str)
    return output

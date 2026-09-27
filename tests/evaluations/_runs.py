"""A finished run's manifest for tests that build a run directory by hand."""

from __future__ import annotations

from pathlib import Path

from silisocs.evaluations.vocabulary import RunStatus
from silisocs.runtime.execution.manifest import write_run_manifest


def index_run(run_dir: Path) -> Path:
    """Write ``run_manifest.json`` indexing what ``run_dir`` holds now; return ``run_dir``.

    Scoring reads a run's config through ``load_run``, which requires the manifest
    every real run writes; call this after the test's files are in place.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    assert write_run_manifest(output_dir=run_dir, status=RunStatus.SUCCESS) is not None
    return run_dir

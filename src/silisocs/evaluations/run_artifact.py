"""Typed run/study artifact loading — the Run Artifact Module.

One interface for loading a finished run: Studio, evaluators, notebooks,
and CLI tools call :func:`load_run` instead of each rediscovering the on-disk
layout. Loading requires ``run_manifest.json`` and treats its artifact index as
the authoritative description of the run.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.action_events import (
    EVENT_STREAMS,
    LIVE_STREAM_RESOLVERS,
    RUN_ARTIFACT_FILES,
    RUN_COMPLETE_MARKER,
    RUN_MANIFEST_FILENAME,
    is_run_dir,
)
from silisocs.evaluations.study_matrix import (
    STUDIES_ROOT,
    MatrixCell,
    default_run_dir,
    matrix_cells,
)
from silisocs.evaluations.vocabulary import (
    HEALTH_COUNTERS,
    EventSemantics,
    RunStatus,
    event_semantics_for,
    parse_event_semantics,
)
from silisocs.runtime.io.jsonl_read import iter_jsonl as _iter_jsonl

__all__ = [
    "GameMasterRecord",
    "RunArtifact",
    "RunStatus",
    "StudyArtifact",
    "iter_jsonl",
    "load_run",
    "load_study",
    "run_is_complete",
]

# NOTE: iterate HEALTH_COUNTERS at use time — it is a live registry
# (register_health_counter), so an import-time snapshot would miss plugins.


def iter_jsonl(files: list[Path]) -> Iterator[dict[str, Any]]:
    """Stream event rows from a run's JSONL files (a live run's torn last row is skipped)."""
    return _iter_jsonl(files, tolerate_torn_tail=True)


def _load_json(path: Path) -> dict[str, Any] | None:
    """A JSON-object file's payload, or None when the file is absent. A present but
    malformed file raises: an artifact is written atomically, so corruption is real.
    """
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Malformed JSON artifact: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"JSON artifact must be an object: {path}")
    return data


@dataclass(frozen=True)
class GameMasterRecord:
    """One game master as the run manifest records it (``game_masters[]``).

    ``database`` is resolved against the run directory (``None`` for a backend
    without one); ``database_recorded`` is False only for a manifest written before
    game masters recorded their database at all (key absent, not null);
    ``event_semantics`` is the vocabulary the backend declared when
    the run was written. Consumers read these fields instead of the raw dict.
    """

    name: str
    backend_type: str
    database: Path | None = None
    database_recorded: bool = True
    supports_checkpoint_branching: bool = False
    backend_class_path: str | None = None
    visualizer: Mapping[str, Any] | None = None
    event_semantics: EventSemantics = field(default_factory=EventSemantics)

    @classmethod
    def from_manifest(cls, raw: Mapping[str, Any], run_dir: Path) -> GameMasterRecord:
        """Build a record from one manifest ``game_masters`` entry (lenient)."""
        database = raw.get("database")
        db_path = Path(database) if isinstance(database, str) and database else None
        if db_path is not None and not db_path.is_absolute():
            db_path = run_dir / db_path
        visualizer = raw.get("visualizer")
        class_path = raw.get("backend_class_path")
        return cls(
            name=str(raw.get("name") or ""),
            backend_type=str(raw.get("backend_type") or "").strip(),
            database=db_path,
            database_recorded="database" in raw,
            supports_checkpoint_branching=bool(raw.get("supports_checkpoint_branching")),
            backend_class_path=str(class_path) if class_path else None,
            visualizer=visualizer if isinstance(visualizer, Mapping) else None,
            event_semantics=parse_event_semantics(raw.get("event_semantics")),
        )


def _declares_anything(semantics: EventSemantics) -> bool:
    return bool(semantics.roles or semantics.fields or semantics.label_tags)


class RunArtifact:
    """A manifest-backed run with streaming access to its indexed event logs."""

    def __init__(self, run_dir: Path, manifest: dict[str, Any]) -> None:
        self.run_dir = run_dir
        self.manifest = manifest
        self._semantics: dict[tuple[str, str], EventSemantics] = {}

    # ---- named artifacts --------------------------------------------------

    def artifact_path(self, key: str) -> Path | None:
        """The run's file (or directory) for a manifest artifact key, or None.

        ``key`` is one of :data:`RUN_ARTIFACT_FILES` (``effective_config``,
        ``sim_metrics``, ``run_stats``, ``prompts_and_responses``,
        ``checkpoints``); an unknown key raises. A finished run answers from its
        manifest index; a RUNNING run's provisional index predates the files it
        writes later, so its conventional location is checked live. Returns None
        when the run did not record (or no longer has) the artifact.
        """
        if key not in RUN_ARTIFACT_FILES:
            known = ", ".join(sorted(RUN_ARTIFACT_FILES))
            raise KeyError(f"Unknown run artifact {key!r}; expected one of: {known}")
        if self.status == RunStatus.RUNNING:
            listed: Any = RUN_ARTIFACT_FILES[key]
        else:
            artifacts = self.manifest.get("artifacts")
            listed = artifacts.get(key) if isinstance(artifacts, dict) else None
        if not isinstance(listed, str) or not listed:
            return None
        path = self.run_dir / listed
        return path if path.exists() else None

    @cached_property
    def effective_config(self) -> dict[str, Any] | None:
        """The run's resolved ``effective_config.yaml``, or None when absent/malformed."""
        path = self.artifact_path("effective_config")
        if path is None:
            return None
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return None
        return data if isinstance(data, dict) else None

    @cached_property
    def metrics(self) -> dict[str, Any] | None:
        """The run's ``sim_metrics.json`` payload, or None when absent (malformed raises)."""
        path = self.artifact_path("sim_metrics")
        return _load_json(path) if path is not None else None

    # ---- manifest fields --------------------------------------------------

    @property
    def status(self) -> str | None:
        """Return the manifest's run status (compare against :class:`RunStatus`)."""
        return self.manifest.get("status")

    @property
    def supports_checkpoint_branching(self) -> bool:
        """Whether every game master's backend promises independent checkpoint branches."""
        game_masters = self.game_masters
        return bool(game_masters) and all(gm.supports_checkpoint_branching for gm in game_masters)

    @property
    def is_complete(self) -> bool:
        """Whether the run finished successfully (its manifest says ``success``)."""
        return self.status == RunStatus.SUCCESS

    @property
    def scenario(self) -> str | None:
        return self.manifest.get("scenario")

    @property
    def seed(self) -> int | None:
        return self.manifest.get("seed")

    @property
    def num_agents(self) -> int | None:
        return self.manifest.get("num_agents")

    @property
    def num_steps(self) -> int | None:
        return self.manifest.get("num_steps")

    @property
    def llm_name(self) -> str | None:
        return self.manifest.get("llm_name")

    @property
    def llm_provider(self) -> str | None:
        return self.manifest.get("llm_provider")

    @cached_property
    def game_masters(self) -> list[GameMasterRecord]:
        """The run's game masters, as recorded in the manifest."""
        layout = self.manifest.get("game_masters")
        return [
            GameMasterRecord.from_manifest(raw, self.run_dir)
            for raw in (layout if isinstance(layout, list) else [])
            if isinstance(raw, Mapping)
        ]

    @property
    def backend_types(self) -> list[str]:
        """The run's distinct backend types, in game-master order."""
        return list(dict.fromkeys(gm.backend_type for gm in self.game_masters if gm.backend_type))

    def game_master(self, name: str) -> GameMasterRecord | None:
        """The recorded game master named ``name``, or None."""
        return next((gm for gm in self.game_masters if gm.name == name), None)

    def semantics_for(self, gm_name: str, *, backend_type: str = "") -> EventSemantics:
        """The event semantics of the backend behind one game master.

        Event rows carry ``gm_name`` (and ``backend_type``), so this is keyed by
        the GM — two ``type: custom`` backends in one run keep their own
        vocabularies. The semantics recorded in the manifest win (they describe
        the backend exactly as it ran); when the run recorded none — a provisional
        manifest, an older run — the live registry for the backend type answers.
        ``backend_type`` locates the GM when ``gm_name`` is unknown (rows written
        before GMs were named). Cached per artifact.
        """
        key = (str(gm_name or ""), str(backend_type or "").strip())
        cached = self._semantics.get(key)
        if cached is not None:
            return cached
        record = self.game_master(key[0]) if key[0] else None
        if record is None and key[1]:
            record = next((gm for gm in self.game_masters if gm.backend_type == key[1]), None)
        semantics = record.event_semantics if record is not None else EventSemantics()
        live_type = record.backend_type if record is not None else key[1]
        if not _declares_anything(semantics) and live_type:
            semantics = event_semantics_for(live_type)
        self._semantics[key] = semantics
        return semantics

    def semantics_for_event(self, row: Mapping[str, Any]) -> EventSemantics:
        """The event semantics for one event row (by its ``gm_name``/``backend_type``).

        Rows of a game master with several backends also name their ``backend``; its record is
        ``<gm_name>.<backend>`` (see ``environments.gm.base_game_master.named_backends``).
        """
        gm_name = str(row.get("gm_name") or "")
        backend = str(row.get("backend") or "")
        return self.semantics_for(
            f"{gm_name}.{backend}" if gm_name and backend else gm_name,
            backend_type=str(row.get("backend_type") or ""),
        )

    @property
    def action_labels(self) -> list[str]:
        """Every action label the run's backends declare in their event semantics.

        The run's action vocabulary: evaluators count each label, 0 when unused,
        so a label one replicate never used reads 0 there instead of missing.
        """
        labels: set[str] = set()
        for gm in self.game_masters:
            labels.update(self.semantics_for(gm.name).label_tags)
        return sorted(labels)

    @property
    def llm_usage(self) -> dict[str, Any] | None:
        usage = self.manifest.get("llm_usage")
        return usage if isinstance(usage, dict) else None

    @property
    def health(self) -> dict[str, int]:
        """Return degraded-run counters from the manifest.

        ``silent_backends`` is a synthetic counter: the number of the run's
        backends that committed no structured action events (manifest health
        carries their names). Surfacing it as a count keeps Studio's zero=green
        health rendering honest for a run whose panels are blank.
        """
        source = self.manifest.get("health")
        if not isinstance(source, dict):
            return {}
        health = {name: int(source.get(name, 0) or 0) for name in HEALTH_COUNTERS}
        silent = source.get("silent_backends")
        if isinstance(silent, list):
            health["silent_backends"] = len(silent)
        return health

    @property
    def provenance(self) -> dict[str, Any]:
        provenance = self.manifest.get("provenance")
        return provenance if isinstance(provenance, dict) else {}

    @property
    def lineage(self) -> dict[str, Any]:
        """Return checkpoint-branch ancestry, or an empty mapping for a root run."""
        lineage = self.manifest.get("lineage")
        return lineage if isinstance(lineage, dict) else {}

    # ---- event logs -------------------------------------------------------

    def event_files(self, stream: str) -> list[Path]:
        """The log files of one :data:`EVENT_STREAMS` stream (e.g. ``action_events``).

        A finished run answers from its manifest index (a listed file that is
        missing raises). A RUNNING run's provisional manifest is a stale
        launch-time snapshot, so its stream files are discovered live with the
        same resolvers the final manifest uses. An unknown stream raises.
        """
        if stream not in EVENT_STREAMS:
            known = ", ".join(EVENT_STREAMS)
            raise KeyError(f"Unknown event stream {stream!r}; expected one of: {known}")
        if self.status == RunStatus.RUNNING:
            return LIVE_STREAM_RESOLVERS[stream](self.run_dir)
        artifacts = self.manifest.get("artifacts")
        listed = artifacts.get(stream) if isinstance(artifacts, dict) else None
        if not isinstance(listed, list):
            return []
        files = [self.run_dir / entry for entry in listed if isinstance(entry, str)]
        missing = [path for path in files if not path.is_file()]
        if missing:
            raise FileNotFoundError(
                f"Run manifest references missing {stream} artifact: {missing[0]}"
            )
        return files

    def iter_events(self, stream: str) -> Iterator[dict[str, Any]]:
        """Stream the rows of one :data:`EVENT_STREAMS` stream from disk."""
        return iter_jsonl(self.event_files(stream))

    def action_event_files(self) -> list[Path]:
        return self.event_files("action_events")

    def exposure_event_files(self) -> list[Path]:
        return self.event_files("exposure_events")

    def probe_event_files(self) -> list[Path]:
        return self.event_files("probe_events")

    def harness_event_files(self) -> list[Path]:
        return self.event_files("harness_events")

    def iter_actions(self) -> Iterator[dict[str, Any]]:
        return self.iter_events("action_events")

    def iter_exposures(self) -> Iterator[dict[str, Any]]:
        return self.iter_events("exposure_events")

    def iter_probes(self) -> Iterator[dict[str, Any]]:
        return self.iter_events("probe_events")

    def iter_harness_events(self) -> Iterator[dict[str, Any]]:
        return self.iter_events("harness_events")

    def live_interventions(self) -> list[dict[str, Any]]:
        """The live interventions the run applied, in order (``[]`` when none).

        Rows are ``{"id", "at_step", "action", "applied_at"}``; each ``at_step`` is
        exact, so they export as a configured ``interventions:`` schedule.
        """
        path = self.artifact_path("live_interventions")
        return list(_iter_jsonl(path, tolerate_torn_tail=True)) if path else []

    # Materialized views of the streams above, parsed once per artifact.
    #
    # The iter_* methods re-read from disk on every call, which is right for a
    # one-pass consumer over a large log (evaluators, the report CLI). A page
    # that builds several panels is the opposite case: each panel would re-parse
    # the same file, so they share one parse through these instead. Holding a
    # run's events costs no more than the panels that already list() them.

    @cached_property
    def actions(self) -> list[dict[str, Any]]:
        """Every action event, parsed once for this artifact instance."""
        return list(self.iter_actions())

    @cached_property
    def exposures(self) -> list[dict[str, Any]]:
        """Every exposure event, parsed once for this artifact instance."""
        return list(self.iter_exposures())

    @cached_property
    def probes(self) -> list[dict[str, Any]]:
        """Every probe event, parsed once for this artifact instance."""
        return list(self.iter_probes())


def run_is_complete(output_dir: str | Path) -> bool:
    """Whether an output finished: the study runner's marker, or a ``success`` manifest.

    A directory with neither is not (yet) complete; a present but corrupt manifest
    raises rather than reading as incomplete.
    """
    root = Path(output_dir)
    if (root / RUN_COMPLETE_MARKER).is_file():
        return True
    return is_run_dir(root) and load_run(root).is_complete


def load_run(run_dir: str | Path) -> RunArtifact:
    """Load a run from its required ``run_manifest.json``."""
    run = Path(run_dir)
    manifest_path = run / RUN_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Run manifest not found: {manifest_path}")
    manifest = _load_json(manifest_path)
    if manifest is None:
        raise ValueError(f"Run manifest must be a valid JSON object: {manifest_path}")
    return RunArtifact(run, manifest)


class StudyArtifact:
    """A loaded study: plan + organized summary (see docs/study_schema.md)."""

    def __init__(self, study_dir: Path) -> None:
        self.study_dir = study_dir

    @cached_property
    def definition(self) -> dict[str, Any] | None:
        """The authored ``study.yaml`` document."""
        for name in ("study.yaml", "study.yml"):
            path = self.study_dir / name
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except OSError:
                continue
            except yaml.YAMLError:
                return None
            return data if isinstance(data, dict) else None
        return None

    @cached_property
    def plan(self) -> dict[str, Any] | None:
        return _load_json(self.study_dir / "generated" / "plan.json")

    @cached_property
    def summary(self) -> dict[str, Any] | None:
        """The organized study summary: descriptive header + aggregated metrics.

        The runner's ``organize`` step writes two sibling files under
        ``generated/organized/`` — ``study_summary.yaml`` (name, question,
        hypothesis ids) and ``summary.json`` (``metrics_by_condition`` /
        ``metrics_stats_by_condition`` built from the eval payloads). Consumers
        like the condition-comparison panel need both, so they are merged here.
        """
        organized = self.study_dir / "generated" / "organized"
        try:
            header = yaml.safe_load((organized / "study_summary.yaml").read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            header = None
        header = header if isinstance(header, dict) else None
        metrics = _load_json(organized / "summary.json")
        if header is None and metrics is None:
            return None
        return {**(header or {}), **(metrics or {})}

    @cached_property
    def run_records(self) -> list[dict[str, Any]]:
        """Organized per-run evaluation records across all hypotheses."""
        records: list[dict[str, Any]] = []
        root = self.study_dir / "generated" / "organized"
        for path in sorted(root.glob("*/runs.json")):
            try:
                rows = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(rows, list):
                continue
            hypothesis = path.parent.name
            records.extend(
                {"hypothesis": hypothesis, **row} for row in rows if isinstance(row, dict)
            )
        return records

    @cached_property
    def progress(self) -> list[dict[str, Any]]:
        """One ``{hypothesis, condition, scenario, seed, status, run_dir}`` row per planned run.

        When the study has been planned, ``generated/plan.json`` is the authority:
        its rows are the runs the runner launches, with their real output
        directories (templates, overrides and working directories already
        resolved). Otherwise the authored matrix is projected tolerantly
        (:func:`~silisocs.evaluations.study_matrix.matrix_cells`) onto the default
        run-dir layout; a cell whose directory an override moves off that layout is
        reported ``skipped`` rather than a false ``pending``. ``reuse_existing``
        runs are ``reused``; a run is ``complete`` when its ``RUN_COMPLETE.json``
        marker exists.
        """
        planned = (self.plan or {}).get("plan")
        if isinstance(planned, list) and planned:
            return [self._planned_progress_row(row) for row in planned if isinstance(row, dict)]
        return [self._matrix_progress_row(cell) for cell in matrix_cells(self.definition)]

    def _planned_run_dir(self, planned: Any) -> Path | None:
        if not isinstance(planned, str) or not planned:
            return None
        path = Path(planned).expanduser()
        if path.is_absolute():
            return path
        # Relative plan paths are anchored at the repo root that holds
        # experiments/studies/<id>/ (see study_matrix.study_workspace).
        parents = self.study_dir.resolve().parents
        depth = len(STUDIES_ROOT.parts)
        return parents[depth] / path if len(parents) > depth else None

    def _planned_progress_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Project one ``plan.json`` row onto its completion marker."""
        reused = row.get("mode") == "reuse_existing"
        run_dir = None if reused else self._planned_run_dir(row.get("planned_output_dir"))
        if reused:
            status = "reused"
        elif run_dir is None:
            status = "skipped"
        else:
            status = "complete" if (run_dir / RUN_COMPLETE_MARKER).is_file() else "pending"
        return {
            "hypothesis": row.get("hypothesis"),
            "condition": row.get("condition"),
            "scenario": row.get("scenario"),
            "seed": row.get("seed"),
            "status": status,
            "run_dir": str(row.get("reused_source") or "") if reused else str(run_dir or ""),
        }

    def _matrix_progress_row(self, cell: MatrixCell) -> dict[str, Any]:
        """One matrix cell projected onto the default run-dir layout.

        A completion marker at the default location wins outright — the standard
        ``output_root_override`` template resolves to exactly this layout, so an
        override must not hide a run that demonstrably completed here. Only when
        the marker is absent does an override mean "path unknown": reported
        ``skipped``, never falsely ``pending``.
        """
        row = {
            "hypothesis": cell.hypothesis,
            "condition": cell.condition,
            "scenario": cell.scenario,
            "seed": cell.seed,
        }
        if cell.reused_source is not None:
            return {**row, "status": "reused", "run_dir": cell.reused_source}
        run_dir = self.study_dir / default_run_dir(
            cell.hypothesis, cell.condition, str(cell.scenario), cell.seed
        )
        if (run_dir / RUN_COMPLETE_MARKER).is_file():
            status = "complete"
        elif cell.custom_output:
            status = "skipped"
        else:
            status = "pending"
        return {**row, "status": status, "run_dir": str(run_dir)}

    @cached_property
    def repro_lock(self) -> dict[str, Any] | None:
        """The study's ``repro_lock.json`` (environment provenance + run records)."""
        return _load_json(self.study_dir / "generated" / "repro_lock.json")

    @property
    def provenance(self) -> dict[str, Any]:
        provenance = (self.repro_lock or {}).get("environment")
        return provenance if isinstance(provenance, dict) else {}


def load_study(study_dir: str | Path) -> StudyArtifact:
    """Load a study directory (``experiments/studies/<id>``) into a StudyArtifact."""
    return StudyArtifact(Path(study_dir))

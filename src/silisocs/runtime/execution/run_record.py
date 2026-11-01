"""A run's final record: metrics, usage summary, health warnings, run events and
the manifest, written however the run ends.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from omegaconf import DictConfig, OmegaConf

from silisocs.environments.gm.base_game_master import named_backends
from silisocs.evaluations.vocabulary import HEALTH_COUNTERS, RunStatus
from silisocs.runtime.execution.branching import branch_lineage as _branch_lineage
from silisocs.runtime.execution.manifest import backend_committed_nothing, write_run_manifest
from silisocs.runtime.execution.process import resolve_project_root, sigterm_deferred
from silisocs.runtime.execution.run_events import RunEventLog
from silisocs.runtime.telemetry import SimMetricsCollector, collect_usage_summary


def record_llm_usage_summary(cfg: Any, *, models: Any, metrics: Any) -> None:
    """Record a run-level LLM token-usage summary (+cost when priced) to sim_metrics.

    ``sim.llm.pricing`` (``{input_per_1m, output_per_1m}``) is optional; without
    it only token counts are reported.
    """
    if not models:
        return
    pricing = OmegaConf.select(cfg, "sim.llm.pricing")
    pricing_map = (
        cast(dict, OmegaConf.to_container(pricing, resolve=True))
        if isinstance(pricing, DictConfig)
        else None
    )
    # ``models`` is already deduped by effective config (build_deduped_models).
    metrics.set_meta("llm_usage", collect_usage_summary(list(models.values()), pricing_map))


def resolved_llm_provider(cfg: Any) -> str:
    """The provider string the run actually used, for run provenance.

    ``llm_name`` alone is provenance-misleading: an offline ``provider=scripted``
    run keeps whatever ``sim.llm.name`` the scenario declared (``gpt-4o-mini``),
    so the manifest read as if a real model had been called. Mirrors the model
    factory's own resolution, where ``sim.llm.disabled`` outranks ``provider``.
    """
    if bool(OmegaConf.select(cfg, "sim.llm.disabled") or False):
        return "disabled"
    return str(OmegaConf.select(cfg, "sim.llm.provider") or "").strip()


def warn_degraded_health(metrics: SimMetricsCollector, logger: logging.Logger) -> None:
    """Surface degraded-run signals so silent failures cannot pass as clean runs."""
    for counter_name, description in HEALTH_COUNTERS.items():
        count = metrics.counter(counter_name)
        if count:
            logger.warning(f"⚠ DEGRADED RUN: {count} {description} (see sim_metrics.json)")


def warn_silent_backends(game_masters: Sequence[Any], logger: logging.Logger) -> None:
    """Surface backends that committed no structured action events.

    Invoke-layer auto-logging covers ordinary ``@app_action`` calls. This warning
    catches runs where no action committed, or where a custom dispatch path
    bypassed invoke without calling ``BackendApp.log_event`` itself.
    """
    for gm in game_masters:
        for name, backend_type, backend in named_backends(gm):
            if backend_committed_nothing(backend):
                _warn_silent_backend(logger, name, backend_type)


def _warn_silent_backend(logger: logging.Logger, name: str, backend_type: str) -> None:
    logger.warning(
        f"⚠ NO ACTION EVENTS: backend {backend_type or '?'!r} "
        f"(game master {name or '?'!r}) committed no structured action events, "
        "so analysis of this run will show nothing it did. Either no agent action succeeded, "
        "its actions opted out of auto-logging, or a custom dispatch path bypassed the invoke "
        "layer without calling log_event(source_user, label, data) (see docs/backends.md)."
    )


@dataclass
class RunRecord:
    """What a run's final record (metrics, manifest, run events) is written from.

    Filled in as the run is built, so a run that fails anywhere after its output
    directory is known still leaves a manifest saying how it ended.
    """

    cfg: DictConfig
    output_dir: str
    metrics: SimMetricsCollector
    logger: logging.Logger
    game_masters: list[Any] = field(default_factory=list)
    models: dict[str, Any] = field(default_factory=dict)
    run_events: RunEventLog | None = None
    # Set by the session when interactive control ended the loop before its last step.
    stopped: bool = False

    @property
    def run_stats_path(self) -> str:
        return os.path.join(self.output_dir, "run_stats.log")

    def log_startup_phase(self, phase_name: str, duration_s: float, details: str = "") -> None:
        """Log a named startup phase's duration to the logger and run-stats file."""
        line = f"Startup {phase_name}: {duration_s:.2f}s" + (f" {details}" if details else "")
        self.logger.info(line)
        self.append_stats_line(line)

    def append_stats_line(self, line: str) -> None:
        """Append one line to the run's ``run_stats.log``."""
        with open(self.run_stats_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def write_manifest(self, status: RunStatus, error: str = "") -> Path | None:
        snapshot = self.metrics.to_dict()
        return write_run_manifest(
            output_dir=self.output_dir,
            status=status,
            error=error,
            meta=snapshot.get("meta"),
            counters=snapshot.get("counters"),
            game_masters=self.game_masters,
            project_root=resolve_project_root(),
            lineage=_branch_lineage(self.cfg),
        )

    @contextlib.contextmanager
    def recording(self) -> Iterator[None]:
        """Record the run's outcome — success, stopped, failed, or interrupted — on exit."""
        try:
            yield
        except KeyboardInterrupt:
            self._finish(RunStatus.INTERRUPTED, "interrupted")
            raise
        except BaseException as exc:
            self.logger.exception("Simulation execution failed before completion marker.")
            self._finish(RunStatus.FAILED, str(exc) or type(exc).__name__)
            raise
        self._finish(RunStatus.STOPPED if self.stopped else RunStatus.SUCCESS)

    def _finish(self, status: RunStatus, error: str = "") -> None:
        with sigterm_deferred():
            self._write_final_record(status, error)

    def _write_final_record(self, status: RunStatus, error: str) -> None:
        self.metrics.mark_sim_end()
        record_llm_usage_summary(self.cfg, models=self.models, metrics=self.metrics)
        # The terminal manifest first: whatever fails after it, the run never stays
        # recorded as "running". (Never raises; see the manifest module docstring.)
        manifest_path = self.write_manifest(status, error)
        if manifest_path is not None:
            self.logger.info("Wrote run manifest to: %s", manifest_path)
        self.metrics.write_json(self.output_dir)

        completion_line = (
            f"Simulation complete: status={status.value} episodes={self.cfg.num_steps} "
            f"output_dir={self.output_dir}" + (f" error={error}" if error else "")
        )
        self.logger.info(completion_line)
        warn_degraded_health(self.metrics, self.logger)
        warn_silent_backends(self.game_masters, self.logger)
        self.append_stats_line(completion_line)

        if self.run_events is not None:
            self.run_events.emit("status", status=status.value, error=error or None)

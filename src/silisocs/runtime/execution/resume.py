"""Checkpoint resume planning for the runtime entrypoint.

Turns the ``sim.checkpoint`` config into the one fresh-start-vs-resume decision a
run makes, before it writes anything into its output directory:

- a fresh start refuses an output directory that already holds a run (appending to
  its event logs and database would silently mix two runs);
- an auto-resume refuses a config that drifted from the run it would continue;
- an in-place resume from checkpoint ``N`` truncates the event logs to episodes
  ``< N``, dropping what a crashed attempt logged past its last checkpoint.

The resulting :class:`ResumePlan` names the checkpoint (if any) to restore from, the
start step, the restore strategy and its action-event logs, and which game masters
carry an authoritative snapshot.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.action_events import (
    resolve_action_event_files,
    resolve_exposure_event_files,
    resolve_harness_event_files,
    resolve_probe_event_files,
)
from silisocs.initialization.context import InitializationContext
from silisocs.runtime.checkpointing import (
    CheckpointRestoreStrategy,
    build_checkpoint_restore,
    checkpoint_authoritative_gm_names,
    checkpoint_runtime_metadata,
    checkpoint_schedule,
    has_checkpoints,
    load_checkpoint_file,
    resolve_checkpoint_source,
    select_resume_source,
)
from silisocs.runtime.io import close_jsonl_writers, rewrite_jsonl

EFFECTIVE_CONFIG_FILENAME = "effective_config.yaml"
PROMPTS_FILENAME = "prompts_and_responses.jsonl"

# Keys a continuation may legitimately change: extending the run, where it is
# written, and the checkpoint cadence itself (``jobname_format`` interpolates
# ``num_steps``).
_RESUMABLE_KEYS = frozenset({"num_steps", "jobname_format", "output_dir", "sim.checkpoint"})


@dataclass
class ResumePlan:
    """The resolved resume decision handed back to the session.

    On a fresh start ``checkpoint_data``/``checkpoint_restore`` are ``None`` and the
    remaining fields hold their fresh-start defaults.
    """

    start_step: int = 0
    checkpoint_data: dict[str, Any] | None = None
    checkpoint_restore: CheckpointRestoreStrategy | None = None
    action_event_files: list[Path] = field(default_factory=list)
    authoritative_gm_names: frozenset[str] = frozenset()
    checkpoint_meta: dict[str, Any] = field(default_factory=dict)

    def initializer_context(self, context: InitializationContext) -> InitializationContext:
        """``context`` with the checkpoint metadata attached when resuming."""
        if self.checkpoint_data is None:
            return context
        # ``replace`` copies every other field verbatim, so a new field on
        # InitializationContext can never be silently dropped here.
        return replace(context, checkpoint=self.checkpoint_meta)


def plan_checkpoint_resume(
    *,
    checkpoint_cfg: Any,
    output_dir: str,
    current_config: Mapping[str, Any],
    metrics: Any,
    logger: logging.Logger,
) -> ResumePlan:
    """Resolve the resume source and build the restore plan (see module docstring).

    ``current_config`` is the run's resolved, redacted config — the same content
    written to ``effective_config.yaml`` — compared against the previous run's copy
    before an auto-resume.
    """
    source_run = getattr(checkpoint_cfg, "source_run", None)
    source_step = getattr(checkpoint_cfg, "source_step", None)
    auto_resume = getattr(checkpoint_cfg, "auto_resume", True)
    restore_cfg = getattr(checkpoint_cfg, "restore", None)
    checkpoint_schedule(checkpoint_cfg)  # a malformed save cadence fails before the run
    if not isinstance(auto_resume, bool):
        raise ValueError(f"sim.checkpoint.auto_resume must be true or false; got {auto_resume!r}.")
    if source_step is not None and not source_run:
        raise ValueError("sim.checkpoint.source_step requires sim.checkpoint.source_run.")
    if source_run and restore_cfg is None:
        raise ValueError("sim.checkpoint.source_run requires sim.checkpoint.restore.")

    source_path = select_resume_source(
        source_run,
        auto_resume=auto_resume,
        restore_present=restore_cfg is not None,
        output_dir=output_dir,
    )
    in_place = source_path is not None and source_path.resolve() == Path(output_dir).resolve()
    if not in_place:
        _refuse_prior_run(Path(output_dir))
    if source_path is None:
        return ResumePlan()
    if in_place and not source_run:
        _refuse_config_drift(Path(output_dir), current_config)

    resume_path = resolve_checkpoint_source(source_path, source_step)
    action_event_files = resolve_action_event_files(source_path)
    checkpoint_restore = build_checkpoint_restore(restore_cfg)

    with metrics.phase("checkpoint_load"):
        checkpoint_data = load_checkpoint_file(resume_path)
        authoritative = checkpoint_authoritative_gm_names(checkpoint_data)
        checkpoint_meta = checkpoint_runtime_metadata(checkpoint_data)

    default_step = checkpoint_data.get("step")
    if default_step is None:
        raise ValueError("Checkpoint is missing required `step` value.")
    start_step = int(default_step)
    if in_place:
        truncate_event_logs(output_dir, before_episode=start_step)

    logger.info(
        "%s from checkpoint %s at step %d",
        "Auto-resuming" if not source_run else "Restoring",
        resume_path,
        start_step,
    )
    checkpoint_meta["auto_resumed"] = not source_run
    checkpoint_meta["checkpoint_step"] = start_step
    checkpoint_meta["checkpoint_file"] = str(resume_path)
    checkpoint_meta["source_run"] = str(source_path)
    checkpoint_meta["action_events_files"] = [str(p) for p in action_event_files]
    checkpoint_meta["authoritative_gm_names"] = sorted(authoritative)
    return ResumePlan(
        start_step=start_step,
        checkpoint_data=checkpoint_data,
        checkpoint_restore=checkpoint_restore,
        action_event_files=action_event_files,
        authoritative_gm_names=authoritative,
        checkpoint_meta=checkpoint_meta,
    )


def truncate_event_logs(run_dir: str | Path, *, before_episode: int) -> None:
    """Drop event-log rows for episodes ``>= before_episode`` (setup rows stay).

    A resumed run re-executes those episodes; the rows a crashed attempt logged for
    them would otherwise duplicate the re-run's.
    """
    close_jsonl_writers(run_dir)
    event_files = [
        *resolve_action_event_files(run_dir),
        *resolve_exposure_event_files(run_dir),
        *resolve_probe_event_files(run_dir),
        *resolve_harness_event_files(run_dir),
    ]
    for path in event_files:
        rewrite_jsonl(path, lambda row: _before(row.get("episode"), before_episode))
    prompts = Path(run_dir) / PROMPTS_FILENAME
    if prompts.is_file():
        rewrite_jsonl(prompts, lambda row: _before(row.get("episode_idx"), before_episode))


def _before(episode: Any, limit: int) -> bool:
    return episode is None or int(episode) < limit


def _refuse_prior_run(output_dir: Path) -> None:
    """Refuse a fresh start (or a branch child) into a directory a run already wrote to."""
    if (
        (output_dir / EFFECTIVE_CONFIG_FILENAME).is_file()
        or has_checkpoints(output_dir)
        or resolve_action_event_files(output_dir)
    ):
        raise ValueError(
            f"Output directory {output_dir} already holds a run, and this run is not "
            "resuming it (no checkpoint to auto-resume, or sim.checkpoint.auto_resume=false). "
            "Starting fresh there would append to that run's event logs and database. "
            "Use a new output_dir, or delete the old run first."
        )


def _refuse_config_drift(output_dir: Path, current_config: Mapping[str, Any]) -> None:
    """Refuse to auto-resume a checkpoint written under a different config."""
    previous_path = output_dir / EFFECTIVE_CONFIG_FILENAME
    if not previous_path.is_file():
        raise ValueError(
            f"Cannot auto-resume {output_dir}: it has checkpoints but no "
            f"{EFFECTIVE_CONFIG_FILENAME} to verify the config against. Resume it "
            "explicitly with sim.checkpoint.source_run, or use a new output_dir."
        )
    previous = yaml.safe_load(previous_path.read_text(encoding="utf-8")) or {}
    drift = sorted(_config_drift(previous, current_config))
    if drift:
        raise ValueError(
            f"Cannot auto-resume {output_dir}: the config changed since its checkpoints "
            f"were written ({', '.join(drift)}). Revert the change, use a new output_dir, "
            "or continue deliberately with sim.checkpoint.source_run."
        )


def _config_drift(previous: Any, current: Any, prefix: str = "") -> set[str]:
    """Dotted keys whose values differ, ignoring :data:`_RESUMABLE_KEYS`."""
    if prefix in _RESUMABLE_KEYS:
        return set()
    if isinstance(previous, Mapping) and isinstance(current, Mapping):
        return {
            key
            for name in set(previous) | set(current)
            for key in _config_drift(
                previous.get(name), current.get(name), f"{prefix}.{name}" if prefix else str(name)
            )
        }
    return set() if previous == current else {prefix}

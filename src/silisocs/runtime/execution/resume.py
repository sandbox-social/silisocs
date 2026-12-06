"""Checkpoint resume planning for the runtime entrypoint.

Turns the ``sim.checkpoint`` config into the one fresh-start-vs-resume decision a
run makes, before it writes anything into its output directory:

- a fresh start (or a branch child) refuses an output directory that already
  holds a run's data — appending to its event logs and database would silently mix
  two runs; a directory holding only a failed attempt's config/manifest is reused;
- an auto-resume refuses a config that drifted from the run it would continue, and
  a run whose checkpoint already covers ``num_steps``;
- once an in-place resume from checkpoint ``N`` has restored, the abandoned
  timeline leaves the working files (:func:`discard_abandoned_timeline`): event-log
  rows for episodes ``>= N`` and, on a rewind, the live interventions applied at
  ``>= N`` and the checkpoints later than ``N``. Nothing is deleted: what leaves is
  moved to ``abandoned_timelines/step_<N>_<UTC time>/``;
- a resume into another directory (a branch, or a plain ``source_run``) copies the
  source run's live interventions before ``N`` (:func:`inherit_live_interventions`).

The resulting :class:`ResumePlan` names the checkpoint (if any) to restore from, the
start step, the restore strategy and its action-event logs, and which game masters
carry an authoritative snapshot.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.action_events import (
    EVENT_STREAMS,
    RUN_ARTIFACT_FILES,
    resolve_action_event_files,
    resolve_stream_files,
)
from silisocs.evaluations.action_events import RUN_MANIFEST_FILENAME as MANIFEST_FILENAME
from silisocs.evaluations.vocabulary import RunStatus
from silisocs.initialization.context import InitializationContext
from silisocs.runtime.checkpointing import (
    CheckpointRestoreStrategy,
    build_checkpoint_restore,
    checkpoint_authoritative_gm_names,
    checkpoint_runtime_metadata,
    checkpoint_schedule,
    discard_checkpoints_after,
    has_checkpoints,
    list_checkpoint_steps,
    load_checkpoint_file,
    resolve_checkpoint_source,
    select_resume_source,
)
from silisocs.runtime.execution.config_drift import config_drift
from silisocs.runtime.io import close_jsonl_writers, iter_jsonl, rewrite_jsonl
from silisocs.simulation_engines.control import (
    LIVE_INTERVENTIONS_FILE,
    append_live_intervention,
    read_live_interventions,
)

EFFECTIVE_CONFIG_FILENAME = "effective_config.yaml"
PROMPTS_FILENAME = "prompts_and_responses.jsonl"
SIM_METRICS_FILENAME = "sim_metrics.json"

# Paths a continuation may legitimately change: extending the run, where it is
# written, the checkpoint cadence, and interactive run control (a Studio run may be
# continued from the CLI).
_RESUMABLE_PATHS = ("num_steps", "output_dir", "sim.checkpoint", "sim.engine.control")

_LOGGER = logging.getLogger(__name__)


@dataclass
class ResumePlan:
    """The resolved resume decision handed back to the session.

    On a fresh start ``checkpoint_data``/``checkpoint_restore`` are ``None`` and the
    remaining fields hold their fresh-start defaults. ``in_place`` marks a resume of
    the run's own output directory; ``previous_metrics`` is then that run's
    ``sim_metrics.json``, so the resumed segment continues its telemetry.
    """

    start_step: int = 0
    checkpoint_data: dict[str, Any] | None = None
    checkpoint_restore: CheckpointRestoreStrategy | None = None
    action_event_files: list[Path] = field(default_factory=list)
    authoritative_gm_names: frozenset[str] = frozenset()
    checkpoint_meta: dict[str, Any] = field(default_factory=dict)
    in_place: bool = False
    previous_metrics: dict[str, Any] | None = None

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
    derived_paths: Collection[str] = (),
) -> ResumePlan:
    """Resolve the resume source and build the restore plan (see module docstring).

    ``current_config`` is the run's resolved, redacted config — the same content
    written to ``effective_config.yaml`` — compared against the previous run's copy
    before an auto-resume; ``derived_paths`` are its interpolated leaves, which the
    comparison skips.
    """
    source_run = getattr(checkpoint_cfg, "source_run", None)
    source_step = getattr(checkpoint_cfg, "source_step", None)
    auto_resume = getattr(checkpoint_cfg, "auto_resume", True)
    restore_cfg = getattr(checkpoint_cfg, "restore", None)
    is_branch = bool(getattr(getattr(checkpoint_cfg, "branch", None), "id", None))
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
        _refuse_prior_run_data(Path(output_dir), is_branch=is_branch)
    if source_path is None:
        return ResumePlan()
    if in_place and not source_run:
        _refuse_finished_run(Path(output_dir), current_config)
        _refuse_config_drift(Path(output_dir), current_config, derived_paths)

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
    num_steps = current_config.get("num_steps")
    if not is_branch and isinstance(num_steps, int) and start_step >= num_steps:
        raise ValueError(
            f"Nothing to run: checkpoint {resume_path} already covers step {start_step} and "
            f"num_steps={num_steps}. Raise num_steps to extend the run, or use a new output_dir."
        )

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
    metrics_path = Path(output_dir) / SIM_METRICS_FILENAME
    return ResumePlan(
        start_step=start_step,
        checkpoint_data=checkpoint_data,
        checkpoint_restore=checkpoint_restore,
        action_event_files=action_event_files,
        authoritative_gm_names=authoritative,
        checkpoint_meta=checkpoint_meta,
        in_place=in_place,
        previous_metrics=(
            json.loads(metrics_path.read_text(encoding="utf-8"))
            if in_place and metrics_path.is_file()
            else None
        ),
    )


def inherit_live_interventions(source_run: str | Path, output_dir: str | Path, step: int) -> None:
    """Give a resume from ``step`` into ``output_dir`` the live interventions applied before it.

    They already happened in ``source_run`` (left untouched), so they are the new
    directory's history too (its resumes replay them); the source's later ones are
    its own future. A directory that already has a record (a re-launch) must agree.
    """
    inherited = [row for row in read_live_interventions(source_run) if int(row["at_step"]) < step]
    present = [row for row in read_live_interventions(output_dir) if int(row["at_step"]) < step]
    if present:
        if present != inherited:
            raise ValueError(
                f"The live interventions before checkpoint step {step} in {output_dir} differ "
                f"from those of {source_run}: they already happened there and cannot change."
            )
        return
    for row in inherited:
        append_live_intervention(output_dir, row)


def discard_abandoned_timeline(run_dir: str | Path, *, step: int) -> Path | None:
    """After an in-place restore to ``step``, move what came after it out of the working files.

    Event-log rows for episodes ``>= step`` always leave (the resumed run re-executes
    those episodes). On a rewind — checkpoints later than ``step`` exist — the live
    interventions applied at ``>= step`` and those checkpoints leave too; a resume
    from the latest checkpoint keeps its live record, whose rows for the re-run
    steps fire again. Nothing is deleted: what leaves goes, at its run-relative
    path, to one new ``abandoned_timelines/step_<step>_<UTC time>/`` folder, which
    is returned (None when nothing left). Logs and record go before checkpoints, so
    a crash midway still reads as a rewind when relaunched. Called only once the
    checkpoint has been applied, so a failed restore leaves the timeline intact.
    """
    run = Path(run_dir)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    archive = run / RUN_ARTIFACT_FILES["abandoned_timelines"] / f"step_{step}_{stamp}"
    moved = truncate_event_logs(run, before_episode=step, archive=archive)
    if any(saved > step for saved in list_checkpoint_steps(run)):
        record = run / LIVE_INTERVENTIONS_FILE
        moved |= _move_rows(record, lambda row: int(row["at_step"]) < step, run, archive)
        moved |= bool(discard_checkpoints_after(run, step, move_to=archive / "checkpoints"))
    return archive if moved else None


def truncate_event_logs(run_dir: str | Path, *, before_episode: int, archive: Path) -> bool:
    """Move event-log rows for episodes ``>= before_episode`` to ``archive``.

    A resumed run re-executes those episodes; the rows an earlier attempt logged for
    them would otherwise duplicate the re-run's. Rows without an episode (setup rows,
    and harness-proxy prompt rows, which sit outside the engine's per-turn context)
    stay. ``run_end`` probe rows go: the resumed run takes its own terminal measurement.
    Returns whether any row moved.
    """
    run = Path(run_dir)
    close_jsonl_writers(run)
    # Every registered event stream (a new stream is truncated with no edit here).
    event_files = [path for key in EVENT_STREAMS for path in resolve_stream_files(run, key)]

    def keep_event(row: dict[str, Any]) -> bool:
        return _before(row.get("episode"), before_episode) and row.get("anchor") != "run_end"

    def keep_prompt(row: dict[str, Any]) -> bool:
        return _before(row.get("episode_idx"), before_episode)

    moved = [_move_rows(path, keep_event, run, archive) for path in event_files]
    return _move_rows(run / PROMPTS_FILENAME, keep_prompt, run, archive) or any(moved)


def _move_rows(
    path: Path, keep: Callable[[dict[str, Any]], bool], run: Path, archive: Path
) -> bool:
    """Move the rows of ``path`` that ``keep`` refuses to its run-relative path in ``archive``.

    The copy is on disk (fsync) before ``path`` is rewritten, so a crash between the
    two loses nothing. A file that loses no rows is not copied, and is rewritten only
    to cut a torn last line (a killed writer's), which the run's appends would follow.
    """
    if not path.is_file():
        return False
    leaving = (row for row in iter_jsonl(path, tolerate_torn_tail=True) if not keep(row))
    first = next(leaving, None)
    if first is None:
        if _torn(path):
            rewrite_jsonl(path, keep)
        return False
    target = archive / path.relative_to(run)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as handle:
        for row in itertools.chain([first], leaving):
            handle.write(json.dumps(row, ensure_ascii=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    rewrite_jsonl(path, keep)
    return True


def _torn(path: Path) -> bool:
    """Whether ``path`` ends mid-line (its writer was killed mid-append)."""
    with path.open("rb") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            return False
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) != b"\n"


def _before(episode: Any, limit: int) -> bool:
    return episode is None or int(episode) < limit


def _holds_run_data(output_dir: Path) -> bool:
    """Whether a run's data (not just its config/manifest) is already in ``output_dir``."""
    return (
        has_checkpoints(output_dir)
        or any(resolve_stream_files(output_dir, key) for key in EVENT_STREAMS)
        or (output_dir / PROMPTS_FILENAME).is_file()
        or any(output_dir.glob("*.db"))
        or any(output_dir.glob("*/*.db"))
    )


def _refuse_prior_run_data(output_dir: Path, *, is_branch: bool) -> None:
    """Refuse a fresh start (or a branch child) into a directory holding a run's data."""
    if not _holds_run_data(output_dir):
        return
    if is_branch:
        raise ValueError(
            f"Branch output directory {output_dir} already holds data from an earlier "
            "attempt. A branch child restores from its parent on every launch, so relaunch "
            "it into a fresh output_dir."
        )
    status = _previous_status(output_dir)
    ended = f"ended {status!r} before its first checkpoint" if status else "has no checkpoint"
    raise ValueError(
        f"Output directory {output_dir} already holds a run's data, and that run {ended} "
        "(or sim.checkpoint.auto_resume=false), so there is nothing to resume. Starting "
        "fresh there would append to its event logs and database: delete the old run "
        "or use a new output_dir."
    )


def _previous_status(output_dir: Path) -> str:
    manifest = output_dir / MANIFEST_FILENAME
    if not manifest.is_file():
        return ""
    return str(json.loads(manifest.read_text(encoding="utf-8")).get("status") or "")


def _refuse_finished_run(output_dir: Path, current_config: Mapping[str, Any]) -> None:
    """Refuse to auto-resume a run that already completed the same ``num_steps``.

    Its last checkpoint may predate its last episodes (a save cadence coarser than
    one step), so resuming would re-run that tail and overwrite a finished result.
    Raising ``num_steps`` is the deliberate way to extend it.
    """
    if _previous_status(output_dir) != RunStatus.SUCCESS:
        return
    previous_steps = _previous_config(output_dir).get("num_steps")
    if previous_steps == current_config.get("num_steps"):
        raise ValueError(
            f"Run {output_dir} already completed num_steps={previous_steps}; relaunching it "
            "would re-run its last episodes and overwrite its results. Use a new "
            "output_dir, or raise num_steps to extend it."
        )


def _previous_config(output_dir: Path) -> dict[str, Any]:
    """The previous run's effective config, or a clear error when it is missing."""
    previous_path = output_dir / EFFECTIVE_CONFIG_FILENAME
    if not previous_path.is_file():
        raise ValueError(
            f"Cannot auto-resume {output_dir}: it has checkpoints but no "
            f"{EFFECTIVE_CONFIG_FILENAME} to verify the config against. Resume it "
            "explicitly with sim.checkpoint.source_run, or use a new output_dir."
        )
    return dict(yaml.safe_load(previous_path.read_text(encoding="utf-8")) or {})


def _refuse_config_drift(
    output_dir: Path, current_config: Mapping[str, Any], derived_paths: Collection[str]
) -> None:
    """Refuse to auto-resume a checkpoint written under a different config."""
    previous = _previous_config(output_dir)
    drift, added = config_drift(
        previous, current_config, exempt=_RESUMABLE_PATHS, derived=derived_paths
    )
    if added:
        _LOGGER.warning(
            "Resuming %s under config keys its checkpoints predate (likely new defaults "
            "from a silisocs upgrade): %s",
            output_dir,
            ", ".join(added),
        )
    if drift:
        raise ValueError(
            f"Cannot auto-resume {output_dir}: the config changed since its checkpoints "
            f"were written ({', '.join(drift)}). Revert the change, use a new output_dir, "
            "or continue deliberately with sim.checkpoint.source_run."
        )

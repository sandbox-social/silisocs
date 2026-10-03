"""Where a run writes: validate the config, resolve the output directory, decide
fresh start vs resume, and write the redacted effective config.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml
from hydra.core.hydra_config import HydraConfig
from hydra.types import RunMode
from omegaconf import DictConfig, OmegaConf

from silisocs.exceptions import ConfigurationError
from silisocs.runtime.configuration.validation import validate_scenario_config
from silisocs.runtime.execution.config_drift import interpolated_paths
from silisocs.runtime.execution.process import PACKAGE_ROOT, resolve_project_root
from silisocs.runtime.execution.resume import (
    EFFECTIVE_CONFIG_FILENAME,
    ResumePlan,
    plan_checkpoint_resume,
)
from silisocs.runtime.io import redact_secrets
from silisocs.runtime.io.atomic import write_text_atomic
from silisocs.runtime.telemetry import SimMetricsCollector


class ConfigValidationError(ConfigurationError):
    """A scenario config rejected by :func:`validate_scenario_config`.

    Distinct from a plain ``ValueError`` so the CLI can report bad user input as
    one actionable message instead of a stack trace, while a genuine internal
    bug still surfaces its full traceback.

    Only the exception types the validators raise deliberately (``ValueError``
    and ``FileNotFoundError``) are wrapped. A validator's own ``AttributeError``
    or ``TypeError`` is a bug in this codebase, not bad user input, and keeps its
    traceback rather than masquerading as a one-line config error.
    """


def hydra_run_dir() -> str | None:
    """Hydra's job output dir, or ``None`` when not running under a Hydra app."""
    try:
        return str(HydraConfig.get().runtime.output_dir)
    except ValueError:
        return None


def absolutize(cfg: DictConfig, key: str, base: Path) -> None:
    """Resolve a relative path-valued config key against ``base``."""
    value = OmegaConf.select(cfg, key)
    if value and not Path(str(value)).expanduser().is_absolute():
        OmegaConf.update(cfg, key, os.path.abspath(base / str(value)), merge=False)


def redact_multirun_snapshot() -> None:
    """Mask credentials in the ``multirun.yaml`` Hydra's sweeper wrote before any job ran.

    The sweeper saves the full config, CLI overrides included, whatever
    ``hydra.output_subdir`` says (which the packaged config sets to null so no
    per-job snapshot is written). Each job runs this first, before anything can fail.
    """
    try:
        hydra_cfg = HydraConfig.get()
    except ValueError:
        return
    path = Path(str(hydra_cfg.sweep.dir), "multirun.yaml")
    if hydra_cfg.mode != RunMode.MULTIRUN or not path.is_file():
        return
    snapshot = yaml.safe_load(path.read_text(encoding="utf-8"))
    redacted = redact_secrets(snapshot)
    if redacted != snapshot:
        # Concurrent sweep jobs may race; each write is whole.
        write_text_atomic(path, yaml.safe_dump(redacted, sort_keys=False))


def prepare_output_directory(
    cfg: DictConfig,
    metrics: SimMetricsCollector,
    logger: logging.Logger,
    *,
    explicit_output_dir: str | None = None,
) -> tuple[str, ResumePlan]:
    """Validate the config, resolve the output directory, and decide fresh vs resume.

    Runs schema validation, resolves the output directory (explicit argument,
    ``output_dir``, or Hydra's job dir, in that order), plans the resume (which
    refuses a dirty directory or a drifted config before anything is written),
    and only then writes the redacted runtime-effective config (plus a snapshot
    next to Hydra's when running under Hydra).
    """
    project_root = resolve_project_root()
    top_scenario = project_root / "scenarios" / cfg.scenario_name
    pkg_scenario = PACKAGE_ROOT / "scenarios" / cfg.scenario_name
    scenario_path = top_scenario if top_scenario.is_dir() else pkg_scenario

    with metrics.phase("config_validation"):
        try:
            validate_scenario_config(cfg, scenario_path)
        # Deliberately narrow: these are the two types the validators raise for
        # rejected user config. Anything else (AttributeError, TypeError, ...) is
        # an internal validator bug and must keep its traceback.
        except (ValueError, FileNotFoundError) as e:
            raise ConfigValidationError(f"Configuration validation failed: {e}") from e

    configured_output_dir = str(OmegaConf.select(cfg, "output_dir", default="") or "").strip()
    if explicit_output_dir is not None:
        output_dir = explicit_output_dir
    elif configured_output_dir:
        output_dir = os.path.abspath(configured_output_dir)
    else:
        hydra_dir = hydra_run_dir()
        if hydra_dir is None:
            raise ValueError(
                "No output directory: outside a Hydra invocation, pass "
                "run_simulation(cfg, output_dir=...) or set 'output_dir' "
                "in the config."
            )
        output_dir = os.path.join(hydra_dir, HydraConfig.get().job.name)

    # Disable struct mode to allow setting new keys, then re-enable.
    OmegaConf.set_struct(cfg, False)
    cfg.output_dir = output_dir
    OmegaConf.set_struct(cfg, True)
    print(f"\nOutput directory: {output_dir}")

    # The effective config is a run artifact (rendered verbatim by Studio's
    # Effective YAML panel, archived, shared): credentials are redacted first, and
    # nothing reads them back — the runtime resolves keys from live config/env.
    effective_yaml = OmegaConf.to_yaml(
        OmegaConf.create(redact_secrets(OmegaConf.to_container(cfg, resolve=True)))
    )
    try:
        resume = plan_checkpoint_resume(
            checkpoint_cfg=OmegaConf.select(cfg, "sim.checkpoint"),
            output_dir=output_dir,
            current_config=yaml.safe_load(effective_yaml),
            metrics=metrics,
            logger=logger,
            derived_paths=interpolated_paths(cfg),
        )
    except (ValueError, FileNotFoundError) as e:
        raise ConfigValidationError(str(e)) from e

    os.makedirs(output_dir, exist_ok=True)
    effective_cfg_path = os.path.join(output_dir, EFFECTIVE_CONFIG_FILENAME)
    write_text_atomic(effective_cfg_path, effective_yaml)
    logger.info("Wrote runtime-effective config to: %s", effective_cfg_path)

    # Mirror it under the Hydra run dir (configs/<run_root_name>/) — only
    # meaningful under a Hydra invocation.
    hydra_dir = hydra_run_dir()
    if hydra_dir is not None:
        config_snapshot_dir = os.path.join(hydra_dir, "configs", os.path.basename(hydra_dir))
        os.makedirs(config_snapshot_dir, exist_ok=True)
        snapshot_path = os.path.join(config_snapshot_dir, EFFECTIVE_CONFIG_FILENAME)
        write_text_atomic(snapshot_path, effective_yaml)
        logger.info("Wrote runtime-effective config snapshot to: %s", snapshot_path)
    return output_dir, resume

"""Run assembly: compose, build, initialize or restore, and run a simulation.

:func:`run_simulation` is the single path every run takes, whether it comes
from the ``silisocs`` CLI (see :mod:`silisocs.runtime.execution.cli`) or from
a notebook/orchestrator via :func:`compose_config` + :func:`run_simulation`.
It brings up the run environment, prepares the output directory (fresh start
vs resume), builds the runtime, runs the episode loop, and records how the run
ended.
"""

import contextlib
import logging
import os
import random
import signal
import sys
import threading
import time
import warnings
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, cast

import yaml

# Environment
from dotenv import find_dotenv, load_dotenv
from hydra.core.hydra_config import HydraConfig
from hydra.types import RunMode
from omegaconf import DictConfig, OmegaConf

from silisocs.agents.harness.runtime import (
    PromptProxyLogger,
    harness_usage_models,
    setup_harness_proxy,
)
from silisocs.agents.memory import build_memory_policy
from silisocs.evaluations.probes.deployment import DefaultProbeRunner
from silisocs.evaluations.vocabulary import HEALTH_COUNTERS, RunStatus
from silisocs.exceptions import ConfigurationError
from silisocs.initialization.agents import build_agent_initializer
from silisocs.initialization.context import InitializationContext
from silisocs.initialization.game_masters import build_game_master_initializer_strategy
from silisocs.initialization.simulation import build_simulation_initializer
from silisocs.runtime.checkpointing import (
    RestoreContext,
    build_checkpoint_save_strategy,
    build_per_gm_checkpoint_restores,
    load_checkpoint_into_runtime,
    restore_rng_state_from_metadata,
    run_checkpoint_restores,
    save_checkpoint,
    should_save_checkpoint,
)
from silisocs.runtime.configuration.external import (
    merge_external_group_overrides,
    register_search_path_plugin,
)

# Local imports
from silisocs.runtime.configuration.validation import validate_scenario_config
from silisocs.runtime.construction.agent_configs import build_agent_configs
from silisocs.runtime.construction.assembly import construct_runtime_with_metrics
from silisocs.runtime.construction.engines import build_engine
from silisocs.runtime.construction.game_masters import (
    build_game_masters,
    collapse_flow_chains,
    resolve_flow_chains,
)
from silisocs.runtime.construction.initialization_context import (
    build_initializer_context,
    populate_agent_data,
)
from silisocs.runtime.construction.models import build_deduped_models, build_global_llm_config
from silisocs.runtime.execution.branching import apply_branch_seed as _apply_branch_seed
from silisocs.runtime.execution.branching import branch_lineage as _branch_lineage
from silisocs.runtime.execution.branching import validate_branch_child
from silisocs.runtime.execution.config_drift import interpolated_paths
from silisocs.runtime.execution.manifest import backend_committed_nothing, write_run_manifest
from silisocs.runtime.execution.resume import (
    EFFECTIVE_CONFIG_FILENAME,
    ResumePlan,
    discard_abandoned_timeline,
    plan_checkpoint_resume,
)
from silisocs.runtime.execution.run_events import RunEventLog
from silisocs.runtime.io import close_jsonl_writers, configure_logging, redact_secrets
from silisocs.runtime.io.atomic import write_text_atomic
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.plugins import load_plugins
from silisocs.runtime.telemetry import (
    SimMetricsCollector,
    collect_usage_summary,
)
from silisocs.simulation_engines.control import build_run_control

# Package root (src/silisocs)
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
CONF_DIR = PACKAGE_ROOT / "conf"
RUNTIME_LAYER_NAME = "silisocs-native"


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


class RunInterrupted(KeyboardInterrupt):
    """SIGTERM (e.g. Studio's Stop) delivered to a running simulation.

    A ``KeyboardInterrupt`` so it takes the same path as Ctrl-C: teardown runs,
    buffered event rows are flushed, and the run is recorded as ``interrupted``.
    """


def _record_llm_usage_summary(cfg: Any, *, models: Any, metrics: Any) -> None:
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


def _resolved_llm_provider(cfg: Any) -> str:
    """The provider string the run actually used, for run provenance.

    ``llm_name`` alone is provenance-misleading: an offline ``provider=scripted``
    run keeps whatever ``sim.llm.name`` the scenario declared (``gpt-4o-mini``),
    so the manifest read as if a real model had been called. Mirrors the model
    factory's own resolution, where ``sim.llm.disabled`` outranks ``provider``.
    """
    if bool(OmegaConf.select(cfg, "sim.llm.disabled") or False):
        return "disabled"
    return str(OmegaConf.select(cfg, "sim.llm.provider") or "").strip()


def _initialize_runtime_environment() -> Path:
    """Apply runtime setup only when the simulation entrypoint is executed.

    Resolves the project root by walking up from the package location until a
    ``pyproject.toml`` is found (works both from a repo checkout and when the
    package is installed in editable mode). Falls back to ``cwd`` when running
    from an installed wheel.
    """
    print(r"""
     _ _ _
 ___(_) (_)___  ___   ___ ___
/ __| | | / __|/ _ \ / __/ __|
\__ \ | | \__ \ (_) | (__\__ \
|___/_|_|_|___/\___/ \___|___/
""")
    print("=" * 80)
    print(f"Runtime layer: {RUNTIME_LAYER_NAME}")
    warnings.filterwarnings(action="ignore", category=FutureWarning, module="concordia")
    print("=" * 80)

    project_root = _resolve_project_root()
    print(f"Project root: {project_root}")
    print("=" * 80)

    if project_root != Path.cwd():
        os.chdir(project_root)

    # Make BOTH the src layout and scenario-local code importable: with the
    # project root on sys.path, `scenarios/<name>/builders.py` resolves as
    # `scenarios.<name>.builders` (implicit namespace packages) from a plain
    # CLI invocation — not only under Studio, which patches the path itself.
    for extra in (project_root / "src", project_root):
        if extra.is_dir() and str(extra) not in sys.path:
            sys.path.insert(0, str(extra))

    print(f"Config directory: {CONF_DIR}")
    return project_root


def _resolve_project_root() -> Path:
    """Walk up from the package to find the project root (contains pyproject.toml).

    Falls back to cwd when running from an installed package without a repo
    checkout above the install location.
    """
    candidate = Path(__file__).resolve().parent
    for _ in range(8):
        if (candidate / "pyproject.toml").is_file():
            return candidate
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return Path.cwd()


@contextlib.contextmanager
def _restored_process_state() -> Iterator[None]:
    """Undo a run's process-wide side effects when it ends, however it ends.

    The run chdirs to the project root and redirects stdout to its logger; both
    are restored so an in-process caller (notebook, orchestrator) gets its own
    back. SIGTERM is translated into :class:`RunInterrupted` for the run's
    duration (main thread only — signal handlers cannot be set elsewhere), and a
    second SIGTERM falls through to the previous handler.
    """
    cwd, stdout = os.getcwd(), sys.stdout
    in_main_thread = threading.current_thread() is threading.main_thread()
    # ``getsignal`` is None for a handler installed from C: restore the default then.
    previous_handler = (
        (signal.getsignal(signal.SIGTERM) or signal.SIG_DFL) if in_main_thread else None
    )
    if in_main_thread:

        def _interrupt(_signum: int, _frame: Any) -> None:
            signal.signal(signal.SIGTERM, previous_handler)
            raise RunInterrupted("SIGTERM")

        signal.signal(signal.SIGTERM, _interrupt)
    try:
        yield
    finally:
        if in_main_thread:
            signal.signal(signal.SIGTERM, previous_handler)
        sys.stdout = stdout
        os.chdir(cwd)


@contextlib.contextmanager
def _sigterm_deferred() -> Iterator[None]:
    """Ignore SIGTERM while a run writes its final record (so it is never half-written)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handler = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, handler or signal.SIG_DFL)


def _setup_run_environment(
    cfg: DictConfig,
) -> tuple[DictConfig, SimMetricsCollector, logging.Logger]:
    """Print the banner and bring up the run environment.

    Initializes the runtime environment + metrics collector + logging, loads ``.env``,
    applies external group overrides, and loads plugins. Returns the merged ``cfg``,
    the metrics collector, and the logger the rest of the run uses.
    """
    print("\n" + "=" * 80)
    print("STARTING SIMULATION")
    print("=" * 80)
    _initialize_runtime_environment()

    metrics = SimMetricsCollector.reset()
    metrics.mark_sim_start()

    logger = logging.getLogger(__name__)
    # usecwd: search from the (project-root) working directory, not from this
    # module's install location, which never holds a user's .env for a wheel.
    dotenv_path = find_dotenv(usecwd=True)
    if dotenv_path and load_dotenv(dotenv_path):
        logger.info("Successfully loaded .env file from: %s", dotenv_path)
    else:
        logger.warning("Warning: .env file not found or empty.")

    configure_logging(logger)
    cfg = merge_external_group_overrides(cfg)
    # Import plugin modules (config `plugins:` list + silisocs.plugins entry
    # points) BEFORE validation, so registered providers/mappers/components
    # resolve like built-ins everywhere downstream.
    load_plugins(cast(Any, OmegaConf.select(cfg, "plugins", default=None)))
    return cfg, metrics, logger


def _hydra_run_dir() -> str | None:
    """Hydra's job output dir, or ``None`` when not running under a Hydra app."""
    try:
        return str(HydraConfig.get().runtime.output_dir)
    except ValueError:
        return None


def _absolutize(cfg: DictConfig, key: str, base: Path) -> None:
    """Resolve a relative path-valued config key against ``base``."""
    value = OmegaConf.select(cfg, key)
    if value and not Path(str(value)).expanduser().is_absolute():
        OmegaConf.update(cfg, key, os.path.abspath(base / str(value)), merge=False)


def _redact_multirun_snapshot() -> None:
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


def _prepare_output_directory(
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
    project_root = _resolve_project_root()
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
        hydra_dir = _hydra_run_dir()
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
    Path(effective_cfg_path).write_text(effective_yaml, encoding="utf-8")
    logger.info("Wrote runtime-effective config to: %s", effective_cfg_path)

    # Mirror it under the Hydra run dir (configs/<run_root_name>/) — only
    # meaningful under a Hydra invocation.
    hydra_dir = _hydra_run_dir()
    if hydra_dir is not None:
        config_snapshot_dir = os.path.join(hydra_dir, "configs", os.path.basename(hydra_dir))
        os.makedirs(config_snapshot_dir, exist_ok=True)
        snapshot_path = os.path.join(config_snapshot_dir, EFFECTIVE_CONFIG_FILENAME)
        Path(snapshot_path).write_text(effective_yaml, encoding="utf-8")
        logger.info("Wrote runtime-effective config snapshot to: %s", snapshot_path)
    return output_dir, resume


def _warn_degraded_health(metrics: SimMetricsCollector, logger: logging.Logger) -> None:
    """Surface degraded-run signals so silent failures cannot pass as clean runs."""
    for counter_name, description in HEALTH_COUNTERS.items():
        count = metrics.counter(counter_name)
        if count:
            logger.warning(f"⚠ DEGRADED RUN: {count} {description} (see sim_metrics.json)")


def _warn_silent_backends(game_masters: Sequence[Any], logger: logging.Logger) -> None:
    """Surface backends that committed no structured action events.

    Invoke-layer auto-logging covers ordinary ``@app_action`` calls. This warning
    catches runs where no action committed, or where a custom dispatch path
    bypassed invoke without calling ``BackendApp.log_event`` itself.
    """
    for gm in game_masters:
        if not backend_committed_nothing(gm):
            continue
        logger.warning(
            f"⚠ NO ACTION EVENTS: backend {getattr(gm, 'backend_type', '?')!r} "
            f"(game master {getattr(gm, 'name', '?')!r}) committed no structured action events, "
            "so analysis of this run will show nothing it did. Either no agent action succeeded, "
            "its actions opted out of auto-logging, or a custom dispatch path bypassed the invoke "
            "layer without calling log_event(source_user, label, data) (see docs/backends.md)."
        )


@dataclass
class _RunRecord:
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

    @property
    def run_stats_path(self) -> str:
        return os.path.join(self.output_dir, "run_stats.log")

    def log_startup_phase(self, phase_name: str, duration_s: float, details: str = "") -> None:
        """Log a named startup phase's duration to the logger and run-stats file."""
        line = f"Startup {phase_name}: {duration_s:.2f}s" + (f" {details}" if details else "")
        self.logger.info(line)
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
            project_root=_resolve_project_root(),
            lineage=_branch_lineage(self.cfg),
        )

    @contextlib.contextmanager
    def recording(self) -> Iterator[None]:
        """Record the run's outcome — success, failed, or interrupted — on exit."""
        try:
            yield
        except KeyboardInterrupt:
            self._finish(RunStatus.INTERRUPTED, "interrupted")
            raise
        except BaseException as exc:
            self.logger.exception("Simulation execution failed before completion marker.")
            self._finish(RunStatus.FAILED, str(exc) or type(exc).__name__)
            raise
        self._finish(RunStatus.SUCCESS)

    def _finish(self, status: RunStatus, error: str = "") -> None:
        with _sigterm_deferred():
            self._write_final_record(status, error)

    def _write_final_record(self, status: RunStatus, error: str) -> None:
        self.metrics.mark_sim_end()
        _record_llm_usage_summary(self.cfg, models=self.models, metrics=self.metrics)
        self.metrics.write_json(self.output_dir)

        completion_line = (
            f"Simulation complete: status={status.value} episodes={self.cfg.num_steps} "
            f"output_dir={self.output_dir}" + (f" error={error}" if error else "")
        )
        self.logger.info(completion_line)
        _warn_degraded_health(self.metrics, self.logger)
        _warn_silent_backends(self.game_masters, self.logger)
        with open(self.run_stats_path, "a", encoding="utf-8") as f:
            f.write(completion_line + "\n")

        if self.run_events is not None:
            self.run_events.emit("status", status=status.value, error=error or None)
        # Self-describing run index (never raises; see manifest module docstring).
        manifest_path = self.write_manifest(status, error)
        if manifest_path is not None:
            self.logger.info("Wrote run manifest to: %s", manifest_path)


def run_simulation(cfg: DictConfig, *, output_dir: str | os.PathLike[str] | None = None) -> Path:
    """Run a composed experiment configuration to completion (programmatic API).

    The in-process twin of the ``silisocs`` CLI, for notebooks, tools, and
    orchestrators::

        from silisocs import compose_config, run_simulation

        cfg = compose_config(overrides=["num_steps=2", "sim.llm.provider=scripted"])
        run_dir = run_simulation(cfg, output_dir="outputs/notebook_run")

    ``cfg`` is any composed experiment config (see :func:`compose_config`).
    Outside a Hydra invocation, pass ``output_dir`` explicitly or set
    ``output_dir`` in the config; a relative ``output_dir`` argument resolves
    against the caller's working directory. Returns the resolved output directory
    holding the run's artifacts (``run_manifest.json``, event logs,
    checkpoints, ...); load them with
    :func:`silisocs.evaluations.run_artifact.load_run`.
    """
    # Relative paths the caller gives resolve against the caller's working
    # directory, captured before the runtime chdirs to the project root.
    caller_cwd = Path.cwd()
    explicit_output_dir = (
        None if output_dir is None else os.path.abspath(caller_cwd / os.fspath(output_dir))
    )
    with contextlib.ExitStack() as teardown:
        _redact_multirun_snapshot()
        teardown.enter_context(_restored_process_state())
        cfg, metrics, logger = _setup_run_environment(cfg)
        _absolutize(cfg, "sim.checkpoint.source_run", caller_cwd)
        branch_seed = _apply_branch_seed(cfg)
        run_dir, resume = _prepare_output_directory(
            cfg, metrics, logger, explicit_output_dir=explicit_output_dir
        )
        if resume.previous_metrics is not None:
            metrics.continue_from(resume.previous_metrics, before_episode=resume.start_step)
        run = _RunRecord(cfg=cfg, output_dir=run_dir, metrics=metrics, logger=logger)
        # Unwound in reverse: resources registered below are released first, then
        # every event log is drained and closed, and only then is the outcome
        # recorded — so the final manifest never precedes the rows it indexes.
        teardown.enter_context(run.recording())
        teardown.callback(close_jsonl_writers, run_dir)
        _build_and_run(cfg, run, resume, teardown, branch_seed)
    return Path(run_dir)


class _Initializers(NamedTuple):
    """The ``sim.initialization`` phases, plus the context they all initialize from."""

    agents: Any
    game_masters: Any
    simulation: Any
    context: InitializationContext


@dataclass
class _Runtime:
    """The constructed runtime, plus what a checkpoint restore rebuilds it with."""

    objects: Any
    models: dict[str, Any]
    object_to_model: dict[str, str]
    memory_factory: Any


def _build_and_run(
    cfg: DictConfig,
    run: _RunRecord,
    resume: ResumePlan,
    teardown: contextlib.ExitStack,
    branch_seed: int | None,
) -> None:
    """Build the runtime, initialize or restore it, and run the episode loop.

    Every resource that must be released (backends, the harness proxy, the run
    controller) is registered on ``teardown`` as soon as it exists.
    """
    metrics, output_dir, start_step = run.metrics, run.output_dir, resume.start_step
    game_masters, agent_configs = _build_specs(cfg, run)

    t0 = time.time()
    initializers = _build_initializers(cfg, resume, agent_configs)
    run.log_startup_phase(
        "build_initializers", time.time() - t0, "phases=agents,game_masters,simulation"
    )

    random.seed(cfg.seed)
    print(f"\n✓ Random seed set to: {cfg.seed}")
    _record_run_meta(cfg, metrics, agent_configs, game_masters, output_dir)

    instances = agent_configs + game_masters
    prompts_file = os.path.join(output_dir, "prompts_and_responses.jsonl")
    # Global sim.llm block is the universal baseline; per-instance `model` dicts
    # (scalar names already arrive as {'name': ...}) override it field-by-field.
    # Built off MODEL_FIELDS in construction/models.py so it can't drift from the resolver.
    global_llm = build_global_llm_config(cfg.sim.llm)

    # One model per distinct effective config (global sim.llm layered with each
    # instance's per-class `model` override); deduped in construction/models.py.
    t0 = time.time()
    with metrics.phase("model_creation"):
        models, object_to_model, model = build_deduped_models(instances, global_llm, prompts_file)
    run.models = models
    run.log_startup_phase("model_creation", time.time() - t0, f"unique_models={len(models)}")

    # The flow -> GM-sequence routing topology is engine/scheduling config (not GM
    # state): the step strategy routes by it and the checkpoint replay router needs
    # it. Resolve once from config and hand it to both consumers.
    flow_chains = resolve_flow_chains(cfg)
    sim_engine = build_engine(
        cfg, flow_chains=flow_chains, sim_roles=initializers.context.sim_roles
    )

    runtime = _construct_runtime(cfg, run, instances, object_to_model, teardown)
    _attach_harness_proxy(runtime, prompts_file, teardown)
    _attach_probe_runner(cfg, sim_engine, output_dir)
    _attach_run_control(cfg, sim_engine, output_dir, teardown)

    # Purpose-built live signal: the loop emits step boundaries here and
    # observers tail this one file (see runtime/execution/run_events.py).
    # A fresh (non-resumed) run truncates a previous run's stale feed.
    run.run_events = RunEventLog(output_dir, fresh_start=start_step <= 0)
    sim_engine.run_event_log = run.run_events
    run.run_events.emit("status", status=RunStatus.RUNNING.value)

    t0 = time.time()
    with metrics.phase("engine_initialize"):
        _initialize_engine(sim_engine, runtime, resume, initializers, initializer_model=model)
        if resume.checkpoint_data is not None:
            _restore_checkpoint(cfg, resume, runtime, flow_chains=flow_chains)
            if resume.in_place:
                discard_abandoned_timeline(output_dir, step=start_step)
            if branch_seed is not None:
                random.seed(branch_seed)
    run.log_startup_phase("engine_initialize", time.time() - t0)

    # Provisional manifest: the run becomes loadable (Studio run page, live
    # Watch panels) while it executes. Status "running" tells consumers the
    # index is live — RunArtifact re-resolves event files on each load
    # instead of trusting this snapshot's artifact list — and the final
    # write at teardown overwrites it with the completed record.
    run.game_masters = runtime.objects.game_masters_by_sequence()
    run.write_manifest(RunStatus.RUNNING)

    _run_episode_loop(cfg, run, sim_engine, runtime.objects, start_step=start_step)


def _build_specs(cfg: DictConfig, run: _RunRecord) -> tuple[list[Any], list[Any]]:
    """Build the game-master and agent construction specs, then fill in agent data."""
    # build gamemasters (world agnostic)
    t0 = time.time()
    with run.metrics.phase("build_game_masters"):
        game_masters = build_game_masters(cfg)
    run.log_startup_phase("build_game_masters", time.time() - t0, f"count={len(game_masters)}")

    # Build agent specs with agents.builder.class_path, or the default
    # persona-pipeline builder when that slot is unset.
    t0 = time.time()
    with run.metrics.phase("build_agents"):
        agent_configs = build_agent_configs(cfg)
    run.log_startup_phase("build_agents", time.time() - t0, f"count={len(agent_configs)}")

    t0 = time.time()
    populate_agent_data(cfg, agent_configs, game_masters)
    run.log_startup_phase(
        "populate_agent_data", time.time() - t0, f"updated_game_masters={len(game_masters)}"
    )
    return game_masters, agent_configs


def _build_initializers(
    cfg: DictConfig, resume: ResumePlan, agent_configs: list[Any]
) -> _Initializers:
    """Build the agent, game-master, and simulation initializers from ``sim.initialization``.

    The shared initialization context carries the checkpoint metadata when the
    run resumes (see :meth:`ResumePlan.initializer_context`).
    """
    context = resume.initializer_context(build_initializer_context(cfg, agent_configs))
    initialization_node = OmegaConf.select(cfg, "sim.initialization")
    initialization_view = cast(
        dict[str, Any],
        OmegaConf.to_container(initialization_node, resolve=True)
        if isinstance(initialization_node, DictConfig)
        else {},
    )
    return _Initializers(
        agents=build_agent_initializer(initialization_view.get("agents")),
        game_masters=build_game_master_initializer_strategy(
            initialization_view.get("game_masters")
        ),
        simulation=build_simulation_initializer(initialization_view.get("simulation")),
        context=context,
    )


def _record_run_meta(
    cfg: DictConfig,
    metrics: SimMetricsCollector,
    agent_configs: Sequence[Any],
    game_masters: Sequence[Any],
    output_dir: str,
) -> None:
    """Record the run's identifying metadata (sizes, seed, scenario, model) to sim_metrics."""
    metrics.set_meta("num_agents", len(agent_configs))
    metrics.set_meta("num_game_masters", len(game_masters))
    metrics.set_meta("num_steps", cfg.num_steps)
    metrics.set_meta("seed", cfg.seed)
    metrics.set_meta("scenario", cfg.scenario_name)
    metrics.set_meta("llm_name", cfg.sim.llm.name)
    metrics.set_meta("llm_provider", _resolved_llm_provider(cfg))
    metrics.set_meta("output_dir", output_dir)
    metrics.set_meta("agent_names", [inst.params["name"] for inst in agent_configs])


def _construct_runtime(
    cfg: DictConfig,
    run: _RunRecord,
    instances: list[Any],
    object_to_model: dict[str, str],
    teardown: contextlib.ExitStack,
) -> _Runtime:
    """Instantiate the agents and game masters, registering backend shutdown on ``teardown``."""
    t0 = time.time()
    memory_cfg = OmegaConf.select(cfg, "sim.memory")
    memory_factory = build_memory_policy(
        cast(dict, OmegaConf.to_container(memory_cfg, resolve=True))
        if isinstance(memory_cfg, DictConfig)
        else None
    )
    runtime_objects = construct_runtime_with_metrics(
        specs=instances,
        models=run.models,
        object_to_model=object_to_model,
        memory_factory=memory_factory,
    )
    teardown.callback(_shutdown_backends, runtime_objects.game_masters)
    run.game_masters = runtime_objects.game_masters_by_sequence()
    _share_agent_names(run.models, [agent.name for agent in runtime_objects.agents])
    run.log_startup_phase("runtime_construction", time.time() - t0)
    return _Runtime(
        objects=runtime_objects,
        models=run.models,
        object_to_model=object_to_model,
        memory_factory=memory_factory,
    )


def _share_agent_names(models: dict[str, Any], agent_names: list[str]) -> None:
    """Hand every language model the run's full roster (``LanguageModel.set_agent_roster``)."""
    for built_model in models.values():
        if isinstance(built_model, LanguageModel):
            built_model.set_agent_roster(list(agent_names))


def _attach_harness_proxy(
    runtime: _Runtime, prompts_file: str, teardown: contextlib.ExitStack
) -> None:
    """Start the harness Model Proxy when the run has harness agents.

    One telemetry plane for harness + native model calls: the proxy binds each
    harness agent to a per-agent routing token, and its usage accumulators fold
    into the unified ``llm_usage`` summary.
    """
    harness_proxy = setup_harness_proxy(
        runtime.objects.agents, prompt_logger=PromptProxyLogger(prompts_file)
    )
    if harness_proxy is not None:
        teardown.callback(harness_proxy.stop)
    for usage_model in harness_usage_models(harness_proxy):
        runtime.models[f"harness::{usage_model.model_name}"] = usage_model


def _attach_probe_runner(cfg: DictConfig, sim_engine: Any, output_dir: str) -> None:
    """Give the engine its probe runner, configured from ``eval.probes``."""
    probes_cfg = OmegaConf.select(cfg, "eval.probes") or OmegaConf.select(cfg, "evaluations.probes")
    probes_cfg_map = (
        cast(dict[str, Any], OmegaConf.to_container(probes_cfg, resolve=True))
        if isinstance(probes_cfg, DictConfig)
        else cast(dict[str, Any], probes_cfg or {})
    )
    sim_engine.probe_runner = DefaultProbeRunner(
        probes_cfg_map, output_dir, seed=int(getattr(cfg, "seed", 0) or 0)
    )


def _attach_run_control(
    cfg: DictConfig, sim_engine: Any, output_dir: str, teardown: contextlib.ExitStack
) -> None:
    """Attach the optional interactive run control (play/pause/step).

    ``none`` builds nothing and the loop runs uninterrupted; ``stdin`` /
    ``control_file`` attach a gate the loop consults at each episode boundary.
    """
    control_node = OmegaConf.select(cfg, "sim.engine.control")
    control_cfg = (
        OmegaConf.to_container(control_node, resolve=True)
        if isinstance(control_node, DictConfig)
        else control_node
    )
    step_gate, run_controller = build_run_control(cast(Any, control_cfg), output_dir=output_dir)
    if step_gate is not None:
        sim_engine.step_gate = step_gate
    if run_controller is not None:
        run_controller.start()
        teardown.callback(run_controller.close)


def _initialize_engine(
    sim_engine: Any,
    runtime: _Runtime,
    resume: ResumePlan,
    initializers: _Initializers,
    *,
    initializer_model: Any,
) -> None:
    """Run the engine's startup; a resume skips the one-time agent/simulation setup."""
    fresh_start = resume.start_step <= 0
    sim_engine.initialize(
        agents=runtime.objects.agents,
        # A resume re-initializes only the game masters a restore strategy
        # replays; a snapshot-restored GM gets its whole state from the
        # checkpoint, and re-running its setup would log phantom init rows.
        game_masters=[
            gm
            for gm in runtime.objects.game_masters_by_sequence()
            if gm.name not in resume.authoritative_gm_names
        ],
        agent_initializer=initializers.agents if fresh_start else None,
        game_master_initializer=initializers.game_masters,
        simulation_initializer=initializers.simulation if fresh_start else None,
        initialization_context=initializers.context,
        # Use the GLOBAL (no-override) model for runtime initialization, not
        # whichever model the first-declared class happens to resolve to (a
        # per-class block could disable it / change provider).
        initializer_model=initializer_model,
    )


def _run_episode_loop(
    cfg: DictConfig, run: _RunRecord, sim_engine: Any, runtime_objects: Any, *, start_step: int
) -> None:
    """Run the episode loop, saving checkpoints at the steps ``sim.checkpoint`` selects."""
    checkpoint_cfg = OmegaConf.select(cfg, "sim.checkpoint")
    checkpoint_output_dir = os.path.join(run.output_dir, "checkpoints")
    t0 = time.time()
    with run.metrics.phase("engine_run_loop"):
        checkpoint_save_strategy = build_checkpoint_save_strategy(
            getattr(checkpoint_cfg, "save", None)
        )

        def checkpoint_callback(step: int) -> None:
            if should_save_checkpoint(step, checkpoint_cfg):
                save_checkpoint(
                    runtime_objects,
                    step=step,
                    checkpoint_path=checkpoint_output_dir,
                    save_strategy=checkpoint_save_strategy,
                )

        sim_engine.run_loop(
            game_masters=runtime_objects.game_masters_by_sequence(),
            agents=runtime_objects.agents,
            max_steps=cfg.num_steps,
            start_step=start_step,
            verbose=True,
            checkpoint_callback=checkpoint_callback,
        )
    run.log_startup_phase("engine_run_loop", time.time() - t0, f"max_steps={cfg.num_steps}")


def _restore_checkpoint(
    cfg: DictConfig, resume: ResumePlan, runtime: _Runtime, *, flow_chains: Any
) -> None:
    """Apply the resume plan's checkpoint: object state, replay, then RNG state."""
    checkpoint_data = cast(dict[str, Any], resume.checkpoint_data)
    if _branch_lineage(cfg) is not None:
        try:
            validate_branch_child(cfg, runtime.objects, checkpoint_data)
        except ValueError as exc:
            raise ConfigValidationError(str(exc)) from exc
    load_checkpoint_into_runtime(
        runtime.objects,
        checkpoint_data,
        models=runtime.models,
        object_to_model=runtime.object_to_model,
        memory_factory=runtime.memory_factory,
    )
    restore_gms = runtime.objects.game_masters_by_sequence()
    all_gm_names = frozenset(str(getattr(gm, "name", "")) for gm in restore_gms)
    # Replay only the game masters that lack an authoritative snapshot;
    # snapshot-restored GMs were already applied by set_state above. Each
    # GM may override the global strategy via its own restore config.
    if resume.checkpoint_restore is not None and all_gm_names - resume.authoritative_gm_names:
        source_run = resume.checkpoint_meta.get("source_run")
        context = RestoreContext(
            game_masters=restore_gms,
            checkpoint_step=resume.start_step,
            authoritative_gm_names=resume.authoritative_gm_names,
            action_events_files=resume.action_event_files,
            flow_chains=collapse_flow_chains(flow_chains),
            run_dir=Path(source_run) if source_run else None,
        )
        run_checkpoint_restores(
            context,
            default_strategy=resume.checkpoint_restore,
            per_gm_strategies=build_per_gm_checkpoint_restores(cfg),
        )
    restore_rng_state_from_metadata(resume.checkpoint_meta)


def _shutdown_backends(game_masters: Sequence[Any]) -> None:
    """Stop each backend's platform engine (SQLite writer threads, connections)."""
    for gm in game_masters:
        shutdown = getattr(getattr(gm, "backend", None), "shutdown", None)
        if callable(shutdown):
            shutdown()


def compose_config(
    *,
    scenario: str | Path | None = None,
    overrides: Sequence[str] = (),
) -> DictConfig:
    """Compose the experiment config without running it (programmatic API).

    ``scenario`` selects a scenario config directory exactly like the CLI's
    ``--config-path`` (a filesystem path, or a repository scenario name such
    as ``"misinformation"``); ``overrides`` are Hydra override strings
    (``["num_agents=4", "sim.llm.provider=scripted"]``). Pair the result with
    :func:`run_simulation`.
    """
    from hydra import compose, initialize_config_dir
    from hydra.core.global_hydra import GlobalHydra

    from silisocs.runtime.configuration.external import set_external_config_dirs

    if GlobalHydra.instance().is_initialized():
        raise RuntimeError(
            "compose_config cannot run inside an active Hydra app — there the "
            "composed cfg already exists; pass it to run_simulation directly."
        )
    set_external_config_dirs([scenario] if scenario is not None else [])
    register_search_path_plugin()
    try:
        with initialize_config_dir(config_dir=str(CONF_DIR), version_base=None):
            cfg = compose(config_name="experiment", overrides=list(overrides))
        # Merge the scenario's flat group files NOW, re-applying the caller's
        # overrides on top (outside Hydra there are no task overrides for the
        # run-time merge to recover)...
        return merge_external_group_overrides(cfg, value_overrides=list(overrides))
    finally:
        # ...and clear the process-global selection either way, so a later
        # run_simulation (or another compose_config) can never merge THIS
        # call's scenario files into a different config.
        set_external_config_dirs([])

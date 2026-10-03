"""Pure planning layer for study definitions.

Loads and validates a ``study.yaml``, expands it into the concrete run matrix
(hypotheses x conditions x scenarios x seeds), assembles the Hydra override set
and run commands for each expanded run, and resolves the study's output layout
(workspace/generated directories, planned run directories, summary paths). It
also groups the expanded matrix for HPC submission.

Every function here is pure: no subprocess, no filesystem writes, no argparse.
Studio, tests, and analysis code can import this module to reason about what a
study *would* run without pulling in the execution stack
(:mod:`silisocs.studies.execute`) or the CLI (:mod:`silisocs.studies.cli`).
The one function that touches the outside world is
:func:`validate_condition_configs`, which READS scenario config files by
composing each unique condition through Hydra (still no writes, no subprocess).
"""

from __future__ import annotations

import copy
import os
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silisocs.evaluations.study_matrix import (
    default_run_dir,
    resolve_scenarios,
    resolve_seeds,
    study_workspace,
)
from silisocs.studies.evaluation_presets import EVAL_PRESETS, PYTHON_TOKEN
from silisocs.studies.study_artifacts import load_study_definition
from silisocs.studies.study_schema import validate_schema
from silisocs.studies.study_types import (
    EvalSpec,
    RunSpec,
    StudyConfigError,
    ensure_mapping,
    ensure_string_list,
    format_command_template,
    format_template_token,
    resolve_command_tokens,
    resolve_study_id,
)

DEFAULT_RUNNER_MODULE = "silisocs.runtime.runner"
PLAN_PREVIEW_ROWS = 10

# The planning surface the CLI, the execution layer, and tests are allowed to
# call. Everything else in this module is an implementation detail of run
# expansion and stays underscore-private.
__all__ = [
    "DEFAULT_RUNNER_MODULE",
    "FILTER_KEYS",
    "PLAN_PREVIEW_ROWS",
    "build_run_command",
    "build_submitit_job_commands",
    "count_array_tasks",
    "csv_compact",
    "expand_runs",
    "filter_run_specs",
    "load_yaml",
    "plan_rows",
    "planned_run_dir",
    "preflight_summary",
    "render_bash_script",
    "resolve_runner_python",
    "resolve_summary_paths",
    "run_cwd",
    "study_generated_dir",
    "study_workspace_dir",
    "submitit_group_filters",
    "unique_condition_configs",
    "validate_condition_configs",
]


def resolve_runner_python() -> str:
    """Return the interpreter every study subprocess is launched with.

    Defaults to the interpreter running this study (it already has silisocs
    importable), which is correct for both ``uv run`` repo workflows and
    pip-installed venvs. ``RUN_STUDY_PYTHON`` overrides it for explicit control.
    Runs AND evaluators share this resolution — an evaluator launched with a
    different interpreter than its run cannot import what the run imported.
    """
    return os.environ.get("RUN_STUDY_PYTHON", "").strip() or sys.executable


def load_yaml(path: Path) -> dict[str, Any]:
    """Load a study definition, re-raising load/parse failures as StudyConfigError."""
    try:
        return load_study_definition(path)
    except (FileNotFoundError, ValueError) as e:
        raise StudyConfigError(str(e)) from e


_BARE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/")
_HYDRA_LITERALS = frozenset({"true", "false", "null", "inf", "nan"})
# Keys the planner sets on every run from the matrix itself (seed, run name, output
# directory, study name); an override of one would silently desync a run from its id.
_RESERVED_OVERRIDE_KEYS = frozenset({"seed", "run_name", "output_dir", "experiment_name"})


def _is_bare(text: str) -> bool:
    """Whether Hydra reads ``text`` unquoted back as this exact string."""
    return (
        bool(text)
        and set(text) <= _BARE_CHARS
        and (text[0].isalpha() or text[0] in "_/")
        and text.lower() not in _HYDRA_LITERALS
    )


def _quote(text: str) -> str:
    """Single-quote ``text`` in Hydra's grammar.

    Hydra unescapes only a quote and a backslash run that precedes a quote or the
    closing quote, so everything else (unicode, newlines, ``${...}``) passes as is.
    """
    escaped = re.sub(r"(\\*)('|$)", lambda m: m.group(1) * 2 + ("\\'" if m.group(2) else ""), text)
    return f"'{escaped}'"


def _normalize_override_value(value: Any) -> str:
    """Render ``value`` as a Hydra override value that parses back to itself."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value if _is_bare(value) else _quote(value)
    if isinstance(value, dict):
        # Hydra dict keys cannot be quoted: a key it would retype (``1``, ``true``)
        # or cannot tokenize must fail here, not reach the run as a different key.
        bad = [key for key in value if not (isinstance(key, str) and _is_bare(key))]
        if bad:
            raise StudyConfigError(f"Override dict keys must be plain identifiers, got {bad!r}")
        return "{" + ",".join(f"{k}:{_normalize_override_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_normalize_override_value(v) for v in value) + "]"
    raise StudyConfigError(f"Unsupported override value type {type(value).__name__}: {value!r}")


def _override_path(key: str) -> str:
    """The config path an override key targets, without its ``+``/``++``/``~`` prefix."""
    return key.lstrip("+~")


def _plus_prefix(key: str) -> str:
    return key[: len(key) - len(key.lstrip("+"))]


def _merge_overrides(*parts: dict[str, Any]) -> dict[str, Any]:
    """Merge override layers so the most specific wins AND is emitted last.

    Keys are matched by config path: a later layer's value replaces an earlier
    one's, keeping the longest ``+``/``++`` prefix any layer used for that path (a
    key only a ``+`` can add must keep it when a later layer re-sets it bare). A
    ``~`` deletion is emitted as written. Insertion order is the emit order Hydra
    applies.
    """
    out: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            path = _override_path(key)
            previous = [k for k in out if _override_path(k) == path]
            for existing in previous:
                del out[existing]
            plus = max((_plus_prefix(k) for k in [*previous, key]), key=len)
            out[key if key.startswith("~") else plus + path] = value
    return out


_RUN_DEFAULT_KEYS = frozenset(
    {
        "config_path",
        "scenario",
        "seed",
        "seeds",
        "seed_repeats",
        "seed_start",
        "runner_module",
        "overrides",
        "checkpoint_every_n_steps",
        "working_directory",
        "run_name_template",
        "output_root_override",
    }
)


def _extract_inline_overrides(run_defaults: dict[str, Any]) -> dict[str, Any]:
    """Return ``run_defaults``' dotted keys (inline overrides); reject unknown plain keys."""
    unknown = sorted(k for k in run_defaults if k not in _RUN_DEFAULT_KEYS and "." not in k)
    if unknown:
        raise StudyConfigError(
            f"study.run_defaults has unknown key(s) {unknown}; "
            f"valid keys are {sorted(_RUN_DEFAULT_KEYS)} or a dotted config override"
        )
    return {key: value for key, value in run_defaults.items() if "." in key}


def _checkpoint_cadence_overrides(run_defaults: dict[str, Any]) -> dict[str, Any]:
    """Resolve the checkpoint cadence override injected into every run.

    Defaults to 1 (a checkpoint every step) so eval.py can read the final
    checkpoint for action-type metrics. Setting
    run_defaults.checkpoint_every_n_steps to another positive int changes the
    cadence; setting it to null/0/false disables the injection entirely.
    """
    cadence = run_defaults.get("checkpoint_every_n_steps", 1)
    if cadence is None or cadence is False or cadence == 0:
        return {}
    if isinstance(cadence, bool) or not isinstance(cadence, int) or cadence < 0:
        raise StudyConfigError(
            "run_defaults.checkpoint_every_n_steps must be a positive int, "
            "or null/0/false to disable checkpoint injection"
        )
    return {"sim.checkpoint.every_n_steps": cadence}


def _with_eval_preset(eval_item: dict[str, Any], source: str) -> dict[str, Any]:
    """Layer an evaluator entry over its named registered ``preset``, if any."""
    preset = eval_item.get("preset")
    if not preset:
        return eval_item
    preset_data = EVAL_PRESETS.get(str(preset))
    if preset_data is None:
        raise StudyConfigError(f"Unknown evaluation preset '{preset}' in {source}")
    merged = copy.deepcopy(preset_data)
    merged.update(eval_item)
    return merged


def _resolve_eval_command(
    study_root: Path, command: tuple[str, ...], source: str, preset: Any
) -> list[str]:
    """Substitute the runner interpreter and resolve ``./`` scripts against the study."""
    runner_python = resolve_runner_python()
    resolved_cmd: list[str] = []
    for raw_token in command:
        # Evaluators run under the SAME interpreter as the runs (see
        # resolve_runner_python): a hard-coded launcher breaks every non-uv
        # environment with ModuleNotFoundError.
        token = raw_token.replace(PYTHON_TOKEN, runner_python)
        if token.startswith("./"):
            resolved = (study_root / token).resolve()
            if not resolved.exists():
                raise StudyConfigError(
                    f"{source}: script not found: {resolved} "
                    f"(required by preset '{preset or 'custom'}')"
                )
            resolved_cmd.append(str(resolved))
        else:
            resolved_cmd.append(token)
    return resolved_cmd


def _resolve_explicit_args(raw: Any, source: str) -> dict[str, str]:
    """Merge an evaluator's ``explicit_args`` overrides onto the default flag names."""
    explicit_args = {
        "checkpoint": "--checkpoint-path",
        "effective_config": "--effective-config-path",
        "metrics": "--metrics-path",
        "prompts": "--prompts-path",
        "run_stats": "--run-stats-path",
    }
    explicit_cfg = ensure_mapping(f"{source}.explicit_args", raw)
    for key, value in explicit_cfg.items():
        if key not in explicit_args:
            raise StudyConfigError(
                f"{source}.explicit_args has unknown key '{key}' (allowed: {sorted(explicit_args)})"
            )
        if not isinstance(value, str) or not value:
            raise StudyConfigError(f"{source}.explicit_args.{key} must be non-empty string")
        explicit_args[key] = value
    return explicit_args


def _resolve_eval_spec(
    study_root: Path,
    item: dict[str, Any],
    default_id: str,
    source: str,
) -> EvalSpec:
    if not isinstance(item, dict):
        raise StudyConfigError(f"{source} must be a mapping")

    eval_item = _with_eval_preset(copy.deepcopy(item), source)
    preset = eval_item.get("preset")

    eval_id = str(eval_item.get("id", default_id)).strip()
    if not eval_id:
        raise StudyConfigError(f"{source}.id must be non-empty")

    command = resolve_command_tokens(eval_item.get("command"), f"{source}.command")
    resolved_cmd = _resolve_eval_command(study_root, command, source, preset)

    input_mode = str(eval_item.get("input_mode", "run_dir")).strip()
    if input_mode not in {"run_dir", "explicit_paths"}:
        raise StudyConfigError(f"{source}.input_mode must be run_dir or explicit_paths")

    explicit_args = _resolve_explicit_args(eval_item.get("explicit_args"), source)

    output_subpath = str(eval_item.get("output_subpath", "eval.json")).strip()
    if not output_subpath:
        raise StudyConfigError(f"{source}.output_subpath must be non-empty")

    return EvalSpec(
        eval_id=eval_id,
        enabled=bool(eval_item.get("enabled", True)),
        command=tuple(resolved_cmd),
        input_mode=input_mode,
        output_arg=str(eval_item.get("output_arg", "--output")),
        run_dir_arg=str(eval_item.get("run_dir_arg", "--run-dir")),
        static_args=tuple(str(x) for x in eval_item.get("static_args", [])),
        explicit_args=explicit_args,
        include_run_dir_in_explicit=bool(eval_item.get("include_run_dir_in_explicit", True)),
        output_subpath=output_subpath,
        manage_io_args=bool(eval_item.get("manage_io_args", True)),
    )


def _merge_eval_specs(
    base: tuple[EvalSpec, ...], extra: tuple[EvalSpec, ...], mode: str
) -> tuple[EvalSpec, ...]:
    norm_mode = str(mode or "append").strip().lower()
    if norm_mode not in {"append", "replace"}:
        raise StudyConfigError("evaluation_mode must be 'append' or 'replace'")
    if norm_mode == "replace":
        replacement_specs: dict[str, EvalSpec] = {spec.eval_id: spec for spec in extra}
        return tuple(replacement_specs.values())

    merged_specs: dict[str, EvalSpec] = {spec.eval_id: spec for spec in base}
    for spec in extra:
        merged_specs[spec.eval_id] = spec
    return tuple(merged_specs.values())


def _resolve_eval_specs(study_root: Path, study_data: dict[str, Any]) -> tuple[EvalSpec, ...]:
    raw_items: list[dict[str, Any]] = []

    multi = study_data.get("evaluations")
    if multi is not None:
        if not isinstance(multi, list):
            raise StudyConfigError("evaluations must be a list of mappings")
        for idx, item in enumerate(multi):
            if not isinstance(item, dict):
                raise StudyConfigError(f"evaluations[{idx}] must be a mapping")
            raw_items.append(item)

    specs: list[EvalSpec] = []
    for idx, item in enumerate(raw_items):
        spec = _resolve_eval_spec(study_root, item, f"eval_{idx + 1}", f"evaluation[{idx}]")
        specs.append(spec)

    dedup: dict[str, EvalSpec] = {}
    for spec in specs:
        dedup[spec.eval_id] = spec
    return tuple(dedup.values())


def _resolve_condition_eval_specs(
    study_root: Path,
    condition_node: dict[str, Any],
) -> tuple[EvalSpec, ...]:
    raw = condition_node.get("evaluations")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise StudyConfigError("condition evaluations must be a list")

    specs: list[EvalSpec] = []
    for idx, item in enumerate(raw):
        spec = _resolve_eval_spec(
            study_root,
            item,
            default_id=f"condition_eval_{idx + 1}",
            source=f"condition.evaluations[{idx}]",
        )
        specs.append(spec)
    dedup: dict[str, EvalSpec] = {}
    for spec in specs:
        dedup[spec.eval_id] = spec
    return tuple(dedup.values())


@dataclass(frozen=True)
class _StudyContext:
    """Study-wide values every condition expansion reads."""

    study_root: Path
    study_name: str
    study_id: str
    base_scenarios: list[str]
    global_eval_specs: tuple[EvalSpec, ...]
    run_defaults: dict[str, Any]
    default_overrides: dict[str, Any]
    config_path: str | None
    working_directory: str | None
    output_root_override: str | None
    runner_module: str
    run_name_template: str
    repo_root: Path | None


@dataclass(frozen=True)
class _ConditionPlan:
    """One condition's resolved settings, shared by all of its runs."""

    where: str
    node: dict[str, Any]
    overrides: dict[str, Any]
    scenarios: list[str]
    mode: str
    common: dict[str, Any]
    command_template: tuple[str, ...] | None
    run_name_template: str
    config_path: str | None
    working_directory: str | None
    output_root_override: str | None


def _optional_str(value: Any, where: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise StudyConfigError(f"{where} must be a string")
    return value


def _study_context(
    study_path: Path, study_data: dict[str, Any], repo_root: Path | None
) -> _StudyContext:
    study = ensure_mapping("study", study_data["study"])
    run_defaults = ensure_mapping("study.run_defaults", study.get("run_defaults"))
    base_scenarios = resolve_scenarios(study, run_defaults, error=StudyConfigError)
    global_eval_specs = _resolve_eval_specs(study_path.parent, study_data)
    default_overrides = _merge_overrides(
        # Checkpoint cadence injected so eval.py can compute action-type metrics.
        # Controlled by run_defaults.checkpoint_every_n_steps (default: 1);
        # studies can also override via run_defaults.overrides.
        _checkpoint_cadence_overrides(run_defaults),
        _extract_inline_overrides(run_defaults),
        ensure_mapping("study.run_defaults.overrides", run_defaults.get("overrides")),
    )
    config_path = _optional_str(run_defaults.get("config_path"), "study.run_defaults.config_path")
    runner_module = str(run_defaults.get("runner_module", DEFAULT_RUNNER_MODULE))
    working_directory = _optional_str(
        run_defaults.get("working_directory"), "study.run_defaults.working_directory"
    )
    study_name = str(study["name"]).strip()
    study_id = resolve_study_id(study)
    run_name_template = str(
        run_defaults.get(
            "run_name_template",
            "{study_id}_{hypothesis_id}_{condition_id}_{scenario}_seed{seed}",
        )
    )
    output_root_override = _optional_str(
        run_defaults.get("output_root_override"), "study.run_defaults.output_root_override"
    )
    return _StudyContext(
        study_root=study_path.parent,
        study_name=study_name,
        study_id=study_id,
        base_scenarios=base_scenarios,
        global_eval_specs=global_eval_specs,
        run_defaults=run_defaults,
        default_overrides=default_overrides,
        config_path=config_path,
        working_directory=working_directory,
        output_root_override=output_root_override,
        runner_module=runner_module,
        run_name_template=run_name_template,
        repo_root=repo_root,
    )


def _plan_condition(
    ctx: _StudyContext, hyp_id: str, cond_id: str, cond_node_any: Any
) -> _ConditionPlan:
    """Resolve a condition's scenarios, execution settings and per-run constants."""
    where = f"hypotheses.{hyp_id}.conditions.{cond_id}"
    cond_node = ensure_mapping(where, cond_node_any)
    overrides = ensure_mapping(f"{where}.overrides", cond_node.get("overrides"))
    cond_scenarios = ensure_string_list(f"{where}.scenarios", cond_node.get("scenarios"))
    sub_experiment = str(cond_node.get("sub_experiment", cond_id)).strip() or cond_id
    scenarios = cond_scenarios or ctx.base_scenarios
    execution = ensure_mapping(f"{where}.execution", cond_node.get("execution"))
    mode = str(execution.get("mode", "run"))
    re_evaluate = bool(execution.get("re_evaluate", False))

    condition_eval_specs = _resolve_condition_eval_specs(ctx.study_root, cond_node)
    eval_mode = str(cond_node.get("evaluation_mode", "append"))
    merged_eval_specs = _merge_eval_specs(ctx.global_eval_specs, condition_eval_specs, eval_mode)

    command_template: tuple[str, ...] | None = None
    if "command" in execution:
        command_template = resolve_command_tokens(
            execution.get("command"), f"{where}.execution.command"
        )

    run_name_template = str(cond_node.get("run_name_template", ctx.run_name_template))
    config_path = _optional_str(
        cond_node.get("config_path", ctx.config_path), f"{where}.config_path"
    )
    working_directory = _optional_str(
        cond_node.get("working_directory", ctx.working_directory),
        f"{where}.working_directory",
    )
    output_root_override = _optional_str(
        cond_node.get(
            "output_root_override",
            execution.get("output_root_override", ctx.output_root_override),
        ),
        f"{where}.output_root_override",
    )

    # Fields every run of this condition shares, reused or launched.
    common: dict[str, Any] = {
        "study_name": ctx.study_name,
        "study_id": ctx.study_id,
        "hypothesis_id": hyp_id,
        "condition_id": cond_id,
        "sub_experiment": sub_experiment,
        "execution_mode": mode,
        "runner_module": ctx.runner_module,
        "re_evaluate": re_evaluate,
        "eval_specs": merged_eval_specs,
    }
    return _ConditionPlan(
        where=where,
        node=cond_node,
        overrides=overrides,
        scenarios=scenarios,
        mode=mode,
        common=common,
        command_template=command_template,
        run_name_template=run_name_template,
        config_path=config_path,
        working_directory=working_directory,
        output_root_override=output_root_override,
    )


def _condition_overrides(
    ctx: _StudyContext, plan: _ConditionPlan, hyp_overrides: dict[str, Any]
) -> dict[str, Any]:
    """Merge study, hypothesis and condition overrides; reject planner-owned keys."""
    merged = _merge_overrides(ctx.default_overrides, hyp_overrides, plan.overrides)
    reserved = sorted(k for k in merged if _override_path(k) in _RESERVED_OVERRIDE_KEYS)
    if reserved:
        raise StudyConfigError(
            f"{plan.where}: overrides {reserved} are set "
            "by the planner from the run matrix; use seeds/seed, run_name_template, "
            "or output_root_override instead"
        )
    return merged


def _build_run_spec(
    ctx: _StudyContext,
    plan: _ConditionPlan,
    merged_overrides: dict[str, Any],
    scenario: str,
    seed: Any,
) -> RunSpec:
    """Build the ``RunSpec`` of one (scenario, seed) cell of a condition."""
    hyp_id = plan.common["hypothesis_id"]
    cond_id = plan.common["condition_id"]
    run_id = f"{hyp_id}__{cond_id}__{scenario}__seed{seed}"
    template_context = {
        "run_id": run_id,
        "study_name": ctx.study_name,
        "study_id": ctx.study_id,
        "hypothesis_id": hyp_id,
        "condition_id": cond_id,
        "sub_experiment": plan.common["sub_experiment"],
        "scenario": scenario,
        "seed": seed,
    }
    run_name = format_template_token(plan.run_name_template, template_context)
    if plan.output_root_override:
        output_dir = format_template_token(plan.output_root_override, template_context)
    else:
        output_dir = str(
            study_workspace(ctx.study_id) / default_run_dir(hyp_id, cond_id, scenario, seed)
        )
    if ctx.repo_root is not None:
        # Anchored at the repo root, not the run's working_directory:
        # one study keeps one tree whatever cwd a condition runs in.
        output_dir = str((ctx.repo_root / output_dir).resolve())
    command_override = None
    if plan.command_template is not None:
        command_override = format_command_template(plan.command_template, template_context)
    return RunSpec(
        **plan.common,
        run_id=run_id,
        scenario=scenario,
        seed=seed,
        run_name=run_name,
        overrides=copy.deepcopy(merged_overrides),
        config_path=(
            format_template_token(plan.config_path, template_context) if plan.config_path else None
        ),
        working_directory=(
            format_template_token(plan.working_directory, template_context)
            if plan.working_directory
            else None
        ),
        output_dir=output_dir,
        command_override=command_override,
    )


def _expand_condition(
    ctx: _StudyContext, plan: _ConditionPlan, hyp_overrides: dict[str, Any]
) -> list[RunSpec]:
    """Every run of one condition: reused references, or scenarios x seeds."""
    if plan.mode == "reuse_existing":
        return _reuse_run_specs(
            plan.where,
            ensure_mapping(f"{plan.where}.reuse", plan.node.get("reuse")),
            default_scenario=plan.scenarios[0],
            default_seed=ctx.run_defaults.get("seed", 1),
            config_path=plan.config_path,
            working_directory=plan.working_directory,
            common=plan.common,
        )
    seeds = resolve_seeds(ctx.run_defaults, plan.node, where=plan.where, error=StudyConfigError)
    merged = _condition_overrides(ctx, plan, hyp_overrides)
    return [
        _build_run_spec(ctx, plan, merged, scenario, seed)
        for scenario in plan.scenarios
        for seed in seeds
    ]


def expand_runs(
    study_path: Path, study_data: dict[str, Any], repo_root: Path | None = None
) -> tuple[list[RunSpec], tuple[EvalSpec, ...], dict[str, Any]]:
    """Validate a study document and expand it into the concrete run matrix.

    Returns the expanded ``RunSpec`` list, the study-global evaluator specs, and
    the validated ``study`` mapping. With ``repo_root`` (every executing verb
    passes it), run output directories are absolute, anchored there.
    """
    validate_schema(study_data)
    study = ensure_mapping("study", study_data["study"])
    hypotheses = ensure_mapping("hypotheses", study_data["hypotheses"])
    ctx = _study_context(study_path, study_data, repo_root)

    run_specs: list[RunSpec] = []
    for hyp_id, hyp_node_any in hypotheses.items():
        hyp_node = ensure_mapping(f"hypotheses.{hyp_id}", hyp_node_any)
        hyp_overrides = ensure_mapping(f"hypotheses.{hyp_id}.overrides", hyp_node.get("overrides"))
        cond_map = ensure_mapping(f"hypotheses.{hyp_id}.conditions", hyp_node.get("conditions"))
        for cond_id, cond_node_any in cond_map.items():
            plan = _plan_condition(ctx, hyp_id, cond_id, cond_node_any)
            run_specs.extend(_expand_condition(ctx, plan, hyp_overrides))

    _reject_colliding_runs(run_specs)
    return run_specs, ctx.global_eval_specs, study


def _reuse_run_specs(
    where: str,
    reuse: dict[str, Any],
    *,
    default_scenario: str,
    default_seed: Any,
    config_path: str | None,
    working_directory: str | None,
    common: dict[str, Any],
) -> list[RunSpec]:
    """One spec per ``reuse.runs`` reference of a ``reuse_existing`` condition."""
    specs: list[RunSpec] = []
    for idx, ref in enumerate(reuse.get("runs", [])):
        at = f"{where}.reuse.runs[{idx}]"
        if not isinstance(ref, dict):
            raise StudyConfigError(f"{at} must be mapping")
        source = ref.get("source")
        if not isinstance(source, str) or not source:
            raise StudyConfigError(f"{at}.source is required")
        scenario = ref.get("scenario", default_scenario)
        seed = ref.get("seed", default_seed)
        if not isinstance(scenario, str) or not scenario:
            raise StudyConfigError(f"{at}.scenario must be non-empty string")
        if not isinstance(seed, int):
            raise StudyConfigError(f"{at}.seed must be int")
        run_id = f"{common['hypothesis_id']}__{common['condition_id']}__reuse_{idx}"
        specs.append(
            RunSpec(
                **common,
                run_id=run_id,
                scenario=scenario,
                seed=seed,
                run_name=run_id,
                overrides={},
                config_path=config_path,
                working_directory=working_directory,
                command_override=None,
                reused_source=source,
                reused_eval=ref.get("eval"),
            )
        )
    return specs


def _reject_colliding_runs(run_specs: list[RunSpec]) -> None:
    """Fail when two expanded runs share a run id or an output directory.

    Duplicate seeds/scenarios, or an ``output_root_override`` that omits a varying
    placeholder, would otherwise launch concurrent runs into the same directory.
    """
    for field in ("run_id", "output_dir"):
        seen: dict[str, str] = {}
        for spec in run_specs:
            value = getattr(spec, field)
            if value is None:
                continue
            if value in seen:
                raise StudyConfigError(
                    f"Runs {seen[value]} and {spec.run_id} share {field} {value!r}; "
                    "deduplicate seeds/scenarios or template the missing placeholder"
                )
            seen[value] = spec.run_id


def runner_overrides(spec: RunSpec) -> list[str]:
    """Render the Hydra override tokens one expanded run is launched with."""
    cmd: list[str] = []
    cmd.append(f"seed={spec.seed}")
    cmd.append(f"run_name={_normalize_override_value(spec.run_name)}")
    if spec.output_dir:
        # ++ adds-or-overrides: scenario worlds REPLACE the base world group, so a
        # scenario that does not re-declare output_dir would reject a bare override.
        cmd.append(f"++output_dir={_normalize_override_value(spec.output_dir)}")
    cmd.append(f"experiment_name={_normalize_override_value(spec.study_name)}")
    # Merge order is emit order (see _merge_overrides): Hydra applies the last
    # override of a path, so the most specific layer must come last.
    cmd.extend(f"{key}={_normalize_override_value(value)}" for key, value in spec.overrides.items())
    return cmd


def build_run_command(spec: RunSpec) -> list[str]:
    """Render the runner argv for one expanded run (or its ``command`` override)."""
    if spec.command_override:
        return list(spec.command_override)

    cmd = [resolve_runner_python(), "-m", spec.runner_module]
    if spec.config_path:
        cmd.extend(["--config-path", spec.config_path])
    cmd.extend(runner_overrides(spec))
    return cmd


def plan_rows(run_specs: list[RunSpec]) -> list[dict[str, Any]]:
    """Project the expanded runs into the JSON-serialisable plan rows."""
    return [
        {
            "run_id": spec.run_id,
            "study_id": spec.study_id,
            "hypothesis": spec.hypothesis_id,
            "condition": spec.condition_id,
            "sub_experiment": spec.sub_experiment,
            "scenario": spec.scenario,
            "seed": spec.seed,
            "run_name": spec.run_name,
            "planned_output_dir": spec.output_dir,
            "working_directory": spec.working_directory,
            "mode": spec.execution_mode,
            "reused_source": spec.reused_source,
            "re_evaluate": spec.re_evaluate,
            "overrides": spec.overrides,
            "command": build_run_command(spec) if spec.execution_mode == "run" else None,
            "evaluators": [e.eval_id for e in spec.eval_specs],
        }
        for spec in run_specs
    ]


def render_bash_script(run_specs: list[RunSpec], repo_root: Path) -> str:
    """Render every runnable spec as a portable, self-contained bash script."""
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f"cd {shlex.quote(str(repo_root))}",
        "",
        "# Generated by run_study.py",
    ]
    for spec in run_specs:
        if spec.execution_mode == "reuse_existing":
            # repr keeps a newline in the source path from escaping the comment.
            lines.append(f"# reuse_existing: {spec.run_id} source={spec.reused_source!r}")
            continue
        rendered = shlex.join(build_run_command(spec))
        if spec.working_directory:
            rendered = f"(cd {shlex.quote(str(run_cwd(spec, repo_root)))} && {rendered})"
        lines.append(rendered)
    lines.append("")
    return "\n".join(lines)


#: The ``--only-*`` selection filters every verb accepts, as argparse dests.
FILTER_KEYS = (
    "only_hypothesis",
    "only_condition",
    "only_sub_experiment",
    "only_seed",
    "only_run_id",
)


def filter_run_specs(
    run_specs: list[RunSpec],
    only_hypothesis: str | None,
    only_condition: str | None,
    only_sub_experiment: str | None,
    only_seed: str | None,
    only_run_id: str | None = None,
) -> list[RunSpec]:
    """Narrow the expanded runs by the CLI's comma-separated ``--only-*`` filters."""
    filtered = run_specs
    if only_run_id:
        allowed = {part.strip() for part in only_run_id.split(",") if part.strip()}
        filtered = [spec for spec in filtered if spec.run_id in allowed]
    if only_hypothesis:
        allowed = {part.strip() for part in only_hypothesis.split(",") if part.strip()}
        filtered = [spec for spec in filtered if spec.hypothesis_id in allowed]
    if only_condition:
        allowed = {part.strip() for part in only_condition.split(",") if part.strip()}
        filtered = [spec for spec in filtered if spec.condition_id in allowed]
    if only_sub_experiment:
        allowed = {part.strip() for part in only_sub_experiment.split(",") if part.strip()}
        filtered = [spec for spec in filtered if spec.sub_experiment in allowed]
    if only_seed:
        try:
            allowed_seeds = {int(part.strip()) for part in only_seed.split(",") if part.strip()}
        except ValueError as e:
            raise StudyConfigError("--only-seed must be a comma-separated list of integers") from e
        filtered = [spec for spec in filtered if spec.seed in allowed_seeds]
    return filtered


def _spec_scale(spec: RunSpec) -> tuple[int | None, int | None]:
    """Extract (num_agents, num_steps) from resolved overrides when derivable."""

    def _as_int(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    return _as_int(spec.overrides.get("num_agents")), _as_int(spec.overrides.get("num_steps"))


def preflight_summary(run_specs: list[RunSpec]) -> list[str]:
    """Render the cost/scale preflight lines for a set of planned runs."""
    lines = [f"Preflight: {len(run_specs)} run(s) planned"]
    total_agent_steps = 0
    unknown = 0
    for spec in run_specs:
        agents, steps = _spec_scale(spec)
        if agents is not None and steps is not None:
            total_agent_steps += agents * steps
        else:
            unknown += 1
    for spec in run_specs[:PLAN_PREVIEW_ROWS]:
        agents, steps = _spec_scale(spec)
        lines.append(
            f"  - {spec.run_id}: "
            f"num_agents={agents if agents is not None else '?'} "
            f"num_steps={steps if steps is not None else '?'}"
        )
    if len(run_specs) > PLAN_PREVIEW_ROWS:
        lines.append(f"  ... and {len(run_specs) - PLAN_PREVIEW_ROWS} more")
    if unknown == len(run_specs) and run_specs:
        lines.append(f"Estimated total agent-steps: ? ({unknown} run(s) with unknown scale)")
    elif unknown:
        lines.append(
            f"Estimated total agent-steps: >= {total_agent_steps} "
            f"({unknown} run(s) with unknown scale)"
        )
    else:
        lines.append(f"Estimated total agent-steps: {total_agent_steps}")
    return lines


def unique_condition_configs(run_specs: list[RunSpec]) -> list[RunSpec]:
    """Return one representative spec per unique (config_path, override set).

    Replicate seeds of one condition compose identically, so the plan-time
    config check only has to compose each distinct combination once. Runs with a
    full ``command`` override (or ``reuse_existing`` mode) are not composed by
    the runner at all and are skipped.
    """
    seen: set[tuple[Any, ...]] = set()
    representatives: list[RunSpec] = []
    for spec in run_specs:
        if spec.execution_mode != "run" or spec.command_override:
            continue
        key = (
            spec.config_path,
            spec.working_directory,
            # In order: emit order decides which duplicate path Hydra keeps.
            tuple((name, repr(value)) for name, value in spec.overrides.items()),
        )
        if key in seen:
            continue
        seen.add(key)
        representatives.append(spec)
    return representatives


def _config_dir_for_check(spec: RunSpec, repo_root: Path) -> str | None:
    """Resolve a spec's ``config_path`` the way the runner subprocess would.

    The runner resolves ``--config-path`` against its own cwd (the run's
    ``working_directory``, else the repo root); the plan check may run from
    anywhere, so relative paths are re-anchored before composing. A value that
    is not a directory is passed through untouched so scenario-name references
    still resolve.
    """
    if not spec.config_path:
        return None
    candidate = Path(spec.config_path).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    resolved = run_cwd(spec, repo_root) / candidate
    return str(resolved) if resolved.is_dir() else spec.config_path


def validate_condition_configs(run_specs: list[RunSpec], repo_root: Path) -> list[dict[str, str]]:
    """Compose every unique condition and return one record per failure.

    A study whose overrides do not compose loses 100% of its runs at startup,
    with nothing in the plan to hint at it. Composing here (read-only, once per
    unique combination, no run) surfaces the Hydra error while it is still
    cheap to fix.
    """
    from silisocs.runtime.execution.session import compose_config

    failures: list[dict[str, str]] = []
    for spec in unique_condition_configs(run_specs):
        overrides = runner_overrides(spec)
        try:
            compose_config(scenario=_config_dir_for_check(spec, repo_root), overrides=overrides)
        except Exception as exc:
            failures.append(
                {
                    "run_id": spec.run_id,
                    "hypothesis": spec.hypothesis_id,
                    "condition": spec.condition_id,
                    "scenario": spec.scenario,
                    "config_path": spec.config_path or "",
                    "overrides": " ".join(overrides),
                    "error": str(exc).strip(),
                }
            )
    return failures


def run_cwd(spec: RunSpec, repo_root: Path) -> Path:
    """The directory a run's subprocess is launched from (and resolves paths against)."""
    if not spec.working_directory:
        return repo_root
    return (repo_root / Path(spec.working_directory).expanduser()).resolve()


def planned_run_dir(spec: RunSpec, repo_root: Path) -> Path | None:
    """Resolve the planned output directory the way the runner does: against its cwd."""
    if not spec.output_dir:
        return None
    return (run_cwd(spec, repo_root) / spec.output_dir).resolve()


def study_workspace_dir(repo_root: Path, study: dict[str, Any]) -> Path:
    """Return the study's workspace directory under the repo root.

    ``run``, ``organize``, and ``summary-append`` all resolve from here, so a study
    kept outside the repo root cannot end up with two artifact trees.
    """
    return repo_root / study_workspace(resolve_study_id(study))


def study_generated_dir(repo_root: Path, study: dict[str, Any]) -> Path:
    """Return the study's ``generated/`` directory under the repo workspace."""
    return study_workspace_dir(repo_root, study) / "generated"


def resolve_summary_paths(repo_root: Path, study_data: dict[str, Any]) -> tuple[Path, Path]:
    """Return the study's (SUMMARY.md, summary_log.jsonl) absolute paths.

    Both default into the SAME workspace/``generated`` tree ``run`` writes to
    (:func:`study_workspace_dir`), rather than re-deriving the layout from
    strings that can drift. ``study.study_summary_path`` /
    ``study.summary_log_path`` still redirect them; a relative value is resolved
    against the repo root, exactly like a run's ``output_dir``.
    """
    study = ensure_mapping("study", study_data.get("study"))
    workspace = study_workspace_dir(repo_root, study)
    generated = study_generated_dir(repo_root, study)

    def _resolve(raw: Any, default: Path) -> Path:
        if raw is None:
            return default
        path = Path(str(raw))
        return path if path.is_absolute() else (repo_root / path).resolve()

    summary_md = _resolve(study.get("study_summary_path"), workspace / "SUMMARY.md")
    summary_log = _resolve(study.get("summary_log_path"), generated / "summary_log.jsonl")
    return summary_md, summary_log


def csv_compact(value: str | None) -> str:
    """Normalise a comma-separated filter value, dropping empty entries."""
    if not value:
        return ""
    return ",".join(part.strip() for part in value.split(",") if part.strip())


def count_array_tasks(run_specs: list[RunSpec], array_mode: str) -> int:
    """Count the HPC array tasks the expanded runs produce under ``array_mode``."""
    if array_mode == "run":
        return len(run_specs)
    if array_mode == "case":
        case_keys = {(spec.hypothesis_id, spec.condition_id) for spec in run_specs}
        return len(case_keys)
    if array_mode == "seed":
        seed_keys = {(spec.hypothesis_id, spec.condition_id, spec.seed) for spec in run_specs}
        return len(seed_keys)
    if array_mode == "hypothesis":
        hypothesis_keys = {spec.hypothesis_id for spec in run_specs}
        return len(hypothesis_keys)
    raise StudyConfigError(f"Unsupported array mode: {array_mode}")


def _case_group(spec: RunSpec) -> dict[str, str]:
    return {"only_hypothesis": spec.hypothesis_id, "only_condition": spec.condition_id}


def _seed_group(spec: RunSpec) -> dict[str, str]:
    return {
        "only_hypothesis": spec.hypothesis_id,
        "only_condition": spec.condition_id,
        "only_seed": str(spec.seed),
    }


def _hypothesis_group(spec: RunSpec) -> dict[str, str]:
    return {"only_hypothesis": spec.hypothesis_id}


# The filters naming the submitted group a run belongs to, per grouped array mode.
_GROUP_FILTERS: dict[str, Callable[[RunSpec], dict[str, str]]] = {
    "case": _case_group,
    "seed": _seed_group,
    "hypothesis": _hypothesis_group,
}


def submitit_group_filters(run_specs: list[RunSpec], array_mode: str) -> list[dict[str, str]]:
    """Return study-runner filters for each submitted group."""
    if array_mode == "run":
        return [{"only_run_id": spec.run_id} for spec in run_specs]
    group_filter = _GROUP_FILTERS.get(array_mode)
    if group_filter is None:
        raise StudyConfigError(f"Unsupported array mode: {array_mode}")
    # One group per distinct filter set, in first-seen order.
    groups: dict[tuple[str, ...], dict[str, str]] = {}
    for spec in run_specs:
        filters = group_filter(spec)
        groups.setdefault(tuple(filters.values()), filters)
    return list(groups.values())


def _filter_args_from_mapping(filters: dict[str, str]) -> list[str]:
    out: list[str] = []
    for key in FILTER_KEYS:
        if filters.get(key):
            out.extend([f"--{key.replace('_', '-')}", filters[key]])
    return out


def build_submitit_job_commands(
    *,
    study_path: Path,
    repo_root: Path,
    groups: list[dict[str, str]],
    max_concurrent: int,
    timeout_seconds: int,
    base_filters: dict[str, str | None] | None = None,
) -> list[list[str]]:
    """Build one ``silisocs-study run`` command per submitted group.

    ``base_filters`` are the submission's own ``--only-*`` selections; a group
    narrows them further (``run`` ANDs every filter), so a job never runs rows the
    submission excluded.
    """
    study_arg = os.path.relpath(study_path, repo_root)
    commands: list[list[str]] = []
    for group in groups:
        filters = {key: value for key, value in (base_filters or {}).items() if value} | group
        command = [
            resolve_runner_python(),
            "-m",
            "silisocs.studies.run_study",
            "--study",
            study_arg,
            "--repo-root",
            str(repo_root),
            "run",
            # The user already confirmed scale by submitting; submitted jobs
            # run non-interactively so the preflight gate must not block them.
            "--yes",
            "--max-concurrent",
            str(max_concurrent),
        ]
        if timeout_seconds > 0:
            command.extend(["--timeout-seconds", str(timeout_seconds)])
        command.extend(_filter_args_from_mapping(filters))
        commands.append(command)
    return commands

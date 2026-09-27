"""Command-line interface for the ``silisocs-study`` study runner.

Holds the argparse surface and the verb handlers it dispatches to (``plan``,
``generate-bash``, ``run``, ``organize``, ``slurm-array``, ``submitit``,
``summary-append``), plus the interactive preflight confirmation. Each handler
is a thin adapter: it resolves paths from the parsed namespace, calls
:mod:`silisocs.studies.plan` to expand/filter the run matrix and
:mod:`silisocs.studies.execute` to launch and record it, and prints the result.

``silisocs.studies.run_study`` re-exports :func:`main` so the console script and
``python -m silisocs.studies.run_study`` keep working.
"""

from __future__ import annotations

import argparse
import os
import random
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from silisocs.runtime.io import append_jsonl_line
from silisocs.runtime.plugins import load_plugins
from silisocs.runtime.provenance import environment_provenance as _environment_provenance
from silisocs.studies.execute import (
    enrich_study_with_results,
    execute_pending_runs,
    partition_completed_runs,
    resolve_gpu_ids_for_run,
    run_command_with_optional_hooks,
    write_study_index,
)
from silisocs.studies.plan import (
    FILTER_KEYS,
    PLAN_PREVIEW_ROWS,
    build_submitit_job_commands,
    count_array_tasks,
    csv_compact,
    expand_runs,
    filter_run_specs,
    load_yaml,
    plan_rows,
    preflight_summary,
    render_bash_script,
    resolve_summary_paths,
    study_generated_dir,
    study_workspace_dir,
    submitit_group_filters,
    unique_condition_configs,
    validate_condition_configs,
)
from silisocs.studies.study_artifacts import (
    load_lock_records,
    organize_study_outputs,
    resolve_study_definition_path,
    study_artifacts_lock,
    write_json,
    write_yaml,
)
from silisocs.studies.study_types import (
    SCHEMA_VERSION,
    EvalSpec,
    RunSpec,
    StudyConfigError,
    ensure_mapping,
    now_iso,
    resolve_study_id,
)

PREFLIGHT_CONFIRM_RUN_COUNT = 50


@dataclass(frozen=True)
class _LoadedStudy:
    """One verb's view of a study: the full expanded plan and its filtered subset."""

    path: Path
    repo_root: Path
    data: dict[str, Any]
    study: dict[str, Any]
    eval_specs: tuple[EvalSpec, ...]
    all_specs: list[RunSpec]
    specs: list[RunSpec]


def _selection_filters(args: argparse.Namespace) -> dict[str, str | None]:
    return {key: getattr(args, key, None) for key in FILTER_KEYS}


def _load_study(args: argparse.Namespace) -> _LoadedStudy:
    """Load, expand, and filter the study named by ``--study`` / ``--repo-root``."""
    path = resolve_study_definition_path(Path(args.study).resolve())
    repo_root = Path(args.repo_root).resolve()
    data = load_yaml(path)
    # Installed ``silisocs.plugins`` entry points register their evaluation presets
    # (and other registries) before the plan resolves ``preset:`` names.
    load_plugins(None)
    all_specs, eval_specs, study = expand_runs(path, data, repo_root)
    specs = filter_run_specs(all_specs, **_selection_filters(args))
    return _LoadedStudy(path, repo_root, data, study, eval_specs, all_specs, specs)


def _confirm_run_count(run_count: int, assume_yes: bool) -> bool:
    """Gate large launches behind --yes or an interactive confirmation."""
    if run_count <= PREFLIGHT_CONFIRM_RUN_COUNT or assume_yes:
        return True
    if not sys.stdin.isatty():
        print(
            f"Aborting: {run_count} runs exceed the preflight threshold "
            f"({PREFLIGHT_CONFIRM_RUN_COUNT}) and stdin is not a TTY. "
            "Re-run with --yes to proceed.",
            file=sys.stderr,
        )
        return False
    answer = input(
        f"About to launch {run_count} runs "
        f"(threshold: {PREFLIGHT_CONFIRM_RUN_COUNT}). Continue? [y/N] "
    )
    return answer.strip().lower() in {"y", "yes"}


def cmd_summary_append(args: argparse.Namespace) -> int:
    """Append a human/LLM study summary entry to JSONL and markdown files."""
    repo_root = Path(args.repo_root).resolve()
    study_path = Path(args.study).resolve()
    study_data = load_yaml(study_path)

    summary_md, summary_log = resolve_summary_paths(repo_root, study_data)
    study = ensure_mapping("study", study_data.get("study"))
    workspace = study_workspace_dir(repo_root, study)
    for label, path in (
        ("study.study_summary_path", summary_md),
        ("study.summary_log_path", summary_log),
    ):
        if not path.is_relative_to(workspace):
            print(
                f"⚠ {label} resolves to {path}, outside this study's workspace "
                f"({workspace}) — `run` writes its generated/ tree there, so this "
                "study's artifacts are split across two directories.",
                file=sys.stderr,
            )
    entry = {
        "created_at": now_iso(),
        "study_id": resolve_study_id(study),
        "study_name": study.get("name"),
        "author": str(args.author),
        "hypothesis": args.hypothesis,
        "condition": args.condition,
        "note": str(args.note),
        "evidence_paths": list(args.evidence or []),
    }

    append_jsonl_line(summary_log, entry)

    summary_md.parent.mkdir(parents=True, exist_ok=True)
    if not summary_md.exists():
        summary_md.write_text(
            f"# Study Summary\n\nStudy: {study.get('name')}\n\n", encoding="utf-8"
        )
    block = [
        "",
        f"## {entry['created_at']} | {entry['author']}",
        f"Hypothesis: {entry['hypothesis'] or 'n/a'}",
        f"Condition: {entry['condition'] or 'n/a'}",
        "",
        entry["note"],
    ]
    if entry["evidence_paths"]:
        block.append("")
        block.append("Evidence:")
        block.extend([f"- {item}" for item in entry["evidence_paths"]])

    with summary_md.open("a", encoding="utf-8") as f:
        f.write("\n".join(block) + "\n")

    print(f"Appended summary log entry: {summary_log}")
    print(f"Updated markdown summary: {summary_md}")
    return 0


def _report_config_failures(failures: list[dict[str, str]], checked: int) -> None:
    """Print every condition that fails Hydra composition, loudly."""
    print(
        f"Condition config check: {checked - len(failures)}/{checked} "
        "unique condition config(s) compose"
    )
    if not failures:
        return
    print(
        f"\n✗ {len(failures)} of {checked} unique condition config(s) FAIL to compose. "
        "Every run of an affected condition would die at startup:",
        file=sys.stderr,
    )
    for failure in failures:
        print(
            f"\n- {failure['hypothesis']}/{failure['condition']} "
            f"(scenario={failure['scenario']}, run_id={failure['run_id']})",
            file=sys.stderr,
        )
        if failure["config_path"]:
            print(f"  config_path: {failure['config_path']}", file=sys.stderr)
        print(f"  overrides: {failure['overrides']}", file=sys.stderr)
        for line in failure["error"].splitlines():
            print(f"  {line}", file=sys.stderr)


def cmd_plan(args: argparse.Namespace) -> int:
    """Validate and expand a study file into a deterministic run plan."""
    loaded = _load_study(args)
    run_specs = loaded.specs

    print(f"Study: {loaded.study['name']}")
    print(f"Schema version: {SCHEMA_VERSION}")
    print(f"Global evaluators: {len(loaded.eval_specs)}")
    print(f"Total expanded runs: {len(run_specs)}")
    for line in preflight_summary(run_specs):
        print(line)

    rows = plan_rows(run_specs)
    if args.output:
        output = Path(args.output).resolve()
        write_json(output, {"schema_version": SCHEMA_VERSION, "plan": rows})
        print(f"Wrote plan JSON: {output}")

    for row in rows[: min(len(rows), PLAN_PREVIEW_ROWS)]:
        print(
            "- "
            f"{row['run_id']} mode={row['mode']} scenario={row['scenario']} seed={row['seed']} evaluators={row['evaluators']}"
        )
    if len(rows) > PLAN_PREVIEW_ROWS:
        print(f"... and {len(rows) - PLAN_PREVIEW_ROWS} more")

    if args.skip_config_check:
        print("Condition config check: skipped (--skip-config-check)")
        return 0

    # Compose each unique (config_path, override set) once — no run, no writes.
    # A plan that "looks fine" while every run dies at Hydra composition is the
    # exact failure this catches.
    checkable = unique_condition_configs(run_specs)
    failures = validate_condition_configs(run_specs, loaded.repo_root)
    _report_config_failures(failures, len(checkable))
    return 1 if failures else 0


def cmd_generate_bash(args: argparse.Namespace) -> int:
    """Render all runnable study commands into a portable bash script."""
    loaded = _load_study(args)
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_bash_script(loaded.specs, loaded.repo_root), encoding="utf-8")
    os.chmod(out, 0o755)

    print(f"Generated bash script for study '{loaded.study['name']}': {out}")
    print(f"Commands: {sum(1 for s in loaded.specs if s.execution_mode == 'run')}")
    return 0


def _count_evaluator_outcomes(records: list[dict[str, Any]]) -> tuple[int, int]:
    """Count (attempted, failed) evaluator invocations from THIS invocation.

    Only evaluators actually launched now are counted: ``reused`` (relinked from
    an earlier invocation) and ``disabled`` entries are neither attempts nor
    failures.
    """
    attempted = 0
    failed = 0
    for record in records:
        for evaluation in record.get("evaluations", []) or []:
            status = str(evaluation.get("status", ""))
            if status not in {"success", "failed"}:
                continue
            attempted += 1
            if status == "failed":
                failed += 1
    return attempted, failed


def _record_study(
    loaded: _LoadedStudy, generated_dir: Path, provenance: dict[str, Any]
) -> tuple[list[dict[str, Any]], Path]:
    """Rebuild the study-wide lock/index/organized artifacts from every run's latest record.

    Records come from the append-only ``repro_lock.jsonl`` (all invocations), not
    just this one, so a filtered or parallel ``run`` never erases other runs; the
    artifact lock serializes concurrent rebuilds.
    """
    with study_artifacts_lock(generated_dir):
        records = load_lock_records(generated_dir, (spec.run_id for spec in loaded.all_specs))
        write_json(
            generated_dir / "repro_lock.json",
            {"schema_version": SCHEMA_VERSION, "environment": provenance, "records": records},
        )
        write_study_index(generated_dir / "study_index.json", loaded.data, records)
        write_yaml(
            generated_dir / "study_enriched.yaml", enrich_study_with_results(loaded.data, records)
        )
        organized_dir = organize_study_outputs(loaded.repo_root, loaded.data, records)
    return records, organized_dir


def _gpu_bindings(
    pending_specs: list[RunSpec], gpu_ids: list[str], max_concurrent: int
) -> dict[str, str]:
    """Spread pending runs across GPUs round-robin, in shuffled order (parallel runs only)."""
    gpu_bindings: dict[str, str] = {}
    if gpu_ids and max_concurrent > 1:
        shuffled = list(pending_specs)
        random.shuffle(shuffled)
        for idx, spec in enumerate(shuffled):
            gpu_bindings[spec.run_id] = gpu_ids[idx % len(gpu_ids)]
    return gpu_bindings


def _gpu_distribution_line(gpu_ids: list[str], gpu_bindings: dict[str, str]) -> str:
    """Describe how this invocation distributes runs over GPUs."""
    if gpu_bindings:
        return (
            "GPU distribution: enabled (randomized round-robin) "
            f"across CUDA_VISIBLE_DEVICES={','.join(gpu_ids)}"
        )
    if gpu_ids:
        return f"GPU distribution: single-worker mode; CUDA_VISIBLE_DEVICES={','.join(gpu_ids)}"
    return "GPU distribution: disabled (no RUN_STUDY_GPU_IDS/CUDA_VISIBLE_DEVICES set)"


def cmd_run(args: argparse.Namespace) -> int:  # noqa: PLR0915
    """Execute the expanded study plan and write reproducibility artifacts."""
    loaded = _load_study(args)
    run_specs = loaded.specs
    repo_root = loaded.repo_root

    generated_dir = study_generated_dir(repo_root, loaded.study)
    generated_dir.mkdir(parents=True, exist_ok=True)
    lock_jsonl = generated_dir / "repro_lock.jsonl"

    # The whole plan, not this invocation's filter: every invocation (including
    # parallel array tasks) writes identical content, so these stay study-wide.
    bash_out = generated_dir / "run_study.sh"
    bash_out.write_text(render_bash_script(loaded.all_specs, repo_root), encoding="utf-8")
    os.chmod(bash_out, 0o755)
    plan_json = generated_dir / "plan.json"
    write_json(plan_json, {"schema_version": SCHEMA_VERSION, "plan": plan_rows(loaded.all_specs)})

    max_concurrent = int(args.max_concurrent)
    timeout_seconds = int(args.timeout_seconds) if args.timeout_seconds > 0 else None
    gpu_ids = resolve_gpu_ids_for_run()

    pending_specs, complete_runs = partition_completed_runs(
        run_specs, repo_root, force=bool(args.force)
    )

    gpu_bindings = _gpu_bindings(pending_specs, gpu_ids, max_concurrent)

    provenance = _environment_provenance(repo_root)
    print(f"Study: {loaded.study['name']}")
    print(f"Schema version: {SCHEMA_VERSION}")
    print(f"Git commit: {provenance.get('git_commit') or 'unknown'}")
    if provenance.get("git_dirty"):
        print("⚠ Working tree has uncommitted changes; repro lock records git_dirty=true")
    print(f"Expanded runs: {len(run_specs)}")
    if complete_runs:
        print(f"Already complete (will skip): {len(complete_runs)}")
    for line in preflight_summary(pending_specs):
        print(line)
    print(f"Global evaluators: {[e.eval_id for e in loaded.eval_specs]}")
    print(f"Max concurrency: {max_concurrent}")
    print(_gpu_distribution_line(gpu_ids, gpu_bindings))
    print(f"Generated artifacts directory: {generated_dir}")
    print(f"Plan JSON: {plan_json}")

    if args.dry_run:
        print("Dry-run only. Wrote plan and bash script.")
        return 0

    # Fail before launching anything if the workspace cannot be locked (no flock).
    with study_artifacts_lock(generated_dir):
        pass

    if not _confirm_run_count(len(pending_specs), bool(args.yes)):
        return 2

    records = execute_pending_runs(
        pending_specs,
        complete_runs,
        repo_root,
        generated_dir,
        timeout_seconds,
        max_concurrent,
        gpu_bindings,
        lock_jsonl,
        force=bool(args.force),
    )
    _, organized_dir = _record_study(loaded, generated_dir, provenance)

    success = sum(
        1 for r in records if r.get("status") in {"success", "reused", "skipped_complete"}
    )
    failed = sum(1 for r in records if r.get("status") in {"failed", "timeout"})
    evals_attempted, evals_failed = _count_evaluator_outcomes(records)
    print("Run complete")
    print(f"Success/reused: {success}")
    print(f"Failed/timeout: {failed}")
    if evals_attempted:
        print(f"Evaluators run: {evals_attempted - evals_failed}/{evals_attempted} succeeded")
    if evals_failed:
        # A study whose evaluators all crash used to exit 0 with an empty
        # summary.json, indistinguishable from a study with nothing to report.
        print(
            f"⚠ Evaluators failed: {evals_failed}/{evals_attempted} — "
            f"see {generated_dir / 'eval'} (per-evaluator .log next to each output)",
            file=sys.stderr,
        )
    print(f"Skipped {len(complete_runs)} already-complete runs (use --force to re-run)")
    print(f"Repro lock JSONL: {lock_jsonl}")
    print(f"Repro lock JSON: {generated_dir / 'repro_lock.json'}")
    print(f"Study index JSON: {generated_dir / 'study_index.json'}")
    print(f"Enriched study YAML: {generated_dir / 'study_enriched.yaml'}")
    print(f"Organized study tree: {organized_dir}")

    return 1 if (failed or evals_failed) else 0


def cmd_organize(args: argparse.Namespace) -> int:
    """Rebuild organized study artifacts from existing reproducibility records."""
    loaded = _load_study(args)
    generated_dir = study_generated_dir(loaded.repo_root, loaded.study)
    with study_artifacts_lock(generated_dir):
        # Only runs the current study.yaml still plans: an edited-out seed or
        # condition must not be averaged into the summary.
        records = load_lock_records(generated_dir, (spec.run_id for spec in loaded.all_specs))
        if not records:
            raise StudyConfigError(f"No run records (repro_lock.jsonl/.json) in {generated_dir}")
        organized_dir = organize_study_outputs(
            loaded.repo_root,
            loaded.data,
            records,
            dry_run=args.dry_run,
            clean=not args.keep_existing,
        )
    print(f"Organized study tree: {organized_dir}")
    return 0


def _write_array_env(path: Path, values: dict[str, str]) -> None:
    """Write the array task's environment as a sourceable, shell-quoted file.

    ``sbatch --export`` splits its list on commas with no escaping, so values
    (comma-separated id filters, hook commands) travel in this file instead.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"export {key}={shlex.quote(value)}\n" for key, value in values.items()),
        encoding="utf-8",
    )


def cmd_slurm_array(args: argparse.Namespace) -> int:
    """Generate (and optionally submit) a Slurm sbatch command from filtered study runs."""
    base_script = Path(args.base_script).resolve()
    if not base_script.is_file():
        raise StudyConfigError(f"Base script not found: {base_script}")

    loaded = _load_study(args)
    run_specs = loaded.specs
    repo_root = loaded.repo_root
    if not run_specs:
        print("No runs matched filters; nothing to submit.")
        return 0

    array_mode = str(args.array_mode).strip().lower()
    total_tasks = count_array_tasks(run_specs, array_mode)
    array_spec = f"0-{total_tasks - 1}"

    stem = f"study_{resolve_study_id(loaded.study)}_{array_mode}_{now_iso()}_{os.getpid()}"
    plan_json = repo_root / "logs" / f"{stem}.json"
    write_json(plan_json, {"schema_version": SCHEMA_VERSION, "plan": plan_rows(run_specs)})

    env_file = repo_root / "logs" / f"{stem}.env"
    if "," in str(env_file):
        raise StudyConfigError(f"sbatch --export cannot carry a path containing ',': {env_file}")
    filters = _selection_filters(args)
    _write_array_env(
        env_file,
        {
            "REPO_ROOT": str(repo_root),
            "STUDY_FILE": os.path.relpath(loaded.path, repo_root),
            "PLAN_JSON": str(plan_json),
            "ARRAY_MODE": array_mode,
            "HYPOTHESIS_IDS": csv_compact(filters["only_hypothesis"]),
            "CONDITION_IDS": csv_compact(filters["only_condition"]),
            "SUB_EXPERIMENT_IDS": csv_compact(filters["only_sub_experiment"]),
            "SEED_IDS": csv_compact(filters["only_seed"]),
            "RUN_IDS": csv_compact(filters["only_run_id"]),
            "MAX_CONCURRENT": str(int(args.max_concurrent)),
            "RUNNER_PYTHON": str(args.runner_python),
            "SILISOCS_HPC_SETUP_COMMAND": str(args.setup_command or ""),
            "SILISOCS_HPC_SERVER_COMMAND": str(args.server_command or ""),
            "SILISOCS_HPC_SERVER_READY_URL": str(args.server_ready_url or ""),
            "SILISOCS_HPC_SERVER_TIMEOUT_SECONDS": str(int(args.server_timeout_seconds)),
        },
    )

    # ALL keeps the submitting shell's environment (PATH, API keys) in the job.
    sbatch_cmd = [
        "sbatch",
        f"--array={array_spec}",
        f"--export=ALL,SILISOCS_STUDY_ENV={env_file}",
        str(base_script),
    ]

    print(f"Array mode: {array_mode}")
    print(f"Matched expanded runs: {len(run_specs)}")
    print(f"Array tasks: {total_tasks}")
    print(f"Array spec: {array_spec}")
    print(f"Plan JSON: {plan_json}")
    print(f"Array environment ({env_file}):")
    print(env_file.read_text(encoding="utf-8"), end="")
    print("Prepared sbatch command:")
    print(shlex.join(sbatch_cmd))

    if not args.submit:
        print("Dry mode: add --submit to dispatch the job.")
        return 0

    result = subprocess.run(
        sbatch_cmd,
        cwd=str(repo_root),
        check=False,
        text=True,
        capture_output=True,
    )
    if result.stdout.strip():
        print(result.stdout.strip())
    if result.returncode != 0 and result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    return int(result.returncode)


def _submitit_parameters(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {
        "name": str(args.job_name),
        "timeout_min": int(args.timeout_minutes),
        "cpus_per_task": int(args.cpus_per_task),
    }
    if args.nodes:
        params["nodes"] = int(args.nodes)
    if args.tasks_per_node:
        params["tasks_per_node"] = int(args.tasks_per_node)
    if args.gpus_per_node:
        params["gpus_per_node"] = int(args.gpus_per_node)
    if args.mem_gb:
        params["mem_gb"] = int(args.mem_gb)
    if args.partition:
        params["slurm_partition"] = str(args.partition)
    if args.account:
        params["slurm_account"] = str(args.account)
    if args.constraint:
        params["slurm_constraint"] = str(args.constraint)
    if args.slurm_comment:
        params["slurm_comment"] = str(args.slurm_comment)
    return params


def cmd_submitit(args: argparse.Namespace) -> int:
    """Submit study run groups with Submitit while preserving study-runner semantics."""
    loaded = _load_study(args)
    run_specs = loaded.specs
    if not run_specs:
        print("No runs matched filters; nothing to submit.")
        return 0

    array_mode = str(args.array_mode).strip().lower()
    commands = build_submitit_job_commands(
        study_path=loaded.path,
        repo_root=loaded.repo_root,
        groups=submitit_group_filters(run_specs, array_mode),
        max_concurrent=int(args.max_concurrent),
        timeout_seconds=int(args.timeout_seconds),
        base_filters=_selection_filters(args),
    )

    print(f"Study: {loaded.study['name']}")
    print(f"Matched expanded runs: {len(run_specs)}")
    print(f"Submitit groups ({array_mode}): {len(commands)}")
    for command in commands[: min(len(commands), PLAN_PREVIEW_ROWS)]:
        print(shlex.join(command))
    if len(commands) > PLAN_PREVIEW_ROWS:
        print(f"... and {len(commands) - PLAN_PREVIEW_ROWS} more")
    if args.dry_run:
        print("Dry mode: no Submitit jobs were submitted.")
        return 0

    try:
        import submitit
    except ImportError as e:  # pragma: no cover - exercised when optional extra missing
        raise StudyConfigError(
            "Submitit support requires the optional hpc dependencies. "
            "Install with `uv sync --extra hpc` or `pip install silisocs[hpc]`."
        ) from e

    folder = Path(args.folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    executor = submitit.AutoExecutor(folder=str(folder))
    executor.update_parameters(**_submitit_parameters(args))
    jobs = [
        executor.submit(
            run_command_with_optional_hooks,
            command,
            str(loaded.repo_root),
            args.setup_command,
            args.server_command,
            args.server_ready_url,
            int(args.server_timeout_seconds),
        )
        for command in commands
    ]
    print(f"Submitted {len(jobs)} Submitit jobs")
    for job in jobs:
        print(f"- {job.job_id}")
    return 0


def _add_filter_args(parser: argparse.ArgumentParser) -> None:
    """The ``--only-*`` selection filters every run-selecting verb accepts."""
    helps = {
        "only_hypothesis": "hypothesis IDs",
        "only_condition": "condition IDs",
        "only_sub_experiment": "sub_experiment labels",
        "only_seed": "seed values",
        "only_run_id": "expanded run IDs",
    }
    for key in FILTER_KEYS:
        parser.add_argument(
            f"--{key.replace('_', '-')}",
            default=None,
            help=f"Optional comma-separated {helps[key]} to include",
        )


def _add_hook_args(parser: argparse.ArgumentParser, unit: str) -> None:
    parser.add_argument(
        "--setup-command",
        default=None,
        help=(
            f"Optional user-owned shell prelude for each {unit}, run in the same shell "
            "as the server and study commands so its environment applies to them"
        ),
    )
    parser.add_argument(
        "--server-command",
        default=None,
        help=f"Optional user-owned long-running server command started for each {unit}",
    )
    parser.add_argument(
        "--server-ready-url",
        default=None,
        help=f"Optional URL polled before running each {unit}",
    )
    parser.add_argument("--server-timeout-seconds", type=int, default=600)


def _add_array_mode_arg(parser: argparse.ArgumentParser, label: str) -> None:
    parser.add_argument(
        "--array-mode",
        choices=["case", "seed", "hypothesis", "run"],
        default="case",
        help=f"{label}: case(default), seed, hypothesis, or run",
    )


def _add_plan_parser(sub: Any) -> None:
    """Register the ``plan`` subcommand."""
    p_plan = sub.add_parser("plan", help="Validate and expand study into concrete runs")
    p_plan.add_argument("--output", help="Optional output JSON path for expanded plan")
    _add_filter_args(p_plan)
    p_plan.add_argument(
        "--skip-config-check",
        action="store_true",
        help=(
            "Do not compose each unique condition config. Planning normally "
            "fails when a condition's overrides do not compose."
        ),
    )
    p_plan.set_defaults(func=cmd_plan)


def _add_generate_bash_parser(sub: Any) -> None:
    """Register the ``generate-bash`` subcommand."""
    p_bash = sub.add_parser("generate-bash", help="Generate runnable bash script")
    p_bash.add_argument("--output", required=True, help="Output path for generated bash script")
    _add_filter_args(p_bash)
    p_bash.set_defaults(func=cmd_generate_bash)


def _add_run_parser(sub: Any) -> None:
    """Register the ``run`` subcommand."""
    p_run = sub.add_parser("run", help="Execute study with optional eval hooks")
    p_run.add_argument("--max-concurrent", type=int, default=1, help="Maximum concurrent runs")
    p_run.add_argument(
        "--timeout-seconds",
        type=int,
        default=0,
        help="Per subprocess timeout (0 disables timeout)",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not execute, only write generated plan and bash script",
    )
    p_run.add_argument(
        "--force",
        action="store_true",
        help="Re-run all runs even when RUN_COMPLETE.json markers exist",
    )
    p_run.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Skip the preflight confirmation when more than "
            f"{PREFLIGHT_CONFIRM_RUN_COUNT} runs would launch"
        ),
    )
    _add_filter_args(p_run)
    p_run.set_defaults(func=cmd_run)


def _add_organize_parser(sub: Any) -> None:
    """Register the ``organize`` subcommand."""
    p_org = sub.add_parser("organize", help="Rebuild organized study artifacts")
    p_org.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not write files, only validate and resolve paths",
    )
    p_org.add_argument(
        "--keep-existing",
        action="store_true",
        help="Do not clean the organized output directory before rebuilding",
    )
    p_org.set_defaults(func=cmd_organize)


def _add_slurm_array_parser(sub: Any) -> None:
    """Register the ``slurm-array`` subcommand."""
    p_slurm = sub.add_parser(
        "slurm-array",
        help="Build Slurm sbatch command from study filters (optionally submit)",
    )
    p_slurm.add_argument(
        "--base-script",
        required=True,
        help="Base Slurm script path (required)",
    )
    _add_array_mode_arg(p_slurm, "Array granularity")
    p_slurm.add_argument(
        "--max-concurrent",
        type=int,
        default=8,
        help="run_study --max-concurrent passed to each array task",
    )
    p_slurm.add_argument(
        "--runner-python",
        default=sys.executable,
        help="Python executable used by the generic array template",
    )
    _add_filter_args(p_slurm)
    p_slurm.add_argument(
        "--submit",
        action="store_true",
        help="Submit to Slurm via sbatch. Otherwise prints command only.",
    )
    _add_hook_args(p_slurm, "array task")
    p_slurm.set_defaults(func=cmd_slurm_array)


def _add_submitit_parser(sub: Any) -> None:
    """Register the ``submitit`` subcommand."""
    p_submitit = sub.add_parser(
        "submitit",
        help="Submit study run groups with optional hpc dependencies",
    )
    _add_array_mode_arg(p_submitit, "Submission granularity")
    p_submitit.add_argument(
        "--folder",
        default="logs/submitit",
        help="Submitit log/checkpoint folder",
    )
    p_submitit.add_argument(
        "--max-concurrent",
        type=int,
        default=1,
        help="run_study --max-concurrent passed inside each submitted group",
    )
    p_submitit.add_argument(
        "--timeout-seconds",
        type=int,
        default=0,
        help="Per subprocess timeout passed inside each submitted group",
    )
    p_submitit.add_argument("--job-name", default="silisocs-study")
    p_submitit.add_argument("--timeout-minutes", type=int, default=240)
    p_submitit.add_argument("--cpus-per-task", type=int, default=4)
    p_submitit.add_argument("--nodes", type=int, default=1)
    p_submitit.add_argument("--tasks-per-node", type=int, default=1)
    p_submitit.add_argument("--gpus-per-node", type=int, default=0)
    p_submitit.add_argument("--mem-gb", type=int, default=0)
    p_submitit.add_argument("--partition", default=None)
    p_submitit.add_argument("--account", default=None)
    p_submitit.add_argument("--constraint", default=None)
    p_submitit.add_argument("--slurm-comment", default=None)
    _add_hook_args(p_submitit, "submitted group")
    _add_filter_args(p_submitit)
    p_submitit.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned Submitit commands without submitting jobs",
    )
    p_submitit.set_defaults(func=cmd_submitit)


def _add_summary_append_parser(sub: Any) -> None:
    """Register the ``summary-append`` subcommand."""
    p_summary = sub.add_parser("summary-append", help="Append a study summary entry")
    p_summary.add_argument("--author", required=True, help="Author label for this summary entry")
    p_summary.add_argument("--note", required=True, help="Summary note text")
    p_summary.add_argument("--hypothesis", default=None, help="Optional hypothesis ID")
    p_summary.add_argument("--condition", default=None, help="Optional condition ID")
    p_summary.add_argument(
        "--evidence",
        action="append",
        default=[],
        help="Evidence path; can be provided multiple times",
    )
    p_summary.set_defaults(func=cmd_summary_append)


def build_parser() -> argparse.ArgumentParser:
    """Build parser for planning, generation, and execution commands."""
    parser = argparse.ArgumentParser(description="Structured study runner for silisocs")
    parser.add_argument(
        "--study",
        required=True,
        help="Path to a study directory or study.yaml file",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root used as execution cwd (default: .)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    _add_plan_parser(sub)
    _add_generate_bash_parser(sub)
    _add_run_parser(sub)
    _add_organize_parser(sub)
    _add_slurm_array_parser(sub)
    _add_submitit_parser(sub)
    _add_summary_append_parser(sub)

    return parser


def main() -> int:
    """Entry point for the study orchestration CLI."""
    parser = build_parser()
    args = parser.parse_args()
    try:
        return int(args.func(args))
    except StudyConfigError as e:
        print(f"Study configuration error: {e}", file=sys.stderr)
        return 2

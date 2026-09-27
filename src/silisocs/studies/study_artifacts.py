"""Shared study artifact utilities for the experiment runner."""

from __future__ import annotations

import fcntl
import json
import math
import os
import shlex
import shutil
import statistics
import warnings
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from silisocs.evaluations.study_matrix import matrix_cell, study_workspace
from silisocs.studies.study_types import StudyConfigError, resolve_study_id

# Two-tailed 95% critical values of the t-distribution, t(0.975, df).
_T_CRITICAL_95: dict[int, float] = {
    1: 12.706,
    2: 4.303,
    3: 3.182,
    4: 2.776,
    5: 2.571,
    6: 2.447,
    7: 2.365,
    8: 2.306,
    9: 2.262,
    10: 2.228,
    11: 2.201,
    12: 2.179,
    13: 2.160,
    14: 2.145,
    15: 2.131,
    16: 2.120,
    17: 2.110,
    18: 2.101,
    19: 2.093,
    20: 2.086,
    21: 2.080,
    22: 2.074,
    23: 2.069,
    24: 2.064,
    25: 2.060,
    26: 2.056,
    27: 2.052,
    28: 2.048,
    29: 2.045,
    30: 2.042,
}
_Z_975 = 1.959964


def _t_critical_95(df: int) -> float:
    """Return t(0.975, df): the table up to df=30, a Cornish-Fisher expansion beyond.

    The expansion is accurate to better than 1e-3 for df > 30 (2.040 at df=31),
    where the plain normal value 1.96 would make intervals ~4% too narrow.
    """
    if df in _T_CRITICAL_95:
        return _T_CRITICAL_95[df]
    z = _Z_975
    return (
        z
        + (z**3 + z) / (4 * df)
        + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
        + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3)
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _metric_stats(values: list[float], runs: int | None = None) -> dict[str, Any]:
    """Compute n/mean/stdev and a 95% t-distribution CI for replicate values.

    ``runs`` is how many replicates the group had; ``n_missing`` reports the ones
    that produced no value, so a metric absent from some runs is visible rather
    than silently averaged over fewer replicates.
    """
    n = len(values)
    mean = statistics.fmean(values)
    stats: dict[str, Any] = {
        "n": n,
        "mean": mean,
        "stdev": None,
        "ci95_low": None,
        "ci95_high": None,
    }
    if runs is not None:
        stats["n_missing"] = runs - n
    if n >= 2:
        stdev = statistics.stdev(values)
        half_width = _t_critical_95(n - 1) * stdev / math.sqrt(n)
        stats.update(stdev=stdev, ci95_low=mean - half_width, ci95_high=mean + half_width)
    return stats


def resolve_study_definition_path(path: Path) -> Path:
    """Resolve a study path to a YAML file.

    Supports the future directory layout where studies live under
    experiments/studies/<study_name_or_id>/study.yaml.
    """
    if path.is_dir():
        candidate = path / "study.yaml"
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"Study directory does not contain study.yaml: {path}")
    return path


def load_study_definition(path: Path) -> dict[str, Any]:
    """Load a study definition YAML file."""
    study_path = resolve_study_definition_path(path)
    with study_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Study definition must load to a mapping: {study_path}")
    if "study" not in data or "hypotheses" not in data:
        raise ValueError(f"Study definition missing required keys: {study_path}")
    return data


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` via temp file + rename, so a concurrent reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_yaml(path: Path, data: dict[str, Any], *, dry_run: bool = False) -> None:
    """Write a study artifact as YAML (``dry_run`` resolves paths without writing)."""
    if not dry_run:
        _write_atomic(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=False))


def write_json(path: Path, data: Any, *, dry_run: bool = False) -> None:
    """Write a study artifact as pretty JSON (``dry_run`` writes nothing)."""
    if not dry_run:
        _write_atomic(path, json.dumps(data, indent=2, sort_keys=False))


@contextmanager
def study_artifacts_lock(generated_dir: Path) -> Iterator[None]:
    """Hold an exclusive lock on a study's ``generated/`` tree.

    Concurrent ``run`` invocations (Slurm array tasks, submitit groups) each
    rebuild the study-wide lock/index/organized files; the lock serializes those
    read-merge-write cycles so none of them drops another's records.
    """
    generated_dir.mkdir(parents=True, exist_ok=True)
    with (generated_dir / ".lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as exc:
            raise StudyConfigError(
                f"Cannot lock {generated_dir} ({exc.strerror}): its filesystem does not "
                "support flock (e.g. Lustre mounted without `flock`/`localflock`). "
                "Put the study workspace (--repo-root) on a filesystem that supports "
                "flock, or ask your admins to enable it."
            ) from exc
        yield


def load_lock_records(
    generated_dir: Path, run_ids: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Every run's latest record, from the append-only ``repro_lock.jsonl``.

    Each ``run`` invocation appends the records it produced, so the log holds the
    whole study even when invocations were filtered or ran in parallel; the last
    line per ``run_id`` wins. ``run_ids`` (the current plan's) drops records of
    runs no longer in ``study.yaml``. A torn trailing line (a writer killed
    mid-append) is skipped with a warning; corruption anywhere else raises. Falls
    back to ``repro_lock.json`` for studies whose log predates this.
    """
    lock_jsonl = generated_dir / "repro_lock.jsonl"
    if lock_jsonl.is_file():
        lines = [
            line for line in lock_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        records = []
        for index, line in enumerate(lines):
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                if index < len(lines) - 1:
                    raise
                warnings.warn(f"Skipping a torn last line in {lock_jsonl}", stacklevel=2)
    else:
        lock_json = generated_dir / "repro_lock.json"
        if not lock_json.is_file():
            return []
        records = json.loads(lock_json.read_text(encoding="utf-8")).get("records", [])
        if not isinstance(records, list):
            raise ValueError(f"Invalid repro_lock.json records payload: {lock_json}")
    wanted = None if run_ids is None else set(run_ids)
    latest = {
        str(record.get("run_id")): record
        for record in records
        if wanted is None or record.get("run_id") in wanted
    }
    return [latest[run_id] for run_id in sorted(latest)]


def create_relative_symlink(target: Path, link: Path, *, dry_run: bool = False) -> None:
    """Create a relative symlink, replacing an existing file or symlink."""
    if link.is_symlink() or link.exists():
        if dry_run:
            return
        if link.is_dir() and not link.is_symlink():
            shutil.rmtree(link)
        else:
            link.unlink()
    rel_target = Path(os.path.relpath(target.resolve(), link.parent.resolve()))
    if dry_run:
        return
    link.symlink_to(rel_target)


def extract_run_metadata(source_dir: Path, command: list[str] | None = None) -> dict[str, Any]:
    """Extract reproducibility metadata from a run directory.

    ``command`` is the exact argv the study launched the run with (its repro
    record's ``command``); it becomes ``run_command`` when given.
    """
    metadata: dict[str, Any] = {"source": str(source_dir)}
    if command:
        metadata["run_command"] = shlex.join(command)
    effective_config = source_dir / "effective_config.yaml"
    if not effective_config.is_file():
        return metadata

    with effective_config.open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}

    sim = cfg.get("sim", {})
    llm = sim.get("llm", {}) if isinstance(sim, dict) else {}
    metadata["model_name"] = llm.get("name")
    metadata["model_config"] = llm.get("provider")

    metadata["scenario"] = cfg.get("scenario_name")

    setting = cfg.get("setting", {}) if isinstance(cfg.get("setting"), dict) else {}
    event = cfg.get("event", {}) if isinstance(cfg.get("event"), dict) else {}
    metadata["world_description"] = (
        event.get("context") or setting.get("background") or setting.get("name")
    )

    metadata["max_steps"] = cfg.get("num_steps")
    metadata["num_agents"] = cfg.get("num_agents")
    metadata["seed"] = cfg.get("seed")
    return metadata


def _load_eval_payload(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else None


def _merge_sections(payloads: list[tuple[str, dict[str, Any]]], section: str) -> dict[str, Any]:
    """Merge one section of several evaluators' payloads for ONE run.

    Different evaluators measure different things, so values are never averaged
    or summed across them: a name only one evaluator emits keeps its name, and a
    name several emit is namespaced ``<eval_id>/<name>`` for each of them.
    """
    owners: dict[str, list[str]] = {}
    for eval_id, payload in payloads:
        for name in payload.get(section) or {}:
            owners.setdefault(name, []).append(eval_id)
    merged: dict[str, Any] = {}
    for eval_id, payload in payloads:
        for name, value in (payload.get(section) or {}).items():
            merged[name if len(owners[name]) == 1 else f"{eval_id}/{name}"] = value
    return merged


def _combine_eval_payloads(payloads: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """Merge one run's ``(eval_id, payload)`` evaluator outputs into one entry."""
    agent_payloads: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for eval_id, payload in payloads:
        for agent, metrics in (payload.get("agents") or {}).items():
            if isinstance(metrics, dict):
                agent_payloads.setdefault(agent, []).append((eval_id, {"m": metrics}))
    return {
        "aggregated": _merge_sections(payloads, "aggregated"),
        "summary": _merge_sections(payloads, "summary"),
        "agents": {
            agent: _merge_sections(per_eval, "m")
            for agent, per_eval in sorted(agent_payloads.items())
        },
        "checkpoint": next(
            (p["checkpoint"] for _, p in payloads if p.get("checkpoint") is not None), None
        ),
    }


def build_summary(eval_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate eval results into the study-wide summary payload.

    Per ``(hypothesis, condition)`` every numeric ``aggregated`` metric is averaged
    across the runs (scenarios and seed replicates) that reported it; its stats
    carry ``n_missing`` for the runs that did not. Non-numeric values are kept in
    each run's entry but never averaged.
    """
    if not eval_results:
        return {"conditions": [], "metrics_by_condition": {}, "metrics_stats_by_condition": {}}

    conditions: list[dict[str, Any]] = []
    for result in eval_results:
        meta = result.get("_meta", {})
        conditions.append(
            {
                "hypothesis": meta.get("hypothesis"),
                "condition": meta.get("condition"),
                "scenario": meta.get("scenario"),
                # Per-run entries: seed/run_id keep replicates distinguishable.
                "seed": meta.get("seed"),
                "run_id": meta.get("run_id"),
                "aggregated": result.get("aggregated", {}),
                "summary": result.get("summary", {}),
            }
        )

    by_hyp_cond: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for condition in conditions:
        hyp = condition["hypothesis"] or ""
        cond = condition["condition"] or ""
        by_hyp_cond.setdefault(hyp, {}).setdefault(cond, []).append(condition)

    metrics_by_condition: dict[str, dict[str, dict[str, float]]] = {}
    metrics_stats_by_condition: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for hyp_id, conds in by_hyp_cond.items():
        metrics_by_condition[hyp_id] = {}
        metrics_stats_by_condition[hyp_id] = {}
        for cond_name, entries in conds.items():
            values: dict[str, list[float]] = {}
            for entry in entries:
                for metric, value in entry["aggregated"].items():
                    if _is_number(value):
                        values.setdefault(metric, []).append(float(value))
            stats = {m: _metric_stats(v, runs=len(entries)) for m, v in sorted(values.items())}
            metrics_by_condition[hyp_id][cond_name] = {m: s["mean"] for m, s in stats.items()}
            metrics_stats_by_condition[hyp_id][cond_name] = stats

    return {
        "conditions": conditions,
        "metrics_by_condition": metrics_by_condition,
        "metrics_stats_by_condition": metrics_stats_by_condition,
    }


def _run_payloads(
    record: dict[str, Any], repo_root: Path, eval_dir: Path, seed_dir: Path, *, dry_run: bool
) -> list[tuple[str, dict[str, Any]]]:
    """Symlink a run's evaluator outputs under ``seed_dir`` and load their payloads."""
    payloads: list[tuple[str, dict[str, Any]]] = []
    first_eval_linked = False
    for eval_item in record.get("evaluations", []):
        eval_id = str(eval_item.get("id", "eval")).strip() or "eval"
        if not eval_item.get("path"):
            continue
        eval_path = (repo_root / str(eval_item["path"])).resolve()
        if not eval_path.exists():
            continue
        eval_target_dir = eval_dir / eval_id
        if not dry_run:
            eval_target_dir.mkdir(parents=True, exist_ok=True)
        create_relative_symlink(eval_path, eval_target_dir / eval_path.name, dry_run=dry_run)
        if not first_eval_linked:
            create_relative_symlink(eval_path, seed_dir / "eval.json", dry_run=dry_run)
            first_eval_linked = True
        payload = _load_eval_payload(eval_path)
        if payload is not None:
            payloads.append((eval_id, payload))

    reused_eval = (record.get("reused") or {}).get("eval")
    if not payloads and reused_eval:
        payload = _load_eval_payload((repo_root / str(reused_eval)).resolve())
        if payload is not None:
            payloads.append(("reused_eval", payload))
    return payloads


def organize_study_outputs(
    repo_root: Path,
    study_data: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    output_root: Path | None = None,
    dry_run: bool = False,
    clean: bool = True,
) -> Path:
    """Build the browsable study tree under experiments/studies/{study_id}/generated/organized."""
    study = study_data["study"]
    study_name = str(study["name"]).strip()
    study_id = resolve_study_id(study)
    organized_root = output_root or (
        repo_root / study_workspace(study_id) / "generated" / "organized"
    )

    if clean and organized_root.exists() and not dry_run:
        shutil.rmtree(organized_root)
    if not dry_run:
        organized_root.mkdir(parents=True, exist_ok=True)

    study_summary = {
        "name": study_name,
        "study_id": study_id,
        "question": study.get("question"),
        "scenarios": study.get("scenarios", []),
        "hypotheses": list(study_data.get("hypotheses", {}).keys()),
    }
    write_yaml(organized_root / "study_summary.yaml", study_summary, dry_run=dry_run)

    all_eval_payloads: list[dict[str, Any]] = []

    for hyp_id, hyp in study_data.get("hypotheses", {}).items():
        hyp_dir = organized_root / hyp_id
        if not dry_run:
            hyp_dir.mkdir(parents=True, exist_ok=True)

        hypothesis_summary = {
            "id": hyp_id,
            "statement": hyp.get("statement"),
            "independent_variable": hyp.get("independent_variable"),
            "prediction": hyp.get("prediction"),
            "status": hyp.get("status", "testing"),
            "conditions": sorted((hyp.get("conditions") or {}).keys()),
        }
        write_yaml(hyp_dir / "hypothesis.yaml", hypothesis_summary, dry_run=dry_run)

        hyp_records = [record for record in records if record.get("hypothesis") == hyp_id]
        hyp_rows: list[dict[str, Any]] = []

        cond_map = hyp.get("conditions") or {}
        for cond_id in cond_map:
            cond_records = [record for record in hyp_records if record.get("condition") == cond_id]
            for record in cond_records:
                scenario = str(record.get("scenario", "")).strip() or "scenario"
                seed = record.get("seed")
                seed_dir = organized_root / matrix_cell(
                    hyp_id, cond_id, scenario, seed if seed is not None else "default"
                )

                run_dir_raw = record.get("run_dir") or record.get("simulation_output_path")
                run_dir = (repo_root / str(run_dir_raw)).resolve() if run_dir_raw else None

                if not dry_run:
                    seed_dir.mkdir(parents=True, exist_ok=True)

                metadata: dict[str, Any] = {
                    "run_id": record.get("run_id"),
                    "study_id": study_id,
                    "study": study_name,
                    "hypothesis": hyp_id,
                    "condition": cond_id,
                    "scenario": scenario,
                    "seed": seed,
                    "status": record.get("status"),
                    "execution_mode": record.get("execution_mode"),
                    "started_at": record.get("started_at"),
                    "finished_at": record.get("finished_at"),
                    "run_dir": str(run_dir) if run_dir is not None else None,
                    "evaluations": record.get("evaluations", []),
                    "eval_paths": record.get("eval_paths", {}),
                }
                if run_dir is not None:
                    metadata.update(extract_run_metadata(run_dir, record.get("command")))
                write_yaml(seed_dir / "config.yaml", metadata, dry_run=dry_run)

                if run_dir is not None and run_dir.exists():
                    create_relative_symlink(run_dir, seed_dir / "run", dry_run=dry_run)

                eval_dir = seed_dir / "eval"
                if not dry_run:
                    eval_dir.mkdir(parents=True, exist_ok=True)

                combined = _combine_eval_payloads(
                    _run_payloads(record, repo_root, eval_dir, seed_dir, dry_run=dry_run)
                )
                combined["_meta"] = {
                    "hypothesis": hyp_id,
                    "condition": cond_id,
                    "scenario": scenario,
                    # Without these, replicate entries in summary.json are
                    # byte-identical and cannot be told apart.
                    "seed": seed,
                    "run_id": record.get("run_id"),
                }
                hyp_rows.append(
                    {
                        "condition": cond_id,
                        "scenario": scenario,
                        "seed": seed,
                        "run_id": record.get("run_id"),
                        "status": record.get("status"),
                        "run_dir": str(run_dir) if run_dir is not None else None,
                        "eval_paths": record.get("eval_paths", {}),
                        "agents": combined["agents"],
                        "aggregated": combined["aggregated"],
                        "summary": combined["summary"],
                    }
                )
                if combined["aggregated"] or combined["summary"]:
                    all_eval_payloads.append(combined)

        write_json(hyp_dir / "runs.json", hyp_rows, dry_run=dry_run)

    write_json(organized_root / "summary.json", build_summary(all_eval_payloads), dry_run=dry_run)
    return organized_root

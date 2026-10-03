"""Execution layer for studies: launch runs, evaluate them, emit artifacts.

Everything with a side effect lives here: spawning the runner subprocess for one
expanded :class:`~silisocs.studies.study_types.RunSpec` (with output-dir
sniffing and timeout kill), the resume/skip logic built on ``RUN_COMPLETE.json``
markers, per-run evaluator invocation, and the bounded-concurrency pool that
drives the pending specs.

Depends on :mod:`silisocs.studies.plan` for the pure command/path resolution and
carries no argparse dependency; the CLI verbs live in
:mod:`silisocs.studies.cli`. File writing is delegated: study-shaped documents go
through :mod:`silisocs.studies.study_artifacts`, JSONL lines through
:mod:`silisocs.runtime.io`.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import signal
import subprocess
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from silisocs.evaluations.action_events import RUN_COMPLETE_MARKER
from silisocs.evaluations.run_artifact import load_run
from silisocs.evaluations.study_matrix import matrix_cell
from silisocs.runtime.checkpointing import resolve_checkpoint_source
from silisocs.runtime.io import append_jsonl_line
from silisocs.runtime.provenance import hash_file as _hash_file
from silisocs.studies.plan import build_run_command, planned_run_dir, run_cwd
from silisocs.studies.study_artifacts import study_artifacts_lock, write_json
from silisocs.studies.study_types import (
    SCHEMA_VERSION,
    EvalSpec,
    RunSpec,
    ensure_mapping,
    format_command_template,
    now_iso,
    resolve_study_id,
)

PROCESS_TIMEOUT_RC = 124
OUTPUT_DIR_PREFIX = "Output directory:"

# The execution surface the CLI drives. Everything else — subprocess plumbing,
# per-spec record building, evaluator invocation — is internal to this module.
__all__ = [
    "PROCESS_TIMEOUT_RC",
    "RUN_COMPLETE_MARKER",
    "enrich_study_with_results",
    "execute_pending_runs",
    "partition_completed_runs",
    "resolve_gpu_ids_for_run",
    "run_command_with_optional_hooks",
    "write_study_index",
]

# Every live study subprocess leads its own process group; an interrupted study
# stops these groups so no run (or anything a run spawned) outlives it, and starts
# no new subprocess once stopping.
_LIVE_PROCESSES: set[subprocess.Popen[str]] = set()
_LIVE_LOCK = threading.Lock()
_STOPPING = threading.Event()
#: Seconds a stopped process group gets between SIGTERM and SIGKILL.
STOP_GRACE_SECONDS = 10.0


def _extract_output_dir_from_line(line: str) -> str | None:
    """Return the path from the runner's ``Output directory: <path>`` line.

    The path runs to the end of the line, so it survives spaces; ``key=value``
    summary lines (``output_dir=...``) are never parsed.
    """
    line = line.strip()
    if line.startswith(OUTPUT_DIR_PREFIX):
        return line[len(OUTPUT_DIR_PREFIX) :].strip() or None
    return None


def _find_latest_checkpoint(run_dir: Path) -> Path | None:
    # Defer to the canonical runtime resolver so study eval picks the exact same
    # checkpoint the runtime restore would (highest parsed step, step_*_checkpoint.json
    # only). It raises FileNotFoundError / ValueError for no-usable / unparseable
    # checkpoints; translate both to this function's "None" contract.
    try:
        return resolve_checkpoint_source(run_dir)
    except (FileNotFoundError, ValueError):
        return None


def _kill_process_group(proc: subprocess.Popen[str], sig: int = signal.SIGKILL) -> None:
    """Signal ``proc`` and every process it spawned (it leads its own session)."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, sig)


def _stop_process_groups(
    procs: list[subprocess.Popen[str]], grace_seconds: float = STOP_GRACE_SECONDS
) -> None:
    """SIGTERM each process group, give them ``grace_seconds`` to exit, then SIGKILL.

    The one stop path for a timed-out run, an interrupted study, and a server hook.
    """
    for proc in procs:
        _kill_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    for proc in procs:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        _kill_process_group(proc)  # stragglers, even once the leader exited
        proc.wait()


def _terminate_live_processes() -> None:
    _STOPPING.set()
    with _LIVE_LOCK:
        live = list(_LIVE_PROCESSES)
    _stop_process_groups(live)


def _run_subprocess(
    command: list[str],
    cwd: Path,
    log_path: Path,
    timeout_seconds: int | None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, list[str], str | None]:
    if _STOPPING.is_set():
        raise RuntimeError("study is stopping; not starting another subprocess")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output_tail: deque[str] = deque(maxlen=40)
    parsed_output_dir: str | None = None

    with log_path.open("w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            command,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=(dict(os.environ) | dict(extra_env)) if extra_env else None,
            start_new_session=True,
        )
        with _LIVE_LOCK:
            _LIVE_PROCESSES.add(proc)

        assert proc.stdout is not None

        # Drain stdout on a separate thread so the timeout is enforced via
        # proc.wait(timeout=...) below even when the child produces NO output: a
        # blocking `for line in proc.stdout` only returns at EOF, so a hang that
        # holds stdout open (deadlock, stuck network/LLM call) would otherwise
        # never reach the timeout and run forever.
        def _drain_stdout() -> None:
            nonlocal parsed_output_dir
            assert proc.stdout is not None
            for line in proc.stdout:
                log_file.write(line)
                output_tail.append(line.rstrip("\n"))
                if parsed_output_dir is None:
                    parsed_output_dir = _extract_output_dir_from_line(line)

        reader = threading.Thread(target=_drain_stdout, daemon=True)
        reader.start()
        try:
            return_code = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _stop_process_groups([proc])
            output_tail.append(f"TIMEOUT after {timeout_seconds}s")
            return_code = PROCESS_TIMEOUT_RC
        finally:
            with _LIVE_LOCK:
                _LIVE_PROCESSES.discard(proc)
        # Reap anything the run left behind: a grandchild still holding stdout
        # open would keep the drain thread writing after the log closes.
        _kill_process_group(proc)
        reader.join(timeout=5)

    return return_code, list(output_tail), parsed_output_dir


def enrich_study_with_results(
    study_data: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Return a copy of the study document with a ``generated`` results block."""
    enriched = copy.deepcopy(study_data)
    generated = {
        "generated_at": now_iso(),
        "schema_version": SCHEMA_VERSION,
        "records": records,
    }
    enriched["generated"] = generated
    return enriched


def write_study_index(
    path: Path, study_data: dict[str, Any], records: list[dict[str, Any]]
) -> None:
    """Write the study index JSON (study identity + every run record)."""
    study = ensure_mapping("study", study_data.get("study"))
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now_iso(),
        "study": {
            "name": study.get("name"),
            "study_id": resolve_study_id(study),
            "study_version": study.get("study_version"),
            "parent_studies": study.get("parent_studies", []),
            "derived_from_runs": study.get("derived_from_runs", []),
        },
        "records": records,
    }
    write_json(path, payload)


def _eval_output_path(generated_dir: Path, spec: RunSpec, eval_spec: EvalSpec) -> Path:
    """The deterministic output path of one evaluator for one run."""
    cell = matrix_cell(spec.hypothesis_id, spec.condition_id, spec.scenario, spec.seed)
    return generated_dir / "eval" / cell / eval_spec.eval_id / eval_spec.output_subpath


def _eval_record(
    eval_id: str,
    status: str,
    path: Path,
    *,
    command: list[str] | None = None,
    log_path: Path | None = None,
    return_code: int | None = None,
    tail: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": eval_id,
        "status": status,
        "path": str(path),
        "command": command or [],
        "log_path": str(log_path) if log_path else None,
        "return_code": return_code,
        "tail": tail or [],
    }


def _resolve_eval_command(
    eval_spec: EvalSpec,
    run_dir: Path,
    eval_output: Path,
    context: dict[str, Any],
) -> list[str]:
    cmd = list(format_command_template(eval_spec.command, context))
    cmd.extend(format_command_template(eval_spec.static_args, context))

    if not eval_spec.manage_io_args:
        return cmd

    if eval_spec.input_mode == "run_dir":
        cmd.extend([eval_spec.run_dir_arg, str(run_dir)])
    else:
        # The run's files come from its manifest index, never a hand-kept layout.
        run = load_run(run_dir)
        explicit_map: dict[str, Path | None] = {
            "checkpoint": _find_latest_checkpoint(run_dir),
            "effective_config": run.artifact_path("effective_config"),
            "metrics": run.artifact_path("sim_metrics"),
            "prompts": run.artifact_path("prompts_and_responses"),
            "run_stats": run.artifact_path("run_stats"),
        }
        for key, path in explicit_map.items():
            if path is not None and Path(path).is_file():
                cmd.extend([eval_spec.explicit_args[key], str(path)])
        if eval_spec.include_run_dir_in_explicit:
            cmd.extend([eval_spec.run_dir_arg, str(run_dir)])

    cmd.extend([eval_spec.output_arg, str(eval_output)])
    return cmd


def _run_evaluations(
    spec: RunSpec,
    run_dir: Path,
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
    extra_env: dict[str, str] | None = None,
    only: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Run the spec's evaluators (or just the ``only`` ids) against ``run_dir``.

    An evaluator succeeds only when it exits 0 AND wrote its output file.
    """
    records: list[dict[str, Any]] = []

    for eval_spec in spec.eval_specs:
        if only is not None and eval_spec.eval_id not in only:
            continue
        eval_output = _eval_output_path(generated_dir, spec, eval_spec)
        eval_log = eval_output.with_suffix(eval_output.suffix + ".log")
        if not eval_spec.enabled:
            records.append(
                _eval_record(eval_spec.eval_id, "disabled", eval_output, log_path=eval_log)
            )
            continue

        eval_context = {
            "run_id": spec.run_id,
            "study_name": spec.study_name,
            "study_id": spec.study_id,
            "hypothesis_id": spec.hypothesis_id,
            "condition_id": spec.condition_id,
            "scenario": spec.scenario,
            "seed": spec.seed,
            "run_dir": str(run_dir),
            "output_path": str(eval_output),
        }
        cmd = _resolve_eval_command(eval_spec, run_dir, eval_output, eval_context)
        rc, tail, _ = _run_subprocess(cmd, repo_root, eval_log, timeout_seconds, extra_env)
        if rc == 0 and not eval_output.is_file():
            tail.append(f"evaluator exited 0 but wrote no output at {eval_output}")
        status = "success" if rc == 0 and eval_output.is_file() else "failed"
        records.append(
            _eval_record(
                eval_spec.eval_id,
                status,
                eval_output,
                command=cmd,
                log_path=eval_log,
                return_code=rc,
                tail=tail,
            )
        )

    return records


def _build_eval_paths(evaluations: list[dict[str, Any]]) -> dict[str, str]:
    """Map evaluation id -> output path for evaluations that produced one."""
    return {
        str(item["id"]): str(item["path"])
        for item in evaluations
        if item.get("status") in {"success", "reused"}
    }


def _write_complete_marker(run_dir: Path, record: dict[str, Any]) -> None:
    """Write the idempotent-resume marker, recording each evaluator's outcome.

    A later ``run`` skips the simulation but re-runs any evaluator not recorded as
    successful (see :func:`_resume_complete_spec`).
    """
    write_json(
        run_dir / RUN_COMPLETE_MARKER,
        {
            "run_id": record["run_id"],
            "finished_at": now_iso(),
            "effective_config_sha256": record["lock"]["effective_config_sha256"],
            "return_code": 0,
            "evaluations": {
                item["id"]: "success" if item["status"] in {"success", "reused"} else item["status"]
                for item in record["evaluations"]
                if item["status"] != "disabled"
            },
        },
    )


def _initialize_run_record(
    spec: RunSpec, assigned_gpu: str | None, started: str, status: str = "pending"
) -> dict[str, Any]:
    """Build the base run record shared by every execution path."""
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": spec.run_id,
        "study": spec.study_name,
        "hypothesis": spec.hypothesis_id,
        "condition": spec.condition_id,
        "sub_experiment": spec.sub_experiment,
        "scenario": spec.scenario,
        "seed": spec.seed,
        "execution_mode": spec.execution_mode,
        "started_at": started,
        "status": status,
        "resolved_overrides": spec.overrides,
        "study_id": spec.study_id,
        "run_name": spec.run_name,
        "planned_output_dir": spec.output_dir,
        "command": None,
        "log_path": None,
        "run_dir": None,
        "simulation_output_path": None,
        "evaluations": [],
        "eval_paths": {},
        "reused": {
            "source": spec.reused_source,
            "eval": spec.reused_eval,
        },
        "lock": {
            "effective_config_sha256": None,
            "effective_config_path": None,
        },
        "gpu_binding": assigned_gpu,
    }


def _set_run_dir(record: dict[str, Any], run_dir: Path) -> None:
    effective_cfg = run_dir / "effective_config.yaml"
    record["run_dir"] = str(run_dir)
    record["simulation_output_path"] = str(run_dir)
    record["lock"] = {
        "effective_config_sha256": _hash_file(effective_cfg),
        "effective_config_path": str(effective_cfg),
    }


def _run_reused_spec(
    spec: RunSpec,
    record: dict[str, Any],
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
    exec_env: dict[str, str] | None,
) -> dict[str, Any]:
    """Resolve (and optionally re-evaluate) an existing run referenced by the spec."""
    reused_source = (repo_root / (spec.reused_source or "")).resolve()
    record["run_dir"] = str(reused_source)
    record["simulation_output_path"] = str(reused_source)
    record["status"] = "reused"

    if spec.reused_eval:
        eval_path = (repo_root / spec.reused_eval).resolve()
        record["evaluations"].append(_eval_record("reused_eval", "reused", eval_path))
        record["eval_paths"]["reused_eval"] = str(eval_path)

    if spec.eval_specs and spec.re_evaluate:
        record["evaluations"] = _run_evaluations(
            spec, reused_source, repo_root, generated_dir, timeout_seconds, exec_env
        )
        record["eval_paths"] = _build_eval_paths(record["evaluations"])

    record["finished_at"] = now_iso()
    return record


def _run_new_spec(
    spec: RunSpec,
    record: dict[str, Any],
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
    exec_env: dict[str, str] | None,
) -> dict[str, Any]:
    """Execute a fresh simulation run, resolve its output dir, and run evaluations."""
    run_log = generated_dir / "logs" / f"{spec.run_id}.log"
    cmd = build_run_command(spec)
    record["command"] = cmd
    record["log_path"] = str(run_log)

    cwd = run_cwd(spec, repo_root)
    rc, tail, parsed_dir = _run_subprocess(cmd, cwd, run_log, timeout_seconds, exec_env)
    record["return_code"] = rc
    record["tail"] = tail

    # The runner resolves a relative output_dir against ITS cwd, so both the
    # printed and the planned path are anchored there, never at the repo root.
    run_dir = (cwd / parsed_dir).resolve() if parsed_dir else planned_run_dir(spec, repo_root)
    if rc == 0 and run_dir is not None and run_dir.is_dir():
        record["status"] = "success"
        _set_run_dir(record, run_dir)
        record["evaluations"] = _run_evaluations(
            spec, run_dir, repo_root, generated_dir, timeout_seconds, exec_env
        )
        record["eval_paths"] = _build_eval_paths(record["evaluations"])
        _write_complete_marker(run_dir, record)
    else:
        record["status"] = "timeout" if rc == PROCESS_TIMEOUT_RC else "failed"
        if rc == 0:
            record["error"] = f"runner exited 0 but its output directory {run_dir} does not exist"

    record["finished_at"] = now_iso()
    return record


def _run_one_spec(
    spec: RunSpec,
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
    assigned_gpu: str | None = None,
) -> dict[str, Any]:
    record = _initialize_run_record(spec, assigned_gpu, now_iso())
    exec_env = {"CUDA_VISIBLE_DEVICES": assigned_gpu} if assigned_gpu else None
    if spec.execution_mode == "reuse_existing":
        return _run_reused_spec(spec, record, repo_root, generated_dir, timeout_seconds, exec_env)
    return _run_new_spec(spec, record, repo_root, generated_dir, timeout_seconds, exec_env)


def _load_complete_marker(run_dir: Path) -> dict[str, Any] | None:
    marker_path = run_dir / RUN_COMPLETE_MARKER
    if not marker_path.is_file():
        return None
    try:
        with marker_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _resume_complete_spec(
    spec: RunSpec,
    run_dir: Path,
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
) -> dict[str, Any]:
    """Record a run skipped because RUN_COMPLETE.json exists, finishing its evaluators.

    Evaluator outputs the marker records as successful are relinked (deterministic
    paths); a missing output, or one the marker records as failed, is re-run, so an
    evaluator failure never sticks until ``--force`` re-runs the whole simulation.
    Markers written before evaluator outcomes were recorded trust existing outputs.
    """
    record = _initialize_run_record(spec, None, now_iso(), status="skipped_complete")
    _set_run_dir(record, run_dir)
    marker = _load_complete_marker(run_dir) or {}
    record["complete_marker"] = marker
    outcomes = marker.get("evaluations") or {}

    rerun: set[str] = set()
    for eval_spec in spec.eval_specs:
        if not eval_spec.enabled:
            continue
        output = _eval_output_path(generated_dir, spec, eval_spec)
        if output.is_file() and outcomes.get(eval_spec.eval_id, "success") == "success":
            record["evaluations"].append(_eval_record(eval_spec.eval_id, "reused", output))
        else:
            rerun.add(eval_spec.eval_id)
    if rerun:
        record["evaluations"] += _run_evaluations(
            spec, run_dir, repo_root, generated_dir, timeout_seconds, only=rerun
        )
        _write_complete_marker(run_dir, record)

    record["eval_paths"] = _build_eval_paths(record["evaluations"])
    record["finished_at"] = now_iso()
    return record


def partition_completed_runs(
    run_specs: list[RunSpec],
    repo_root: Path,
    force: bool,
) -> tuple[list[RunSpec], list[tuple[RunSpec, Path]]]:
    """Split specs into pending runs and ``(spec, run_dir)`` pairs already complete."""
    if force:
        return list(run_specs), []

    pending: list[RunSpec] = []
    complete: list[tuple[RunSpec, Path]] = []
    for spec in run_specs:
        run_dir = planned_run_dir(spec, repo_root)
        if (
            spec.execution_mode == "run"
            and run_dir is not None
            and (run_dir / RUN_COMPLETE_MARKER).is_file()
        ):
            complete.append((spec, run_dir))
        else:
            pending.append(spec)
    return pending, complete


def _set_aside_stale_run_dir(spec: RunSpec, repo_root: Path, force: bool) -> Path | None:
    """Move a planned run directory the runtime would refuse to start into.

    The runtime refuses a fresh start into a non-empty output directory, so a run
    that died before its first checkpoint could never be retried there. Such a
    directory (or, under ``--force``, any non-empty one) is renamed to
    ``<dir>.stale-<timestamp>`` — kept, never deleted. A directory holding a
    checkpoint is left alone: the runtime auto-resumes from it.
    """
    run_dir = planned_run_dir(spec, repo_root)
    if spec.execution_mode != "run" or run_dir is None or not run_dir.is_dir():
        return None
    if not any(run_dir.iterdir()) or (not force and _find_latest_checkpoint(run_dir)):
        return None
    stale = run_dir.with_name(f"{run_dir.name}.stale-{now_iso()}")
    run_dir.rename(stale)
    return stale


@contextlib.contextmanager
def _sigterm_raises() -> Iterator[None]:
    """Turn SIGTERM into ``SystemExit(143)`` while runs execute.

    Studio stops a study with ``killpg(SIGTERM)``, which never reaches the runs
    (each leads its own session). Raising here lets the executor's cleanup stop
    every live run's process group instead of the CLI dying and orphaning them.
    Only the main thread may install signal handlers; elsewhere this is a no-op.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _raise(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, _raise)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def execute_pending_runs(
    pending_specs: list[RunSpec],
    complete_runs: list[tuple[RunSpec, Path]],
    repo_root: Path,
    generated_dir: Path,
    timeout_seconds: int | None,
    max_concurrent: int,
    gpu_bindings: dict[str, str],
    lock_jsonl: Path,
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Run the pending specs concurrently, streaming each record to the lock JSONL.

    Already-complete runs are recorded (finishing any missing evaluators) and each
    pending spec is run via ``_run_one_spec`` in the same bounded pool; a worker
    exception becomes a failed record rather than aborting the study. An interrupt
    kills every live run's process group before propagating. A pending run's
    unresumable leftover directory is set aside first
    (:func:`_set_aside_stale_run_dir`); the record notes where it went.
    """
    records: list[dict[str, Any]] = []
    set_aside: dict[str, str] = {}
    for spec in pending_specs:
        stale = _set_aside_stale_run_dir(spec, repo_root, force)
        if stale is not None:
            set_aside[spec.run_id] = str(stale)
            print(f"[  moved] {spec.run_id}: unresumable run dir set aside as {stale}")

    with _sigterm_raises(), ThreadPoolExecutor(max_workers=max_concurrent) as pool:
        future_map = {
            pool.submit(
                _resume_complete_spec, spec, run_dir, repo_root, generated_dir, timeout_seconds
            ): spec
            for spec, run_dir in complete_runs
        }
        future_map |= {
            pool.submit(
                _run_one_spec,
                spec,
                repo_root,
                generated_dir,
                timeout_seconds,
                gpu_bindings.get(spec.run_id),
            ): spec
            for spec in pending_specs
        }
        try:
            for future in as_completed(future_map):
                spec = future_map[future]
                try:
                    record = future.result()
                except Exception as e:  # pragma: no cover
                    record = _initialize_run_record(spec, None, now_iso(), status="failed")
                    record["error"] = str(e)
                    record["finished_at"] = now_iso()
                if spec.run_id in set_aside:
                    record["set_aside_dir"] = set_aside[spec.run_id]
                records.append(record)
                # The file lock, not a thread lock: parallel array tasks append too.
                with study_artifacts_lock(lock_jsonl.parent):
                    append_jsonl_line(lock_jsonl, record)
                print(f"[{record.get('status', 'unknown'):>7}] {record.get('run_id')}")
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            _terminate_live_processes()
            raise

    return records


def resolve_gpu_ids_for_run() -> list[str]:
    """Return the GPU ids study runs may be distributed across, newest env first."""
    manual = os.environ.get("RUN_STUDY_GPU_IDS", "").strip()
    if manual:
        return [token.strip() for token in manual.split(",") if token.strip()]

    visible = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()
    if visible:
        return [token.strip() for token in visible.split(",") if token.strip()]

    return []


def _wait_for_ready_url(url: str, timeout_seconds: int, server: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f"Server hook exited with code {server.returncode} before {url}")
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if 200 <= int(response.status) < 500:
                    return
        except Exception as e:
            last_error = e
        time.sleep(2)
    detail = f": {last_error}" if last_error else ""
    raise RuntimeError(f"Server hook did not become ready at {url}{detail}")


def with_setup(command: list[str], setup_command: str | None) -> list[str]:
    """Run ``command`` in the SAME login shell as ``setup_command``.

    A setup run in its own shell loses everything it sets up (``module load``,
    ``source .venv/bin/activate``) before the command starts.
    """
    if not setup_command:
        return command
    return ["bash", "-lc", f'{{ {setup_command}\n}} && exec "$@"', "bash", *command]


def run_command_with_optional_hooks(
    command: list[str],
    cwd: str,
    setup_command: str | None,
    server_command: str | None,
    server_ready_url: str | None,
    server_timeout_seconds: int,
) -> int:
    """Run one submitted study command with user-owned setup/server hooks.

    The setup command prefixes both the server and the study command in their own
    shells, so its environment applies to each. The server leads its own process
    group, killed as a whole on teardown so nothing it spawned is orphaned.
    """
    server_proc: subprocess.Popen[str] | None = None
    try:
        if server_command:
            server_proc = subprocess.Popen(
                with_setup(["bash", "-lc", server_command], setup_command),
                cwd=cwd,
                text=True,
                start_new_session=True,
            )
            if server_ready_url:
                _wait_for_ready_url(server_ready_url, server_timeout_seconds, server_proc)
        result = subprocess.run(with_setup(command, setup_command), cwd=cwd, check=False)
        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, command)
        return int(result.returncode)
    finally:
        if server_proc is not None:
            _stop_process_groups([server_proc], grace_seconds=20)

"""The run queue and subprocess lifecycle behind Studio's job records."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import psutil
import yaml

from silisocs.evaluations.run_artifact import load_run
from silisocs.runtime.io.redaction import redact_secrets
from silisocs.studio.jobs.store import Job, JobStore
from silisocs.studio.jobs.tail import _checkpoint_finished_step

_log = logging.getLogger("silisocs.studio")

# A recorded start time identifies a PID only this closely: PIDs are reused,
# and after a reboot a stale job row could otherwise name someone else's process.
_PID_IDENTITY_TOLERANCE_SECONDS = 2.0


def _held(job: Job) -> bool:
    """Whether an interactive run is waiting at an episode boundary (paused).

    Held means the control target (or the start-paused hold before episode 0)
    is at or below the next episode the run's per-step checkpoints say it
    reached; a running episode is never held.
    """
    try:
        target = json.loads(Path(str(job.control_path)).read_text(encoding="utf-8")).get("target")
    except FileNotFoundError:
        paused = "sim.engine.control.start_paused=true" in job.command.get("argv", [])
        target = 0 if paused else None
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(target, int) or isinstance(target, bool) or not job.output_dir:
        return False
    return _checkpoint_finished_step(Path(job.output_dir)) + 1 >= target


def _slots(job: Job) -> int:
    """Run slots a job occupies: one, one per concurrent replicate for a study.

    A PAUSED interactive run takes none — otherwise a paused parent would starve
    the (start-paused) branches queued behind it.
    """
    if job.control_path and _held(job):
        return 0
    return max(1, int(job.command.get("slots", 1)))


def _child_environment() -> dict[str, str]:
    """Studio's environment minus its own control-plane secret."""
    return {key: value for key, value in os.environ.items() if key != "STUDIO_AUTH_TOKEN"}


def _process_alive(job: Job) -> bool:
    """Whether the job's PID is still the process Studio started (not a reused PID)."""
    if not job.pid or job.started_at is None:
        return False
    try:
        started = psutil.Process(job.pid).create_time()
    except psutil.Error:
        return False
    return abs(started - job.started_at) < _PID_IDENTITY_TOLERANCE_SECONDS


class JobManager:
    """FIFO run queue plus viewer-process management."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        output_root: str | Path,
        max_concurrent_runs: int = 1,
    ) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.output_root = Path(output_root).resolve()
        self.snapshots = self.state_dir / "snapshots"
        self.logs = self.state_dir / "logs"
        # Job records hold launch commands (credentials included): owner-only.
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.snapshots.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        # One Studio per state directory: two would reconcile (and kill) each
        # other's processes.
        self._lock_file = (self.state_dir / "studio.lock").open("w")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.close()
            raise RuntimeError(
                f"Another Studio is already using the state directory {self.state_dir}; "
                "give this one its own --state-dir."
            ) from None
        self.store = JobStore(self.state_dir / "studio.db")
        self.max_concurrent_runs = max(1, int(max_concurrent_runs))
        self._processes: dict[str, subprocess.Popen[Any]] = {}
        self._condition = threading.Condition()
        self._closing = False
        self.reconcile()
        self._worker = threading.Thread(target=self._queue_loop, daemon=True, name="studio-jobs")
        self._worker.start()

    def close(self) -> None:
        """Stop the queue thread and Studio's viewer processes; detached runs keep going."""
        self._closing = True
        with self._condition:
            self._condition.notify_all()
        for job_id in list(self._processes):
            if self.store.get(job_id).kind == "viewer":
                self.stop(job_id, grace_seconds=1.0)
        self._lock_file.close()

    def submit(
        self,
        *,
        kind: str,
        command: list[str],
        cwd: str | Path,
        scenario: str | None = None,
        snapshot: dict[str, Any] | None = None,
        output_dir: str | Path | None = None,
        parent_study: str | None = None,
        port: int | None = None,
        env: dict[str, str] | None = None,
        control_path: str | Path | None = None,
        slots: int = 1,
    ) -> Job:
        job_id = uuid.uuid4().hex[:16]
        snapshot_path = self.snapshots / f"{job_id}.yaml"
        snapshot_path.write_text(
            yaml.safe_dump(redact_secrets(snapshot or {}), sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        job = Job(
            id=job_id,
            kind=kind,
            status="queued",
            pid=None,
            created_at=time.time(),
            started_at=None,
            ended_at=None,
            exit_code=None,
            scenario=scenario,
            config_snapshot_path=str(snapshot_path),
            output_dir=str(Path(output_dir).resolve()) if output_dir else None,
            log_path=str(self.logs / f"{job_id}.log"),
            parent_study=parent_study,
            port=port,
            command_json=json.dumps(
                {
                    "argv": command,
                    "cwd": str(Path(cwd).resolve()),
                    "env": dict(env or {}),
                    "control_path": str(Path(control_path).resolve()) if control_path else None,
                    "slots": slots,
                }
            ),
        )
        self.store.insert(job)
        if kind == "viewer":
            self._start(job)
        else:
            with self._condition:
                self._condition.notify_all()
        return self.store.get(job_id)

    def _queue_loop(self) -> None:
        # Never let one bad tick kill the worker: a dead worker leaves every
        # later job queued forever with nothing to say why.
        while not self._closing:
            try:
                self._start_ready_jobs()
            except Exception:
                _log.exception("Studio job queue tick failed")
            with self._condition:
                self._condition.wait(timeout=0.5)

    def _start_ready_jobs(self) -> None:
        active = [job for job in self.store.list("queued", "running") if job.kind != "viewer"]
        used = sum(_slots(job) for job in active if job.status == "running")
        for job in reversed(active):  # oldest first
            if job.status != "queued":
                continue
            needed = _slots(job)
            # A job wider than the whole limit still runs, alone.
            if needed and used and used + needed > self.max_concurrent_runs:
                return
            if self._start(job):
                used += needed

    def _start(self, job: Job) -> bool:
        """Claim a queued job and spawn it; ``False`` when it was stopped meanwhile."""
        if not self.store.transition(job.id, "queued", status="running"):
            return False
        payload = job.command
        try:
            log_handle = Path(job.log_path).open("a", encoding="utf-8")  # noqa: SIM115
            try:
                process = subprocess.Popen(
                    payload["argv"],
                    cwd=payload["cwd"],
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                    env={**_child_environment(), **payload.get("env", {})},
                )
            except Exception as exc:
                log_handle.write(f"Studio failed to start job: {exc}\n")
                log_handle.close()
                raise
        except Exception:
            _log.exception("Studio could not start job %s", job.id)
            self.store.update(job.id, status="failed", ended_at=time.time(), exit_code=127)
            return False
        self._processes[job.id] = process
        self.store.update(job.id, pid=process.pid, started_at=time.time())
        threading.Thread(
            target=self._monitor,
            args=(job.id, process, log_handle),
            daemon=True,
            name=f"studio-job-{job.id}",
        ).start()
        if self.store.get(job.id).status == "killed":  # stopped between claim and spawn
            self._terminate(process.pid, process, grace_seconds=1.0)
        return True

    def _monitor(self, job_id: str, process: subprocess.Popen[Any], log_handle: Any) -> None:
        try:
            exit_code = int(process.wait())
            log_handle.close()
            current = self.store.get(job_id)
            if current.status == "killed":
                status, reason = "killed", "stopped from Studio"
            elif exit_code == 0:
                status, reason = "finished", ""
            else:
                status = "failed"
                reason = (
                    f"stopped (terminated by signal {abs(exit_code)})"
                    if exit_code < 0
                    else f"process exited with code {exit_code} without finalizing the run"
                )
            if reason:
                self._finalize_run_manifest(current.output_dir, reason)
            self.store.update(job_id, status=status, ended_at=time.time(), exit_code=exit_code)
        except Exception:
            _log.exception("Studio lost track of job %s", job_id)
        finally:
            self._processes.pop(job_id, None)
            with self._condition:
                self._condition.notify_all()

    def _monitor_external(self, job_id: str) -> None:
        """Follow a process inherited from an earlier Studio instance.

        A restarted Studio cannot recover ``Popen``'s exit status; it keeps
        truthful liveness and reconciles the terminal state from the run's
        completion marker.
        """
        try:
            while (job := self.store.get(job_id)).status == "running" and _process_alive(job):
                time.sleep(0.5)
            if job.status == "running":
                self._settle_dead_job(job)
        except Exception:
            _log.exception("Studio lost track of inherited job %s", job_id)
        finally:
            with self._condition:
                self._condition.notify_all()

    def _settle_dead_job(self, job: Job) -> None:
        complete = self._output_complete(job.output_dir)
        if not complete:
            self._finalize_run_manifest(
                job.output_dir, "process disappeared before the run finalized"
            )
        self.store.update(
            job.id,
            status="finished" if complete else "orphaned",
            ended_at=time.time(),
            exit_code=0 if complete else job.exit_code,
        )

    def stop(self, job_id: str, *, grace_seconds: float = 3.0) -> Job:
        job = self.store.get(job_id)
        now = time.time()
        if self.store.transition(
            job_id, "queued", status="killed", ended_at=now, exit_code=-signal.SIGTERM
        ):
            return self.store.get(job_id)
        # Mark first, then signal: the monitor then reads "killed" rather than
        # recording a deliberate stop as a crash.
        if not self.store.transition(job_id, "running", status="killed", ended_at=now):
            return self.store.get(job_id)  # already terminal
        process = self._processes.get(job_id)
        if process is not None:
            self._terminate(process.pid, process, grace_seconds=grace_seconds)
        elif job.pid and _process_alive(job):
            self._terminate(job.pid, None, grace_seconds=grace_seconds)
        return self.store.get(job_id)

    @staticmethod
    def _terminate(
        pid: int, process: subprocess.Popen[Any] | None, *, grace_seconds: float
    ) -> None:
        """SIGTERM the job's process group, SIGKILL it after the grace period."""
        try:
            os.killpg(pid, signal.SIGTERM)
            if process is not None:
                try:
                    process.wait(timeout=grace_seconds)
                    return
                except subprocess.TimeoutExpired:
                    pass
            else:
                deadline = time.monotonic() + grace_seconds
                while psutil.pid_exists(pid) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not psutil.pid_exists(pid):
                    return
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def control(self, job_id: str, command: Mapping[str, Any]) -> dict[str, Any]:
        """Write an interactive run's control file (play/pause/step/stop).

        ``command`` carries ``{"stopped": true}`` to end the run at its next
        episode boundary, or ``{"target": <int|null>}`` to permit episodes below
        ``target`` (``null`` = run freely). The runner's ``control_file``
        controller polls this file; the write fully replaces it, so only the
        acted-on key is present each time.
        """
        job = self.store.get(job_id)  # raises KeyError -> 404 at the route
        if not job.control_path:
            raise ValueError("Job is not interactive")
        if job.status not in ("queued", "running"):
            # Writing a terminal job's control file would return 200 while doing
            # nothing; refuse loudly instead.
            raise ValueError(f"Job is {job.status}; run controls only apply to a live job")
        if command.get("stopped"):
            state: dict[str, Any] = {"stopped": True}
            if job.status == "queued":
                # The runner discards a stop file at startup, so a queued run is
                # ended by never starting it.
                self.stop(job_id)
                return {"job": job_id, **state}
        elif "target" in command:
            target = command["target"]
            if target is not None and (isinstance(target, bool) or not isinstance(target, int)):
                raise ValueError("target must be an integer or null")
            state = {"target": target}
        else:
            raise ValueError("control requires 'target' or 'stopped'")
        path = Path(job.control_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        staged.write_text(json.dumps(state), encoding="utf-8")
        staged.replace(path)
        return {"job": job_id, **state}

    def reconcile(self) -> None:
        """Heal persisted running jobs after a Studio restart."""
        for job in self.store.list("running"):
            if not _process_alive(job):
                self._settle_dead_job(job)
            elif job.kind == "viewer":
                # A viewer serves the Studio that launched it; a new one is
                # started on demand.
                self._terminate(job.pid or 0, None, grace_seconds=1.0)
                self.store.update(job.id, status="killed", ended_at=time.time())
            else:
                threading.Thread(
                    target=self._monitor_external,
                    args=(job.id,),
                    daemon=True,
                    name=f"studio-inherited-{job.id}",
                ).start()

    @staticmethod
    def _finalize_run_manifest(output_dir: str | None, reason: str) -> None:
        """Mark a dead job's still-``running`` manifest as failed, with the reason.

        The manifest is the archive's source of truth: without this, a run whose
        process died (crash, kill, host reboot) lists as running forever. A
        manifest that is missing or already terminal is left alone; one that
        cannot be rewritten is logged.
        """
        if not output_dir or not (Path(output_dir) / "run_manifest.json").is_file():
            return
        try:
            artifact = load_run(output_dir)
            if artifact.status != "running":
                return
            manifest = {**artifact.manifest, "status": "failed", "error": reason}
            path = Path(output_dir) / "run_manifest.json"
            staged = path.with_name(f".{path.name}.tmp")
            staged.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            staged.replace(path)
        except (OSError, ValueError) as exc:
            _log.warning("Could not mark %s failed (%s): %s", output_dir, reason, exc)

    @staticmethod
    def _output_complete(output_dir: str | None) -> bool:
        if not output_dir:
            return False
        root = Path(output_dir)
        if (root / "RUN_COMPLETE.json").is_file():
            return True
        try:
            status = str(load_run(root).status or "").lower()
        except (OSError, ValueError):
            return False
        return status in {"complete", "finished", "success", "succeeded"}

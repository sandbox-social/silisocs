"""SQLite persistence for Studio job lifecycle records."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from silisocs.runtime.io.redaction import redact_secrets

TERMINAL_STATUSES = frozenset({"finished", "failed", "killed", "orphaned"})


@dataclass(frozen=True)
class Job:
    id: str
    kind: str
    status: str
    pid: int | None
    created_at: float
    started_at: float | None
    ended_at: float | None
    exit_code: int | None
    scenario: str | None
    config_snapshot_path: str | None
    output_dir: str | None
    log_path: str
    parent_study: str | None
    port: int | None
    command_json: str

    @property
    def command(self) -> dict[str, Any]:
        """The launch payload: ``argv``, ``cwd``, ``env``, ``control_path``, ``slots``."""
        payload = json.loads(self.command_json or "{}")
        return payload if isinstance(payload, dict) else {}

    @property
    def control_path(self) -> str | None:
        """An interactive run's control file; ``None`` for a fire-and-forget job."""
        return self.command.get("control_path")

    def to_dict(self) -> dict[str, Any]:
        """The API projection: credentials in the launch command are masked."""
        data = asdict(self)
        del data["command_json"]
        data["command"] = redact_secrets(self.command)
        data["control_path"] = self.control_path
        data["interactive"] = bool(self.control_path)
        return data


_COLUMNS = tuple(field.name for field in fields(Job))


class JobStore:
    """Thread-safe SQLite persistence for job lifecycle records."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs(
                  id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                  pid INTEGER, created_at REAL NOT NULL, started_at REAL, ended_at REAL,
                  exit_code INTEGER, scenario TEXT, config_snapshot_path TEXT,
                  output_dir TEXT, log_path TEXT NOT NULL, parent_study TEXT,
                  port INTEGER, command_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs(status, created_at);
                CREATE INDEX IF NOT EXISTS jobs_parent_study ON jobs(parent_study);
                CREATE INDEX IF NOT EXISTS jobs_output_dir ON jobs(output_dir);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def _select(self, where: str = "", args: tuple[Any, ...] = (), suffix: str = "") -> list[Job]:
        query = f"SELECT * FROM jobs {where} ORDER BY created_at DESC {suffix}"
        with self._lock, self._connect() as connection:
            return [Job(**dict(row)) for row in connection.execute(query, args)]

    def insert(self, job: Job) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                f"INSERT INTO jobs ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                tuple(asdict(job).values()),
            )

    def update(self, job_id: str, **values: Any) -> None:
        self.transition(job_id, None, **values)

    def transition(self, job_id: str, expected: str | None, **values: Any) -> bool:
        """Apply ``values`` only while the job's status is ``expected`` (any when None).

        The compare-and-set is what keeps the queue and ``stop`` from racing: a
        job stopped while queued can no longer be started, and vice versa.
        """
        if not values:
            return False
        columns = ", ".join(f"{name}=?" for name in values)
        where, args = "id=?", [job_id]
        if expected is not None:
            where, args = "id=? AND status=?", [job_id, expected]
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE jobs SET {columns} WHERE {where}", (*values.values(), *args)
            )
            return cursor.rowcount == 1

    def get(self, job_id: str) -> Job:
        jobs = self._select("WHERE id=?", (job_id,))
        if not jobs:
            raise KeyError(job_id)
        return jobs[0]

    def list(self, *statuses: str) -> list[Job]:
        """Every job, newest first; only those in ``statuses`` when any are given."""
        if not statuses:
            return self._select()
        return self._select(f"WHERE status IN ({', '.join('?' * len(statuses))})", statuses)

    def for_output(self, output_dir: str | Path, *, kind: str = "run") -> Job | None:
        """The newest ``kind`` job that wrote ``output_dir`` (stored resolved, indexed)."""
        jobs = self._select(
            "WHERE output_dir=? AND kind=?", (str(Path(output_dir).resolve()), kind), "LIMIT 1"
        )
        return jobs[0] if jobs else None

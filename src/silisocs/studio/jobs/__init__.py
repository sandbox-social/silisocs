"""Persistent local control plane for Studio subprocess jobs.

``store`` persists job records, ``manager`` runs the queue and owns process
lifecycles, and ``tail`` turns a job's live files into SSE events.
"""

from __future__ import annotations

import socket

from silisocs.studio.jobs.manager import JobManager
from silisocs.studio.jobs.store import TERMINAL_STATUSES, Job, JobStore
from silisocs.studio.jobs.tail import JobEventTail

__all__ = ["TERMINAL_STATUSES", "Job", "JobEventTail", "JobManager", "JobStore", "allocate_port"]


def allocate_port() -> int:
    """Ask the OS for an available local TCP port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])

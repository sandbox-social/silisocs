"""Error-path tests for isolated failures in concurrent engine batches.

``RuntimeEngine._drain`` is the single production drain primitive under every
traversal path: it runs each agent turn on the engine's turn executor and must
isolate a failing turn: the rest still complete, the failure is counted in
``agent_turn_failures``, and the failing task is recorded — never crashing the step.
"""

from __future__ import annotations

from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.simulation_engines.base_engines import RuntimeEngine


def _drain_via_pool(tasks, worker_limit, failed_tasks) -> None:
    """Thin test shim: exercise the production ``_drain`` primitive inside a real
    worker-limited executor phase (threads executor; the drain drives turns by side
    effect and records failures in ``failed_tasks``).
    """
    engine = RuntimeEngine()
    try:
        with engine._executor.phase(worker_limit):
            engine._drain(tasks, failed_tasks)
    finally:
        engine.close()


def test_batch_isolates_a_failing_agent_and_counts_it() -> None:
    SimMetricsCollector.reset()
    ran: list[str] = []
    tasks = {
        "alice": lambda: ran.append("alice"),
        "bob": _raise,
        "carol": lambda: ran.append("carol"),
    }
    failed: list[str] = []
    _drain_via_pool(tasks, 4, failed)

    # The healthy turns still ran; the failing one is isolated (no crash), counted,
    # and recorded in failed_tasks.
    assert set(ran) == {"alice", "carol"}
    assert failed == ["bob"]
    assert SimMetricsCollector.get().counter("agent_turn_failures") == 1


def test_empty_batch_drains_without_touching_counters() -> None:
    SimMetricsCollector.reset()
    failed: list[str] = []
    _drain_via_pool({}, 4, failed)
    assert failed == []
    assert SimMetricsCollector.get().counter("agent_turn_failures") == 0


def _raise() -> str:
    raise RuntimeError("agent turn blew up")

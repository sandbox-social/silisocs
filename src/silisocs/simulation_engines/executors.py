"""Turn executors: how one action phase's turn thunks actually run.

The scheduler (:class:`~silisocs.simulation_engines.scheduling.SchedulingMixin`) owns
*what* runs when — batches, chains, stage barriers, per-GM caps, failure isolation —
and hands each turn to the engine's executor, the single place the ``threads`` and
``asyncio`` modes (``sim.engine.executor``) differ. Both expose the same five calls,
so every scheduling semantic is identical across executors by construction:

* ``phase(worker_limit)`` — bracket one action phase; ``worker_limit`` bounds the
  turns in flight (the thread pool's size, or an ``asyncio.Semaphore``).
* ``turn(policy, **kwargs)`` — the thunk for one turn under ``policy``.
* ``semaphore(permits)`` / ``hold(sem, thunk)`` — the per-GM cap primitive.
* ``submit(thunk)`` — start a thunk; returns a ``concurrent.futures.Future`` the
  (always synchronous) caller blocks on.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import threading
from collections.abc import Callable, Iterator
from typing import Any

from silisocs.runtime.class_loading import drop_undeclared_optional
from silisocs.runtime.concurrency import EventLoopThread

# Turn-policy arguments a custom ``run``/``run_async`` may leave undeclared.
_OPTIONAL_TURN_KWARGS = frozenset({"verbose"})


def _turn_kwargs(method: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    return drop_undeclared_optional(method, kwargs, _OPTIONAL_TURN_KWARGS)


class ThreadTurnExecutor:
    """One pool worker per in-flight turn (the default)."""

    name = "threads"

    def __init__(self) -> None:
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._pool_size = 0

    @contextlib.contextmanager
    def phase(self, worker_limit: int) -> Iterator[None]:
        # The pool persists across phases and is rebuilt only when the limit changes.
        size = max(1, worker_limit)
        if self._pool is None or self._pool_size != size:
            self.close()
            self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=size)
            self._pool_size = size
        yield

    def turn(self, policy: Any, **kwargs: Any) -> Callable[[], Any]:
        return functools.partial(policy.run, **_turn_kwargs(policy.run, kwargs))

    def semaphore(self, permits: int) -> threading.BoundedSemaphore:
        return threading.BoundedSemaphore(permits)

    def hold(self, sem: Any, thunk: Callable[[], Any]) -> Callable[[], Any]:
        def gated() -> Any:
            with sem:
                return thunk()

        return gated

    def submit(self, thunk: Callable[[], Any]) -> concurrent.futures.Future[Any]:
        if self._pool is None:
            raise RuntimeError("Turns can only be submitted inside an executor phase.")
        return self._pool.submit(thunk)

    def close(self) -> None:
        if self._pool is not None:
            # Wait for in-flight turns (and drop queued ones): an interrupted run
            # (Ctrl-C / SIGTERM) must not tear down backends and event logs under
            # turns that are still writing to them. Idle at a normal phase boundary.
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None


class AsyncioTurnExecutor:
    """Turns are coroutines on one background event loop.

    Sync agents/policies hop to helper threads via ``asyncio.to_thread``; the loop's
    helper pool is sized to the phase's ``worker_limit``, so a sync-only roster gets
    the same concurrency as under threads.
    """

    name = "asyncio"

    def __init__(self) -> None:
        self._runner: EventLoopThread | None = None
        self._runner_guard = threading.Lock()
        self._gate: asyncio.Semaphore | None = None

    def runner(self) -> EventLoopThread:
        """Lazily start (or restart) the loop thread; exactly one wins a race.

        The concurrent multi-GM path drains from several driver threads at once;
        two loops would bind the shared gate/semaphores to different event loops.
        """
        runner = self._runner
        if runner is None or not runner.alive:
            with self._runner_guard:
                runner = self._runner
                if runner is None or not runner.alive:
                    runner = EventLoopThread()
                    self._runner = runner
        return runner

    @contextlib.contextmanager
    def phase(self, worker_limit: int) -> Iterator[None]:
        # Started here, single-threaded, before the scheduler fans out to drivers.
        self.runner().ensure_thread_capacity(max(1, worker_limit))
        self._gate = asyncio.Semaphore(max(1, worker_limit))
        try:
            yield
        finally:
            self._gate = None

    def turn(self, policy: Any, **kwargs: Any) -> Callable[[], Any]:
        return functools.partial(self._policy_turn, policy, kwargs)

    @staticmethod
    async def _policy_turn(policy: Any, kwargs: dict[str, Any]) -> Any:
        """The policy's ``run_async`` when it has one, else its sync ``run`` on a
        helper thread (the floor for custom sync-only turn policies).
        """
        run_async = getattr(policy, "run_async", None)
        if callable(run_async):
            return await run_async(**_turn_kwargs(run_async, kwargs))
        return await asyncio.to_thread(
            functools.partial(policy.run, **_turn_kwargs(policy.run, kwargs))
        )

    def semaphore(self, permits: int) -> asyncio.Semaphore:
        # Built off-loop from drain threads: asyncio primitives bind on first await.
        return asyncio.Semaphore(permits)

    def hold(self, sem: Any, thunk: Callable[[], Any]) -> Callable[[], Any]:
        async def gated() -> Any:
            async with sem:
                return await thunk()

        return gated

    def submit(self, thunk: Callable[[], Any]) -> concurrent.futures.Future[Any]:
        return self.runner().submit(self._gated(thunk))

    async def _gated(self, thunk: Callable[[], Any]) -> Any:
        gate = self._gate
        if gate is None:
            return await thunk()
        async with gate:
            return await thunk()

    def close(self) -> None:
        with self._runner_guard:
            runner, self._runner = self._runner, None
        if runner is not None:
            runner.shutdown()


TurnExecutor = ThreadTurnExecutor | AsyncioTurnExecutor


def build_turn_executor(mode: str) -> TurnExecutor:
    """Build the executor named by ``sim.engine.executor`` (``threads`` | ``asyncio``)."""
    normalized = str(mode or "threads").strip().lower()
    if normalized == "threads":
        return ThreadTurnExecutor()
    if normalized == "asyncio":
        return AsyncioTurnExecutor()
    raise ValueError(f"Unknown sim.engine.executor={mode!r}; use 'threads' or 'asyncio'.")

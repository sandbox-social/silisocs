"""Turn-scheduling machinery for the native runtime engine.

``SchedulingMixin`` owns everything about *how* a step's turns get scheduled and
drained — batch prep, per-GM concurrency semaphores, the worker-limit/retry
telemetry envelope, and the serial / concurrent-chain / staged-barrier traversal
paths. Running an individual turn is delegated to the engine's turn executor
(:mod:`~silisocs.simulation_engines.executors`), the one place the ``threads`` and
``asyncio`` modes differ. It is mixed into
:class:`~silisocs.simulation_engines.base_engines.RuntimeEngine`, which keeps the
lifecycle concerns (construction, the per-GM lock, the observe/act/resolve turn
body, per-step GM updates, the loop). The two are split for readability, not
runtime isolation: the mixin methods run with ``self`` bound to the engine and rely
on the small, fixed slice of engine state annotated below.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, cast

from silisocs.agents.base_agent import Agent
from silisocs.runtime.concurrency import run_tasks
from silisocs.runtime.telemetry import (
    SimMetricsCollector,
    capture_retry_counters,
    collect_retry_telemetry,
    collect_unique_models,
    set_model_retry_phase,
    summarize_retry_delta,
)
from silisocs.runtime.types import ActionSpec, flow_of
from silisocs.simulation_engines.executors import TurnExecutor
from silisocs.simulation_engines.policies.routers import RouteInfo
from silisocs.simulation_engines.recorders import probe_empty, retry_empty
from silisocs.simulation_engines.runtime_base import (
    BranchHop,
    Hop,
    StepBatch,
    StepResult,
    TurnPolicy,
)
from silisocs.simulation_engines.worker_cap import (
    compute_dynamic_worker_limit,
    update_adaptive_worker_cap,
)

_LOGGER = logging.getLogger(__name__)

# One prepped agent batch (a GM and its {task_name: thunk} map) and one chain stage
# (the groups that drain together — a single group for a normal hop, several for a
# resolved branch).
_Group = tuple[Any, dict[str, Callable[[], Any]]]
_Stage = list[_Group]


@dataclass
class _BranchStage:
    """A branch stage whose routing is resolved at drain time.

    Carried through prep in place of a concrete ``_Stage`` so the router runs only
    after the flow's earlier hops have drained (concurrent path: on the flow's driver
    thread; staged path: after the prior stage barrier; serial path: when the traversal
    reaches it).
    """

    hop: BranchHop


# One prepped chain stage: concrete groups, or a branch resolved at drain time.
_ChainStage = _Stage | _BranchStage


@dataclass
class _StepLog:
    """One step's telemetry inputs, filled while hops are prepped and drained.

    ``active_names`` holds the turns actually scheduled: a branch's agents join it
    when the branch resolves, so an agent its chosen GM does not select is not
    counted. ``failed_tasks`` is appended from concurrent drivers (GIL-safe).
    """

    active_names: set[str] = field(default_factory=set)
    models: dict[int, Any] = field(default_factory=dict)
    primary_gm_name: str = ""
    failed_tasks: list[str] = field(default_factory=list)
    # Routers' ``RouteInfo.run_calls`` for this step, bounded by the phase's worker
    # limit (set once the limit is known; None outside an action phase).
    route_calls: Callable[[Mapping[str, Callable[[], Any]]], dict[str, Any]] | None = None

    def add_gm(self, game_master: Any, agents: Sequence[Any]) -> None:
        for model_obj in collect_unique_models(game_master, list(agents)):
            self.models[id(model_obj)] = model_obj
        if not self.primary_gm_name:
            self.primary_gm_name = str(game_master.name)


def _stage_width(stage: _ChainStage) -> int:
    """Turns in a stage: the sum of its group sizes, or a branch's candidate count
    (every candidate acts on at most one chosen GM, so the count bounds the width).
    """
    if isinstance(stage, _BranchStage):
        return len(stage.hop.candidates)
    return sum(len(tasks) for _, tasks in stage)


def _ensure_gm_method(game_master: Any, method: str) -> Callable[..., Any]:
    fn = getattr(game_master, method, None)
    if not callable(fn):
        raise TypeError(f"Runtime game masters must expose {method}(...).")
    return fn


def _record_isolated_failure(task_name: str, failed_tasks: list[str]) -> None:
    """Log, count, and record one isolated turn failure (shared by every drain).

    Call only from inside an ``except`` block — ``logger.exception`` reads the live
    exception context.
    """
    _LOGGER.exception("Agent turn failed (isolated): %s", task_name)
    SimMetricsCollector.get().increment_counter("agent_turn_failures")
    failed_tasks.append(task_name)


def _bounded_calls(
    worker_limit: int,
) -> Callable[[Mapping[str, Callable[[], Any]]], dict[str, Any]]:
    """A ``RouteInfo.run_calls`` running at most ``worker_limit`` calls at once.

    One semaphore is shared by every flow routing in the phase, so concurrent
    branch resolutions stay within the limit together, not each.
    """
    slots = threading.BoundedSemaphore(max(1, worker_limit))

    def gated(call: Callable[[], Any]) -> Any:
        with slots:
            return call()

    def run_calls(calls: Mapping[str, Callable[[], Any]]) -> dict[str, Any]:
        return run_tasks(
            {name: functools.partial(gated, call) for name, call in calls.items()},
            max_workers=max(1, worker_limit),
        )

    return run_calls


def _raise_first_chain_error(errors: Mapping[int, BaseException]) -> None:
    """Raise the lowest-indexed chain's error (flow order, independent of thread
    timing) after every other chain finished; log the rest.
    """
    if not errors:
        return
    ordered = [errors[index] for index in sorted(errors)]
    for extra in ordered[1:]:
        _LOGGER.error("Additional chain pipeline failure", exc_info=extra)
    raise ordered[0]


class SchedulingMixin:
    """Turn-scheduling machinery mixed into ``RuntimeEngine`` (see module docstring)."""

    # State provided by RuntimeEngine.__init__ that the scheduling methods read.
    turn_policy: TurnPolicy
    gm_turn_policies: dict[str, TurnPolicy]
    gm_concurrency_caps: dict[str, int]
    _configured_worker_cap: int | None
    _action_phase_cap: int | None
    _executor: TurnExecutor
    _gm_sems: dict[int, Any]
    _gm_sems_guard: threading.Lock
    _gm_lock: Callable[[Any], Any]  # host: gm -> threading.Lock (per-GM turn serialization)

    def _gm_semaphore(self, game_master: Any, worker_limit: int) -> Any | None:
        """Return this GM's concurrency semaphore for the current phase, or None when uncapped.

        Sized to min(configured cap, phase worker_limit) — a GM never gets more
        concurrency than the global ceiling — and created once per phase
        (double-checked under ``_gm_sems_guard``; the hot path is a GIL-atomic read).
        """
        cap = self.gm_concurrency_caps.get(str(getattr(game_master, "name", "") or ""))
        if cap is None:
            return None
        key = id(game_master)
        sem = self._gm_sems.get(key)
        if sem is None:
            with self._gm_sems_guard:
                sem = self._gm_sems.get(key)
                if sem is None:
                    sem = self._executor.semaphore(max(1, min(int(cap), max(1, worker_limit))))
                    self._gm_sems[key] = sem
        return sem

    def _wrap_turn(
        self, game_master: Any, worker_limit: int, thunk: Callable[[], Any]
    ) -> Callable[[], Any]:
        """Wrap a turn thunk so it holds one per-GM permit for its whole duration.

        Single acquire/release seam for the per-GM cap. The permit wraps the WHOLE
        turn (so a multi-action turn holds one permit). Invariant: acquire the per-GM
        semaphore BEFORE the per-GM lock — permit-holders only take the brief per-GM
        lock afterward and always make progress, so there is no pool-starvation
        deadlock.

        Operational envelope: under threads a gated turn blocks on the permit *while
        occupying a turn-pool worker*, so keep per-GM caps well below
        ``sim.max_concurrent_actions`` (a throughput cliff, not a deadlock). Under
        asyncio a waiting turn merely suspends while holding an in-flight permit.
        """
        if not self.gm_concurrency_caps:
            return thunk
        sem = self._gm_semaphore(game_master, worker_limit)
        return thunk if sem is None else self._executor.hold(sem, thunk)

    def _wrap_group(
        self, game_master: Any, worker_limit: int, tasks: dict[str, Callable[[], Any]]
    ) -> dict[str, Callable[[], Any]]:
        """Wrap every thunk in a batch with the per-GM cap, gating on ``game_master``."""
        if not self.gm_concurrency_caps:
            return tasks
        return {
            name: self._wrap_turn(game_master, worker_limit, thunk) for name, thunk in tasks.items()
        }

    def agent_flow_tag(self, game_master: Any, agent_name: str) -> str:
        """Public step-strategy API: the flow tag a game master assigns an agent.

        Reads the GM's mapping in place — callers invoke this once per agent per
        step, so copying the full tag dict here would be O(N^2) per step.
        """
        flow_map = getattr(game_master, "agent_flow_tags", None) or {}
        return flow_of(flow_map, agent_name)

    def selected_turns(
        self,
        *,
        game_master: Any,
        candidate_agents: Sequence[Agent],
    ) -> list[tuple[Agent, ActionSpec]]:
        """Public step-strategy API: (agent, ActionSpec) turns a GM selects to act.

        A GM selecting the same agent twice in one batch is a component bug (the
        turns would silently collapse into one), so it raises.
        """
        by_name = {agent.name: agent for agent in candidate_agents}
        acting_fn = _ensure_gm_method(game_master, "acting_agents")
        prompt_fn = _ensure_gm_method(game_master, "action_prompt")
        gm_name = getattr(game_master, "name", "<unknown>")
        selected: list[tuple[Agent, ActionSpec]] = []
        seen: set[str] = set()
        for raw_name in acting_fn(candidate_agents):
            name = str(raw_name).strip()
            if name not in by_name:
                _LOGGER.warning(
                    "Ignoring unknown acting agent '%s' from game master '%s'.", name, gm_name
                )
                continue
            if name in seen:
                raise ValueError(
                    f"Game master '{gm_name}' selected agent '{name}' more than once in one "
                    "batch; next_acting must return each acting agent at most once."
                )
            seen.add(name)
            selected.append((by_name[name], cast(ActionSpec, prompt_fn(name))))
        return selected

    def fresh_turn_spec(self, game_master: Any, agent_name: str) -> ActionSpec:
        """Public step-strategy API: a new ActionSpec for one more act by ``agent_name``.

        For a turn policy that lets an agent act repeatedly within a step (the
        ``autonomous`` loop): action-prompt components carry mutable state and a harness
        spec carries a per-turn Tool Bridge, so the GM is asked again, under its lock,
        instead of reusing the step's first spec.
        """
        prompt_fn = _ensure_gm_method(game_master, "action_prompt")
        with self._gm_lock(game_master):
            return cast(ActionSpec, prompt_fn(agent_name))

    # --- Branch routing (resolved when the flow's chain reaches the branch) ---

    def _resolve_branch(
        self,
        hop: BranchHop,
        run_calls: Callable[[Mapping[str, Callable[[], Any]]], dict[str, Any]] | None = None,
    ) -> list[StepBatch]:
        """Run a branch's router, validate its assignment, and select turns per chosen GM.

        The router call runs unlocked — it may take real time (call agents, read live
        backend state); ``run_calls`` (the phase-bounded runner) becomes its
        ``RouteInfo.run_calls``. The per-chosen-GM ``selected_turns`` that follows
        mutates GM next_acting state, so it runs under that GM's lock — the same lock
        ``run_agent_step`` takes — so mid-step selection cannot race a concurrent turn.
        Iterating ``hop.gms`` (config order) and candidate order keeps a deterministic
        router's resolution deterministic.
        """
        info = RouteInfo(flow=hop.flow_name, step=hop.step_index, seed=hop.seed)
        if run_calls is not None:
            info = replace(info, run_calls=run_calls)
        route = hop.router(hop.candidates, hop.gms, info)
        if not isinstance(route, Mapping):
            raise TypeError(
                f"Router for flow '{hop.flow_name}' must return a mapping of agent name "
                f"-> GM name; got {type(route).__name__}."
            )
        assigned = {str(name): str(gm_name).strip() for name, gm_name in route.items()}
        by_name = {agent.name: agent for agent in hop.candidates}
        unknown = sorted(set(assigned) - set(by_name))
        if unknown:
            raise ValueError(
                f"Router for flow '{hop.flow_name}' routed unknown agent(s) {unknown}; "
                f"this stage's agents are {sorted(by_name)}."
            )
        missing = sorted(set(by_name) - set(assigned))
        if missing:
            raise ValueError(
                f"Router for flow '{hop.flow_name}' left agent(s) {missing} unrouted; "
                "every agent must be assigned one of the branch's GMs."
            )
        bad = sorted({gm for gm in assigned.values() if gm not in hop.gms})
        if bad:
            raise ValueError(
                f"Router for flow '{hop.flow_name}' returned {bad}, not among its "
                f"choices {list(hop.gms)}."
            )
        batches: list[StepBatch] = []
        for gm_name, gm in hop.gms.items():
            chosen = [agent for agent in hop.candidates if assigned[agent.name] == gm_name]
            if not chosen:
                continue
            with self._gm_lock(gm):
                turns = self.selected_turns(game_master=gm, candidate_agents=chosen)
            batches.append(
                StepBatch(
                    flow_name=hop.flow_name,
                    game_master=gm,
                    turns=turns,
                    turn_policy=hop.turn_policy,
                )
            )
        return batches

    def _concrete_stage(self, stage: _ChainStage, log: _StepLog) -> _Stage:
        """A stage's drain-ready groups, resolving a branch (and logging its turns) now."""
        if not isinstance(stage, _BranchStage):
            return stage
        groups: _Stage = []
        for batch in self._resolve_branch(stage.hop, log.route_calls):
            log.active_names.update(agent.name for agent, _ in batch.turns)
            groups.append((batch.game_master, self._batch_tasks(batch)))
        return groups

    @staticmethod
    def _empty_step_result() -> StepResult:
        return StepResult(
            skipped=True,
            primary_game_master="",
            probe_phase=probe_empty(0),
            action_phase={"active_agents": 0, "duration_s": 0.0, "retry": retry_empty()},
        )

    def _batch_tasks(self, batch: StepBatch) -> dict[str, Callable[[], Any]]:
        """Build the {task_name: thunk} map for one batch (thunks are executor-shaped)."""
        # Precedence: per-flow override (set by the step strategy) > per-GM default
        # (keyed by GM name, lets a backend dictate its own action cadence) > global.
        policy = (
            batch.turn_policy
            or self.gm_turn_policies.get(batch.game_master.name)
            or self.turn_policy
        )
        return {
            f"{batch.game_master.name}::{agent.name}": self._executor.turn(
                policy,
                engine=self,
                game_master=batch.game_master,
                agent=agent,
                action_spec=spec,
                verbose=False,
            )
            for agent, spec in batch.turns
        }

    def _prep_stage(self, hop: Hop, log: _StepLog) -> _ChainStage:
        """Prep one hop into a stage, registering its models and primary GM in ``log``.

        A branch stays a ``_BranchStage`` (resolved at drain time); its telemetry is
        estimated optimistically — every choice GM's models are unioned in, and its
        width is bounded by its candidate count — so ``primary_game_master`` and the
        worker envelope are the same whether or not a hop is a branch.
        """
        if isinstance(hop, BranchHop):
            for gm in hop.gms.values():
                log.add_gm(gm, hop.candidates)
            return _BranchStage(hop)
        if hop is None:
            return []
        log.active_names.update(agent.name for agent, _ in hop.turns)
        log.add_gm(hop.game_master, [agent for agent, _ in hop.turns])
        return [(hop.game_master, self._batch_tasks(hop))]

    def _drain(self, tasks: dict[str, Callable[[], Any]], failed_tasks: list[str]) -> None:
        """Run one group of turn thunks on the executor and block until all finish.

        The single drain primitive under every traversal path. Per-turn failure
        isolation: a raising turn is logged, counted, and recorded in
        ``failed_tasks``; it never aborts siblings. Every executor hands back
        ``concurrent.futures`` futures, so this loop — and every barrier/ordering
        semantic above it — is identical across executors.

        A turn that raises ``asyncio.CancelledError`` (a ``BaseException``) is a turn
        failure too: the asyncio executor already hands it back as
        ``concurrent.futures.CancelledError``, while a thread-pool future re-raises it
        verbatim. Interrupting the step itself (``KeyboardInterrupt``/``SystemExit``
        on the calling thread) is never caught here.
        """
        future_to_name = {
            self._executor.submit(task_fn): task_name for task_name, task_fn in tasks.items()
        }
        for future in concurrent.futures.as_completed(future_to_name):
            try:
                future.result()
            except (Exception, asyncio.CancelledError):
                _record_isolated_failure(future_to_name[future], failed_tasks)

    def _drain_stage(self, stage: _Stage, worker_limit: int, log: _StepLog) -> None:
        """Drain every group of a stage together as one barrier."""
        tasks: dict[str, Callable[[], Any]] = {}
        for game_master, group in stage:
            tasks.update(self._wrap_group(game_master, worker_limit, group))
        self._drain(tasks, log.failed_tasks)

    def _run_action_phase(
        self,
        *,
        peak_turns: int,
        log: _StepLog,
        runner: Callable[[int], None],
    ) -> StepResult:
        """Wrap an action-phase ``runner`` with the once-per-step telemetry envelope.

        ``requested_workers`` is the step's PEAK concurrent turns on every path;
        worker sizing, retry-phase bracketing, the adaptive cap update, and
        StepResult assembly are identical regardless of how the turns were scheduled.
        """
        requested_workers = max(1, peak_turns)
        dynamic_cap, worker_limit = compute_dynamic_worker_limit(
            requested_workers=requested_workers,
            phase_cap=self._action_phase_cap,
            configured_worker_cap=self._configured_worker_cap,
        )
        models = list(log.models.values())
        before = capture_retry_counters(models)
        set_model_retry_phase(models, "action")
        action_start = time.time()
        # Per-GM semaphores and routing calls are bounded by THIS phase's worker_limit.
        self._gm_sems.clear()
        log.route_calls = _bounded_calls(worker_limit)
        try:
            with self._executor.phase(worker_limit):
                runner(worker_limit)
        finally:
            set_model_retry_phase(models, "other")
            self._gm_sems.clear()
        action_duration = time.time() - action_start
        retry_delta = summarize_retry_delta(before, capture_retry_counters(models))
        self._action_phase_cap = update_adaptive_worker_cap(
            previous_cap=self._action_phase_cap,
            requested_workers=requested_workers,
            calls=retry_delta["calls"],
            retry_per_call=retry_delta["retry_per_call"],
            failure_ratio=retry_delta["failure_ratio"],
        )
        active_names = log.active_names
        return StepResult(
            active_agent_names=tuple(sorted(active_names)),
            skipped=not bool(active_names),
            requested_workers=requested_workers,
            worker_limit=worker_limit,
            dynamic_worker_cap=dynamic_cap,
            configured_worker_cap=self._configured_worker_cap,
            phase_timings={"step_action": action_duration},
            retry_telemetry=collect_retry_telemetry(models, requested_workers, phase="action"),
            action_phase={
                "active_agents": len(active_names),
                "duration_s": round(action_duration, 4),
                "retry": retry_delta,
                "failed_turns": len(log.failed_tasks),
            },
            probe_phase=probe_empty(len(active_names)),
            primary_game_master=log.primary_gm_name,
            # Sorted so the failure set is deterministic across concurrent drivers.
            failed_turns=tuple(sorted(log.failed_tasks)),
        )

    def execute_batches(
        self,
        *,
        batches: Sequence[Hop],
    ) -> StepResult:
        """Public step-strategy API: run hops strictly serially, one batch at a time.

        Accepts full hops: ``None`` (idle) slots are skipped, and a ``BranchHop`` is
        resolved IN PLACE when the traversal reaches it — its router runs after every
        earlier batch has drained — and its per-GM batches then drain one at a time.
        This is the execution path used by the base/sequential/flow step strategies and
        by the ``multi_gm_serial`` traversal.
        """
        log = _StepLog()
        stages = [self._prep_stage(hop, log) for hop in batches if hop is not None]
        # Short-circuit only when there are genuinely no batches, not merely no selected
        # turns, so an all-inactive step still emits the full telemetry envelope.
        if not log.primary_gm_name:
            return self._empty_step_result()

        def runner(worker_limit: int) -> None:
            for stage in stages:
                for group in self._concrete_stage(stage, log):
                    self._drain_stage([group], worker_limit, log)

        # Batches drain one at a time, so the peak is the widest single stage.
        peak = max(map(_stage_width, stages))
        return self._run_action_phase(peak_turns=peak, log=log, runner=runner)

    def _prep_grouped(
        self, ordered_batches: Sequence[StepBatch], rest_chains: Sequence[Sequence[Hop]]
    ) -> tuple[_StepLog, list[_Stage], list[list[_ChainStage]], int]:
        """Shared prep for the concurrent and staged multi-GM paths.

        ``ordered_batches`` is the flow_order serial prefix (one stage per batch);
        ``rest_chains`` is the remaining flows' hop lists IN FLOW ORDER, each hop
        prepped into a stage (an idle slot becomes an empty stage, keeping flows
        stage-aligned). Also returns the peak concurrent turns: the prefix runs before
        the rest (they never overlap), and within a flow chain only one stage runs at
        a time, so the widest single wave is the prefix's widest stage vs. the sum over
        flows of each flow's widest stage (that sum also bounds the staged path's
        widest column).
        """
        log = _StepLog()
        prefix: list[_Stage] = []
        for batch in ordered_batches:
            stage = self._prep_stage(batch, log)
            if isinstance(stage, _BranchStage):
                # flow_order flows cannot contain a branch (rejected at build).
                raise RuntimeError("A flow_order prefix flow cannot contain a branch.")
            prefix.append(stage)
        rest = [[self._prep_stage(hop, log) for hop in chain] for chain in rest_chains]
        peak = max(
            max(map(_stage_width, prefix), default=0),
            sum(max(map(_stage_width, chain), default=0) for chain in rest),
        )
        return log, prefix, rest, peak

    def execute_chain_groups(
        self,
        *,
        ordered_batches: Sequence[StepBatch],
        rest_chains: Sequence[Sequence[Hop]],
    ) -> StepResult:
        """Public step-strategy API: concurrent multi-GM execution.

        ``ordered_batches`` (flow_order-listed flows) run first as a strict serial
        prefix, preserving declared cross-flow precedence (e.g. seed-then-act). Each
        remaining flow's chain (idle ``None`` slots dropped) then runs as an
        independent pipeline on its own driver thread: stages drain in order (a
        branch resolves after the flow's earlier stages, so its router observes their
        effects), turns on different GMs proceed in parallel, and turns on the same GM
        serialize on the per-GM lock in ``run_agent_step``. Drivers run on a SEPARATE
        pool capped at ``worker_limit`` (the turn executor is the throughput
        bottleneck). A per-turn failure is isolated; a driver-level fault (e.g. a
        broken router) stops that flow and fails the step after the other flows finish.
        """
        log, prefix, rest, peak = self._prep_grouped(ordered_batches, rest_chains)
        if not log.primary_gm_name:
            return self._empty_step_result()
        active_chains = [[stage for stage in chain if stage] for chain in rest]
        active_chains = [chain for chain in active_chains if chain]

        def drive(chain: list[_ChainStage], worker_limit: int) -> None:
            for stage in chain:
                self._drain_stage(self._concrete_stage(stage, log), worker_limit, log)

        def runner(worker_limit: int) -> None:
            for stage in prefix:
                self._drain_stage(stage, worker_limit, log)
            if not active_chains:
                return
            driver_count = min(max(1, worker_limit), len(active_chains))
            with concurrent.futures.ThreadPoolExecutor(max_workers=driver_count) as drivers:
                futures = {
                    drivers.submit(drive, chain, worker_limit): index
                    for index, chain in enumerate(active_chains)
                }
                errors = {
                    futures[future]: exc
                    for future in concurrent.futures.as_completed(futures)
                    if (exc := future.exception()) is not None
                }
            _raise_first_chain_error(errors)

        return self._run_action_phase(peak_turns=peak, log=log, runner=runner)

    def execute_staged_groups(
        self,
        *,
        ordered_batches: Sequence[StepBatch],
        rest_chains: Sequence[Sequence[Hop]],
    ) -> StepResult:
        """Public step-strategy API: staged multi-GM execution with a per-stage barrier.

        ``ordered_batches`` run first as a strict serial prefix, exactly as in
        ``execute_chain_groups``. The remaining flows' hop lists are then advanced one
        stage column at a time: every hop in a column drains together, and the next
        column does not start until ALL of the current column's turns finish — the
        global barrier. A branch in a column resolves when the column runs — after the
        prior barrier. A flow that idles (``None``) or ends contributes nothing to a
        column. Failure semantics match the concurrent path: a broken router stops its
        flow and fails the step after the other flows finish every column.
        """
        log, prefix, rest, peak = self._prep_grouped(ordered_batches, rest_chains)
        if not log.primary_gm_name:
            return self._empty_step_result()
        depth = max((len(chain) for chain in rest), default=0)

        def runner(worker_limit: int) -> None:
            for stage in prefix:
                self._drain_stage(stage, worker_limit, log)
            errors: dict[int, BaseException] = {}
            for stage_index in range(depth):
                # Task names are f"{gm}::{agent}" and each agent is in one flow, so a
                # column's groups never collide.
                column: _Stage = []
                for chain_index, chain in enumerate(rest):
                    if chain_index in errors or stage_index >= len(chain):
                        continue
                    try:
                        column.extend(self._concrete_stage(chain[stage_index], log))
                    except Exception as exc:
                        errors[chain_index] = exc
                self._drain_stage(column, worker_limit, log)
            _raise_first_chain_error(errors)

        return self._run_action_phase(peak_turns=peak, log=log, runner=runner)

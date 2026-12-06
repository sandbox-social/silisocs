"""Native strategy-driven runtime engine.

The engine keeps the *lifecycle* concerns — construction, the per-GM lock, the
observe/act/resolve turn body, per-step GM updates, participation gating, and the
loop hand-off. Everything about *how* a step's turns get scheduled and drained lives
in :class:`~silisocs.simulation_engines.scheduling.SchedulingMixin`, which is mixed
in below; see that module for the split rationale.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Mapping
from typing import Any, cast

from silisocs.runtime.class_loading import drop_undeclared_optional
from silisocs.runtime.language_models.base import model_turn_context
from silisocs.runtime.types import ActionOutput, ActionSpec
from silisocs.simulation_engines.executors import build_turn_executor
from silisocs.simulation_engines.policies.factory import build_turn_policy
from silisocs.simulation_engines.policies.loops import FixedStepsLoopStrategy
from silisocs.simulation_engines.policies.steps import BaseStepStrategy
from silisocs.simulation_engines.recorders import DefaultEngineRecorder
from silisocs.simulation_engines.runtime_base import (
    AgentStepResult,
    EngineRecorder,
    LoopStrategy,
    ProbeRunner,
    StepResult,
    StepStrategy,
    TurnPolicy,
    set_gm_episode_index,
)
from silisocs.simulation_engines.scheduling import SchedulingMixin, _ensure_gm_method

_LOGGER = logging.getLogger(__name__)


def _gm_episode_index(game_master: Any) -> int:
    """The GM recorder's stamped episode (``EventRecorder.episode``), -1 if none."""
    episode = getattr(getattr(game_master, "recorder", None), "episode", None)
    return -1 if episode is None else int(episode)


class RuntimeEngine(SchedulingMixin):
    """Strategy-driven runtime engine.

    Turn-scheduling behavior comes from :class:`SchedulingMixin`; this class owns the
    lifecycle: the per-GM lock, the single-turn observe/act/resolve body, per-step GM
    updates, participation gating, and the loop hand-off.
    """

    def __init__(
        self,
        *,
        loop_strategy: LoopStrategy | None = None,
        step_strategy: StepStrategy | None = None,
        turn_policy: TurnPolicy | None = None,
        gm_turn_policies: Mapping[str, TurnPolicy] | None = None,
        gm_concurrency_caps: Mapping[str, int] | None = None,
        participation: Any | None = None,
        interventions: Any | None = None,
        seed: int = 0,
        probe_runner: ProbeRunner | None = None,
        recorder: EngineRecorder | None = None,
        worker_cap: int | None = None,
        executor: str = "threads",
    ) -> None:
        """Assemble the engine from built parts (``runtime.construction.build_engine``
        reads the config); ``worker_cap`` is ``sim.max_concurrent_actions``.
        """
        self.loop_strategy = loop_strategy or FixedStepsLoopStrategy()
        self.step_strategy = step_strategy or BaseStepStrategy()
        self.turn_policy = turn_policy or build_turn_policy(
            {"built_in": "single_action", "params": {}}
        )
        # Per-GM turn policies (keyed by GM name) let a backend set its own action
        # cadence; consulted in _batch_tasks (SchedulingMixin) per-flow override but
        # above global.
        self.gm_turn_policies: dict[str, TurnPolicy] = dict(gm_turn_policies or {})
        # Per-GM concurrency caps (keyed by GM name): a per-GM BoundedSemaphore caps
        # how many of that GM's turns run concurrently; empty = global cap only.
        self.gm_concurrency_caps: dict[str, int] = dict(gm_concurrency_caps or {})
        # Sim-level participation policy: filters each step's agent roster before
        # any scheduling or GM next_acting runs. None = every agent participates.
        self.participation = participation
        # Declarative mid-run interventions fired at step boundaries by the loop
        # strategy (None/empty = no-op). See simulation_engines/interventions.py.
        self.interventions = interventions
        self.seed = int(seed)
        self.probe_runner = probe_runner
        self.recorder = recorder or DefaultEngineRecorder(output_dir="")
        self._configured_worker_cap = worker_cap
        self._action_phase_cap: int | None = None
        self._gm_locks: dict[int, threading.Lock] = {}
        self._gm_locks_guard = threading.Lock()
        self._gm_sems: dict[int, Any] = {}
        self._gm_sems_guard = threading.Lock()
        self._initialization_context: Any | None = None
        # Turn executor: "threads" (one pool worker per in-flight turn, the
        # default) or "asyncio" (turns are coroutines on one background event
        # loop). The worker-limit envelope means max concurrent turns in both.
        self._executor = build_turn_executor(executor)

    def _gm_lock(self, game_master: Any) -> threading.Lock:
        # A game master that owns its turn lock (ComponentGameMaster) shares it with
        # its harness agents' Tool Bridges, which execute calls mid-turn.
        owned = getattr(game_master, "turn_lock", None)
        if owned is not None:
            return cast(threading.Lock, owned)
        key = id(game_master)
        # Lock-free hot path: dict reads are GIL-atomic, and this is called twice
        # per agent turn, so taking the guard here would convoy every worker
        # thread on one process-wide lock. The guard only covers first creation.
        lock = self._gm_locks.get(key)
        if lock is None:
            with self._gm_locks_guard:
                lock = self._gm_locks.setdefault(key, threading.Lock())
        return lock

    def initialize(
        self,
        *,
        agents: list[Any],
        game_masters: list[Any],
        agent_initializer: Any | None,
        game_master_initializer: Any | None,
        simulation_initializer: Any | None,
        initialization_context: Any | None,
        initializer_model: Any | None,
    ) -> None:
        self._initialization_context = initialization_context
        if agent_initializer is not None:
            agent_initializer.initialize(
                agents=agents,
                model=initializer_model,
                context=initialization_context,
            )
        if game_master_initializer is not None:
            game_master_initializer.initialize(
                agents=agents,
                game_masters=game_masters,
                context=initialization_context,
            )
        if simulation_initializer is not None:
            simulation_initializer.initialize(
                agents=agents,
                game_masters=game_masters,
                model=initializer_model,
                context=initialization_context,
            )

    def observation(self, game_master: Any, agent_name: str) -> str:
        """The GM's current observation for ``agent_name``, read under the right lock.

        Observation components that declare themselves read-only (see
        ObservationComponent.read_only) run WITHOUT the per-GM lock: backend reads
        use thread-local WAL connections and event logging is thread-safe, so the
        step's timeline reads proceed concurrently instead of serializing every
        turn on one lock. A turn policy binds this onto a harness agent's Tool
        Bridge for ``observe_before_act: always``.
        """
        observe_fn = _ensure_gm_method(game_master, "make_observation")
        lock_free_fn = getattr(game_master, "observation_is_lock_free", None)
        if callable(lock_free_fn) and lock_free_fn(agent_name):
            return str(observe_fn(agent_name))
        with self._gm_lock(game_master):
            return str(observe_fn(agent_name))

    def _observe_phase(self, game_master: Any, agent: Any) -> None:
        """Deliver the GM's pre-action observation to the agent (turn phase 1)."""
        observation = self.observation(game_master, agent.name)
        if observation.strip():
            agent.observe(observation)

    def _resolve_phase(self, game_master: Any, agent: Any, action_output: ActionOutput) -> str:
        """Resolve the agent's action against the GM and feed back the result (phase 3)."""
        with self._gm_lock(game_master):
            resolve_fn = _ensure_gm_method(game_master, "resolve_action")
            raw_resolved = resolve_fn(agent.name, action_output)
        # Keep a ResolveReport (str subclass with commit counts) intact for the turn
        # policy; coerce any non-str return to str. resolved stays a str either way.
        resolved = raw_resolved if isinstance(raw_resolved, str) else str(raw_resolved)
        if resolved.strip():
            agent.observe(resolved)
        return resolved

    @staticmethod
    def _as_action_output(raw_action: Any) -> ActionOutput:
        return (
            raw_action
            if isinstance(raw_action, ActionOutput)
            else ActionOutput.from_text(str(raw_action or ""))
        )

    def run_agent_step(
        self,
        *,
        game_master: Any,
        agent: Any,
        action_spec: ActionSpec,
        verbose: bool = False,
        observe_before_action: bool = True,
    ) -> AgentStepResult:
        del verbose
        with model_turn_context(
            agent,
            phase="action",
            episode_idx=_gm_episode_index(game_master),
            action_tag=action_spec.tag,
        ):
            if observe_before_action:
                self._observe_phase(game_master, agent)
            action_output = self._as_action_output(agent.act(action_spec))
            rendered = str(action_output)
            resolved = self._resolve_phase(game_master, agent, action_output)
            return AgentStepResult(
                agent_name=agent.name,
                rendered_action=rendered,
                raw_action=action_output,
                resolved_result=resolved,
            )

    async def run_agent_step_async(
        self,
        *,
        game_master: Any,
        agent: Any,
        action_spec: ActionSpec,
        verbose: bool = False,
        observe_before_action: bool = True,
    ) -> AgentStepResult:
        """Async twin of :meth:`run_agent_step`, used by the asyncio turn executor.

        The act phase awaits ``agent.act_async`` — loop-native for agents that
        override it, a helper thread for sync-only agents — so both kinds mix in
        one step. The observe/resolve phases stay synchronous and hop to helper
        threads: they are short, but may contend on the per-GM ``threading.Lock``,
        which must never block the shared event loop. The model runtime context
        is task-scoped (see ``ContextLocal``), so ``to_thread`` propagates it.
        """
        del verbose
        with model_turn_context(
            agent,
            phase="action",
            episode_idx=_gm_episode_index(game_master),
            action_tag=action_spec.tag,
        ):
            if observe_before_action:
                await asyncio.to_thread(self._observe_phase, game_master, agent)
            # Duck-typed agents that don't subclass the Agent ABC may lack
            # act_async entirely; their sync act runs on a helper thread, the
            # same floor the ABC's default provides.
            act_async = getattr(agent, "act_async", None)
            if callable(act_async):
                raw_action = await act_async(action_spec)
            else:
                raw_action = await asyncio.to_thread(agent.act, action_spec)
            action_output = self._as_action_output(raw_action)
            rendered = str(action_output)
            resolved = await asyncio.to_thread(
                self._resolve_phase, game_master, agent, action_output
            )
            return AgentStepResult(
                agent_name=agent.name,
                rendered_action=rendered,
                raw_action=action_output,
                resolved_result=resolved,
            )

    def _participating_agents(self, agents: list[Any], step_index: int) -> list[Any]:
        """Apply the sim-level participation filter to this step's roster.

        The policy can only remove agents: its returned names are intersected with
        the live roster (order preserved), so it never adds or reorders. The active
        roster gates both scheduling AND per-step GM updates (so per-step backend
        work like recsys refresh is O(active)); probes and GM initialization still
        see the full roster, and an update component that needs the population
        declares ``requires_full_roster = True`` (see ComponentGameMaster.update).
        """
        if self.participation is None:
            return agents
        names = self.participation.participating_agents(
            agent_names=[agent.name for agent in agents],
            step_index=step_index,
            seed=self.seed,
        )
        allowed = {str(name).strip() for name in names}
        return [agent for agent in agents if agent.name in allowed]

    def run_step(
        self,
        *,
        step_index: int,
        game_masters: list[Any],
        agents: list[Any],
        verbose: bool = False,
    ) -> StepResult:
        for game_master in game_masters:
            set_gm_episode_index(game_master, step_index)
        # Participation FIRST: GM updates and scheduling both receive the step's
        # active roster, so per-step GM work scales with who acts, not with the
        # population (the GM keeps the full roster from initialize()).
        active_agents = self._participating_agents(agents, step_index)
        for game_master in game_masters:
            update_fn = _ensure_gm_method(game_master, "update")
            with self._gm_lock(game_master):
                update_fn(
                    step=step_index, agents=active_agents, context=self._initialization_context
                )
        step_run = self.step_strategy.run
        # ``verbose`` is optional on the StepStrategy contract: passed only where declared.
        return step_run(
            **drop_undeclared_optional(
                step_run,
                {
                    "engine": self,
                    "step_index": step_index,
                    "game_masters": game_masters,
                    "agents": active_agents,
                    "verbose": verbose,
                },
                ("verbose",),
            )
        )

    def close(self) -> None:
        """Release the turn executor (its pool or event-loop thread); safe to repeat."""
        self._executor.close()

    def run_loop(
        self,
        *,
        game_masters: list[Any],
        agents: list[Any],
        max_steps: int,
        start_step: int,
        verbose: bool,
        checkpoint_callback: Any | None,
    ) -> None:
        try:
            self.loop_strategy.run(
                engine=self,
                game_masters=game_masters,
                agents=agents,
                max_steps=max_steps,
                start_step=start_step,
                verbose=verbose,
                checkpoint_callback=checkpoint_callback,
            )
            if self.interventions:
                # A custom loop that never called the intervention helpers would
                # otherwise run its whole schedule as a silent no-op.
                self.interventions.require_driven(
                    loop_name=str(
                        getattr(self.loop_strategy, "name", "") or type(self.loop_strategy).__name__
                    )
                )
                self.interventions.reject_pending_requests(
                    emit=getattr(getattr(self, "run_event_log", None), "emit", None)
                )
            # The loop ended (ran out of steps, or was stopped at a boundary): give
            # every backend its run-end hook, whatever loop strategy drove the run.
            for game_master in game_masters:
                finalize = getattr(getattr(game_master, "backend", None), "finalize", None)
                if callable(finalize):
                    finalize()
        finally:
            # Release executor resources deterministically with the run. Steps
            # driven outside run_loop (tests, custom callers) call close() or rely
            # on the pool/loop threads never blocking interpreter exit.
            self.close()

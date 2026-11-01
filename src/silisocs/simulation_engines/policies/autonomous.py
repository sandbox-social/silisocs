"""The ``autonomous`` step strategy: agents free-run, episodes are action budgets.

Under every other step strategy an episode is one scheduled turn per agent: the
engine decides when each agent acts and the turn policy decides how many actions a
turn takes. An **autonomous** episode inverts that. Every active agent is launched at
once and runs its own loop — observe the live world, act, observe again — at its own
pace, with no barrier between agents, until the episode's end condition stops it:

- ``actions_per_agent``: each agent's budget of COMMITTED actions (reads and the
  FINISHED control action do not count);
- ``actions_per_episode``: a budget the whole world shares, first come first served;
- ``episode_seconds``: a wall-clock deadline (an action in flight completes).

The episode ends when every agent has stopped, and the loop then does what it does at
every episode boundary — probes, interventions, the checkpoint, the interactive gate —
on a quiescent world. So the knobs set the level of control: huge budgets and one
step is full autonomy with a single pause at the end; small budgets are frequent
pauses; ``ban_agents`` / ``unban_agents`` interventions hold particular agents through
one or more episodes while the rest run on.

Budgets are exact for harness agents: the engine binds an :class:`ActionBudget` onto
each turn's Tool Bridge, which reserves one action per committed call and answers a
call past the budget with a message telling the agent to end its turn. A native agent
is told its remaining budget as an observation before each action and is stopped
between actions; a multi-action tool-calling turn may overshoot by what it emitted
in that one call. ``max_acts_per_agent`` caps the ``act()`` calls an agent gets per
episode whatever it commits, so an agent that keeps emitting invalid actions cannot
spin. An agent that emits nothing (``SKIP``) or the FINISHED control action rests until
the next episode.

``observe_before_act`` is the turn policies' knob, with each act as a turn: ``first``
(the default) observes before every act, ``never`` does not, and ``always`` also
follows each of a harness agent's tool results with its observation, so an agent in a
long harness turn sees what others do while it acts.

Every action still lands in ``action_events.jsonl`` and every harness call in
``harness_events.jsonl`` (stamped with the episode), and the step's ``action_phase``
telemetry reports the episode's acts, committed actions and why each agent stopped.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Generator, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, cast

from silisocs.agents.base_agent import Agent
from silisocs.runtime.types import TOOL_SURFACE_KEY, ActionSpec
from silisocs.simulation_engines.policies.loops import emit_run_event
from silisocs.simulation_engines.policies.turns import (
    _count_structured_actions,
    _is_finished_event,
    _normalize_observe_before_act,
    bind_tool_observation,
)
from silisocs.simulation_engines.runtime_base import (
    AgentStepResult,
    StepBatch,
    StepResult,
    StepStrategy,
)

_LOGGER = logging.getLogger(__name__)

# Why an agent's loop ended this episode (reported per agent in action_phase).
ENDED_BUDGET = "budget"  # its own or the world's action budget was spent
ENDED_DEADLINE = "deadline"  # episode_seconds elapsed
ENDED_RESTED = "rested"  # it emitted nothing or the FINISHED control action
ENDED_CAP = "act_cap"  # max_acts_per_agent reached
ENDED_FAILED = "failed"  # the turn raised (the engine isolates and counts it)

_DEFAULT_MAX_ACTS_FACTOR = 4
_DEFAULT_MAX_ACTS_WITHOUT_BUDGET = 100


class EpisodeBudget:
    """Thread-safe committed-action budgets for one episode: per agent and shared.

    ``None`` means unbounded on that axis. :meth:`view` hands out the per-agent
    :class:`~silisocs.agents.harness.bridge.ActionBudget` the Tool Bridge enforces.
    """

    def __init__(self, *, per_agent: Mapping[str, int | None], total: int | None = None) -> None:
        self._lock = threading.Lock()
        self._per_agent = {str(name): limit for name, limit in per_agent.items()}
        self._total = total
        self._used: dict[str, int] = dict.fromkeys(self._per_agent, 0)

    def remaining(self, agent: str) -> int | None:
        """Actions ``agent`` may still commit (``None`` = unbounded)."""
        with self._lock:
            return self._remaining(agent)

    def _remaining(self, agent: str) -> int | None:
        limits = []
        own = self._per_agent.get(agent)
        if own is not None:
            limits.append(own - self._used.get(agent, 0))
        if self._total is not None:
            limits.append(self._total - sum(self._used.values()))
        return max(0, min(limits)) if limits else None

    def acquire(self, agent: str) -> bool:
        """Reserve one action for ``agent``; ``False`` when its budget is spent."""
        with self._lock:
            remaining = self._remaining(agent)
            if remaining is not None and remaining <= 0:
                return False
            self._used[agent] = self._used.get(agent, 0) + 1
            return True

    def release(self, agent: str) -> None:
        """Give back a reservation whose action did not commit."""
        with self._lock:
            self._used[agent] = max(0, self._used.get(agent, 0) - 1)

    def consume(self, agent: str, count: int) -> None:
        """Book ``count`` committed actions after the fact (native turns)."""
        if count > 0:
            with self._lock:
                self._used[agent] = self._used.get(agent, 0) + int(count)

    def used(self, agent: str) -> int:
        with self._lock:
            return self._used.get(agent, 0)

    def used_total(self) -> int:
        with self._lock:
            return sum(self._used.values())

    def view(self, agent: str) -> _AgentBudgetView:
        return _AgentBudgetView(self, agent)


@dataclass(frozen=True)
class _AgentBudgetView:
    """One agent's handle on the shared :class:`EpisodeBudget` (an ``ActionBudget``)."""

    budget: EpisodeBudget
    agent: str

    def acquire(self) -> bool:
        return self.budget.acquire(self.agent)

    def release(self) -> None:
        self.budget.release(self.agent)


def budget_notice(remaining: int) -> str:
    """The observation telling an agent how much of its episode budget is left."""
    plural = "" if remaining == 1 else "s"
    return (
        f"Episode budget: {remaining} action{plural} left before the world pauses "
        "(reading does not count). The world pauses when it is spent, and you act "
        "again next episode."
    )


@dataclass
class _EpisodeLog:
    """What happened in one autonomous episode (filled concurrently, GIL-safe)."""

    acts: dict[str, int] = field(default_factory=dict)
    ended: dict[str, str] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)


# One agent loop: yields ("spec", None) to fetch a fresh turn spec, ("act", spec) to run
# one observe/act/resolve cycle; receives the ActionSpec or AgentStepResult back.
_Drive = Generator[tuple[str, Any], Any, str]


class AutonomousTurn:
    """The per-agent loop one autonomous episode runs under (a turn-policy object).

    Shared by every agent in the episode: the budget and the log inside it are
    thread-safe, and each ``run`` drives one agent. It plugs into the scheduler as a
    batch's ``turn_policy``, so worker limits, per-GM caps and failure isolation apply
    unchanged, under either turn executor.
    """

    name = "autonomous"
    uses_finish_action: ClassVar[bool] = True

    def __init__(
        self,
        *,
        budget: EpisodeBudget,
        max_acts: int,
        deadline: float | None,
        log: _EpisodeLog,
        notify_budget: bool = True,
        observe_before_act: str = "first",
    ) -> None:
        self.budget = budget
        self.max_acts = max(1, int(max_acts))
        self.deadline = deadline
        self.log = log
        self.notify_budget = notify_budget
        self.observe_before_act = observe_before_act

    def expected_actions_per_turn(self) -> float:
        return float(self.max_acts)

    # ---- the loop ---------------------------------------------------------- #

    def _drive(self, agent: Any, first_spec: ActionSpec) -> _Drive:
        name = str(agent.name)
        spec: ActionSpec = first_spec
        last_action = ""
        acts = 0
        while True:
            remaining = self.budget.remaining(name)
            stop = self._stop_reason(acts, remaining)
            if stop is not None:
                return self._end(name, acts, stop, last_action)
            if acts:
                # A fresh spec per act: a harness spec carries a per-turn Tool Bridge.
                spec = yield ("spec", None)
            surface = spec.extra_args.get(TOOL_SURFACE_KEY)
            bind_budget = getattr(surface, "bind_budget", None)
            harness = callable(bind_budget)
            if callable(bind_budget):
                bind_budget(self.budget.view(name))
            if self.notify_budget and remaining is not None:
                agent.observe(budget_notice(remaining))
            result: AgentStepResult = yield ("act", spec)
            acts += 1
            if not harness:
                # Native turn: the Bridge did not book it; prefer the resolver's count.
                committed = getattr(result.resolved_result, "committed", None)
                emitted = _count_structured_actions(result.raw_action)
                self.budget.consume(name, emitted if committed is None else int(committed))
            if self._rests(result, surface if harness else None):
                return self._end(name, acts, ENDED_RESTED, result.rendered_action)
            last_action = result.rendered_action

    def _stop_reason(self, acts: int, remaining: int | None) -> str | None:
        """Why the agent must stop before another act (``None`` = it may act)."""
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return ENDED_DEADLINE
        if remaining is not None and remaining <= 0:
            return ENDED_BUDGET
        if acts >= self.max_acts:
            return ENDED_CAP
        return None

    @staticmethod
    def _rests(result: AgentStepResult, surface: Any) -> bool:
        """Whether this act ended the agent's episode: nothing emitted, or FINISHED.

        A harness turn always reports finished, so only an EMPTY harness turn (no tool
        call at all) rests the agent; one that acted keeps going.
        """
        if surface is not None:
            return not getattr(surface, "executed", ())
        if not _count_structured_actions(result.raw_action):
            return True
        return _is_finished_event(
            raw_action=result.raw_action,
            resolved_result=result.resolved_result,
            finished_signal="FINISHED",
        )

    def _bind_tool_observation(
        self, engine: Any, game_master: Any, agent: Any, spec: ActionSpec
    ) -> None:
        bind_tool_observation(
            self.observe_before_act,
            engine=engine,
            game_master=game_master,
            agent=agent,
            action_spec=spec,
        )

    def _end(self, name: str, acts: int, reason: str, last_action: str) -> str:
        self.log.acts[name] = acts
        self.log.ended[name] = reason
        return last_action

    # ---- drivers (sync / async) ------------------------------------------- #

    def run(
        self,
        *,
        engine: Any,
        game_master: Any,
        agent: Any,
        action_spec: ActionSpec,
        verbose: bool = False,
    ) -> str:
        del verbose
        drive = self._drive(agent, action_spec)
        try:
            kind, payload = next(drive)
            while True:
                if kind == "spec":
                    answer: Any = engine.fresh_turn_spec(game_master, agent.name)
                else:
                    self._bind_tool_observation(engine, game_master, agent, payload)
                    answer = engine.run_agent_step(
                        game_master=game_master,
                        agent=agent,
                        action_spec=payload,
                        observe_before_action=self.observe_before_act != "never",
                    )
                kind, payload = drive.send(answer)
        except StopIteration as stop:
            return str(stop.value or "")
        except BaseException:
            self.log.ended[str(agent.name)] = ENDED_FAILED
            raise

    async def run_async(
        self,
        *,
        engine: Any,
        game_master: Any,
        agent: Any,
        action_spec: ActionSpec,
        verbose: bool = False,
    ) -> str:
        import asyncio  # noqa: PLC0415  (only the asyncio executor reaches here)

        del verbose
        drive = self._drive(agent, action_spec)
        try:
            kind, payload = next(drive)
            while True:
                if kind == "spec":
                    answer: Any = await asyncio.to_thread(
                        engine.fresh_turn_spec, game_master, agent.name
                    )
                else:
                    self._bind_tool_observation(engine, game_master, agent, payload)
                    answer = await engine.run_agent_step_async(
                        game_master=game_master,
                        agent=agent,
                        action_spec=payload,
                        observe_before_action=self.observe_before_act != "never",
                    )
                kind, payload = drive.send(answer)
        except StopIteration as stop:
            return str(stop.value or "")
        except BaseException:
            self.log.ended[str(agent.name)] = ENDED_FAILED
            raise


def _optional_positive(value: Any, key: str) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"sim.engine.step.params.{key} must be a positive integer or null."
        ) from None
    if number < 1:
        raise ValueError(f"sim.engine.step.params.{key} must be a positive integer or null.")
    return number


@dataclass
class AutonomousStepStrategy(StepStrategy):
    """Every agent free-runs concurrently until an action budget or deadline ends the episode.

    See the module docstring for the semantics. ``flow_actions_per_agent`` overrides
    ``actions_per_agent`` for the agents of a flow (``null`` = unbounded for that flow),
    so one population can mix tightly budgeted and free-running roles. The engine's
    turn-policy slots are not consulted: the agent loop IS the turn.
    """

    name: str = "autonomous"
    uses_finish_action: ClassVar[bool] = True

    actions_per_agent: int | None = 3
    actions_per_episode: int | None = None
    episode_seconds: float | None = None
    max_acts_per_agent: int | None = None
    flow_actions_per_agent: Mapping[str, int | None] = field(default_factory=dict)
    budget_notice: bool = True
    observe_before_act: str = "first"

    def __post_init__(self) -> None:
        self.observe_before_act = _normalize_observe_before_act(self.observe_before_act)
        self.actions_per_agent = _optional_positive(self.actions_per_agent, "actions_per_agent")
        self.actions_per_episode = _optional_positive(
            self.actions_per_episode, "actions_per_episode"
        )
        self.max_acts_per_agent = _optional_positive(self.max_acts_per_agent, "max_acts_per_agent")
        if self.episode_seconds is not None and float(self.episode_seconds) <= 0:
            raise ValueError("sim.engine.step.params.episode_seconds must be positive or null.")
        self.flow_actions_per_agent = {
            str(flow): _optional_positive(limit, f"flow_actions_per_agent['{flow}']")
            for flow, limit in dict(self.flow_actions_per_agent or {}).items()
        }
        bounded = (
            self.actions_per_agent is not None
            or self.actions_per_episode is not None
            or self.episode_seconds is not None
            or self.max_acts_per_agent is not None
        )
        if not bounded:
            raise ValueError(
                "sim.engine.step 'autonomous' needs an episode end: set actions_per_agent, "
                "actions_per_episode, episode_seconds or max_acts_per_agent."
            )

    def _max_acts(self) -> int:
        if self.max_acts_per_agent is not None:
            return self.max_acts_per_agent
        budgets = [self.actions_per_agent, *self.flow_actions_per_agent.values()]
        known = [limit for limit in budgets if limit is not None]
        if known:
            return _DEFAULT_MAX_ACTS_FACTOR * max(known)
        return _DEFAULT_MAX_ACTS_WITHOUT_BUDGET

    def _agent_limit(self, engine: Any, gm: Any, agent_name: str) -> int | None:
        flow = engine.agent_flow_tag(gm, agent_name)
        if flow in self.flow_actions_per_agent:
            return self.flow_actions_per_agent[flow]
        return self.actions_per_agent

    def run(
        self,
        *,
        engine: Any,
        step_index: int,
        game_masters: list[Any],
        agents: list[Any],
        verbose: bool = False,
    ) -> StepResult:
        del verbose
        if not game_masters:
            raise ValueError("No game masters configured.")
        if len(game_masters) > 1:
            raise ValueError(
                "sim.engine.step 'autonomous' runs on one game master; it does not route "
                f"flow chains across {len(game_masters)} GMs. Use a multi_gm* strategy there."
            )
        gm = game_masters[0]
        turns = engine.selected_turns(game_master=gm, candidate_agents=cast(list[Agent], agents))
        budget = EpisodeBudget(
            per_agent={agent.name: self._agent_limit(engine, gm, agent.name) for agent, _ in turns},
            total=self.actions_per_episode,
        )
        log = _EpisodeLog()
        deadline = (
            None if self.episode_seconds is None else log.started + float(self.episode_seconds)
        )
        policy = AutonomousTurn(
            budget=budget,
            max_acts=self._max_acts(),
            deadline=deadline,
            log=log,
            notify_budget=self.budget_notice,
            observe_before_act=self.observe_before_act,
        )
        batch = StepBatch(flow_name=self.name, game_master=gm, turns=turns, turn_policy=policy)
        # One stage holding every agent: they all run at once (within the worker limit).
        result = engine.execute_chain_groups(ordered_batches=[], rest_chains=[[batch]])
        summary = {
            "acts": sum(log.acts.values()),
            "committed": budget.used_total(),
            "acts_by_agent": dict(sorted(log.acts.items())),
            "ended": dict(sorted(log.ended.items())),
            "elapsed_s": round(time.monotonic() - log.started, 4),
        }
        result.action_phase["autonomous"] = summary
        emit_run_event(
            engine,
            "autonomous_episode",
            step=step_index,
            acts=summary["acts"],
            committed=summary["committed"],
            ended=summary["ended"],
        )
        _LOGGER.info(
            "autonomous episode %s: %s acts, %s committed actions, agents ended %s",
            step_index,
            summary["acts"],
            summary["committed"],
            summary["ended"],
        )
        return result

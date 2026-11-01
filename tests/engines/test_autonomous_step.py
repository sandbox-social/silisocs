"""The ``autonomous`` step strategy: agents free-run until an action budget ends the episode."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.agents.harness.fake import FakeHarnessAgent
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.runtime.configuration.validation.runtime_structure import validate_runtime_structure
from silisocs.runtime.construction.engines import build_engine
from silisocs.runtime.language_models import NoLanguageModel
from silisocs.runtime.telemetry import SimMetricsCollector
from silisocs.runtime.types import ActionOutput, ActionSpec, OutputType, ResolveReport
from silisocs.simulation_engines.policies.autonomous import (
    ENDED_BUDGET,
    ENDED_CAP,
    ENDED_DEADLINE,
    ENDED_RESTED,
    AutonomousStepStrategy,
    EpisodeBudget,
)
from tests._game_master import bridge_over, recorded

# --------------------------------------------------------------------------- #
# Doubles
# --------------------------------------------------------------------------- #


class _Agent:
    """Emits ``script`` in order (the last entry repeats); ``""`` is a SKIP."""

    def __init__(self, name: str, script: list[str] | None = None, delay: float = 0.0) -> None:
        self.name = name
        self.observations: list[str] = []
        self.actions: list[str] = []
        self._script = script or ["post"]
        self._delay = delay

    def observe(self, observation: str) -> None:
        self.observations.append(observation)

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        if self._delay:
            time.sleep(self._delay)
        text = self._script[min(len(self.actions), len(self._script) - 1)]
        self.actions.append(text)
        return ActionOutput.from_text(text)


class _GameMaster:
    """Commits every ``post``; anything else is attempted but not committed."""

    def __init__(self, names: list[str], flows: dict[str, str] | None = None) -> None:
        self.name = "gm"
        self.selected = names
        self.agent_flow_tags = flows or dict.fromkeys(names, "default")
        self.resolved: list[tuple[str, str]] = []
        self.prompts: dict[str, int] = {}
        self.in_flight = 0
        self.peak_in_flight = 0
        self._lock = threading.Lock()

    def update(self, *, step: int, agents: list[Any], context: Any = None) -> None:
        del step, agents, context

    def acting_agents(self, candidate_agents: list[Any]) -> list[str]:
        available = {agent.name for agent in candidate_agents}
        return [name for name in self.selected if name in available]

    def action_prompt(self, agent_name: str) -> ActionSpec:
        self.prompts[agent_name] = self.prompts.get(agent_name, 0) + 1
        return ActionSpec(prompt=f"act:{agent_name}", output_type=OutputType.TEXT)

    def make_observation(self, agent_name: str) -> str:
        return f"timeline:{agent_name}:{len(self.resolved)}"

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        text = str(action)
        with self._lock:
            self.resolved.append((agent_name, text))
        committed = 1 if text == "post" else 0
        return ResolveReport(f"resolved:{text}", committed=committed, attempted=1, finished=False)


def _engine(**params: Any) -> Any:
    cfg = OmegaConf.create(
        {
            "seed": 0,
            "sim": {
                "max_concurrent_actions": 8,
                "engine": {"step": {"built_in": "autonomous", "params": params}},
            },
        }
    )
    return build_engine(cfg)


def _run(engine: Any, gm: Any, agents: list[Any]) -> dict[str, Any]:
    result = engine.run_step(step_index=0, game_masters=[gm], agents=agents, verbose=False)
    return result.action_phase["autonomous"]


@pytest.fixture(autouse=True)
def _reset_metrics() -> Any:
    SimMetricsCollector.reset()
    yield
    SimMetricsCollector.reset()


# --------------------------------------------------------------------------- #
# Native agents
# --------------------------------------------------------------------------- #


def test_each_agent_acts_until_its_own_budget_is_spent() -> None:
    engine = _engine(actions_per_agent=3)
    alice, bob = _Agent("Alice"), _Agent("Bob")
    gm = _GameMaster(["Alice", "Bob"])

    summary = _run(engine, gm, [alice, bob])

    assert len(alice.actions) == len(bob.actions) == 3
    assert summary["committed"] == 6 and summary["acts"] == 6
    assert summary["ended"] == {"Alice": ENDED_BUDGET, "Bob": ENDED_BUDGET}
    # Every act observed the live world first, and was told its remaining budget.
    timelines = [obs for obs in alice.observations if obs.startswith("timeline:")]
    assert len(timelines) == 3
    notices = [obs for obs in alice.observations if obs.startswith("Episode budget:")]
    assert [n.split()[2] for n in notices] == ["3", "2", "1"]
    # A fresh spec per act, not one spec reused.
    assert gm.prompts["Alice"] == 3


def test_agents_run_concurrently_not_in_lockstep() -> None:
    engine = _engine(actions_per_agent=2)
    gm = _GameMaster(["A", "B", "C"])

    class _Tracking(_Agent):
        def act(self, action_spec: ActionSpec) -> ActionOutput:
            with gm._lock:
                gm.in_flight += 1
                gm.peak_in_flight = max(gm.peak_in_flight, gm.in_flight)
            try:
                return super().act(action_spec)
            finally:
                with gm._lock:
                    gm.in_flight -= 1

    agents = [_Tracking(name, delay=0.05) for name in ("A", "B", "C")]
    _run(engine, gm, agents)
    assert gm.peak_in_flight > 1


def test_invalid_actions_do_not_burn_the_budget_but_the_act_cap_stops_spinning() -> None:
    engine = _engine(actions_per_agent=2, max_acts_per_agent=5)
    alice = _Agent("Alice", script=["garbage"])
    summary = _run(engine, _GameMaster(["Alice"]), [alice])
    assert len(alice.actions) == 5
    assert summary["committed"] == 0
    assert summary["ended"] == {"Alice": ENDED_CAP}


def test_a_skip_or_finished_rests_the_agent_for_the_episode() -> None:
    engine = _engine(actions_per_agent=5)
    quiet = _Agent("Quiet", script=["post", ""])
    done = _Agent("Done", script=["post", "FINISHED", "post"])
    summary = _run(engine, _GameMaster(["Quiet", "Done"]), [quiet, done])
    assert len(quiet.actions) == 2 and len(done.actions) == 2
    assert summary["ended"] == {"Done": ENDED_RESTED, "Quiet": ENDED_RESTED}
    assert summary["committed"] == 2


def test_a_world_budget_is_shared_first_come_first_served() -> None:
    engine = _engine(actions_per_agent=None, actions_per_episode=5, max_acts_per_agent=10)
    agents = [_Agent(name) for name in ("A", "B", "C")]
    summary = _run(engine, _GameMaster(["A", "B", "C"]), agents)
    # Single-action native turns are exact: the world committed exactly its budget.
    assert summary["committed"] == 5
    assert sum(len(agent.actions) for agent in agents) == 5
    assert set(summary["ended"].values()) == {ENDED_BUDGET}


def test_flow_budgets_override_the_default_and_null_means_unbounded() -> None:
    engine = _engine(
        actions_per_agent=1, flow_actions_per_agent={"bots": None}, max_acts_per_agent=4
    )
    human, bot = _Agent("Human"), _Agent("Bot")
    gm = _GameMaster(["Human", "Bot"], flows={"Human": "default", "Bot": "bots"})
    summary = _run(engine, gm, [human, bot])
    assert len(human.actions) == 1 and len(bot.actions) == 4
    assert summary["ended"] == {"Bot": ENDED_CAP, "Human": ENDED_BUDGET}
    # An unbounded agent gets no budget notice.
    assert not any(obs.startswith("Episode budget:") for obs in bot.observations)


def test_a_deadline_ends_the_episode_after_the_action_in_flight() -> None:
    engine = _engine(actions_per_agent=None, episode_seconds=0.12, max_acts_per_agent=100)
    alice = _Agent("Alice", delay=0.05)
    summary = _run(engine, _GameMaster(["Alice"]), [alice])
    assert 1 <= len(alice.actions) <= 4
    assert summary["ended"] == {"Alice": ENDED_DEADLINE}
    assert summary["elapsed_s"] >= 0.1


def test_the_episode_is_a_barrier_and_the_step_telemetry_is_complete() -> None:
    engine = _engine(actions_per_agent=2)
    agents = [_Agent("A", delay=0.02), _Agent("B")]
    gm = _GameMaster(["A", "B"])
    result = engine.run_step(step_index=3, game_masters=[gm], agents=agents, verbose=False)
    # run_step returned only once every agent loop had finished.
    assert len(gm.resolved) == 4
    assert result.active_agent_names == ("A", "B")
    assert result.action_phase["active_agents"] == 2
    assert result.action_phase["autonomous"]["acts_by_agent"] == {"A": 2, "B": 2}
    assert result.action_phase["failed_turns"] == 0


def test_a_failing_agent_is_isolated_and_reported() -> None:
    engine = _engine(actions_per_agent=2)

    class _Broken(_Agent):
        def act(self, action_spec: ActionSpec) -> ActionOutput:
            raise RuntimeError("boom")

    good = _Agent("Good")
    result = engine.run_step(
        step_index=0, game_masters=[_GameMaster(["Bad", "Good"])], agents=[_Broken("Bad"), good]
    )
    assert len(good.actions) == 2
    assert result.failed_turns == ("gm::Bad",)
    assert result.action_phase["autonomous"]["ended"] == {"Bad": "failed", "Good": ENDED_BUDGET}


def test_autonomous_refuses_several_game_masters() -> None:
    engine = _engine(actions_per_agent=1)
    with pytest.raises(ValueError, match="one game master"):
        engine.run_step(
            step_index=0,
            game_masters=[_GameMaster(["A"]), _GameMaster(["A"])],
            agents=[_Agent("A")],
        )


# --------------------------------------------------------------------------- #
# Harness agents: the Tool Bridge enforces the budget inside one turn
# --------------------------------------------------------------------------- #


def test_the_tool_bridge_enforces_the_budget_inside_a_harness_turn(tmp_path: Any) -> None:
    from silisocs.environments.backends.twitter_like.app import TwitterLikeApp

    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice"], following_graph={})
    try:
        # Each turn tries to read, then post three times; the budget allows two per episode.
        script = [{"name": "get_own_timeline", "arguments": {"limit": 5}}] + [
            {"name": "create_tweet", "arguments": {"status": f"post {i}"}} for i in range(3)
        ]
        agent = FakeHarnessAgent(NoLanguageModel(), name="Alice", script=script)
        gm = ComponentGameMaster(
            name="g",
            backend=app,
            backend_type="twitter_like",
            agents=[agent],
            components={"initialize": {"built_in": "none"}},
        )
        engine = _engine(actions_per_agent=2, max_acts_per_agent=3)
        result = engine.run_step(step_index=0, game_masters=[gm], agents=[agent])

        assert app.count_committed_events(labels=["post"], agent="Alice") == 2
        summary = result.action_phase["autonomous"]
        assert summary["committed"] == 2 and summary["ended"] == {"Alice": ENDED_BUDGET}
        # The first turn posted twice and was refused once; the loop then stopped.
        assert summary["acts"] == 1
        # A budget refusal is logged for the agent, but is not a harness tool failure.
        assert SimMetricsCollector.get().counter("harness_tool_failures") == 0
    finally:
        app.shutdown()


def test_budget_refusal_tells_the_agent_to_stop(tmp_path: Any) -> None:
    from silisocs.agents.harness.bridge import BUDGET_EXHAUSTED
    from silisocs.environments.backends.twitter_like.app import TwitterLikeApp

    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice"], following_graph={})
    try:
        budget = EpisodeBudget(per_agent={"Alice": 1})
        surface = bridge_over(app, "Alice")
        surface.bind_budget(budget.view("Alice"))
        first = surface.execute("create_tweet", {"status": "one"})
        second = surface.execute("create_tweet", {"status": "two"})
        read = surface.execute("get_own_timeline", {"limit": 5})
        assert first.ok and not second.ok and second.error == BUDGET_EXHAUSTED
        assert "end your turn" in second.result
        assert read.ok, "reads never draw on the budget"
        # A call that did not commit gives its reservation back.
        budget2 = EpisodeBudget(per_agent={"Alice": 1})
        surface2 = bridge_over(app, "Alice")
        surface2.bind_budget(budget2.view("Alice"))
        declined = surface2.execute("like_tweet", {"post_id": 999999})
        assert not declined.ok and declined.error == "not-committed"
        assert budget2.remaining("Alice") == 1
    finally:
        app.shutdown()


@pytest.mark.parametrize(("mode", "bound"), [("always", True), ("first", False)])
def test_observe_before_act_always_follows_each_tool_result_with_an_observation(
    tmp_path: Any, mode: str, bound: bool
) -> None:
    from types import SimpleNamespace

    from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
    from silisocs.runtime.types import TOOL_SURFACE_KEY
    from silisocs.simulation_engines.policies.turns import bind_tool_observation

    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice"], following_graph={})
    try:
        surface = bridge_over(app, "Alice")
        engine = SimpleNamespace(observation=lambda gm, name: f"NOW: what {name} sees")
        spec = ActionSpec(
            prompt="act", output_type=OutputType.TEXT, extra_args={TOOL_SURFACE_KEY: surface}
        )
        bind_tool_observation(
            mode, engine=engine, game_master=None, agent=_Agent("Alice"), action_spec=spec
        )
        posted = surface.execute("create_tweet", {"status": "one"})
        refused = surface.execute("no_such_action", {})
        assert posted.ok
        assert posted.result.endswith("\n\nNOW: what Alice sees") is bound
        # A call the Bridge refuses never reached the world, so it carries no observation.
        assert "NOW:" not in refused.result
    finally:
        app.shutdown()


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def _cfg(params: dict[str, Any]) -> Any:
    return OmegaConf.create(
        {"seed": 0, "sim": {"engine": {"step": {"built_in": "autonomous", "params": params}}}}
    )


def test_the_built_in_takes_its_own_params_and_rejects_unknown_ones() -> None:
    validate_runtime_structure(_cfg({"actions_per_agent": 2, "flow_order": []}))
    with pytest.raises(ValueError, match="Unsupported config key"):
        validate_runtime_structure(_cfg({"actions_per_agents": 2}))
    with pytest.raises(ValueError, match="Unsupported config key"):
        validate_runtime_structure(
            OmegaConf.create(
                {
                    "sim": {
                        "engine": {"step": {"built_in": "base", "params": {"actions_per_agent": 2}}}
                    }
                }
            )
        )


def test_an_episode_needs_an_end() -> None:
    with pytest.raises(ValueError, match="needs an episode end"):
        AutonomousStepStrategy(actions_per_agent=None)
    with pytest.raises(ValueError, match="positive integer"):
        AutonomousStepStrategy(actions_per_agent=0)
    strategy = AutonomousStepStrategy(actions_per_agent=None, episode_seconds=5)
    assert strategy._max_acts() == 100
    assert isinstance(
        build_engine(_cfg({"actions_per_agent": 2})).step_strategy, AutonomousStepStrategy
    )

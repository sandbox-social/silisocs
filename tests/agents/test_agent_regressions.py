"""Regression tests for the native/fixed agent, memory, and initialization fixes."""

from __future__ import annotations

from typing import Any

import pytest
from omegaconf import OmegaConf

from silisocs.agents.fixed import FixedAgent
from silisocs.agents.memory import MemoryPolicy, SummarizingMemory
from silisocs.agents.native import NativeAgent
from silisocs.initialization.agents.runtime import build_agent_initialization_context
from silisocs.initialization.context import InitializationContext
from silisocs.initialization.simulation.seed_posts import (
    AgentSeedPostProvider,
    FallbackSeedPostProvider,
    FileSeedPostProvider,
)
from silisocs.runtime.construction.agent_builders.persona_pipeline import (
    PersonaPipelineAgentBuilder,
)
from silisocs.runtime.construction.assembly import RuntimeObjects, add_agent
from silisocs.runtime.language_models import NoLanguageModel, ScriptedLanguageModel
from silisocs.runtime.types import ActionSpec, OutputType

_TEXT = ActionSpec(prompt="x", output_type=OutputType.TEXT)


def _content(agent: FixedAgent) -> str:
    return str(agent.act(_TEXT)).split("\n")[2]


# --------------------------------------------------------------------------- #
# FixedAgent
# --------------------------------------------------------------------------- #


def test_fixed_agent_does_not_run_ahead_on_resolve_feedback() -> None:
    plan = {ep: [{"action_type": "POST", "content": f"ep{ep}"}] for ep in range(3)}
    agent = FixedAgent(name="A", fixed_action_plan=plan)
    for step in range(3):
        agent.observe(f"EPISODE: {step}\ntimeline ...")
        first = _content(agent)
        agent.observe("Action resolved: posted.")  # marker-less resolve feedback
        second = _content(agent)
        assert (first, second) == (f"CONTENT: ep{step}", "CONTENT: ")


def test_fixed_agent_ignores_episode_mentions_inside_posts() -> None:
    plan = {0: [{"action_type": "POST", "content": "ep0"}], 5: [{"action_type": "POST"}]}
    agent = FixedAgent(name="A", fixed_action_plan=plan)
    agent.observe("EPISODE: 0\nBob: loved episode 5 of the show!")
    assert _content(agent) == "CONTENT: ep0"


def test_fixed_agent_emits_plan_actions_as_written() -> None:
    agent = FixedAgent(
        name="A",
        action_output_mode="generic_action",
        fixed_action_plan={0: [{"action_type": "like_post", "target_id": "1"}]},
    )
    assert str(agent.act(_TEXT)).startswith("ACTION: like_post")


def test_fixed_agent_seed_post_request_consumes_no_plan_item() -> None:
    agent = FixedAgent(name="A", fixed_action_plan={0: [{"action_type": "POST", "content": "c"}]})
    assert AgentSeedPostProvider().get_seed_posts(
        agents=[agent], context=InitializationContext()
    ) == {"A": ""}
    assert _content(agent) == "CONTENT: c"


def test_fixed_agent_restores_legacy_checkpoint_key() -> None:
    agent = FixedAgent(name="A", fixed_action_plan={0: [{"action_type": "POST"}]})
    agent.set_state({"current_episode": 0, "last_observation_had_episode": True})
    assert agent.get_state()["episode_markers_seen"] is True


# --------------------------------------------------------------------------- #
# Strict agent params
# --------------------------------------------------------------------------- #


def _build_agents(class_path: str, class_params: dict[str, Any]) -> list[Any]:
    """Build agents through the real persona pipeline and construction path."""
    cfg = OmegaConf.create(
        {
            "persona_pipeline": {
                "defaults": {
                    "field_map": {"name": "name", "context": "context", "username": "handle"},
                    "params": {"world_context": "town", "party": "green"},
                },
                "classes": {
                    "voters": {
                        "count": 1,
                        "class_path": class_path,
                        "data": {
                            "source": "inline",
                            "records": [{"name": "A", "context": "ctx", "handle": "a1"}],
                        },
                        "params": class_params,
                    }
                },
            }
        }
    )
    specs = PersonaPipelineAgentBuilder(cfg).build_agent_configs()
    return [
        add_agent(
            runtime=RuntimeObjects(),
            spec=spec,
            models={"m": NoLanguageModel()},
            object_to_model={spec.params["name"]: "m"},
        )
        for spec in specs
    ]


@pytest.mark.parametrize(
    "class_path",
    [
        "silisocs.agents.native.NativeAgent",
        "silisocs.agents.fixed.FixedAgent",
        "silisocs.agents.harness.fake.FakeHarnessAgent",
    ],
)
def test_defaults_and_framework_fields_reach_only_classes_that_declare_them(
    class_path: str,
) -> None:
    # `username`, `party` (defaults) and `context`/`sim_role` (framework) are lenient.
    (agent,) = _build_agents(class_path, {})
    assert agent.name == "A"


def test_class_params_are_strict() -> None:
    with pytest.raises(ValueError, match="styl"):
        _build_agents("silisocs.agents.native.NativeAgent", {"styl": "terse"})


def test_harness_agents_fold_world_context_into_their_persona() -> None:
    (agent,) = _build_agents("silisocs.agents.harness.fake.FakeHarnessAgent", {})
    assert "town" in agent._persona


# --------------------------------------------------------------------------- #
# Memory and initialization
# --------------------------------------------------------------------------- #


def test_initialization_memories_are_seeded_once_into_memory_only() -> None:
    agent = NativeAgent(
        name="A",
        model=NoLanguageModel(),
        shared_memories=["World is X."],
        specific_memories=["cats"],
    )
    ctx = InitializationContext(
        shared_memories=("World is X.",),
        player_shared_memories={"A": ("World is X.",)},
        player_specific_memories={"A": ("cats",)},
    )
    agent.initialize(build_agent_initialization_context("A", ctx))
    assert agent.get_all_memories_as_text() == ["World is X.", "cats"]
    assert agent.get_state()["observations"] == []


def test_class_shared_memories_stay_in_their_class() -> None:
    ctx = InitializationContext(
        shared_memories=("global",),
        player_shared_memories={"A": ("global", "class A lore"), "B": ("global",)},
    )
    assert build_agent_initialization_context("B", ctx).shared_memories == ("global",)
    assert "class A lore" in build_agent_initialization_context("A", ctx).memories


def test_memory_policy_without_set_state_fails_at_build() -> None:
    class _NoRestore(MemoryPolicy):
        def record(self, text: str) -> None: ...

        def render(self, *, query: str | None = None) -> str:
            return ""

        def all_memories(self) -> list[str]:
            return []

    with pytest.raises(TypeError):
        _NoRestore()  # type: ignore[abstract]


def test_summarizing_retrieval_with_no_recent_window() -> None:
    memory = SummarizingMemory(render_count=0, retrieved_count=1)
    for text in ("apples are red", "the sky is blue"):
        memory.record(text)
    assert memory.render(query="blue sky") == "Relevant past memories:\nthe sky is blue"


# --------------------------------------------------------------------------- #
# Seed-post files
# --------------------------------------------------------------------------- #


class _Named:
    def __init__(self, name: str) -> None:
        self.name = name


def test_seed_post_file_matching_no_agent_raises(tmp_path: Any) -> None:
    path = tmp_path / "seeds.csv"
    path.write_text("name,seed_post\nZed,hello\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no seed post for any"):
        FileSeedPostProvider(str(path)).get_seed_posts(
            agents=[_Named("Alice")],  # type: ignore[list-item]
            context=InitializationContext(),
        )


def test_fallback_generates_when_the_file_covers_no_agent(tmp_path: Any) -> None:
    path = tmp_path / "seeds.csv"
    path.write_text("name,seed_post\nZed,hello\n", encoding="utf-8")
    agent = NativeAgent(name="Alice", model=ScriptedLanguageModel(text_response="my seed"))
    posts = FallbackSeedPostProvider(str(path)).get_seed_posts(
        agents=[agent], context=InitializationContext()
    )
    assert posts == {"Alice": "my seed"}


def test_malformed_previous_tweets_names_the_row(tmp_path: Any) -> None:
    path = tmp_path / "seeds.csv"
    path.write_text('name,previous_tweets\nAlice,"[unterminated"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        FileSeedPostProvider(str(path)).get_seed_posts(
            agents=[_Named("Alice")],  # type: ignore[list-item]
            context=InitializationContext(),
        )

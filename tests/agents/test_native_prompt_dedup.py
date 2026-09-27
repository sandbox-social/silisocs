"""NativeAgent's prompt shows each item once: an observation stays in "Recent
observations" until it scrolls out of that window, and only then enters memory.
"""

from __future__ import annotations

from collections import Counter

from silisocs.agents.memory import build_memory_policy
from silisocs.agents.native import NativeAgent
from silisocs.runtime.language_models import NoLanguageModel


def _agent(observation_history: int | None = 10, memory: dict | None = None) -> NativeAgent:
    return NativeAgent(
        name="A",
        model=NoLanguageModel(),
        observation_history=observation_history,
        shared_memories=["seed-1", "seed-2"],
        specific_memories=["seed-3"],
        memory_policy=build_memory_policy(memory) if memory else None,
    )


def _sections(agent: NativeAgent) -> tuple[list[str], list[str]]:
    context = agent._context()
    recent = context.split("Recent observations:\n", 1)[1].split("\n\nMemory:", 1)[0]
    memory = context.split("Memory:\n", 1)[1] if "Memory:\n" in context else ""
    return recent.splitlines(), [line for line in memory.splitlines() if line]


def test_every_item_appears_exactly_once() -> None:
    agent = _agent()
    for idx in range(1, 16):
        agent.observe(f"obs-{idx:02d}")
    recent, memory = _sections(agent)
    assert recent == [f"obs-{idx:02d}" for idx in range(6, 16)]
    assert memory == ["seed-1", "seed-2", "seed-3", *(f"obs-{idx:02d}" for idx in range(1, 6))]
    counts = Counter(recent + memory)
    assert set(counts.values()) == {1}


def test_zero_observation_history_clamps_to_one() -> None:
    agent = _agent(observation_history=0)
    for text in ("a", "b", "c"):
        agent.observe(text)
    assert _sections(agent) == (["c"], ["seed-1", "seed-2", "seed-3", "a", "b"])


def test_fewer_observations_than_the_window_stay_out_of_memory() -> None:
    agent = _agent()
    for text in ("a", "b", "c"):
        agent.observe(text)
    assert _sections(agent) == (["a", "b", "c"], ["seed-1", "seed-2", "seed-3"])


def test_retrieval_still_surfaces_an_older_relevant_memory() -> None:
    agent = _agent(
        observation_history=2,
        memory={"built_in": "retrieval", "params": {"window_count": 1, "retrieved_count": 1}},
    )
    for text in ("apple pie recipe shared", "filler one", "filler two", "filler three"):
        agent.observe(text)
    agent.observe("who wants apple pie")
    recent, memory = _sections(agent)
    assert recent == ["filler three", "who wants apple pie"]
    assert "apple pie recipe shared" in memory
    assert not set(recent) & set(memory)


def test_summarizing_compresses_only_what_left_the_window() -> None:
    agent = _agent(
        observation_history=2,
        memory={
            "built_in": "summarizing",
            "params": {"max_memories": 4, "chunk_size": 2, "render_count": 2},
        },
    )
    for idx in range(8):
        agent.observe(f"o{idx}")
    recent, memory = _sections(agent)
    assert recent == ["o6", "o7"]
    assert memory[0] == "Summary of earlier events:"
    assert not set(recent) & set(memory)


def test_checkpoint_restore_renders_the_same_prompt() -> None:
    agent = _agent()
    for idx in range(15):
        agent.observe(f"obs-{idx}")
    restored = _agent()
    restored.set_state(agent.get_state())
    assert restored._context() == agent._context()
    restored.observe("next")
    agent.observe("next")
    assert restored._context() == agent._context()

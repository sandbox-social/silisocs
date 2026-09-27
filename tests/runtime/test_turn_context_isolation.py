"""A model's per-turn context is per thread/task, shared by every provider for free."""

from __future__ import annotations

import threading
from typing import Any

from silisocs.runtime.language_models import LanguageModel, ScriptedLanguageModel


def test_concurrent_scripted_turns_each_see_their_own_agent() -> None:
    model = ScriptedLanguageModel()
    both_stamped = threading.Barrier(2)
    seen: dict[str, str] = {}

    def turn(agent: str) -> None:
        model.set_runtime_context(agent_name=agent, episode_idx=3, phase="action")
        both_stamped.wait()  # the other turn has overwritten anything shared by now
        seen[agent] = model.meta_data["agent_name"]
        model.clear_runtime_context()

    threads = [threading.Thread(target=turn, args=(name,)) for name in ("Blair", "Devon")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen == {"Blair": "Blair", "Devon": "Devon"}
    assert model.meta_data["agent_name"] == "scripted"  # cleared after the turn


def test_a_custom_provider_gets_the_turn_context_without_overriding_anything() -> None:
    class Minimal(LanguageModel):
        def sample_text(self, prompt: str, **_kwargs: Any) -> str:
            return str(self.runtime_context().get("agent_name"))

    model = Minimal()
    model.set_runtime_context(agent_name="Alex", action_tag="post")
    assert model.sample_text("hi") == "Alex"
    assert model.runtime_context() == {"agent_name": "Alex", "tag": "post"}
    model.clear_runtime_context()
    assert model.runtime_context() == {}

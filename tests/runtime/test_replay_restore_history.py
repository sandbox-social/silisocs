"""Replay restore re-executes each logged action against the history it first saw.

A replay-restored game master's recorder holds the checkpoint's whole record after
``set_state``; replay must rewind it so an action reading its own history
(``count_committed_events``) and the clock (``current_episode``) decides as it did.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from silisocs.environments.backends.base import ActionResult, BackendApp, app_action
from silisocs.runtime.checkpointing.restore import RestoreContext, SocialActionEventReplayRestore
from silisocs.runtime.types import ActionOutput, ToolCall
from tests._game_master import game_master_over


def _vote_replay(label: str, data: Mapping[str, Any]) -> ActionOutput | None:
    return ActionOutput.from_tool_calls([ToolCall("vote", {"choice": data["choice"]})])


class _Ballot(BackendApp):
    """One vote per agent per episode, enforced from the committed history."""

    replay_mapper = staticmethod(_vote_replay)

    def __init__(self, **kwargs: Any) -> None:
        self.votes: list[tuple[int, str, str]] = []

    def name(self) -> str:
        return "ballot"

    def description(self) -> str:
        return "Vote once per episode."

    @app_action
    def vote(self, agent_name: str, choice: str) -> ActionResult:
        """Cast this episode's vote.

        Args:
            agent_name: The acting agent.
            choice: The option voted for.
        """
        episode = self.current_episode()
        if self.count_committed_events(labels={"vote"}, agent=agent_name, since_episode=episode):
            return ActionResult("already voted this episode", committed=False)
        self.votes.append((episode, agent_name, choice))
        return ActionResult(f"{agent_name} voted {choice}", data={"choice": choice})


def _vote(gm: Any, agent: str, choice: str) -> None:
    gm.resolve_action(agent, ActionOutput.from_tool_calls([ToolCall("vote", {"choice": choice})]))


def _action_log(gm: Any, path: Path) -> Path:
    """The run's action log for ``gm``'s committed events (as the runtime writes it)."""
    rows = [{"event_type": "action", "gm_name": gm.name, **event} for event in gm.recorder.state()]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _played_game_master() -> Any:
    gm = game_master_over(_Ballot())
    for episode, ballots in enumerate([("Ada", "x"), ("Ada", "y"), ("Bo", "z")]):
        gm.recorder.set_episode(episode)
        _vote(gm, *ballots)
        _vote(gm, ballots[0], "again")  # refused: already voted this episode
    return gm


def test_replay_restores_a_backend_that_reads_its_own_history(tmp_path: Path) -> None:
    source = _played_game_master()
    assert [vote[1:] for vote in source.backend.votes] == [("Ada", "x"), ("Ada", "y"), ("Bo", "z")]
    checkpoint = source.get_state()
    restored = game_master_over(_Ballot())
    restored.set_state(checkpoint)
    SocialActionEventReplayRestore().restore(
        RestoreContext(
            game_masters=[restored],
            checkpoint_step=3,
            action_events_files=[_action_log(source, tmp_path / "action_events.jsonl")],
        )
    )
    assert restored.backend.votes == source.backend.votes
    assert restored.recorder.state() == checkpoint["committed_events"]


def test_a_replayed_action_the_backend_refuses_fails_the_restore(tmp_path: Path) -> None:
    source = _played_game_master()
    log = _action_log(source, tmp_path / "action_events.jsonl")
    # A row the backend cannot accept again: Ada's second vote in episode 0.
    with log.open("a", encoding="utf-8") as handle:
        row = {"event_type": "action", "gm_name": "gm", "label": "vote", "source_user": "Ada"}
        handle.write(json.dumps({**row, "episode": 0, "data": {"choice": "dup"}}) + "\n")
    restored = game_master_over(_Ballot())
    restored.set_state(source.get_state())
    with pytest.raises(ValueError, match="Replaying 'vote' by 'Ada' \\(episode 0\\) was rejected"):
        SocialActionEventReplayRestore().restore(
            RestoreContext(game_masters=[restored], checkpoint_step=3, action_events_files=[log])
        )

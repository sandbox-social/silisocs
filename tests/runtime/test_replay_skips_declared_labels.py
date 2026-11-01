"""Replay skips the labels each backend layer declares non-replayable, before any mapper."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from silisocs.environments.backends.base import app_action
from silisocs.environments.backends.social.app import SocialBackendApp
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.runtime.checkpointing import register_replay_mapper
from silisocs.runtime.checkpointing.restore import RestoreContext, SocialActionEventReplayRestore
from silisocs.runtime.types import ActionOutput, ToolCall
from tests._game_master import recorded


class _GM:
    def __init__(self, backend: Any, backend_type: str) -> None:
        self.name = "gm"
        # A game master records its backend's actions (replay re-executes through it).
        self.backend = recorded(backend)
        self.backend_type = backend_type
        self.resolved: list[tuple[str, ActionOutput]] = []

    def resolve_action(self, agent_name: str, action: ActionOutput) -> str:
        self.resolved.append((agent_name, action))
        return "ok"


def _write_log(path: Path, labels: list[str]) -> Path:
    rows = [
        {
            "event_type": "action",
            "label": label,
            "source_user": "Ada",
            "episode": 0,
            "gm_name": "gm",
            "data": {"post_text": "hello", "post_id": "1"},
        }
        for label in labels
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_an_old_log_with_recsys_diagnostic_rows_resumes(tmp_path: Path) -> None:
    """Pre-wave-2 runs logged recsys_update_* rows into the action log; they are skipped."""
    app = TwitterLikeApp(db_path=str(tmp_path / "t.db"))
    try:
        gm = _GM(app, "twitter_like")
        labels = [
            "initialize",
            "init_create_user",
            "recsys_init",
            "recsys_update_attempt",
            "recsys_update_skipped",
            "recsys_update_complete",
            "recsys_reinit_after_restore",
            "timeline_retrieval",
            "finish_action_episode",
            "post",
        ]
        SocialActionEventReplayRestore().restore(
            RestoreContext(
                game_masters=[gm],
                action_events_files=[_write_log(tmp_path / "a.jsonl", labels)],
                checkpoint_step=1,
            )
        )
        assert [action.tool_calls[0].name for _, action in gm.resolved] == ["create_tweet"]
    finally:
        app.shutdown()


class _Board(SocialBackendApp):
    non_replayable_labels = frozenset({"peek"})

    def name(self) -> str:
        return "board"

    def description(self) -> str:
        return ""

    @app_action
    def shout(self, agent_name: str, text: str) -> str:
        """Shout."""
        return text


def test_a_strict_custom_mapper_never_sees_base_bookkeeping_rows(tmp_path: Path) -> None:
    seen: list[str] = []

    def _strict(label: str, data: Mapping[str, Any]) -> ActionOutput:
        seen.append(label)
        if label != "shout":
            raise ValueError(f"unknown label {label}")
        return ActionOutput.from_tool_calls([ToolCall("shout", {"text": data["post_text"]})])

    register_replay_mapper("strict_board", _strict)
    gm = _GM(_Board(), "strict_board")
    labels = ["initialize", "recsys_update_skipped", "finish_action_episode", "peek", "shout"]
    SocialActionEventReplayRestore().restore(
        RestoreContext(
            game_masters=[gm],
            action_events_files=[_write_log(tmp_path / "a.jsonl", labels)],
            checkpoint_step=1,
        )
    )
    assert seen == ["shout"]
    assert _Board.replay_skipped_labels() >= {"peek", "initialize", "finish_action_episode"}


def test_an_unknown_label_still_reaches_the_mapper(tmp_path: Path) -> None:
    app = TwitterLikeApp(db_path=str(tmp_path / "t.db"))
    try:
        with pytest.raises(ValueError, match="Unknown microblog action event label"):
            SocialActionEventReplayRestore().restore(
                RestoreContext(
                    game_masters=[_GM(app, "twitter_like")],
                    action_events_files=[_write_log(tmp_path / "a.jsonl", ["teleport"])],
                    checkpoint_step=1,
                )
            )
    finally:
        app.shutdown()

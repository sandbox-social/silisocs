"""Backend checkpoint, episode-stamping and logging primitives.

A backend implements only its own ``get_state``/``set_state``; the committed-events
mirror and the episode clock belong to the game master's recorder, which the public
``log_event`` seam reports to.
"""

from __future__ import annotations

from typing import Any

import pytest

from silisocs.environments.backends.base import (
    COMMITTED_EVENTS_KEY,
    BackendApp,
    EventRecorder,
    app_action,
)
from silisocs.environments.backends.social.app import PlatformBackedSocialApp
from silisocs.environments.backends.sqlite_state import SQLITE_SNAPSHOT_KEY
from silisocs.environments.backends.twitter_like.engine import TwitterLikePlatform
from silisocs.environments.gm.game_master import ComponentGameMaster
from tests._game_master import game_master_over, recorded


class _Logger:
    def __init__(self) -> None:
        self.episode_idx: int | None = 0
        self.rows: list[dict[str, Any]] = []

    def log(self, row: dict[str, Any]) -> None:
        self.rows.append(row)


class _Counter(BackendApp):
    provides_checkpoint_state = True

    def __init__(self) -> None:
        super().__init__()
        self.total = 0
        self.seen_during_restore: list[dict[str, Any]] = []

    def name(self) -> str:
        return "counter"

    def description(self) -> str:
        return ""

    @app_action
    def add(self, agent_name: str, amount: int) -> str:
        """Add to the total.

        Args:
            agent_name: Actor.
            amount: How much.
        """
        self.total += amount
        return "ok"

    def get_state(self) -> dict[str, Any]:
        return {"total": self.total}

    def set_state(self, state: dict[str, Any]) -> None:
        self.seen_during_restore = list(self.iter_committed_events())
        self.total = int(state["total"])


def _counter_with_history(cls: type[_Counter] = _Counter) -> _Counter:
    app = recorded(cls(), action_logger=_Logger())
    app.recorder.set_episode(1)
    app.invoke_action_detailed("add", {"agent_name": "Alice", "amount": 2})
    app.recorder.set_episode(2)
    app.invoke_action_detailed("add", {"agent_name": "Bob", "amount": 3})
    return app


def test_checkpoint_state_carries_the_mirror_beside_the_backend_state() -> None:
    app = _counter_with_history()
    assert app.get_state() == {"total": 5}  # the backend's own state only
    payload = game_master_over(app).get_state()
    assert payload["backend"]["state"] == {"total": 5}
    assert [event["episode"] for event in payload[COMMITTED_EVENTS_KEY]] == [1, 2]

    restored = _Counter()
    game_master_over(restored).set_state(payload)
    assert restored.total == 5
    assert list(restored.iter_committed_events()) == list(app.iter_committed_events())
    # The mirror is already restored while set_state runs (replaying backends read it).
    assert restored.seen_during_restore == list(app.iter_committed_events())


def test_a_checkpoint_written_before_the_wrapper_restores() -> None:
    # Older checkpoints kept the mirror inside the backend's state under the same key;
    # the game master restores it to its recorder and hands the backend only its own.
    received: list[dict[str, Any]] = []

    class _Recording(_Counter):
        def set_state(self, state: dict[str, Any]) -> None:
            received.append(dict(state))
            super().set_state(state)

    legacy = {
        "total": 7,
        "committed_events": [
            {"label": "add", "source_user": "Alice", "episode": 3, "data": {"amount": 7}}
        ],
    }
    restored = _Recording()
    game_master_over(restored).set_state({"backend": {"backend_type": "custom", "state": legacy}})
    assert restored.total == 7
    assert received == [{"total": 7}]
    assert restored.count_committed_events(since_episode=3) == 1


def test_actions_refired_during_restore_leave_the_mirror_exact() -> None:
    class _Replaying(_Counter):
        def set_state(self, state: dict[str, Any]) -> None:
            for event in list(self.iter_committed_events()):
                with self.replaying(event["episode"]):
                    self.invoke_action_detailed("add", {"agent_name": "x", "amount": 1})
            self.total = int(state["total"])

    payload = game_master_over(_counter_with_history(_Replaying)).get_state()
    logger = _Logger()
    restored = game_master_over(recorded(_Replaying(), action_logger=logger))
    restored.set_state(payload)
    assert restored.get_state()[COMMITTED_EVENTS_KEY] == payload[COMMITTED_EVENTS_KEY]
    assert restored.backend.total == 5
    assert logger.rows == []  # replay never re-logs


def test_set_episode_stamps_every_logger_the_recorder_has() -> None:
    app = _Counter()
    assert app.episode_index is None
    assert app.current_episode() == 0
    action, exposure = _Logger(), _Logger()
    recorder = EventRecorder(action_logger=action, exposure_logger=exposure)
    recorder.attach(app)
    assert app.episode_index == 0  # the clock starts at episode 0 (setup rows)
    recorder.set_episode(4)  # harness_logger unset: skipped, not an error
    assert app.episode_index == 4
    assert app.current_episode() == 4
    assert action.episode_idx == 4
    assert exposure.episode_idx == 4


def test_log_event_is_the_public_commit_seam() -> None:
    logger = _Logger()
    app = recorded(_Counter(), action_logger=logger)
    app.recorder.set_episode(6)
    app.log_event("system", "seed", {"n": 1})
    assert logger.rows == [{"source_user": "system", "label": "seed", "data": {"n": 1}}]
    assert [event["episode"] for event in app.iter_committed_events()] == [6]


class _Forum(PlatformBackedSocialApp):
    """A custom platform-backed backend: declares its engine and one extra attribute."""

    platform_class = TwitterLikePlatform

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.topic = "general"
        super().__init__()

    def name(self) -> str:
        return "forum"

    def description(self) -> str:
        return ""

    def _extra_state(self) -> dict[str, Any]:
        return {"topic": self.topic}

    def _apply_extra_state(self, state: Any) -> None:
        self.topic = str(state["topic"])


def test_a_custom_platform_backend_inherits_the_sqlite_lifecycle(tmp_path: Any) -> None:
    src = _Forum(str(tmp_path / "nested" / "src.db"))  # the directory is created for it
    assert src.provides_checkpoint_state and src.supports_checkpoint_branching
    recorded(src, action_logger=_Logger())
    src._create_accounts(["Alice"], {})
    src.topic = "news"
    payload = src.get_state()
    events = src.recorder.state()
    src.shutdown()
    assert set(payload) == {SQLITE_SNAPSHOT_KEY, "user_mapping", "topic"}

    dst = recorded(_Forum(str(tmp_path / "dst.db")))
    dst.recorder.restore(events)
    dst.set_state(payload)
    assert dst.topic == "news"
    assert dst._get_username("Alice") == payload["user_mapping"]["Alice"]
    assert dst._platform.get_user_id(dst._get_username("Alice")) is not None
    assert dst.count_committed_events(labels=["init_create_user"]) == 1
    dst.shutdown()
    dst.shutdown()  # idempotent


class _NaturalForum(_Forum):
    """The natural ordering: ``super().__init__()`` FIRST, then ``db_path``."""

    def __init__(self, db_path: str) -> None:
        PlatformBackedSocialApp.__init__(self)
        self.db_path = db_path
        self.topic = "general"


def test_the_platform_opens_lazily_so_db_path_may_follow_super_init(
    tmp_path: Any, monkeypatch: Any
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    app = _NaturalForum(str(tmp_path / "run" / "forum.db"))
    recorded(app, action_logger=_Logger())
    app._create_accounts(["Alice"], {})
    payload = app.get_state()
    app.shutdown()
    assert (tmp_path / "run" / "forum.db").is_file()
    assert list(cwd.iterdir()) == []  # no stray database from a premature open
    assert payload["user_mapping"] == {"Alice": app._get_username("Alice")}

    unused = _NaturalForum(str(tmp_path / "unused.db"))
    unused.shutdown()  # never opens an engine it did not use
    assert not (tmp_path / "unused.db").exists()

    missing = _NaturalForum("")
    with pytest.raises(ValueError, match="no db_path"):
        missing._create_accounts(["Bob"], {})


def test_a_platform_backend_without_platform_class_says_what_to_declare() -> None:
    class _Bare(PlatformBackedSocialApp):
        def name(self) -> str:
            return "bare"

        def description(self) -> str:
            return ""

    with pytest.raises(NotImplementedError, match="declares no platform_class"):
        _Bare().get_state()


def _messaging_gm(tmp_path: Any) -> ComponentGameMaster:
    return ComponentGameMaster(
        name="g",
        backend_config={"backend_type": "messaging", "output_dir": str(tmp_path)},
        components={
            "initialize": {"built_in": "none"},
            "next_acting": {"built_in": "fixed_order"},
            "action_prompt": {"built_in": "default"},
            "observe": {"built_in": "app_observation"},
            "resolve": {"built_in": "generic_action"},
            "update": {"built_in": "none"},
        },
        action_mode="generic",
    )


def test_game_master_checkpoints_the_backend_through_the_wrapper(tmp_path: Any) -> None:
    gm = _messaging_gm(tmp_path / "a")
    gm.recorder.set_episode(2)
    gm.backend.log_event("Alice", "note", {"x": 1})
    saved = gm.get_state()
    assert saved[COMMITTED_EVENTS_KEY][0]["episode"] == 2
    assert COMMITTED_EVENTS_KEY not in saved["backend"]["state"]

    fresh = _messaging_gm(tmp_path / "b")
    fresh.set_state(saved)
    assert list(fresh.backend.iter_committed_events()) == list(gm.backend.iter_committed_events())

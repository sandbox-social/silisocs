"""Mastodon checkpoint: the committed-events mirror is the replayable state.

The game master checkpoints the mirror beside the backend's ``get_state`` (no
action-log re-read, so no flush race and no O(n^2) file scans), and ``set_state``
replays it without writing the replayed rows to ``action_events.jsonl`` again — so repeated resumes never compound
duplicate rows. Every state-changing label replays, and a ``post_status`` keeps
its visibility / reply target. Runs in dry-run mode: no server is touched.
"""

from __future__ import annotations

import json
from pathlib import Path

from silisocs.environments.backends.mastodon.apps import SocialNetworkApp
from silisocs.runtime.io import EventLogger
from silisocs.runtime.io.jsonl import flush_jsonl_writers
from tests._game_master import game_master_over, recorded


def _app(log_path: Path) -> SocialNetworkApp:
    logger = EventLogger("action", str(log_path))
    logger.episode_idx = 0
    app = recorded(SocialNetworkApp(perform_operations=False), action_logger=logger)
    app.set_user_mapping({"Alice Smith": "user0001", "Bob Jones": "user0002"})
    return app


def _rows(log_path: Path) -> list[dict]:
    flush_jsonl_writers()
    return [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]


def test_resume_replays_history_without_rewriting_the_action_log(tmp_path) -> None:
    log_path = tmp_path / "action_events.jsonl"
    src = _app(log_path)
    src.post_toot("Alice Smith", "hello")
    src.follow_user("Bob Jones", "Alice Smith")
    state = game_master_over(src, backend_type="mastodon").get_state()
    rows_before = len(_rows(log_path))

    # Resume twice into the same output file (auto_resume): no new rows appear.
    for _ in range(2):
        dst = _app(log_path)
        gm = game_master_over(dst, backend_type="mastodon")
        gm.set_state(state)
        assert list(dst.iter_committed_events()) == list(src.iter_committed_events())
        state = gm.get_state()
    assert len(_rows(log_path)) == rows_before


def test_replay_covers_every_state_changing_label(tmp_path) -> None:
    src = _app(tmp_path / "a.jsonl")
    src.post_status("Alice Smith", "secret", visibility="direct", spoiler_text="cw")
    src.block_user("Alice Smith", "Bob Jones")
    src.mute_account("Bob Jones", "Alice Smith", notifications=True, duration=60)
    src.send_direct_message("Alice Smith", "Bob Jones", "hi")

    replayed: list[tuple[str, dict]] = []
    dst = _app(tmp_path / "b.jsonl")
    original = dst.invoke_action_detailed

    def _record(name: str, args: dict) -> tuple[bool, str]:
        replayed.append((name, dict(args)))
        return original(name, args)

    dst.invoke_action_detailed = _record  # type: ignore[method-assign,assignment]
    state = game_master_over(src, backend_type="mastodon").get_state()
    game_master_over(dst, backend_type="mastodon").set_state(state)

    names = [name for name, _ in replayed]
    assert names == ["post_status", "block_user", "mute_account", "send_direct_message"]
    post_args = replayed[0][1]
    # A direct post must not come back public.
    assert post_args["visibility"] == "direct" and post_args["spoiler_text"] == "cw"
    assert replayed[2][1]["notifications"] is True and replayed[2][1]["duration"] == 60

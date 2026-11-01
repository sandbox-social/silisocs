"""Regression tests for the Mastodon backend (dry-run / fake ops; no server)."""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from silisocs.environments.backends.base import ActionResult
from silisocs.environments.backends.mastodon.apps import SocialNetworkApp
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from tests._game_master import recorded


def _app(**kwargs: Any) -> SocialNetworkApp:
    app = recorded(SocialNetworkApp(perform_operations=False, **kwargs))
    app.set_user_mapping({"Alice Smith": "user0001", "Alice Jones": "user0002", "Bob": "user0003"})
    return app


def test_colliding_names_raise_and_shared_first_names_are_ambiguous() -> None:
    app = _app()
    assert app.public_get_username("Alice Smith") == "user0001"
    with pytest.raises(ValueError, match="ambiguous"):
        app.public_get_username("Alice")
    with pytest.raises(ValueError, match="collide"):
        app.set_user_mapping({"Mary Ann": "user0001", "MaryAnn": "user0002"})


def test_acting_on_yourself_is_not_a_commit() -> None:
    committed, _ = _app().invoke_action_detailed(
        "follow_user", {"agent_name": "Bob", "target_user": "Bob"}
    )
    assert committed is False


def test_existing_relationship_is_a_live_noop() -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("follow must not run when already following")

    app = _app()
    app.perform_operations = True
    app._mastodon_ops = SimpleNamespace(
        relationship=lambda _u, _t: {"following": True}, follow=_boom
    )
    result = app.follow_user("Bob", "Alice Smith")
    assert isinstance(result, ActionResult) and result.committed is False


def test_failed_reply_is_rejected_not_reposted_as_a_new_toot() -> None:
    posts: list[dict] = []

    def _post_status(**kwargs: Any) -> None:
        posts.append(kwargs)
        raise RuntimeError("parent not found")

    app = _app()
    app.perform_operations = True
    app._mastodon_ops = SimpleNamespace(post_status=_post_status)
    committed, message = app.invoke_action_detailed(
        "reply_to_toot", {"agent_name": "Bob", "status": "hi", "in_reply_to_id": 9}
    )
    assert committed is False and "parent not found" in message
    assert len(posts) == 1  # no fallback root post
    assert app.count_committed_events() == 0


def test_own_timeline_is_text() -> None:
    committed, message = _app().invoke_action_detailed(
        "get_own_timeline", {"agent_name": "Bob", "limit": 5}
    )
    assert committed is True and message.startswith("Own Mastodon Timeline:")


def test_custom_mode_accepts_canonical_names_and_counts_real_errors() -> None:
    metrics = SimMetricsCollector.reset()
    app = _app()
    for action in ("like_toot", "boost_toot", "reply_to_toot"):
        result = app.parse_and_resolve_action(
            "Bob", {"action_type": action, "target_id": "12", "content": "x"}
        )
        assert "Unknown action type" not in str(result)
    assert "not a valid" in str(
        app.parse_and_resolve_action("Bob", {"action_type": "like", "target_id": "abc"})
    )
    app.like_toot = lambda *_a, **_k: (_ for _ in ()).throw(KeyError("bug"))  # type: ignore[method-assign]
    result = app.parse_and_resolve_action("Bob", {"action_type": "like", "target_id": "1"})
    assert isinstance(result, ActionResult)
    assert result.committed is False
    assert metrics.counter("backend_action_errors") == 1


def test_media_attachments_are_confined_to_the_media_dir(tmp_path: Path) -> None:
    (tmp_path / "cat.png").write_bytes(b"png")
    disabled = _app()
    assert not disabled.invoke_action_detailed(
        "post_toot", {"agent_name": "Bob", "status": "x", "media_links": ["cat.png"]}
    )[0]
    enabled = _app(media_dir=str(tmp_path))
    for bad in ("../secret.txt", "/etc/passwd", "https://example.com/a.png"):
        assert not enabled.invoke_action_detailed(
            "post_toot", {"agent_name": "Bob", "status": "x", "media_links": [bad]}
        )[0]
    assert enabled.invoke_action_detailed(
        "post_toot", {"agent_name": "Bob", "status": "x", "media_links": ["cat.png"]}
    )[0]


def test_mastodon_logger_is_plain_stdlib() -> None:
    """No import-time handlers, no loguru ``diagnose`` printing secrets in tracebacks."""
    from silisocs.environments.backends.mastodon.logging_config import logger

    assert isinstance(logger, logging.Logger)
    assert logger.handlers == []


def test_env_file_is_private(tmp_path: Path) -> None:
    create_env_file = pytest.importorskip(
        "silisocs.environments.backends.mastodon.mastodon_ops.create_env_file"
    )
    env_path = tmp_path / ".env"
    create_env_file.update_env_file(env_path, {"MASTODON_CLIENT_SECRET": "s3cret"}, False)
    assert stat.S_IMODE(os.stat(env_path).st_mode) == 0o600
    assert "MASTODON_CLIENT_SECRET=s3cret" in env_path.read_text()

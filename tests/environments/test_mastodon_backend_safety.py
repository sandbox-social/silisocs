"""Safety checks for the Mastodon backend integration."""

from __future__ import annotations

import builtins
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from silisocs.environments.backends.base import ActionResult
from silisocs.environments.backends.mastodon import apps as mastodon_apps
from silisocs.environments.backends.mastodon.apps import SocialNetworkApp
from silisocs.runtime.telemetry.collector import SimMetricsCollector
from tests._game_master import recorded


def _rejected(result: object) -> str:
    """Unwrap a failure/no-op return: it must be a typed non-committed result.

    A plain-string return would be auto-logged as a COMMITTED row by the
    invocation layer, so failure branches must return
    ``ActionResult(committed=False)``.
    """
    assert isinstance(result, ActionResult), f"expected ActionResult, got {result!r}"
    assert result.committed is False
    return result.message


def test_mastodon_dry_run_init_does_not_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Constructing the Mastodon backend in dry-run mode must be non-interactive."""
    monkeypatch.setattr(
        mastodon_apps,
        "_load_mastodon_ops",
        lambda: (_ for _ in ()).throw(AssertionError("mastodon ops imported")),
    )
    monkeypatch.setattr(
        builtins,
        "input",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("input called")),
    )

    app = SocialNetworkApp(perform_operations=False)

    assert app.perform_operations is False


def test_packaged_mastodon_config_defaults_to_dry_run() -> None:
    """Packaged Mastodon config should not mutate a server by default."""
    config_path = Path(__file__).parents[2] / "src" / "silisocs" / "conf" / "env" / "mastodon.yaml"

    cfg = yaml.safe_load(config_path.read_text())
    params = cfg["gm"]["backend"]["params"]

    assert params["perform_operations"] is False
    assert params["reset_server_on_setup"] is False


def test_mastodon_live_mode_imports_backend_ops_module_or_install_hint() -> None:
    """Live mode should import Mastodon ops or fail with an optional-extra hint."""
    try:
        app = SocialNetworkApp(perform_operations=True)
    except RuntimeError as exc:
        assert "silisocs[mastodon]" in str(exc)
    else:
        assert app._mastodon_ops is not None
        assert app._mastodon_ops.__name__.endswith(".mastodon_ops")


def test_mastodon_live_mode_optional_extra_error_is_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing optional dependencies should mention the Mastodon extra."""

    def missing_extra() -> None:
        raise RuntimeError(mastodon_apps._MASTODON_EXTRA_INSTALL_HINT)

    monkeypatch.setattr(mastodon_apps, "_load_mastodon_ops", missing_extra)

    with pytest.raises(RuntimeError, match=r"silisocs\[mastodon\]"):
        SocialNetworkApp(perform_operations=True)


def test_mastodon_user_mapping_does_not_clear_server_without_reset_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mappings should not clear a live Mastodon server without explicit reset opt-in."""
    ops = SimpleNamespace(
        check_env=lambda: (_ for _ in ()).throw(AssertionError("check_env called")),
        clear_mastodon_server=lambda _count: (_ for _ in ()).throw(AssertionError("clear called")),
    )
    app = SocialNetworkApp(perform_operations=False)
    app.perform_operations = True
    app._mastodon_ops = ops

    app.set_user_mapping({"Alice": "user0001"})

    assert app.get_user_mapping() == {"Alice": "user0001"}


def test_mastodon_user_mapping_clears_server_only_with_reset_flag() -> None:
    """The destructive Mastodon reset path should require a separate explicit flag."""
    calls: list[tuple[str, int | None]] = []
    ops = SimpleNamespace(
        check_env=lambda: calls.append(("check_env", None)),
        clear_mastodon_server=lambda count: calls.append(("clear", count)),
    )
    app = SocialNetworkApp(perform_operations=False, reset_server_on_setup=True)
    app.perform_operations = True
    app._mastodon_ops = ops

    app.set_user_mapping({"Alice Smith": "user0001", "Bob Jones": "user0002"})

    # Exactly the run's accounts are reset — never one more.
    assert calls == [("check_env", None), ("clear", 2)]


def test_mastodon_actions_tolerate_missing_action_logger() -> None:
    """Dry-run Mastodon actions work when the recorder writes no action log."""
    app = recorded(SocialNetworkApp(perform_operations=False))
    app.set_user_mapping(
        {
            "AliceSmith": "user0001",
            "BobJones": "user0002",
        }
    )

    result = app.follow_user("Alice Smith", "Bob Jones")

    assert "followed" in result


def test_mastodon_action_logger_accepts_runtime_positional_events() -> None:
    """Mastodon logging should match the shared social backend logger contract."""

    class Logger:
        def __init__(self) -> None:
            self.events: list[dict] = []

        def log(self, event: dict) -> None:
            self.events.append(event)

    logger = Logger()
    app = recorded(SocialNetworkApp(perform_operations=False), action_logger=logger)

    app._log_action_event("system", "initialize", {"num_users": 2})

    assert logger.events == [
        {"source_user": "system", "label": "initialize", "data": {"num_users": 2}}
    ]


def test_mastodon_display_name_lookup_supports_single_and_two_token_names() -> None:
    """Mastodon actions should accept full display names and generated single-token names."""
    app = recorded(SocialNetworkApp(perform_operations=False))
    app.set_user_mapping(
        {
            "Alice Smith": "user0001",
            "Bob Jones": "user0002",
            "user_1": "user0003",
        }
    )

    assert app.public_get_username("Alice Smith") == "user0001"
    assert app.public_get_username("AliceSmith") == "user0001"
    assert app.public_get_username("Alice") == "user0001"
    assert app.public_get_username("user_1") == "user0003"
    assert "followed" in app.follow_user("Alice Smith", "Bob Jones")
    assert "posted a toot" in app.post_toot("user_1", "hello")
    assert "liked post" in app.like_toot("user_1", "123")
    assert "boosted post" in app.boost_toot("user_1", "123")


def test_mastodon_already_liked_or_boosted_noop_logs_no_event() -> None:
    """An already-liked/boosted toot is a no-op and must NOT log an action row.

    get_state embeds the logged action history and set_state replays it on restore,
    so a redundant like/boost row would be re-issued — the committed-only contract.
    """

    class Logger:
        def __init__(self) -> None:
            self.events: list[dict] = []

        def log(self, event: dict) -> None:
            self.events.append(event)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("real like/boost op must not run on an already-done no-op")

    logger = Logger()
    ops = SimpleNamespace(
        like_check=lambda _u, _t: True,  # already liked
        boost_check=lambda _u, _t: True,  # already boosted
        like_toot=_boom,
        boost_toot=_boom,
    )
    app = recorded(SocialNetworkApp(perform_operations=False), action_logger=logger)
    app.set_user_mapping({"user_1": "user0003"})
    app.perform_operations = True
    app._mastodon_ops = ops

    like_msg = _rejected(app.like_toot("user_1", "123"))
    boost_msg = _rejected(app.boost_toot("user_1", "123"))

    assert "previously liked" in like_msg
    assert "previously boosted" in boost_msg
    assert logger.events == []  # neither no-op logged a row


def test_mastodon_failed_live_op_leaves_no_committed_row() -> None:
    """A raising live Mastodon op is never a committed action.

    A transport/server failure is not the agent's mistake: it is counted as an
    unexpected backend error (and still leaves no committed row), while a
    request the server refused as invalid is a plain rejection.
    """
    metrics = SimMetricsCollector.reset()

    class Logger:
        def __init__(self) -> None:
            self.events: list[dict] = []

        def log(self, event: dict) -> None:
            self.events.append(event)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("server unreachable")

    logger = Logger()
    ops = SimpleNamespace(
        relationship=lambda _u, _t: {},  # not yet following/blocking
        follow=_boom,
        block_user=_boom,
        update_bio=_boom,
    )
    app = recorded(SocialNetworkApp(perform_operations=False), action_logger=logger)
    app.set_user_mapping({"Alice Smith": "user0001", "Bob Jones": "user0002"})
    app.perform_operations = True
    app._mastodon_ops = ops

    for action, payload in (
        ("follow_user", {"agent_name": "Alice Smith", "target_user": "Bob Jones"}),
        ("block_user", {"agent_name": "Alice Smith", "target_user": "Bob Jones"}),
        ("update_profile", {"agent_name": "Alice Smith", "bio": "new bio"}),
    ):
        committed, message = app.invoke_action_detailed(action, payload)
        assert committed is False, action
        assert "server unreachable" in message, action
    assert metrics.counter("backend_action_errors") == 3
    assert logger.events == []
    assert app.count_committed_events() == 0

    # A refused request (unknown account) is a rejection: not counted.
    class NotFoundError(Exception):
        pass

    def _missing(*_args: object, **_kwargs: object) -> None:
        raise NotFoundError("no such account")

    app._mastodon_ops = SimpleNamespace(
        REJECTED_ERRORS=(NotFoundError,), relationship=lambda _u, _t: {}, follow=_missing
    )
    committed, message = app.invoke_action_detailed(
        "follow_user", {"agent_name": "Alice Smith", "target_user": "Bob Jones"}
    )
    assert committed is False and "Error trying to follow" in message
    assert metrics.counter("backend_action_errors") == 3


class _EventLogger:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def log(self, event: dict) -> None:
        self.events.append(event)


def _live_app(ops: SimpleNamespace, logger: _EventLogger) -> SocialNetworkApp:
    """A Mastodon app in live mode with fake ops (no real server involved)."""
    app = recorded(SocialNetworkApp(perform_operations=False), action_logger=logger)
    app.set_user_mapping({"Alice Smith": "user0001", "Bob Jones": "user0002"})
    app.perform_operations = True
    app._mastodon_ops = ops
    return app


def test_mastodon_failed_profile_read_leaves_no_committed_row() -> None:
    """A failed live profile read must not log fabricated bio text as committed."""

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("rate limited")

    logger = _EventLogger()
    app = _live_app(SimpleNamespace(read_bio=_boom), logger)

    committed, message = app.invoke_action_detailed(
        "read_profile", {"agent_name": "Alice Smith", "target_user": "Bob Jones"}
    )

    assert committed is False
    assert "rate limited" in message
    assert logger.events == []
    assert app.count_committed_events() == 0


def test_mastodon_partial_delete_commits_only_what_was_deleted() -> None:
    """N-1 real server-side deletions must not be reported as fully uncommitted."""
    from silisocs.environments.backends.mastodon.errors import PartialDeletionError

    def _partial(*_args: object, **_kwargs: object) -> None:
        raise PartialDeletionError(deleted=[11, 12], failed=[13])

    logger = _EventLogger()
    app = _live_app(SimpleNamespace(delete_posts=_partial), logger)

    committed, message = app.invoke_action_detailed(
        "delete_posts", {"agent_name": "Alice Smith", "post_ids": [11, 12, 13]}
    )

    assert committed is True
    assert "deleted 2 post(s)" in message
    assert "1 failed" in message
    [event] = logger.events
    assert event["label"] == "delete_posts"
    assert event["data"]["post_ids"] == ["11", "12"]
    assert event["data"]["failed_post_ids"] == ["13"]
    assert app.count_committed_events(labels=["delete_posts"]) == 1


def test_mastodon_total_delete_failure_stays_uncommitted() -> None:
    from silisocs.environments.backends.mastodon.errors import PartialDeletionError

    def _total(*_args: object, **_kwargs: object) -> None:
        raise PartialDeletionError(deleted=[], failed=[11])

    logger = _EventLogger()
    app = _live_app(SimpleNamespace(delete_posts=_total), logger)

    committed, _message = app.invoke_action_detailed(
        "delete_posts", {"agent_name": "Alice Smith", "post_ids": [11]}
    )

    assert committed is False
    assert logger.events == []
    assert app.count_committed_events() == 0

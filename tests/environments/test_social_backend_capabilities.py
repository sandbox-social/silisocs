"""Social capabilities are declared by the backend class, never looked up by name.

Custom verbs, the post action, accounts, recommenders, the committed-text filter,
and the custom-mode resolve default all come from what the backend declares.
"""

from __future__ import annotations

import logging
import re
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from silisocs.environments.backends.base import ActionResult, BackendApp, app_action
from silisocs.environments.backends.factory import create_backend_app
from silisocs.environments.backends.mastodon.apps import SocialNetworkApp
from silisocs.environments.backends.messaging.app import MessagingApp
from silisocs.environments.backends.reddit_like.app import RedditLikeApp
from silisocs.environments.backends.social.app import CustomVerb, SocialBackendApp
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.gm.components.resolve import GenericActionResolveComponent
from silisocs.environments.gm.components.social_media.resolve import ParsedActionResolveComponent
from silisocs.environments.gm.components.social_media.update import (
    SocialRecommendationUpdateComponent,
)
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.runtime.types import ACTION_FORMAT_KEY, ActionFormat, ActionOutput, ToolCall
from tests._game_master import recorded


class _Logger:
    episode_idx = 0

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log(self, row: dict[str, Any]) -> None:
        self.rows.append(dict(row))


@pytest.fixture
def twitter(tmp_path: Any) -> Any:
    app = recorded(TwitterLikeApp(db_path=str(tmp_path / "tw.db")))
    app.setup_social_state(agent_names=["Alice", "Bob"], following_graph={})
    app.recorder.action_logger = _Logger()
    yield app
    app.shutdown()


# --------------------------------------------------------------------------- #
# Custom verbs
# --------------------------------------------------------------------------- #


class _Shouter(SocialBackendApp):
    """A minimal social backend: one action, two verbs, nothing else written."""

    def name(self) -> str:
        return "shouter"

    def description(self) -> str:
        return "Shout at things."

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        shout = CustomVerb("shout", lambda content, _target: {"text": content})
        poke = CustomVerb("poke", lambda _content, target: {"thing_id": target}, needs_target=True)
        return {"post": shout, "yell": shout, "poke": poke}

    @app_action
    def shout(self, agent_name: str, text: str) -> str:
        """Shout."""
        return f"{agent_name} shouts {text}"

    @app_action
    def poke(self, agent_name: str, thing_id: int) -> str:
        """Poke a thing."""
        return f"{agent_name} pokes {thing_id!r}"


def test_declared_verbs_drive_dispatch_aliases_and_targets() -> None:
    app = recorded(_Shouter(), action_logger=_Logger())
    result = app.parse_and_resolve_action("Ada", {"action_type": "YELL", "content": "hi"})
    assert isinstance(result, ActionResult) and result.committed
    assert result.message == "Ada shouts hi"
    # The action's own name reaches its verb too; the target is coerced to int (repr 7).
    assert app.parse_and_resolve_action("Ada", {"action_type": "poke", "target_id": "7"}) == (
        ActionResult("Ada pokes 7", committed=True)
    )
    assert sorted(map(sorted, app.action_aliases())) == [["poke"], ["post", "shout", "yell"]]
    assert app.verb_needs_target("poke") and not app.verb_needs_target("yell")
    assert not app.verb_needs_target("nonexistent")
    # Committed through the invoke path: auto-logged once each.
    assert [row["label"] for row in app.recorder.action_logger.rows] == ["shout", "poke"]


def test_a_target_verb_without_a_numeric_target_is_an_invalid_target() -> None:
    result = _Shouter().parse_and_resolve_action("Ada", {"action_type": "poke", "target_id": "x"})
    assert isinstance(result, ActionResult) and not result.committed
    assert "not a valid numeric id" in result.message


def test_unknown_verb_and_finish_tokens() -> None:
    app = _Shouter()
    unknown = app.parse_and_resolve_action("Ada", {"action_type": "dance"})
    assert isinstance(unknown, ActionResult) and not unknown.committed
    assert "Unknown action type: dance" in unknown.message
    assert app.parse_and_resolve_action("Ada", {"action_type": "FINISHED"}) == (
        "Finished action episode"
    )


def test_a_backend_without_verbs_has_no_custom_mode() -> None:
    class _Quiet(SocialBackendApp):
        def name(self) -> str:
            return "quiet"

        def description(self) -> str:
            return ""

    app = _Quiet()
    assert app.action_aliases() == []
    with pytest.raises(NotImplementedError, match="declares no 'post' custom verb"):
        app.post_action("Ada", "hello")


def test_twitter_custom_post_logs_exactly_the_direct_action_row(twitter: Any) -> None:
    twitter.parse_and_resolve_action("Alice", {"action_type": "post", "content": "via verb"})
    twitter.create_tweet("Alice", "direct")
    rows = twitter.recorder.action_logger.rows
    assert [(row["label"], sorted(row["data"])) for row in rows] == [
        ("post", ["post_id", "post_text"]),
        ("post", ["post_id", "post_text"]),
    ]


def test_custom_verbs_honor_the_backends_action_filter(twitter: Any) -> None:
    twitter.set_action_filters(enabled_actions=["create_tweet", "FINISHED"])
    blocked = twitter.parse_and_resolve_action("Alice", {"action_type": "like", "target_id": "1"})
    assert isinstance(blocked, ActionResult) and not blocked.committed
    # Spoken in the agent's verb, not the backend method it maps to.
    assert blocked.message == "'like' is not enabled on this platform."
    assert "like_tweet" not in blocked.message


def test_a_configured_alias_of_a_verbs_action_reaches_the_verb(twitter: Any) -> None:
    twitter.set_action_aliases({"create_tweet": "tweet"})
    result = twitter.parse_and_resolve_action("Alice", {"action_type": "tweet", "content": "x"})
    assert isinstance(result, ActionResult) and result.committed


def test_alias_groups_hold_only_true_synonyms(tmp_path: Any) -> None:
    """Verbs sharing one CustomVerb are synonyms; verbs sharing only an action are not."""
    groups = {frozenset(group) for group in RedditLikeApp.__new__(RedditLikeApp).action_aliases()}
    assert frozenset({"create_comment", "comment", "reply"}) in groups
    # upvote (a post) and upvote_comment both perform action ``upvote``: kept apart,
    # and the action's name joins neither.
    assert frozenset({"upvote"}) in groups and frozenset({"upvote_comment"}) in groups
    twitter_groups = {
        frozenset(g) for g in TwitterLikeApp(db_path=str(tmp_path / "t.db")).action_aliases()
    }
    assert frozenset({"repost_tweet", "repost", "retweet", "boost"}) in twitter_groups
    assert frozenset({"create_tweet", "post"}) in twitter_groups


@pytest.mark.parametrize(
    ("excluded", "blocked", "allowed"),
    [("upvote_comment", "upvote_comment", "upvote"), ("upvote", "upvote", "upvote_comment")],
)
def test_reddit_flow_filter_on_one_vote_verb_leaves_the_other(
    tmp_path: Any, excluded: str, blocked: str, allowed: str
) -> None:
    app = RedditLikeApp(db_path=str(tmp_path / "r.db"))
    try:
        component = ParsedActionResolveComponent(
            backend=app, flow_action_filters={"default": {"excluded_actions": [excluded]}}
        )
        assert not component.action_allowed("Ada", blocked)
        assert component.action_allowed("Ada", allowed)
        enabled = ParsedActionResolveComponent(
            backend=app, flow_action_filters={"default": {"enabled_actions": ["comment"]}}
        )
        assert enabled.action_allowed("Ada", "reply")  # a true synonym of comment
        assert not enabled.action_allowed("Ada", "upvote")
    finally:
        app.shutdown()


# --------------------------------------------------------------------------- #
# Post action (seed posts, inject_post)
# --------------------------------------------------------------------------- #


def test_post_action_comes_from_the_post_verb(twitter: Any) -> None:
    assert twitter.post_action("Alice", "hello") == ToolCall("create_tweet", {"status": "hello"})


def test_reddit_post_action_targets_the_backends_default_subreddit(tmp_path: Any) -> None:
    app = recorded(RedditLikeApp(db_path=str(tmp_path / "rd.db")))
    try:
        app.setup_social_state(
            agent_names=["Alice"],
            graph_config={
                "subreddits": [{"name": "news", "roles": "all"}],
                "default_subreddit": "news",
            },
        )
        call = app.post_action("Alice", "Big story")
        assert call == ToolCall(
            "create_reddit_post",
            {"subreddit": "news", "title": "Big story", "content": "Big story"},
        )
        # Explicit arguments win over the verb's.
        assert app.post_action("Alice", "x", subreddit="other").arguments["subreddit"] == "other"
    finally:
        app.shutdown()


def test_mastodon_post_action() -> None:
    call = SocialNetworkApp().post_action("Alice", "toot")
    assert call == ToolCall("post_toot", {"status": "toot"})


# --------------------------------------------------------------------------- #
# Accounts
# --------------------------------------------------------------------------- #


def test_mastodon_inherits_the_cannot_create_accounts_default() -> None:
    app = SocialNetworkApp()
    app.set_user_mapping({"Alice": "user0001"})
    app.ensure_account("Alice")  # a known account is fine
    with pytest.raises(ValueError, match="SocialNetworkApp cannot create accounts"):
        app.ensure_account("Daily News")
    assert "ensure_account" not in SocialNetworkApp.__dict__


def test_platform_backed_apps_share_one_account_implementation() -> None:
    for cls in (TwitterLikeApp, RedditLikeApp):
        for name in ("ensure_account", "_get_username", "_create_accounts"):
            assert name not in cls.__dict__


# --------------------------------------------------------------------------- #
# Recommenders
# --------------------------------------------------------------------------- #


def test_recommenders_are_declared_by_the_backend(twitter: Any) -> None:
    assert twitter.supported_recsys_types() == frozenset({"twitter", "twitter_tfidf", "twhin"})
    assert SocialNetworkApp().supported_recsys_types() == frozenset()
    assert twitter.recsys_active_types() == set()
    twitter.init_recsys(recsys_type="twitter_tfidf", like_trace_window=3)
    assert twitter.recsys_active_types() == {"twitter_tfidf"}
    assert twitter._platform.active_recsys_types() == frozenset({"twitter_tfidf"})
    init_row = twitter.recorder.action_logger.rows[-1]
    assert init_row["label"] == "recsys_init"
    assert init_row["data"] == {"recsys_type": "twitter_tfidf", "like_trace_window": 3}


def test_update_component_validates_against_the_backend_at_build(twitter: Any) -> None:
    with pytest.raises(ValueError, match="Unsupported recommendation algorithm 'reddit'"):
        SocialRecommendationUpdateComponent(backend=twitter, default_recsys_type="reddit")
    component = SocialRecommendationUpdateComponent(
        backend=twitter, default_recsys_type="twitter_tfidf"
    )
    with pytest.raises(ValueError, match="Unsupported recommendation algorithm 'reddit'"):
        component.set_recsys_type("reddit")
    assert component.default_recsys_type == "twitter_tfidf"
    with pytest.raises(ValueError, match="Unsupported recommendation algorithm 'twitter'"):
        SocialRecommendationUpdateComponent(
            backend=SocialNetworkApp(), default_recsys_type="twitter"
        )


def test_timeline_modes_are_declared_by_the_backend(twitter: Any, tmp_path: Any) -> None:
    shared = {"follower_chronological", "pure_recsys", "hybrid_recsys_follower"}
    assert twitter.supported_timeline_modes() == frozenset(shared | {"curated_global"})
    reddit = RedditLikeApp(db_path=str(tmp_path / "rd.db"))
    assert reddit.supported_timeline_modes() == frozenset(shared)
    reddit.shutdown()
    # Mastodon serves its chronological feed whatever the mode: left unchecked.
    assert SocialNetworkApp().supported_timeline_modes() is None


def test_observe_component_validates_timeline_mode_against_the_backend(twitter: Any) -> None:
    from silisocs.environments.gm.components.social_media.observe import (
        TimelineMakeObservation,
    )

    with pytest.raises(ValueError, match="Unsupported timeline_mode 'recommendation'"):
        TimelineMakeObservation(backend=twitter, timeline_mode="recommendation")
    component = TimelineMakeObservation(backend=twitter, timeline_mode="curated_global")
    with pytest.raises(ValueError, match="Unsupported timeline_mode 'bogus'"):
        component.set_params({"timeline_mode": "bogus"})
    assert component._timeline_mode == "curated_global"
    assert component.set_params({"timeline_mode": "pure_recsys"}) == {"timeline_mode"}
    # A backend declaring no modes takes any (Mastodon ignores the mode).
    TimelineMakeObservation(backend=SocialNetworkApp(), timeline_mode="anything")


def test_recsys_diagnostics_stay_out_of_the_committed_action_log(
    twitter: Any, caplog: pytest.LogCaptureFixture
) -> None:
    component = SocialRecommendationUpdateComponent(
        backend=twitter, default_recsys_type="twitter_tfidf"
    )
    with caplog.at_level(logging.DEBUG):
        component.update(step=0, agents=[])  # nobody active: skipped
    component.update(step=1, agents=[])
    labels = {row["label"] for row in twitter.recorder.action_logger.rows}
    assert not {label for label in labels if label.startswith("recsys_update_")}
    assert "recsys_reinit_after_restore" not in labels
    assert "update_skipped" in caplog.text


# --------------------------------------------------------------------------- #
# Committed-text filter reads the class's event semantics
# --------------------------------------------------------------------------- #


def test_text_filter_reads_each_backends_declared_text_fields() -> None:
    app = recorded(MessagingApp())
    app.initialize(["Ada", "Bo"])
    app.invoke_action_detailed(
        "send_message", {"agent_name": "Ada", "recipient": "Bo", "text": "Vaccines"}
    )
    assert app.count_committed_events(text_contains_any=["vaccine"]) == 1
    assert app.count_committed_events(text_contains_any=["bo"]) == 0  # recipient is not text


def test_a_backend_declaring_no_text_fields_never_matches_text() -> None:
    class _Plain(BackendApp):
        def name(self) -> str:
            return "plain"

        def description(self) -> str:
            return ""

        @app_action
        def say(self, agent_name: str, text: str) -> str:
            """Say something."""
            return text

    app = recorded(_Plain())
    app.invoke_action_detailed("say", {"agent_name": "Ada", "text": "vaccine"})
    assert app.count_committed_events() == 1
    assert app.count_committed_events(text_contains_any=["vaccine"]) == 0


# --------------------------------------------------------------------------- #
# Backend params and the custom-mode resolve default
# --------------------------------------------------------------------------- #


def test_perform_operations_is_a_strict_mastodon_only_param(tmp_path: Any) -> None:
    with pytest.raises((TypeError, ValueError), match="perform_operations"):
        create_backend_app(
            "twitter_like",
            db_path=str(tmp_path / "tw.db"),
            params={"perform_operations": False},
        )
    app = create_backend_app("mastodon", params={"perform_operations": False})
    assert isinstance(app, SocialNetworkApp) and app.perform_operations is False


class _Counter(BackendApp):
    def name(self) -> str:
        return "counter"

    def description(self) -> str:
        return "Count."

    @app_action
    def add(self, agent_name: str) -> str:
        """Add one."""
        return agent_name


_GENERIC_SLOTS = {
    "initialize": {"built_in": "none"},
    "next_acting": {"built_in": "all_agents"},
    "update": {"built_in": "none"},
}


def test_the_resolve_default_is_backend_neutral(twitter: Any) -> None:
    for backend, backend_type in ((_Counter(), "counter"), (twitter, "twitter_like")):
        gm = ComponentGameMaster(
            name="gm", backend=backend, backend_type=backend_type, components=_GENERIC_SLOTS
        )
        assert isinstance(gm.resolve_component, GenericActionResolveComponent)


def test_a_text_resolver_gm_executes_typed_tool_calls(twitter: Any) -> None:
    """Seed posts and injected actions are typed calls; a text resolver must not drop them."""
    gm = ComponentGameMaster(
        name="gm",
        backend=twitter,
        backend_type="twitter_like",
        components={**_GENERIC_SLOTS, "resolve": {"built_in": "parsed_action"}},
    )
    assert isinstance(gm.resolve_component, ParsedActionResolveComponent)
    gm.resolve_action("Alice", ActionOutput.from_tool_calls([twitter.post_action("Alice", "hi")]))
    assert twitter.count_committed_events(labels=["post"], agent="Alice") == 1


def test_parsed_action_on_a_non_social_backend_names_what_it_lacks() -> None:
    with pytest.raises(TypeError, match=r"_Counter is not a SocialBackendApp and lacks"):
        ComponentGameMaster(
            name="gm",
            backend=_Counter(),
            backend_type="counter",
            components={**_GENERIC_SLOTS, "resolve": {"built_in": "parsed_action"}},
        )


def test_the_documented_custom_verb_example_runs() -> None:
    docs = Path(__file__).resolve().parents[2] / "docs" / "backends.md"
    block = re.search(r"```python\n(from silisocs[^`]*class Board[^`]*)```", docs.read_text())
    assert block is not None
    namespace: dict[str, Any] = {}
    exec(textwrap.dedent(block.group(1)), namespace)
    board = recorded(namespace["Board"]())
    assert board.parse_and_resolve_action("Ada", {"action_type": "upvote", "target_id": "3"}) == (
        ActionResult("Ada liked post 3", committed=True)
    )
    assert board.post_action("Ada", "hi") == ToolCall("write", {"text": "hi"})


def test_the_gm_stamps_its_resolvers_action_format_into_the_action_spec(twitter: Any) -> None:
    generic = ComponentGameMaster(
        name="gm",
        backend=_Counter(),
        backend_type="counter",
        components=_GENERIC_SLOTS,
        action_prompt_template="Act, {name}.",
    )
    spec = generic.action_prompt("Ada")
    assert spec.extra_args[ACTION_FORMAT_KEY] == ActionFormat.GENERIC_ACTION
    social = ComponentGameMaster(
        name="gm",
        backend=twitter,
        backend_type="twitter_like",
        components={**_GENERIC_SLOTS, "resolve": {"built_in": "parsed_action"}},
        action_prompt_template="Act, {name}.",
    )
    assert social.action_prompt("Alice").extra_args[ACTION_FORMAT_KEY] == (
        ActionFormat.PARSED_ACTION
    )


# --------------------------------------------------------------------------- #
# Review fixes: lock, text fields, recommender edges, accounts
# --------------------------------------------------------------------------- #


def test_an_overridden_custom_mode_dispatcher_runs_under_the_state_lock() -> None:
    """A backend that still overrides parse_and_resolve_action is not left to race."""
    held: list[bool] = []

    class _Legacy(_Shouter):
        def parse_and_resolve_action(self, user_name: str, action_data: dict) -> str:
            del user_name, action_data
            # RLock._is_owned: True only when the calling thread holds it.
            held.append(self.state_lock._is_owned())  # type: ignore[attr-defined]
            return "done"

    component = ParsedActionResolveComponent(backend=_Legacy())
    assert component.resolve(active_agent="Ada", action="ACTION TYPE: yell\nCONTENT: hi") == "done"
    assert held == [True]


def test_bio_updates_match_the_committed_text_filter(tmp_path: Any) -> None:
    """``new_bio`` is declared authored text (``profile.text``), as it was pre-wave-2."""
    twitter = recorded(TwitterLikeApp(db_path=str(tmp_path / "t.db")))
    reddit = recorded(RedditLikeApp(db_path=str(tmp_path / "r.db")))
    mastodon = recorded(SocialNetworkApp())
    try:
        for app in (twitter, reddit, mastodon):
            app.setup_social_state(
                agent_names=["Ada"],
                graph_config={"subreddits": [{"name": "general"}]} if app is reddit else {},
                following_graph={},
            )
            committed, _ = app.invoke_action_detailed(
                "update_profile", {"agent_name": "Ada", "bio": "Birdwatcher"}
            )
            assert committed
            assert app.count_committed_events(text_contains_any=["birdwatch"]) == 1, app
    finally:
        twitter.shutdown()
        reddit.shutdown()


def test_ensure_account_without_a_name_mapping_says_it_cannot_create_accounts() -> None:
    with pytest.raises(ValueError, match="_Shouter cannot create accounts"):
        _Shouter().ensure_account("Daily News")


def test_platform_init_recsys_forwards_options_to_a_kwargs_platform() -> None:
    from silisocs.environments.backends.social.app import PlatformBackedSocialApp

    received: dict[str, Any] = {}

    class _Platform:
        SUPPORTED_RECSYS_TYPES = frozenset({"any"})

        def init_recsys(self, recsys_type: str, **options: Any) -> None:
            received.update(options, recsys_type=recsys_type)

    class _App(PlatformBackedSocialApp):
        def name(self) -> str:
            return "kw"

        def description(self) -> str:
            return ""

    app = recorded(_App())
    app._platform = _Platform()
    app.init_recsys("any", depth=3)
    assert received == {"recsys_type": "any", "depth": 3}


def test_update_component_refuses_a_pre_wave2_update_recommendations_signature() -> None:
    class _OldRecsys(_Shouter):
        def supported_recsys_types(self) -> frozenset[str]:
            return frozenset({"chrono"})

        def update_recommendations(  # type: ignore[override]
            self, max_posts: int = 10, active_user_ids: list[int] | None = None
        ) -> None:
            del max_posts, active_user_ids

    with pytest.raises(TypeError, match="must accept `active_agent_names`.*active_user_ids"):
        SocialRecommendationUpdateComponent(backend=_OldRecsys(), default_recsys_type="chrono")
    # The current signature builds.
    SocialRecommendationUpdateComponent(backend=_Shouter(), default_recsys_type=None)

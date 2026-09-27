"""Regression tests for the shipped backends (SQLite social + in-memory backends)."""

from __future__ import annotations

import math
from typing import Any

import pytest

from silisocs.environments.backends.messaging.app import MessagingApp
from silisocs.environments.backends.public_goods.app import PublicGoodsApp
from silisocs.environments.backends.reddit_like.app import RedditLikeApp
from silisocs.environments.backends.reddit_like.engine import RedditLikePlatform
from silisocs.environments.backends.resource_market.app import ResourceMarketApp
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.backends.twitter_like.engine import TwitterLikePlatform
from silisocs.environments.backends.virtual_space.app import VirtualSpaceApp


@pytest.fixture
def twitter(tmp_path: Any):
    app = TwitterLikeApp(db_path=str(tmp_path / "tw.db"))
    app.setup_social_state(agent_names=["Alice", "Bob"])
    yield app
    app.shutdown()


def _call(app: Any, action: str, **kwargs: Any) -> tuple[bool, str]:
    return app.invoke_action_detailed(action, kwargs)


# --------------------------------------------------------------------------- #
# SQLite social backends
# --------------------------------------------------------------------------- #


def test_agents_never_share_an_account(tmp_path: Any) -> None:
    for cls in (TwitterLikeApp, RedditLikeApp):
        app = cls(db_path=str(tmp_path / f"{cls.__name__}.db"))
        try:
            app.setup_social_state(agent_names=["Mary Ann Smith", "Mary Ann Jones"])
            assert len(set(app._user_mapping.values())) == 2
            with pytest.raises(ValueError, match="both map"):
                app.setup_social_state(agent_names=["Ann Lee", "ann lee"])
        finally:
            app.shutdown()


def test_twitter_unfollow_without_follow_is_an_uncommitted_noop(twitter: Any) -> None:
    committed, _ = _call(twitter, "unfollow_user", agent_name="Alice", target_user="Bob")
    assert committed is False
    assert twitter._platform.view_profile("bob")["followers_count"] == 0


def test_twitter_reposts_share_the_original(twitter: Any) -> None:
    _call(twitter, "create_tweet", agent_name="Bob", status="original")
    _call(twitter, "follow_user", agent_name="Bob", target_user="Alice")
    assert _call(twitter, "repost_tweet", agent_name="Alice", post_id=1)[0]
    # Reposting the repost, or reposting again, adds nothing new.
    assert _call(twitter, "repost_tweet", agent_name="Alice", post_id=2)[0] is False
    timeline = twitter.format_timeline_for_observation(twitter.get_timeline("Bob", 5))
    assert "reposted @bob" in timeline and "Content: original" in timeline


def test_twitter_like_and_dislike_are_exclusive(twitter: Any) -> None:
    _call(twitter, "create_tweet", agent_name="Bob", status="x")
    _call(twitter, "like_tweet", agent_name="Alice", post_id=1)
    _call(twitter, "dislike_post", agent_name="Alice", post_id=1)
    with twitter._platform.get_connection() as conn:
        row = conn.execute("SELECT likes_count, dislikes_count FROM posts WHERE id = 1").fetchone()
    assert (row["likes_count"], row["dislikes_count"]) == (0, 1)


def test_twitter_rejects_empty_tweets_and_reports_post_count(twitter: Any) -> None:
    assert _call(twitter, "create_tweet", agent_name="Alice", status="   ")[0] is False
    _call(twitter, "create_tweet", agent_name="Alice", status="hi")
    assert "Posts: 1" in _call(twitter, "view_profile", agent_name="Bob", target_user="Alice")[1]


def test_agent_limits_are_clamped(twitter: Any) -> None:
    for i in range(3):
        _call(twitter, "create_tweet", agent_name="Alice", status=f"t{i}")
    _, message = _call(twitter, "search_posts", agent_name="Bob", query="t", limit=-1)
    assert message.count("Tweet ID") == 1


def test_recommendations_keep_rank_order_and_drop_muted_authors(tmp_path: Any) -> None:
    platform = TwitterLikePlatform(str(tmp_path / "rec.db"))
    try:
        platform.create_users([("a", ""), ("b", ""), ("c", "")])
        for author in ("b", "b", "c", "b"):
            platform.create_post(author, "p")
        platform._store_recommendations({"twitter": {1: [4, 2, 3, 1]}}, None)
        assert [p["id"] for p in platform.get_recommendations("a", 3)] == [4, 2, 3]
        platform.mute_user("a", "b")
        assert [p["id"] for p in platform.get_recommendations("a", 3)] == [3]
    finally:
        platform.shutdown()


def test_failed_recommender_leaves_previous_recommendations(tmp_path: Any) -> None:
    platform = TwitterLikePlatform(str(tmp_path / "rec.db"))
    try:
        platform.create_users([("a", ""), ("b", "")])
        platform.create_post("b", "p")
        platform._store_recommendations({"twitter": {1: [1]}}, None)
        platform._recsys_types = {"twitter": {"model": None}}

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("model crashed")

        platform._rec_embedding = _boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="model crashed"):
            platform.update_recommendations()
        assert [p["id"] for p in platform.get_recommendations("a", 5)] == [1]
    finally:
        platform.shutdown()


def test_timeline_read_failures_propagate(twitter: Any) -> None:
    with pytest.raises(ValueError, match="Unknown timeline strategy"):
        twitter.get_timeline_mode("no_such_mode", "Alice", 5)


def test_sqlite_writes_after_shutdown_raise_instead_of_hanging(tmp_path: Any) -> None:
    platform = TwitterLikePlatform(str(tmp_path / "x.db"))
    platform.create_users([("a", "")])
    platform.shutdown()
    platform.shutdown()  # idempotent
    with pytest.raises(RuntimeError, match="shut down"):
        platform.create_post("a", "late")


def test_direct_messages_show_the_newest(tmp_path: Any) -> None:
    platform = TwitterLikePlatform(str(tmp_path / "dm.db"))
    try:
        platform.create_users([("a", ""), ("b", "")])
        for i in range(5):
            platform.send_dm("b", "a", f"m{i}")
        assert [m["content"] for m in platform.view_dms_with("a", "b", limit=2)] == ["m3", "m4"]
    finally:
        platform.shutdown()


def test_read_only_viewer_never_creates_a_database(tmp_path: Any) -> None:
    missing = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        TwitterLikePlatform(str(missing), read_only=True)
    assert not missing.exists()


def test_reddit_hot_score_favours_newer_posts() -> None:
    # Recency is the creation episode (sim time), not the wall clock.
    newer = RedditLikePlatform.reddit_hot_score(5, 0, 2)
    older = RedditLikePlatform.reddit_hot_score(5, 0, 1)
    assert newer > older
    assert math.isclose(RedditLikePlatform.reddit_hot_score(10, 0, 1), 2.0)


def test_reddit_posts_record_their_episode(tmp_path: Any) -> None:
    class _Logger:
        episode_idx = 4

        def log(self, row: dict) -> None:
            del row

    app = RedditLikeApp(db_path=str(tmp_path / "rd.db"), action_logger=_Logger())
    try:
        app.setup_social_state(agent_names=["Alice"])
        _call(app, "create_reddit_post", agent_name="Alice", subreddit="general", title="t",
              content="c")  # fmt: skip
        with app._platform.get_connection() as conn:
            assert conn.execute("SELECT episode FROM posts").fetchone()["episode"] == 4
    finally:
        app.shutdown()


def test_reddit_duplicate_membership_changes_are_not_commits(tmp_path: Any) -> None:
    app = RedditLikeApp(db_path=str(tmp_path / "rd.db"))
    try:
        app.setup_social_state(agent_names=["Alice", "Bob"])
        assert (
            _call(app, "join_subreddit", agent_name="Alice", subreddit_name="general")[0] is False
        )
        assert _call(app, "leave_subreddit", agent_name="Alice", subreddit_name="r/general")[0]
        assert (
            _call(app, "leave_subreddit", agent_name="Alice", subreddit_name="general")[0] is False
        )
        assert _call(app, "create_subreddit", agent_name="Bob", subreddit_name="general",
                     description="dupe")[0] is False  # fmt: skip
    finally:
        app.shutdown()


def test_reddit_custom_mode_posts_to_the_default_subreddit(tmp_path: Any) -> None:
    app = RedditLikeApp(db_path=str(tmp_path / "rd.db"))
    try:
        app.setup_social_state(
            agent_names=["Alice"],
            graph_config={"subreddits": [{"name": "politics", "roles": "voter"}],
                          "default_subreddit": "politics"},
            sim_roles={"Alice": "voter"},
        )  # fmt: skip
        result = app.parse_and_resolve_action("Alice", {"action_type": "post", "content": "hi"})
        assert "posted in r/politics" in str(result)
    finally:
        app.shutdown()


def test_reddit_single_role_string_is_not_a_substring_match(tmp_path: Any) -> None:
    app = RedditLikeApp(db_path=str(tmp_path / "rd.db"))
    try:
        app.setup_social_state(
            agent_names=["Alice", "Bob"],
            graph_config={"subreddits": [{"name": "politics", "roles": "voter"}]},
            sim_roles={"Alice": "voter"},
        )
        (setup,) = app.iter_committed_events(labels=["initialize"])
        assert setup["source_user"] == "system"
        assert setup["data"] == {
            "platform": "reddit_like",
            "num_users": 2,
            "num_subreddits": 1,
            "num_subscriptions": 1,
        }
    finally:
        app.shutdown()


def test_reddit_votes_and_comments(tmp_path: Any) -> None:
    platform = RedditLikePlatform(str(tmp_path / "rd.db"))
    try:
        platform.create_users([("a", ""), ("b", "")])
        platform.create_subreddit("s")
        first = platform.create_post("a", "s", "t1")
        second = platform.create_post("a", "s", "t2")
        comment = platform.create_comment("b", first, "c")
        with pytest.raises(ValueError, match="not found on post"):
            platform.create_comment("b", second, "reply", parent_id=comment)
        platform.vote("a", first, "post", 1)  # self-vote: recorded, no karma
        platform.vote("b", first, "post", 1)
        profile = platform.view_profile("a")
        assert profile is not None
        assert profile["karma"] == 1
        assert platform.unlike_post("b", first) is True
        assert platform.undo_dislike_post("b", first) is False
    finally:
        platform.shutdown()


def test_reddit_popular_feed_pages_by_score(tmp_path: Any) -> None:
    platform = RedditLikePlatform(str(tmp_path / "rd.db"))
    try:
        platform.create_users([("a", ""), ("b", ""), ("c", "")])
        platform.create_subreddit("s")
        top = platform.create_post("a", "s", "top")
        low = platform.create_post("a", "s", "low")
        platform.vote("b", top, "post", 1)
        platform.vote("c", top, "post", 1)
        platform.vote("b", low, "post", 1)
        page1 = platform.get_feed("popular", limit=1)
        page2 = platform.get_feed("popular", limit=1, cursor=page1["next_cursor"])
        assert [p["id"] for p in page1["posts"] + page2["posts"]] == [top, low]
    finally:
        platform.shutdown()


# --------------------------------------------------------------------------- #
# In-memory backends
# --------------------------------------------------------------------------- #


def test_market_rejects_invented_resources_and_fractions() -> None:
    app = ResourceMarketApp()
    app.initialize(["A", "B"])
    assert _call(app, "produce_resource", agent_name="A", resource="gold", quantity=1)[0] is False
    assert _call(app, "produce_resource", agent_name="A", resource="food", quantity=5)[0] is False
    assert _call(app, "produce_resource", agent_name="A", resource="food")[0] is True
    assert _call(app, "list_resource", agent_name="A", resource="food", quantity=1,
                 price=1.5)[0] is False  # fmt: skip
    assert _call(app, "list_resource", agent_name="A", resource="food", quantity=1, price=2)[0]
    assert _call(app, "buy_listing", agent_name="B", listing_id=1)[0]
    assert app._listings == {}  # closed listings are not kept


def test_virtual_space_conversations_stay_in_the_room() -> None:
    app = VirtualSpaceApp()
    app.initialize(["A", "B", "C"])
    _call(app, "move", agent_name="C", destination="garden")
    _call(app, "talk", agent_name="A", target_user="B", message="secret")
    assert "secret" in app.observe("B")
    assert "secret" not in app.observe("C")


def test_messages_arrive_at_the_next_round() -> None:
    app = MessagingApp()
    app.initialize(["A", "B"])
    _call(app, "send_message", agent_name="A", recipient="B", text="hello")
    assert "hello" in app.observe("A", step=0)  # the sender sees it at once
    assert "hello" not in app.observe("B", step=0)
    assert "hello" in app.observe("B", step=1)


def test_public_goods_rejects_fractions_and_play_after_the_last_round() -> None:
    app = PublicGoodsApp(num_rounds=1)
    app.initialize(["A", "B"])
    assert _call(app, "contribute", agent_name="A", amount=2.5)[0] is False
    assert _call(app, "contribute", agent_name="A", amount=2)[0] is True

    class _Logger:
        episode_idx = 1

        def log(self, row: dict) -> None:
            del row

    app.action_logger = _Logger()
    assert _call(app, "contribute", agent_name="B", amount=2)[0] is False

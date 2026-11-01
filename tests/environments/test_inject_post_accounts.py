"""``inject_post`` can post as any account, not only a simulated agent.

A name no agent has (a news outlet, a platform notice) posts from a
backend-only account the backend creates on its first post; a backend that
cannot create accounts refuses loudly instead of dropping the post.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from silisocs.environments.backends.reddit_like.app import RedditLikeApp
from silisocs.environments.backends.social.app import CustomVerb, SocialBackendApp
from silisocs.environments.backends.twitter_like.app import TwitterLikeApp
from silisocs.environments.gm.components.resolve import ToolCallingResolveComponent
from silisocs.simulation_engines.interventions import InterventionSchedule
from tests._game_master import recorded


class _Agent:
    def __init__(self, name: str) -> None:
        self.name = name


class _GM:
    """The slice of a game master an injection touches: backend, recorder, resolve."""

    def __init__(self, backend: Any, backend_type: str) -> None:
        self.name = "social"
        self.backend = recorded(backend)
        self.recorder = self.backend.recorder
        self.backend_type = backend_type
        self._resolve = ToolCallingResolveComponent(backend=backend)

    def resolve_action(self, agent_name: str, action: Any) -> str:
        return str(self._resolve.resolve_action(agent_name, action))


class _Engine:
    _initialization_context = None


def _inject(gm: _GM, author: str, text: str, agents: list[str]) -> None:
    schedule = InterventionSchedule.parse(
        {
            "interventions": [
                {"at_step": 1, "actions": [{"kind": "inject_post", "author": author, "text": text}]}
            ]
        }
    )
    schedule.validate_targets(agent_names=agents, max_steps=5)
    schedule.apply_due(
        step=1, engine=_Engine(), game_masters=[gm], agents=[_Agent(name) for name in agents]
    )


@pytest.fixture(params=["twitter_like", "reddit_like"])
def social_gm(request: pytest.FixtureRequest, tmp_path: Any) -> Any:
    app_cls = TwitterLikeApp if request.param == "twitter_like" else RedditLikeApp
    app = recorded(app_cls(db_path=str(tmp_path / "social.db")))
    app.setup_social_state(agent_names=["Alice", "Bob"], following_graph={})
    yield _GM(app, request.param)
    app.shutdown()


def _posts_by(app: Any, username: str) -> int:
    return app.count_committed_events(agent=username, labels=["post"])


def test_a_non_agent_author_posts_from_its_own_account(social_gm: _GM) -> None:
    app = social_gm.backend
    _inject(social_gm, "Daily News", "Breaking: rates cut", agents=["Alice", "Bob"])
    _inject(social_gm, "Daily News", "Update: markets rally", agents=["Alice", "Bob"])

    assert app._get_username("Daily News") == "dailynews"
    assert _posts_by(app, "Daily News") == 2
    # The account is created once, on the first post.
    assert app.count_committed_events(agent="Daily News", labels=["init_create_user"]) == 1


def test_an_agent_author_posts_from_the_agent_account(social_gm: _GM) -> None:
    app = social_gm.backend
    _inject(social_gm, "Alice", "hello", agents=["Alice", "Bob"])
    assert _posts_by(app, "Alice") == 1
    assert app.count_committed_events(labels=["init_create_user"]) == 2  # Alice, Bob only


def test_the_account_survives_a_checkpoint_round_trip(social_gm: _GM, tmp_path: Any) -> None:
    _inject(social_gm, "Daily News", "first", agents=["Alice"])
    state = social_gm.backend.get_state()
    restored = type(social_gm.backend)(db_path=str(tmp_path / "restored.db"))
    try:
        restored.set_state(state)
        assert restored._get_username("Daily News") == "dailynews"
    finally:
        restored.shutdown()


class _PreProvisionedApp(SocialBackendApp):
    """A backend whose accounts exist up front (like Mastodon's user_mapping)."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, str]] = []

    def name(self) -> str:
        return "PreProvisioned"

    def description(self) -> str:
        return "accounts are provisioned outside the run"

    def _get_username(self, display_name: str) -> str:
        if display_name != "Alice":
            raise ValueError(f"No username found for display name: {display_name}")
        return "alice"

    # ensure_account: the inherited SocialBackendApp default (known names only).

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        return {"post": CustomVerb("create_tweet", lambda content, _target: {"status": content})}

    def create_tweet(self, agent_name: str, status: str) -> str:
        self.posts.append((agent_name, status))
        return "posted"


class _NoAccountsApp(_PreProvisionedApp):
    """No ``ensure_account`` hook at all: only agents can post."""

    ensure_account = None  # type: ignore[assignment]


def test_a_backend_that_cannot_create_accounts_refuses_an_unknown_author() -> None:
    gm = _GM(_PreProvisionedApp(), "twitter_like")
    with pytest.raises(
        ValueError, match="cannot post as 'Daily News'.*PreProvisionedApp cannot create accounts"
    ):
        _inject(gm, "Daily News", "Breaking", agents=["Alice"])
    assert gm.backend.posts == []


def test_a_backend_without_the_hook_refuses_an_unknown_author() -> None:
    gm = _GM(_NoAccountsApp(), "twitter_like")
    with pytest.raises(ValueError, match="has no accounts to post from"):
        _inject(gm, "Daily News", "Breaking", agents=["Alice"])
    assert gm.backend.posts == []


def test_an_author_whose_username_belongs_to_an_agent_is_refused(social_gm: _GM) -> None:
    # "alice" reduces to agent Alice's username: posting as it would act from her account.
    with pytest.raises(ValueError, match="already belongs to 'Alice'"):
        _inject(social_gm, "alice", "not really Alice", agents=["Alice", "Bob"])
    assert _posts_by(social_gm.backend, "Alice") == 0


def test_a_non_agent_author_is_warned_about_before_the_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    schedule = InterventionSchedule.parse(
        {
            "interventions": [
                {"at_step": 1, "actions": [{"kind": "inject_post", "author": "Alcie", "text": "x"}]}
            ]
        }
    )
    with caplog.at_level("WARNING", logger="silisocs.simulation_engines.interventions"):
        schedule.validate_targets(agent_names=["Alice"], max_steps=5)
    assert any(
        "['Alcie']" in rec.message and "check the spelling" in rec.message for rec in caplog.records
    )


def _reddit_with_default(tmp_path: Any) -> RedditLikeApp:
    app = recorded(RedditLikeApp(db_path=str(tmp_path / "reddit.db")))
    app.setup_social_state(
        agent_names=["Alice"],
        following_graph={},
        graph_config={"subreddits": [{"name": "news"}], "default_subreddit": "news"},
    )
    return app


def test_inject_post_uses_the_reddit_backend_default_subreddit(tmp_path: Any) -> None:
    app = _reddit_with_default(tmp_path)
    try:
        _inject(_GM(app, "reddit_like"), "Alice", "hello", agents=["Alice"])
        (post,) = app.iter_committed_events(labels=["post"])
        assert post["data"]["subreddit"] == "news"
    finally:
        app.shutdown()


def test_seed_posts_use_the_reddit_backend_default_subreddit(tmp_path: Any) -> None:
    from silisocs.initialization.context import InitializationContext
    from silisocs.initialization.simulation.runtime import SeedPostsSimulationInitializer
    from silisocs.initialization.simulation.seed_posts import SeedPostProvider

    class _Provider(SeedPostProvider):
        def get_seed_posts(self, *, agents: Any, context: Any) -> dict[str, str]:
            del context
            return {agent.name: "seed" for agent in agents}

    app = _reddit_with_default(tmp_path)
    try:
        SeedPostsSimulationInitializer(seed_post_provider=_Provider()).initialize(
            agents=[_Agent("Alice")],  # type: ignore[list-item]
            game_masters=[_GM(app, "reddit_like")],
            model=None,  # type: ignore[arg-type]
            context=InitializationContext(),
        )
        (post,) = app.iter_committed_events(labels=["post"])
        assert post["data"]["subreddit"] == "news"
    finally:
        app.shutdown()


def test_inject_post_args_override_the_backend_default_subreddit(tmp_path: Any) -> None:
    app = _reddit_with_default(tmp_path)
    app.setup_social_state(
        agent_names=["Alice"],
        following_graph={},
        graph_config={"subreddits": [{"name": "news"}, {"name": "sports"}]},
    )
    try:
        schedule = InterventionSchedule.parse(
            {
                "interventions": [
                    {
                        "at_step": 1,
                        "actions": [
                            {
                                "kind": "inject_post",
                                "author": "Alice",
                                "text": "goal!",
                                "args": {"subreddit": "sports"},
                            }
                        ],
                    }
                ]
            }
        )
        schedule.apply_due(
            step=1,
            engine=_Engine(),
            game_masters=[_GM(app, "reddit_like")],
            agents=[_Agent("Alice")],
        )
        (post,) = app.iter_committed_events(labels=["post"])
        assert post["data"]["subreddit"] == "sports"
    finally:
        app.shutdown()


class _NoPostVerbApp(_PreProvisionedApp):
    """A social backend that declares no ``post`` verb."""

    def custom_verbs(self) -> Mapping[str, CustomVerb]:
        return {}


def test_a_social_backend_without_a_post_verb_refuses_naming_inject_action() -> None:
    gm = _GM(_NoPostVerbApp(), "custom")
    with pytest.raises(ValueError, match=r"inject_post: .*no 'post' custom verb.*inject_action"):
        _inject(gm, "Alice", "hi", agents=["Alice"])
    assert gm.backend.posts == []

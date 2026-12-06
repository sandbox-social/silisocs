"""The town scenario's components: a rule and a dynamic spanning two backends."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from silisocs.environments.gm.components.initialize import InitializationContext
from silisocs.environments.gm.game_master import ComponentGameMaster
from silisocs.runtime.types import ActionOutput

_TOWN = "scenarios.town.rules"


class _Resident:
    def __init__(self, name: str) -> None:
        self.name = name


def _town(tmp_path: Path) -> ComponentGameMaster:
    agents = [_Resident("Alex"), _Resident("Blair")]
    town = ComponentGameMaster(
        name="town",
        backends={
            "feed": {"backend_type": "twitter_like", "output_dir": str(tmp_path / "feed")},
            "market": {"backend_type": "resource_market", "output_dir": str(tmp_path / "market")},
        },
        components={
            "resolve": {"class_path": f"{_TOWN}.AdvertiseBeforeListing"},
            "update": {
                "built_in": "compose",
                "params": {
                    "parts": [{"built_in": "app_update"}, {"class_path": f"{_TOWN}.MarketNews"}]
                },
            },
        },
        tool_calling_mode="single",
        agents=agents,
        output_dir=str(tmp_path),
    )
    town.initialize(agents=agents, context=InitializationContext())
    town.recorder.set_episode(0)
    return town


def _act(town: ComponentGameMaster, agent: str, name: str, **arguments: Any) -> Any:
    return town.resolve_action(agent, ActionOutput.from_tool_calls([(name, arguments)]))


def test_listing_requires_advertising_in_the_feed_first(tmp_path: Path) -> None:
    town = _town(tmp_path)
    listing = {"resource": "food", "quantity": 1, "price": 3}

    refused = _act(town, "Alex", "market__LIST_RESOURCE", **listing)
    assert refused.committed == 0
    assert "advertise in the feed" in refused
    # The rule binds every name the market answers to for that action.
    assert _act(town, "Alex", "market__list_resource", **listing).committed == 0

    assert _act(town, "Alex", "feed__create_tweet", status="Fresh food for sale!").committed == 1
    assert _act(town, "Alex", "market__LIST_RESOURCE", **listing).committed == 1


def test_market_trades_become_feed_news(tmp_path: Path) -> None:
    town = _town(tmp_path)
    _act(town, "Alex", "feed__create_tweet", status="Fresh food for sale!")
    _act(town, "Alex", "market__LIST_RESOURCE", resource="food", quantity=1, price=3)
    assert _act(town, "Blair", "market__BUY_LISTING", listing_id=1).committed == 1

    town.recorder.set_episode(1)
    town.update(step=1, agents=[])

    feed = town.backend.backends["feed"]
    news = list(feed.iter_committed_events(labels={"post"}, agent="market_news"))
    assert len(news) == 1
    assert "1 trade(s)" in str(news[0]["data"])

"""The town's components: one rule and one dynamic that span its two backends.

Both reach each backend through ``backend.backends`` and act through the game master's
catalog (``backend.invoke_action_detailed`` with a ``<backend>__<action>`` name), so
every effect they have is recorded like any other action.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from silisocs.environments.gm.components.base import UpdateComponent
from silisocs.environments.gm.components.resolve import ToolCallingResolveComponent
from silisocs.runtime.types import RUNTIME_AGENT_PARAM, ResolveReport


class AdvertiseBeforeListing(ToolCallingResolveComponent):
    """Sellers must post in the feed this episode before listing goods on the market.

    A rule no single backend can enforce: it reads the feed to decide on a market
    action. Because harness tool calls resolve here too, it binds every agent.
    """

    def resolve(self, *, active_agent: str, action: Any) -> str:
        lists = any(self._is_listing(call.name) for call in action.tool_calls)
        if lists and not self._advertised(active_agent):
            return ResolveReport(
                "The town requires sellers to advertise in the feed before listing goods.",
                committed=0,
                attempted=len(action.tool_calls),
                finished=False,
            )
        return super().resolve(active_agent=active_agent, action=action)

    def _is_listing(self, action_name: str) -> bool:
        """Whether this names the market's listing action, under any name it answers to."""
        routed = self.backend.route(action_name)
        market = self.backend.backends["market"]
        return (
            routed is not None
            and routed[0] is market
            and market.canonical_action_name(routed[1]) == "list_resource"
        )

    def _advertised(self, agent_name: str) -> bool:
        feed = self.backend.backends["feed"]
        episode = self.backend.current_episode()
        return (
            feed.count_committed_events(labels={"post"}, agent=agent_name, since_episode=episode)
            > 0
        )


class MarketNews(UpdateComponent):
    """Each step, a news account posts the previous step's market trades to the feed.

    A dynamic coupling two backends: market activity becomes feed content, through
    the feed's own post action, so it is logged and replays with the feed.
    """

    def __init__(self, *, backend: Any, author: str = "market_news") -> None:
        super().__init__()
        self.backend = backend
        self.author = str(author)

    def update(self, *, step: int, agents: Sequence[Any], context: Any | None = None) -> None:
        del agents, context
        if step == 0:
            return
        trades = self.backend.backends["market"].count_committed_events(
            labels={"buy_listing"}, since_episode=step - 1, before_episode=step
        )
        feed = self.backend.backends["feed"]
        feed.ensure_account(self.author)
        call = self.backend.qualify(
            "feed",
            feed.post_action(
                self.author, f"Market report: {trades} trade(s) closed in the last round."
            ),
        )
        committed, result = self.backend.invoke_action_detailed(
            call.name, {**call.arguments, RUNTIME_AGENT_PARAM: self.author}
        )
        if not committed:
            raise RuntimeError(f"The town's market report was not posted: {result}")

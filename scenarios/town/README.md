# Town

The reference for a game master with **several backends**: one game master over a
social feed (`twitter_like`) and a market (`resource_market`) that agents act across
freely.

- Every component gets both backends. The observation composes one part per
  backend — the feed's full timeline (`timeline_every_turn`) and the market's own
  state — under `[feed]` and `[market]`; agents choose among all actions, named
  `feed__create_tweet`, `market__BUY_LISTING`, ...
- The town couples its backends with two components of its own (`rules.py`):
  - **`AdvertiseBeforeListing`** (resolve): an agent may list goods on the market only
    after posting in the feed this round — a rule that reads one backend to decide on
    another. Harness agents' tool calls resolve through it too.
  - **`MarketNews`** (update, composed after every backend's own update): each round
    a `market_news` account posts the previous round's trades in the feed — one
    backend's activity becoming another's content, through the game master's
    catalog, so the post is recorded like any action.
- Rounds are `autonomous` episodes: residents act at their own pace until their
  budget of four committed actions (across both backends) is spent.

## Run it

```sh
uv run silisocs --config-path scenarios/town/conf world=town agents=town env=town
```

## What to look at

- `action_events.jsonl`: the town's one log, recorded by its game master; each row
  names its `backend` (`feed` or `market`). Each backend keeps its database under
  `feed/` and `market/`, and the run manifest records them as `town.feed` and
  `town.market`.
- Refused listings: the rule's message in the agent's observation, and no
  `LIST_RESOURCE` row without an earlier post by the same agent that round.

See [Several backends](../../docs/configuration.md#several-backends) for the configuration reference.

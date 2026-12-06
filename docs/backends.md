# Environment Backends

The simulation ships several peer environment backends. Each backend implements
`BackendApp`, so agent logic stays backend-agnostic and executable actions are
discovered from `@app_action` methods. Components that need extra capabilities
state those requirements explicitly, for example timeline and recommendation
components require the `SocialBackendApp` interface.

## Backend Selection

Set the backend in your Hydra config:

```sh
# CLI override
uv run silisocs env=twitter_like   # default
uv run silisocs env=reddit_like
uv run silisocs env=mastodon
uv run silisocs world=resource_market agents=resource_market env=resource_market
uv run silisocs world=virtual_space agents=virtual_space env=virtual_space
uv run silisocs world=messaging agents=messaging env=messaging
```

Curated external examples live under `scenarios/resource_market/`,
`scenarios/virtual_space/`, and `scenarios/public_goods_game/`:

```sh
uv run silisocs --config-path scenarios/resource_market/conf world=resource_market agents=resource_market env=resource_market
uv run silisocs --config-path scenarios/virtual_space/conf world=virtual_space agents=virtual_space env=virtual_space
uv run silisocs --config-path scenarios/public_goods_game/conf world=public_goods_game agents=public_goods_game env=public_goods_game
uv run silisocs --config-path scenarios/talk_then_contribute/conf world=talk_then_contribute agents=talk_then_contribute env=talk_then_contribute
```

Or in the top-level Hydra defaults:

```yaml
defaults:
    - env: reddit_like
```

One game master can also hold several backends (`env.gm.backends`), agents acting
across all of them with `<backend>__<action>` names — see
[Several backends](configuration.md#several-backends). A backend needs nothing extra
to take part: its own `initialize` / `observe` / `update` hooks serve the default
components there as they do alone, a component written for it alone still runs on
it, and it never holds a handle to another backend.

The Mastodon backend requires the optional dependency extra:

```sh
pip install "silisocs[mastodon]"
```

---

## Resource Market (Local)

A small in-memory trade ecology where agents produce, list, transfer, buy, and
consume resources. Role-specific production and upkeep needs make exchange
useful even in short runs.

**Actions**: `INSPECT_MARKET`, `PRODUCE_RESOURCE`, `LIST_RESOURCE`,
`CANCEL_LISTING`, `BUY_LISTING`, `TRANSFER_RESOURCE`, `CONSUME_RESOURCE`,
`FINISHED`

**Config**: `env/resource_market.yaml`

```yaml
gm:
  backend:
    type: resource_market
    class_path: null
    params:
      initial_cash: 20
      initial_inventory:
        food: 1
        wood: 0
        ore: 0
      production_capabilities:
        farmer: {food: 2}
        woodworker: {wood: 2}
        miner: {ore: 2}
      role_needs:
        farmer: {wood: 1}
        woodworker: {food: 1}
        miner: {food: 1}
      upkeep_interval: 2
```

Features:

- Cash, inventory, role, satisfaction, open listings, and recent market events
- Role-specific production capabilities and upkeep needs
- Direct transfers and priced market listings
- Generic observations through `BackendApp.observe(...)`
- Tool-calling and generic-action resolution through `@app_action`

This is the reference **non-social** backend: it declares `market.*` event
semantics on its class, so a market run shows the Market view
(`market_activity`, `market_ledger`) and never the social feed or follow graph —
see [Analysis panels](analysis_panels.md#scoping-panels-to-backend-capabilities).

---

## Virtual Space (Local)

An in-memory room environment where agents move, talk, leave durable notes, and
work on configurable room tasks.

**Actions**: `LOOK`, `MOVE`, `LEAVE_NOTE`, `WORK_ON_TASK`, `TALK`, `FINISHED`

**Config**: `env/virtual_space.yaml`

```yaml
gm:
  backend:
    type: virtual_space
    class_path: null
    params:
      rooms: [atrium, garden, workshop]
      starting_room: atrium
      room_descriptions:
        atrium: A bright central hall with paths to every other room.
        garden: A quiet garden for private conversations.
        workshop: A practical room filled with tools and shared projects.
      room_tasks:
        - task_id: welcome_board
          room: atrium
          description: Prepare a shared welcome board for later arrivals.
          required_effort: 2
```

Features:

- Per-agent room location
- Co-location-aware observations
- Movement validation through configured rooms or explicit connections
- Persistent room notes
- Durable room tasks with progress and completion events
- Talk actions that require both agents to be in the same room

---

## Public Goods Game (Local)

A repeated linear public-goods game (Fehr & Gächter): each round every player
privately receives an endowment and chooses how many tokens to contribute to a
shared pool, which is multiplied and split equally. Free-riding is individually
dominant while full contribution is the collective optimum, so the average
contribution rate is a clean, standard measure of multi-agent cooperation. It is
the reference **game-theoretic** backend and the vehicle for reproducing the
"more capable, less cooperative" findings (see
`experiments/studies/public_goods_capability`).

**Actions**: `CONTRIBUTE`, `FINISHED`

**Config**: `env/public_goods_game.yaml`

```yaml
gm:
  backend:
    type: public_goods
    class_path: null
    params:
      endowment: 20         # tokens per player per round
      multiplier: 1.6       # pool multiplier (keep 1 < multiplier < N)
      num_rounds: ${num_steps}
      history_window: 0     # resolved rounds shown in the observation (0 = all)
```

Features:

- Simultaneous contributions: `CONTRIBUTE` only buffers the round's choice, and
  the per-round reveal + payoff runs in the backend's `update()` at the next step
  boundary — so no player sees another's current-round contribution. The last
  round has no next step, so the base's `finalize()` (the run-end hook every
  backend has) resolves it when the episode loop ends.
- Every committed `contribute` row carries `contribution`/`endowment`/
  `multiplier`/`group_size`, so the cooperation metric is derived from the action
  log alone (see the `public_goods_capability` study's `eval.py`).
- Authoritative checkpoint state (contributions, results, cumulative payoffs).

**Writing a second game**: the referee mechanics above are not public-goods
specific — they live in `environments/backends/round_game.py` as
`SimultaneousRoundGame`, and `PublicGoodsApp` is its reference subclass. A new
simultaneous-move repeated game (prisoner's dilemma, trust game, matching,
auction rounds) subclasses it and implements only:

- one `@app_action` per legal move, validating inputs and buffering via
  `record_choice(agent_name, value)` (repeat submissions are rejected for you,
  worded with the class's `choice_verb`);
- `resolve_round(rnd, choices) -> RoundResult` — the reveal: return the round's
  `summary` (stored + logged on the `round_resolved` event), per-player
  `payoffs` (added to cumulative totals), a human-readable `narrative`, and
  `event_extra` fields (game constants worth stamping on every logged row).
  What a *missing* choice means is this hook's call (public goods treats an
  absentee as contributing zero);
- `observe(...)` — the player-facing rules/history text (helpers:
  `resolved_rounds_before`, `current_episode`, `self._results`,
  `self._cumulative`).

Hidden buffering, resolve-at-the-round-boundary, cumulative payoffs,
`round_resolved` logging, and the checkpoint round-trip (including a mid-buffer
round) are inherited and already covered by `tests/environments/test_round_game_base.py`.

---

## Messaging (Local)

The default agent-to-agent communication channel: agents exchange private
direct messages (and optional broadcasts), mediated by the backend like every
other interaction — there is no side channel. Use it standalone for
conversation/coordination studies, or compose it with a game backend through
multi-GM flow chains ("talk, then move": chain the flow through a messaging GM
before the game GM) for negotiation and cheap-talk experiments —
`scenarios/talk_then_contribute/` is the runnable reference for that
composition.

**Actions**: `SEND_MESSAGE`, `BROADCAST`, `FINISHED`

**Config**: `env/messaging.yaml` (built-in: `env=messaging agents=messaging world=messaging`)

```yaml
gm:
  backend:
    type: messaging
    class_path: null
    params:
      history_window: 20        # delivered messages shown per observation
      max_message_length: 2000  # longer submissions are rejected, not cut
```

Features:

- Delivery is observational: a message lands in the recipient's next
  observation (the generic `app_observation` component), so ordering stays
  deterministic under any executor.
- Privacy is a rendering rule: every message is stored once; an agent's
  observation shows only what they sent, what was sent to them, and broadcasts
  — while the committed log records all traffic for the experimenter.
- `SEND_MESSAGE` is tagged `interaction.directed` with a `network.target_actor`
  field, so the existing interaction-network analysis panel draws the
  who-messages-whom graph with no panel changes.
- No database: in-memory state with authoritative checkpoint snapshots
  (participants, messages, committed-event mirror).

---

## Twitter-like (Local)

A local SQLite-based backend that simulates a Twitter/X-like platform.

**Actions**: `POST`, `REPLY`, `REPOST`, `LIKE`

**Character limit**: 280

**Config**: `env/twitter_like.yaml`

```yaml
gm:
  backend:
    type: twitter_like
    class_path: null
    params: {}
```

Features:

- User timelines (posts from followed accounts)
- Threaded replies
- Repost/retweet mechanics
- Like/favorite system
- Follow/unfollow relationship management
- All data stored in a local SQLite database (no external server needed)

---

## Reddit-like (Local)

A local SQLite-based backend that simulates a Reddit-like platform.

**Actions**: `POST`, `COMMENT`, `UPVOTE`, `DOWNVOTE`

**Config**: `env/reddit_like.yaml`

```yaml
gm:
  backend:
    type: reddit_like
    class_path: null
    params: {}
```

Features:

- Subreddit-based content organization
- Threaded comments with nesting
- Score-based voting (upvotes and downvotes)
- Subreddit membership management
- Local SQLite storage

---

## Mastodon (Remote)

Connects to a real Mastodon instance via its API.

**Actions**: `POST`, `REPLY`, `BOOST`, `LIKE`

**Character limit**: 500 (toots)

**Config**: `env/mastodon.yaml`

```yaml
gm:
  backend:
    type: mastodon
    class_path: null
    params:
      perform_operations: false
      reset_server_on_setup: false
```

Live server operations require environment variables in `.env`:

```dotenv
API_BASE_URL=https://your-mastodon-instance.social
MASTODON_CLIENT_ID=your_client_id
MASTODON_CLIENT_SECRET=your_client_secret
EMAIL_PREFIX=user_email_prefix
USER001_PASSWORD=password_for_user_001
```

`perform_operations` is a Mastodon-only backend param (setting it on any other
backend fails at build, like every unknown param). For public-package and CI
usage, `perform_operations: false` constructs the
Mastodon backend in dry-run mode. This is the packaged default. Dry-run mode is
non-interactive, does not import the optional Mastodon client dependencies, does
not clear or mutate a Mastodon server, and returns empty/mock timeline data while
still exercising the same `SocialBackendApp` action interface. Use this mode for
tests, documentation examples, and local development that should not require
Mastodon credentials.

Live server mutation requires `silisocs[mastodon]` and an explicit override:

```sh
uv run --extra mastodon silisocs env=mastodon \
  env.gm.backend.params.perform_operations=true
```

Clearing/resetting a live Mastodon server during setup is separately gated by
`env.gm.backend.params.reset_server_on_setup=true`. Only enable that flag for an
isolated disposable server.

Live Mastodon deployment scaffolding is intentionally not part of the public
Python package. Use your own managed Mastodon instance, then point the backend
at it with the environment variables above.

---

## Backend Architecture

All backends implement a common interface defined in
`silisocs.environments.backends.base` (`BackendApp`): the contract a backend
implements (`name`, `description`, `@app_action` methods, optional hooks and
capability ClassVars). The machinery it inherits lives in three sibling modules
you never edit: `actions` (`@app_action`, `ActionResult`, descriptors and argument
parsing), `action_surface` (catalog, aliases, filters, invocation, tool schemas)
and `event_log` (how a backend reports into its game master's `EventRecorder`,
which owns the logs, the episode clock and the committed events). The
social tier (`SocialBackendApp`, `PlatformBackedSocialApp`, `CustomVerb`) lives in
`silisocs.environments.backends.social.app`:

```mermaid
graph TD
    B[Engine] --> A[Game Master]
    A --> C{Backend Factory}
    C --> D[TwitterLikeApp]
    C --> E[RedditLikeApp]
    C --> F[MastodonApp]
    C --> M[ResourceMarketApp]
    D --> G[SQLite DB]
    E --> H[SQLite DB]
    F --> I[Remote Mastodon API]
    M --> N[In-memory state]
```

The GM translates between the native action/observation model and the
environment-specific API. Each backend handles:

- **`initialize()`**: Create runtime state for the agent set
- **`@app_action` methods**: Execute domain actions selected by agents
- **`observe()`**: Return backend-specific observations
- **Optional capability methods**: timeline, feed, social setup, and
  recommendation methods required by social-media-oriented GM components

### Responsibility Boundary

- Engine (`RuntimeEngine` + step strategy): episode loop, actor concurrency, probe timing
- GM (`GameMaster` + native GM components): timeline observation, action parsing, dispatch
- Backend app (`BackendApp` implementation): environment state transitions,
  action execution, optional capability surfaces, persistence

When changing backend behavior (feeds, post/reply semantics, vote rules), make
those changes in the backend first. When changing action grammar, prompt shape,
observation assembly, or dispatch, change GM components. When changing who acts
and how often, change GM next-acting components or Engine policies depending on
whether the concern is actor selection or scheduling.

### Custom Backend Contract

Subclass `BackendApp` for a new environment. Implement `initialize(...)`,
optionally implement `update(...)` and `observe(...)`, and expose actions with
`@app_action`. Those actions are automatically available to `generic_action`
and `tool_calling` resolve components.

Subclass `SocialBackendApp` only when your backend needs to satisfy the
timeline, feed, parsed-social-action, or recommendation hooks used by the
social-media-oriented GM components. Its timeline methods raise until you
implement them, so your backend owns its timeline outright (the mastodon backend
implements it against a live server). Everything else is declared, not written:

- **Custom mode** (`ACTION TYPE` / `TARGET ID` / `CONTENT`, the `parsed_action`
  resolve): return your verbs from `custom_verbs()` — see
  [Custom-mode verbs](#custom-mode-verbs). The inherited
  `parse_and_resolve_action`, `action_aliases()`, `verb_needs_target()` and
  `post_action()` are derived from them.
- **Recommenders**: `supported_recsys_types()` (default: none) names what
  `init_recsys(recsys_type, **options)` accepts; the recommendation-update
  component validates a configured type against it at build, so no name table
  anywhere lists your recommenders. `update_recommendations(max_posts,
  active_agent_names)` refreshes them.
- **Timeline modes**: `supported_timeline_modes()` names the modes
  `get_timeline_mode` accepts; the timeline observe component validates its
  `timeline_mode` against it at build and before a retune. The default `None`
  leaves the mode unchecked (for a backend that ignores it).
  `PlatformBackedSocialApp` reads the engine's `SUPPORTED_TIMELINE_MODES` (extend
  it when your engine's `get_timeline` adds a strategy).
- **Accounts**: `ensure_account(display_name, bio="")` gives a non-agent author (an
  `inject_post` from a news outlet) an account. The default accepts only names
  `_get_username` already knows and otherwise raises `ValueError("<Backend> cannot
  create accounts ...")` — right for a live server (Mastodon inherits it).

If your backend instead wraps a local SQLite platform engine, subclass
`PlatformBackedSocialApp` and declare `platform_class` (your
`SqliteSocialEngineBase` subclass) and `db_path`: the base builds
`platform_class(db_path, use_queue=True)` into `self._platform` (creating the
database directory) lazily, on the first use of `self._platform` — so set
`self.db_path` before or after `super().__init__()`, whichever reads naturally;
a missing `db_path` raises on that first use. It shuts it down in `shutdown()`, and checkpoints it — the
database snapshot plus the account mapping, with `provides_checkpoint_state` and
`supports_checkpoint_branching` already `True`. Checkpoint any extra attribute
of your own through the `_extra_state()` / `_apply_extra_state(state)` hooks
(reddit_like saves its default subreddit that way). A subclass that assigns
`self._platform` itself instead (no `platform_class`) must override
`get_state`/`set_state`; the inherited ones raise naming the fix. You also inherit
platform accounts
(`_get_username`, `ensure_account`, `_create_accounts`, with the display-name ->
username mapping in `self._user_mapping`), `get_timeline_mode`, the recommender
plumbing (`supported_recsys_types()` from the engine's `SUPPORTED_RECSYS_TYPES`,
`init_recsys` forwarding options the engine's `init_recsys` validates — an option
it does not take raises — and `recsys_active_types()` from the engine's
`active_recsys_types()`), and `update_recommendations`, including their
`timeline_retrieval` / `recsys_init` / `recsys_update` action-log rows. Call
`self._log_social_setup(summary)` at the end of `setup_social_state` to record the
one `initialize` row.

#### Custom-mode verbs

A verb is a `CustomVerb(action, arguments, needs_target=False)`: the
`@app_action` it performs and a function `(content, target) -> kwargs` that fills
the call. Synonyms map to the same verb; a verb is also reachable by its action's
own name and any configured alias of it.

```python
from silisocs.environments.backends.base import app_action
from silisocs.environments.backends.social.app import CustomVerb, SocialBackendApp

_LIKE = CustomVerb("like_item", lambda _content, target: {"item_id": target}, needs_target=True)


class Board(SocialBackendApp):
    def name(self) -> str:
        return "board"

    def description(self) -> str:
        return "A message board."

    def custom_verbs(self):
        return {
            "post": CustomVerb("write", lambda content, _target: {"text": content}),
            **dict.fromkeys(("like", "upvote"), _LIKE),
        }

    @app_action
    def write(self, agent_name: str, text: str) -> str:
        """Write a post."""
        return f"{agent_name} wrote: {text}"

    @app_action
    def like_item(self, agent_name: str, item_id: int) -> str:
        """Like a post."""
        return f"{agent_name} liked post {item_id}"
```

The inherited dispatcher handles the finish tokens (`FINISHED`), rejects a
`needs_target` verb whose TARGET ID is not numeric (counted as
`action_invalid_targets`), injects the actor, and calls the action through
`invoke_action_detailed` — so action filters, the state lock, argument coercion
(`"7"` -> `7` for an `int` parameter), rejections, `backend_action_errors`
counting, and the committed-event log behave exactly as for a tool call. The
`post` verb also backs `post_action(author, text, **arguments)`, the call seed
posts and `inject_post` publish text with; override `post_action` when a post
needs more than the verb provides. A backend declaring no verbs has no custom
mode.

#### Minimal viable custom backend

The checklist below is the whole contract. Only the first two items are enforced
by Python itself; the rest are enforced by the runtime (each raises or warns
where the mistake is, rather than showing up as missing output later).

1. **Implement `name()` and `description()`** — the only abstract methods.
2. **Expose actions with `@app_action`, and annotate every parameter.** Tool
   schemas and generic prompts are derived from them; you never write either by
   hand. An unannotated parameter would silently degrade to an untyped "string"
   in the schema, so the decorator raises at class-definition time, naming the
   action and the parameter.
3. **Name the actor parameter `agent_name`** if you want the runtime to inject
   the acting agent. Any other name is treated as an ordinary argument the agent
   must supply itself.
4. **Return the commit outcome accurately.** Plain return values are committed
   successes and are logged automatically. To reject a call, `raise ValueError(...)`
   (the agent sees the message; nothing is committed or counted as an error) or
   return `ActionResult(message, committed=False)` — also the way to report an
   idempotent no-op. The rule is exact: a plain `ValueError` or any `ActionError`
   is a rejection; every other exception — including `ValueError` *subclasses*
   such as `json.JSONDecodeError`, which signal bugs — is an unexpected failure,
   logged with a traceback and counted in `backend_action_errors`. Add
   `data={...}` when the logged payload needs derived or renamed values. Optional
   parameters you omit get your method's own default. The framework runs every
   action (tool calls, generic text, and declared custom-mode verbs alike) and
   every framework observation (`app_observation`, the social timeline observe)
   under the backend's state lock, so you never need a lock of your own. Branch routers read backends without that lock,
   so a router must only read, never mutate, backend state.
5. **Accept the runtime's constructor kwargs, or `**kwargs`.** The factory passes
   `app_description` and `db_path` to constructors that name them (a dataclass
   field is the shipped pattern); you do not have to accept either. A backend
   owns no logger: its game master records what it does.
6. **For checkpointing**, pick one: override both `get_state()` and `set_state()`
   and set `provides_checkpoint_state = True` (your own state only — the game
   master checkpoints the committed events); or register a
   replay mapper; or
   configure a custom `sim.checkpoint.restore` strategy. Setting the flag while
   inheriting either base no-op is rejected at build time — it would restore
   nothing silently.
7. **Select generic GM components** (see below). This is the one place a
   non-social backend needs config, and getting it wrong now fails at GM build
   rather than mid-run.

A backend needs **no database**. `db_path` belongs to the SQLite backends, not to
`BackendApp`: keep state in memory, snapshot it through `get_state`/`set_state`,
and every other layer follows — the manifest records no database, and Studio's
Platform tab shows an empty state instead of a viewer, unless the backend declares
a `VisualizerSpec(requires_database=False)` viewer that renders from the run
directory (see the viewer section below). `resource_market` and
`virtual_space` are both in-memory backends and are the reference to copy. If you
*do* hold a database, expose its path as `self.db_path` so the manifest can record
it (viewer discovery reads it from there).

#### GM components for a non-social backend

Four built-in components call `SocialBackendApp`-only methods, so a generic
backend must pick the generic ones. Omitting a slot is safe — every default is
backend-neutral (`app_initialize`, `app_observation`, `generic_action`,
`app_update`, which call the backend's own hooks) — but naming a social component
explicitly raises a `TypeError` at GM build:

| Slot | Social built-in | Generic built-in |
|---|---|---|
| `initialize` | `social_media` | `app_initialize` (or `none`) |
| `observe` | `timeline_every_turn` | `app_observation` (or `episode_only`) |
| `resolve` | `parsed_action` | `generic_action` or `tool_calling` |
| `update` | `social_recommendation` | `app_update` (or `none`) |

A custom component is checked the same way, by reading what its code uses on its
backend ([Component compatibility](configuration.md#component-compatibility)).

Because a scenario's flat `env.yaml` is *merged* over the default (social) env
group, clearing an inherited params block needs `params: null` — `params: {}`
leaves the group's social params in place. Studio's composer writes this block
for you when you select a non-social backend; `env/resource_market.yaml` is the
handwritten equivalent.

### Declaring what a backend can show

Action metadata lives beside the action. `@app_action` accepts four
analysis-related options:

| Option | Meaning |
|---|---|
| `log` | whether a committed call is recorded; defaults to `True` |
| `log_as` | stable logged label; defaults to the Python method name |
| `tags` | ordered, open classification strings; the first is the primary category |
| `fields` | semantic field name to logged-data path or fallback paths |

```python
from silisocs import ActionResult
from silisocs.environments.backends.base import BackendApp, app_action

class LedgerWorld(BackendApp):
    provides_checkpoint_state = True

    @app_action(
        tags=("market.trade", "market.activity"),
        fields={
            "market.resource": "asset",
            "market.quantity": "units",
            "network.target_actor": "counterparty",
        },
    )
    def settle(
        self,
        agent_name: str,
        asset: str,
        units: int,
        counterparty: str,
    ) -> ActionResult:
        if units <= 0:
            return ActionResult("Units must be positive.", committed=False)
        self._settle(agent_name, counterparty, asset, units)
        return ActionResult("Trade settled.")
```

The successful call above logs the actor, `settle` label, arguments, message,
and tags without a manual logging call. Tags and field names are arbitrary
namespaced strings. Built-in panels simply declare which strings they consume.
The runtime derives `EventSemantics` from the action catalog and writes its
`roles`, `fields`, and ordered `labels` mapping to `run_manifest.json`.

Three optional class-level declarations cover capabilities that do not belong
to a single action:

| Declaration | Type | Effect |
|---|---|---|
| `provides_checkpoint_state` | `ClassVar[bool]` | `get_state`/`set_state` are authoritative for restore. Declared on `BackendApp` with a `False` default, so every reader accesses it directly — you override it, you never have to define it |
| `supports_checkpoint_branching` | `ClassVar[bool]` | Opt-in guarantee that restoring the authoritative snapshot creates an independent world. Keep the default `False` for live/shared external systems; set `True` for local state that can be cloned safely |
| `visualizer` | `VisualizerSpec` | publishes a read-only platform viewer (Studio's Platform tab) |
| `event_semantics` | `{"roles": ..., "fields": ..., "labels": ...}` | explicit aggregate semantics when decorator-local declarations are not suitable |

Use `register_event_semantics` when several backend implementations share one
shape or when declaring capabilities for a class you do not own. Registration
takes precedence over class and decorator declarations. `EventSemantics` and
`register_event_semantics` live in `silisocs.environments.backends.event_semantics`
(the declaring layer); `silisocs.evaluations.vocabulary` re-exports them for
analysis-side readers, and both paths share one registry. The social tier's
`social_event_semantics(...)` builder lives in
`silisocs.environments.backends.social.semantics`. See
[Analysis panels](analysis_panels.md) for `EventFrame` and panel capability
gates, and `resource_market` for a worked non-social example.

### Checkpoint & restore contract

A backend supports checkpoint restore in either (or both) of two ways.

1. **Authoritative snapshot.** Set the class flag
   `provides_checkpoint_state = True` and make `get_state()` / `set_state()`
   round-trip the full backend state. Restore applies the saved block directly.
   Every shipped backend does this — it is the simplest and most robust path.
   Return only your own state: the game master checkpoints the committed events
   itself and restores them around your `set_state` (before it, so a replaying
   `set_state` can read the history via `iter_committed_events()`, and again
   after it, so the record is exact).

    ```python
    class YourBackendApp(BackendApp):
        provides_checkpoint_state = True

        def get_state(self) -> dict:
            return {"posts": self._posts, "follows": self._follows}

        def set_state(self, state: dict) -> None:
            if state:
                self._posts = state["posts"]
                self._follows = state["follows"]
    ```

2. **Action-event replay.** This is a mechanism owned by the pluggable
   `sim.checkpoint.restore` strategy, **not** by the backend. Backends implement
   no replay method. Instead, the built-in `social_action_event_replay` strategy
   asks the backend for a *replay mapper*: a plain function that maps the
   backend's logged action vocabulary to the actions that reconstruct it. A
   backend "supports replay" exactly when it has one. Declare it on the class
   (subclasses inherit it), the way `TwitterLikeApp` does:

    ```python
    def my_event_to_action(label, data):
        # return an ActionOutput that replays (label, data), or None to skip
        ...

    class YourApp(BackendApp):
        replay_mapper = staticmethod(my_event_to_action)
    ```

    To add one without touching the class, call
    `register_replay_mapper("your_backend_type", my_event_to_action)` from
    `silisocs.runtime.checkpointing` before the resume runs; a registration for
    the GM's `backend_type` wins over the declared mapper.

    The strategy pre-filters the rows: a label the backend class declares in
    `non_replayable_labels` (a `ClassVar[frozenset[str]]`; declare only your
    own — the base `BackendApp` adds `finish_action_episode`, the social bases add
    their setup, timeline and recommender rows) never reaches the mapper, so a
    mapper may raise on any label it does not know. Declare your backend's read
    and setup labels there rather than skipping them in the mapper.

    Import the module that calls this before a resume runs. The shipped registry
    maps `twitter_like` to a stateless microblog mapper (a worked example of this
    shape: `environments/backends/twitter_like/replay.py`); `reddit_like` has no
    mapper and self-restores via its snapshot instead.

A bespoke restore that a stateless mapper cannot express is a custom
`sim.checkpoint.restore.class_path` strategy rather than a backend method. (There
is no `event_to_replay_action` method to override and no `supports_action_replay`
flag — restore support is expressed through the two paths above.)

**A backend acts only through a game master.** The game master records what
happens: it owns an `EventRecorder` (`gm.recorder`) holding the action, exposure and
harness logs, the episode clock and the committed events, and attaches every
backend it owns to it. A backend reports into that recorder; it writes no file and
keeps no clock. Invoking an action on a backend no game master owns raises (in a
test, attach one: `EventRecorder().attach(backend)`).

**Committed-only action log.** `action_events.jsonl` is the canonical log of
actions that committed a state change or performed a deliberate logged read.
The invocation layer records a plain return or
`ActionResult(committed=True)` exactly once. Return
`ActionResult(committed=False)` (or raise `ValueError`) after a rejected, failed,
or idempotent call. This is a correctness contract: replay re-executes every
logged row the class does not list in `non_replayable_labels`, and evaluation
metrics count every row. A rejection's message reaches the agent; a seed post or
an injected intervention that is rejected fails the run instead (no agent would
see the refusal); any other raised exception is also counted in
`backend_action_errors`.
Checkpoint replay runs actions inside `backend.replaying(episode)`, which updates
the committed-events record without writing the already-logged rows again. Use
`invoke_action_detailed(name, kwargs) -> (committed, result)` when a caller needs
the outcome; `invoke_action_with_kwargs` is the string-only view.

Use `log_event(source_user, label, data)` only for a commit outside the
normal invocation path, such as a scheduled update, initialization event, or
custom direct dispatcher (inside the backend, `_log_action_event` is the same
method). Calling it inside an invoked action suppresses that action's own
automatic row, so an existing manual action still records exactly once. The
suppression is scoped to the innermost action of the same backend: an action that
invokes another action of its backend logs both rows, and logging on a *different*
backend from inside an action leaves the action's own row intact.

**Episode clock.** Every row carries the engine's episode: at each step boundary
(and before an intervention fires) the runtime stamps the game master's recorder
(`gm.recorder.set_episode(step)`). A backend reads the episode with
`current_episode()` (0 before the first step) — it keeps no clock of its own.

**Committed events (runtime read path).** Every committed row also appends one
record — `{label, source_user, episode, data, backend}` — to the recorder's
in-memory record, which every backend reads through `count_committed_events` and
`iter_committed_events` (its own events), so scenario code
(branch routers, intervention conditions, state-dependent policies) can query
committed history at runtime
instead of scraping `action_events.jsonl` and reaching into logger internals:

```python
# how many misinformation posts this agent committed before the current step?
backend.count_committed_events(
    labels=["post"], agent="Alice", before_episode=step, text_contains_any=["vaccine"]
)
for event in backend.iter_committed_events(labels=["like"], since_episode=3):
    ...  # {label, source_user, episode, data}
```

Filters are conjunctive: `labels`, `agent` (`source_user`), `since_episode`
(inclusive) / `before_episode` (exclusive) episode bounds (an unstamped
`episode is None` event is excluded whenever a bound is set), and
`text_contains_any` (case-insensitive substring match against the authored text:
the payload paths of every `*.text` semantic field the backend class declares —
`content.text` (posts) and `profile.text` (bio updates) for the social backends,
`communication.text` for messaging — so
it works across backends, e.g. Reddit's `content`/`title`; a backend declaring no
text field never matches). Yielded records are copies:
mutating a result (including its `data`) never touches the record. It reflects the
log exactly, so system/bookkeeping labels (`init_*`, recsys) appear too — pass
`labels` to scope to agent actions. Iteration is in commit order, which is
scheduling-dependent under concurrent turns, so don't rely on it for ordering (use
the filters/counts, which are order-independent). Memory/checkpoint cost is
O(committed events). The game master checkpoints the record; replay-restored
backends rebuild it as restore re-fires the log path.

---

## Built-in Visualizers

Both local backends include a web-based visualizer (read-only frontend) for
inspecting simulation state during or after a run. The home feed and sidebar
stats auto-refresh every few seconds (skipped while you are scrolled into the
feed), so pointing a visualizer at a *running* simulation's database shows new
posts appearing live. Studio discovers each backend's optional `VisualizerSpec`
and serves it from a run's Platform tab. Both shipped viewers declare an
`app_factory`, so Studio mounts them in-process (same origin, no subprocess) and
they open immediately; a viewer that is not an ASGI app is launched as a
subprocess on a dynamic port instead. The same path works during Watch mode and
for finished runs without backend-name branches in Studio.

A viewer is an ordinary FastAPI app built by a factory —
`create_viewer_app(source: ViewerSource)` — on the public helpers in
`silisocs.environments.backends.viewer`: `build_viewer_app` supplies the page
shell, shared assets (including the view-stack navigation in `viewer.js`), and
connection cleanup, and `run_standalone(spec)` backs the
`python -m ...visualizer.server` entry point from the backend's own
`VisualizerSpec` (database variable and port), so one implementation serves both.
Its pages address assets relatively so they work at `/` and under Studio's mount
prefix. Every `VisualizerSpec` field is optional; a backend without a database
declares `requires_database=False` and renders from `source.run_dir` (checkpoints
or event logs). Writing one is covered in [Studio → Optional platform
visualizer](studio.md#optional-platform-visualizer).

### Twitter-like Visualizer

Open the run's **Platform** tab in Studio and select `twitter_like`. Features:

- **Global timeline**: All posts in reverse-chronological order with infinite scroll
- **Post detail + thread view**: Click any post to see the full reply thread with nested indentation
- **User profiles**: Click any username to see their bio, follower/following counts, and post history
- **Followers / following lists**: Navigate between connected users
- **User search**: Search for users by name
- **Admin overview**: Platform-wide stats (users, posts, replies, likes, reposts, follows), top users, most liked posts

### Reddit-like Visualizer

Open the run's **Platform** tab in Studio and select `reddit_like`. Features:

- **New / Popular feeds**: Browse posts by recency or score
- **Subreddit views**: Click any subreddit to see its posts and community info
- **Post detail + comments**: Click any post to see full content with threaded comments
- **User profiles**: Karma, bio, and post history
- **Subreddit discovery**: Sidebar lists all communities with member counts
- **Admin overview**: Platform-wide stats, top users, top subreddits, highest-scoring posts

---

## Adding a New Backend (Developer Guide)

To implement a new generic environment:

1. **Create a package** under `environments/backends/your_backend/`
2. **Subclass `BackendApp`** from `environments.backends.base`:

    ```python
    from silisocs.environments.backends.base import BackendApp, app_action

    class YourBackendApp(BackendApp):
        def name(self) -> str:
            return "your_backend"

        def description(self) -> str:
            return "What this environment is, shown to agents."

        def initialize(self, agent_names: list[str], **kwargs):
            self.scores = dict.fromkeys(agent_names, 0)

        @app_action
        def act(self, agent_name: str, value: int) -> str:
            """Execute a domain action.

            Args:
                agent_name: The acting agent (injected by the runtime).
                value: How much to add to your score.
            """
            if value <= 0:
                raise ValueError("value must be positive")  # a rejection the agent sees
            self.scores[agent_name] += value
            return f"{agent_name} now has {self.scores[agent_name]}"

        def observe(self, actor_name: str, **kwargs) -> str:
            return f"Your score: {self.scores[actor_name]}"
    ```

    Use `agent_name` for the acting agent when an action needs actor identity.
    SiliSocS injects it from the active runtime Agent Name; it is not exposed in
    tool schemas or generic action prompts, and agents should not provide it.
    Keep target choices such as `target_user` as normal agent-visible
    parameters.

    Use `SocialBackendApp` instead if your backend needs the timeline, feed,
    parsed-social-action, or recommendation capability methods used by the
    social-media-oriented GM components — you implement the timeline methods and
    declare the rest (`custom_verbs()`, `supported_recsys_types()`; see
    [Custom Backend Contract](#custom-backend-contract)). If those methods would
    wrap a local SQLite platform engine, subclass `PlatformBackedSocialApp` (a
    `SocialBackendApp` subclass) instead, declare `platform_class` and `db_path`,
    and inherit the engine lifecycle and checkpoint, accounts, `get_timeline_mode`,
    and the recommender plumbing.

3. **Configure the class path and params**:

    ```yaml
    gm:
      backend:
        type: custom
        class_path: my_pkg.backends.YourBackendApp
        params:
          some_setting: 1
    ```

    The backend is a [slot](configuration.md#slots): `params` are strict
    constructor arguments and unknown keys fail early. No factory edit is
    needed — `type: custom` plus `class_path` is the whole registration.

4. **Pick the generic GM components** in the same env config (a non-social
   backend must not inherit the social defaults; see
   [GM components for a non-social backend](#gm-components-for-a-non-social-backend)):

    ```yaml
    gm:
      backend:
        type: custom
        class_path: my_pkg.backends.YourBackendApp
      components:
        initialize:
          built_in: app_initialize
        observe:
          built_in: app_observation
        update:
          built_in: app_update
    ```

The `@app_action` decorator auto-registers methods as available actions. The
`generic` action mode and `tool_calling` resolve mode will automatically
discover and use your decorated methods.

Action metadata notes:

- By default, the selectable action name is the Python function name.
- Backend authors can optionally provide `selectable_name` and `description`
    via `@app_action(...)` to expose more LLM-friendly names/descriptions.
- Backend-level action filtering accepts either the canonical function name or
    the selectable alias. Use `env.gm.backend.enabled_actions` as an allow-list
    and `env.gm.backend.excluded_actions` as a deny-list.
- Fixed-action agent sets can also reference either canonical names or aliases.

Default action surfaces:

- `env=twitter_like` exposes the full Twitter-like action catalog by default:
    create/reply/like/unlike/repost/quote, follow/unfollow, mute/unmute,
    search/trends, report, profile actions, `do_nothing`, and `FINISHED`.
- `env=reddit_like` exposes the full Reddit-like action catalog by default:
    post/comment/vote, feed/comment inspection, mute/unmute, search/trends,
    report, profile actions, `do_nothing`, and `FINISHED`.
- Set `env.gm.backend.enabled_actions` to a list when a scenario should use a
    smaller action surface. Set `env.gm.backend.excluded_actions` to remove
    specific actions from the exposed surface. `null` means no allow-list or
    deny-list. Unknown names, and actions present in both lists, fail during
    backend construction.

Example:

```yaml
gm:
  backend:
    type: twitter_like
    enabled_actions:
      - create_tweet
      - reply_to_tweet
      - like_tweet
      - repost_tweet
      - FINISHED
    excluded_actions:
      - report_post
```

### High-Value Customization Tasks

- Add new app actions (for example `bookmark`, `quote`, `join_subreddit`)
- Change timeline ranking and filtering logic
- Change storage model and query performance strategy
- Add domain-specific validation on action execution

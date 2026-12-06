# AGENTS.md

This file is a contributor guide for LLM coding agents working in this repository.

## 1) What This Repository Is

Silisocs is a native social simulation framework with an optional Concordia
compatibility bridge for legacy scenarios. It has:

- YAML-first scenario and runtime configuration (Hydra + OmegaConf)
- A social-media game-master/environment layer
- Multiple platform backends (Twitter-like, Reddit-like, Mastodon)
- Declarative persona pipeline plus custom builder extension path
- Probe-based evaluation and rich runtime telemetry
- Studio visual workspace for scenario creation, launch, inspection, and analysis

The runtime entrypoint is:

- `src/silisocs/runtime/execution/cli.py` (`cli_main`/`main`: subcommand dispatch
  and the Hydra app), which runs `session.py::run_simulation` (`runner.py` is a
  thin re-export shim kept for the `python -m silisocs.runtime.runner` invocation)

## 2) High-Level Architecture

Core runtime layers:

### 1. Agent Construction Layer
- `src/silisocs/runtime/construction/agent_builders/`
- Builds agent construction specs from `agents.persona_pipeline` and class data sources
- Supports fixed-action set loading and template rendering
- Entry point: `AgentBuilder.build_agent_configs()`

### 2. Agent Runtime Layer
- `src/silisocs/agents/base_agent.py` — Abstract Agent interface (shared
  primitives beside it: `model_call.py` plans a model call, `history.py` keeps
  observation history)
- `src/silisocs/agents/native.py` — default LLM-backed native agent
- `src/silisocs/agents/fixed.py` — deterministic fixed-action agent
- Custom agents subclass `Agent`, accept a `LanguageModel`, implement
  `name`, `observe(str)`, and `act(ActionSpec) -> ActionOutput`
- A text-acting game master in `custom` mode needs an action prompt for every agent
  that reads one: `construction/game_masters.py::require_action_prompts` checks
  each built agent against the action-prompt component serving its flow; a class that never reads the
  prompt declares `reads_action_prompt = False` (FixedAgent)
- To add a custom agent, point `persona_pipeline.classes.*.class_path` at the
  runtime class and provide strict constructor `params`

### 3. Game Master Layer (Component-Slotted Architecture)
- `src/silisocs/environments/gm/base_game_master.py` — Base coordinator
- `src/silisocs/environments/gm/game_master.py` — ComponentGameMaster and MultiFlowGameMaster
  (the turn pipeline); `gm/checkpoint.py` (its checkpoint payload) and
  `gm/routing.py` (which component serves a flow) sit beside it
- `src/silisocs/environments/gm/components/` — Pluggable components:
  - `next_acting.py` — Determine which agent acts next
  - `observe.py` — Generate timeline/episode observations
  - `resolve.py` — Parse agent output into backend actions
  - `app_update.py` — Schedule backend/recommendation updates
- To add custom component: implement `Component` interface, set in `env.gm.components.{role}.class_path`
- **One role table, one build path.** `components/factory.py::ROLE_SPECS` names each
  role's base class, built-ins, default and runtime kwargs; every role builds through
  `build_component` / `build_role_components` on `runtime.class_loading.build_slot`
  (errors name the slot path, e.g. `env.gm.components.observe`, or the GM's
  `components_path` in multi-GM). The plain `ComponentGameMaster` is the flow-routing
  GM with `routes_flows = False`; `MultiFlowGameMaster` only flips it.
- **A GM owns its backend, or several (`backends:`), and records what happens.**
  The GM owns an `EventRecorder` (`backends/event_log.py`, `gm.recorder`): the
  action/exposure/harness logs, the episode clock the engine stamps
  (`recorder.set_episode`), and the committed events, which it checkpoints. Every
  backend it owns is attached to it and reports into it; a backend no GM owns cannot
  act (invoking raises), and the Tool Bridge has no path around the GM. With several
  backends, every component gets them all as a `gm/backend_set.py::BackendSet` in
  its `backend` slot — one catalog of `<backend>__<action>` names, execution routed
  to that backend, and the neutral hooks (`initialize` / `observe` / `update`) run on
  each. Backends own no components. **Which backend a component runs on is read
  from its code** (`components/backend_use.py::component_backend`, at build and
  hot-swap; it reads the game master's backend only as the framework hands it over,
  see §6): the set when it has every name the class uses on its backend, else the
  one backend that has them all (so a single-backend component is reused
  unchanged), else a build error (missing, or ambiguous); `resolve` and
  `action_prompt` never narrow (the prompt, Tool Bridge and resolve must name
  actions alike), so one fitting a single backend is a build error; and an
  initialize / observe / update slot must reach every backend
  (`factory._require_every_backend`, via `compose.backends_run_on`), so a
  single-backend one alone in its slot is a build error naming the compose to
  write (`{backend: <name>, built_in: none}` leaves one out on purpose);
  `required_backend` is an optional declaration on top. **`compose`** (`components/compose.py`, a built-in of
  initialize / observe / update) runs several components in one slot: its `parts`
  are ordinary slots of the role, run in order, and it is the ONE place a backend is
  named — a part with `backend: <name>` runs on that backend alone
  (`ComposedComponent.part_backends`); any other component, and any part naming
  none, is given all the backends. It is one component to the GM (flow
  routing, retuning, checkpoint — each part's state saved with its class and backend
  — hot-swap), and the GM runs a plain update compose's parts one by one
  (`compose.leaf_components`) so each gets the roster it declares; a compose that
  overrides `update` is run as one component.
  Coupling between backends lives only in components
  and recorded actions, never in a backend holding another. The GM writes one log
  whose rows name their `backend`; readers that list backends (manifest,
  silent-backend check) iterate `base_game_master.named_backends`
  (`<gm>.<backend>` records). Engine, step strategies and chains see it as one GM.
- **The GM owns what every component shares**, so a custom component stays thin: it
  stamps the resolve `action_format` and a harness agent's Tool Bridge onto the
  action spec, runs each harness tool call mid-turn through the resolve component
  under its `turn_lock` (`execute_tool_call`; the engine takes the same lock),
  short-circuits the finished `harness_turn` payload before resolve, executes a
  typed tool call (seed posts, injected actions) through the shared
  `components/resolve.py::execute_tool_calls` path when the agent's resolver reads
  text only (`consumes_tool_calls = False`), and binds the
  slot's `flow_action_filters` onto the public `ResolveComponent` base
  (`set_flow_action_filters` / `action_allowed` / `reject_filtered_action`, backed by
  `components/action_filter.py::FlowActionFilter`). A resolver reports the
  turn-ending signal as `ResolveReport(..., finished=...)` (`FINISH_TOKENS` in
  `runtime/types.py`); turn policies read it and fall back to scanning the text only
  for a plain-string custom resolve.
- **Observe components share one base** (`components/base.py::ObservationComponent`,
  re-exported from `observe.py`: backend, flow tags, the `episode_observation_flows`
  short-circuit; implement `observe_agent(agent_name, flow)`). An empty slot gets the
  role's backend-neutral default (`factory.ROLE_SPECS[role].default`). No flow name is
  special: an agent class declaring `wants_episode_observation = True` (FixedAgent)
  gets `EPISODE: <n>` from the game master whatever observe component serves it;
  other flows get it only when listed in `episode_observation_flows`.
  Backend-specific observe params are declared by the backend's own
  `BackendApp.observe(...)` signature and validated against it at build.

### 4. Engine Layer (Execution Policies)
- `src/silisocs/simulation_engines/base_engines.py` — `RuntimeEngine`, the single
  strategy-driven engine (startup, per-step GM updates, action concurrency, retry
  telemetry, probe phases). Traversal is *chosen* by the step strategy —
  `build_engine` selects it from `sim.engine.step.built_in` — but *executed* by the
  engine's `SchedulingMixin` (`simulation_engines/scheduling.py`), which owns three
  shapes: `execute_batches`, `execute_chain_groups`, and `execute_staged_groups`.
  Every shipped step strategy composes those. Scenario/project code selects a custom
  `StepStrategy` with `sim.engine.step.class_path`; if that is still too narrow, it
  selects a custom whole engine with `sim.engine.class_path`. Add another
  `SchedulingMixin` execution shape only when upstreaming a reusable built-in, never
  merely to express one scenario or reproduction.
- `src/silisocs/simulation_engines/policies/` — loop, step, and turn policies:
  - Turn policy: `single_action`, `fixed_count`, `open_ended`
  - Step policy: `base`, `sequential`, `flow`, `multi_gm`, `multi_gm_serial`, `multi_gm_staged`,
    `autonomous` (no lockstep: agents free-run concurrently until an action budget or
    deadline ends the episode; the Tool Bridge enforces a harness agent's budget inside
    its turn via `ToolSurface.bind_budget`; the step-built-in registry is
    `policies/factory.py::STEP_STRATEGY_BUILT_INS`, and a built-in's own constructor
    params pass config validation)
  - Loop policy: default episode loop
- To add a custom policy: implement the relevant Protocol/ABC and reference it via
  `class_path`

### 5. Backend Action Layer
- `src/silisocs/environments/backends/base.py` — the `BackendApp` contract: what a
  backend implements (`name`, `description`, `@app_action` methods, optional
  hooks, capability ClassVars). The inherited machinery is split by concern into
  `actions.py` (`@app_action`, `ActionResult`, descriptors, argument parsing),
  `action_surface.py` (catalog/`action_catalog()`, aliases, filters, invocation,
  tool schemas) and `event_log.py` (the game master's `EventRecorder`, and how a
  backend reports into it). All of it is domain-neutral and imports nothing
  social; a backend needs no `__init__` call into the base. A backend holds state
  and describes what happens; its game master records it.
- `src/silisocs/environments/backends/social/app.py` — the social tier:
  `SocialBackendApp` is a capability interface on top of `BackendApp` (timelines,
  social state, recommendations, declared custom verbs); `PlatformBackedSocialApp`
  is the opt-in base that implements those against a local platform engine
  (`self._platform`); `social/semantics.py` builds the social event semantics
- `src/silisocs/environments/backends/round_game.py` — SimultaneousRoundGame, the
  reusable referee base for simultaneous-move repeated games (hidden choice
  buffering, resolve-at-the-round-boundary, payoffs, checkpoint round-trip)
- The seven built-in backend types (authoritative list: `_BUILTIN_BACKENDS` in
  `environments/backends/factory.py`, exposed as `registered_backend_types()`):
  - `twitter_like` — TwitterLikeApp, SQLite platform engine (`PlatformBackedSocialApp`)
  - `reddit_like` — RedditLikeApp, SQLite platform engine (`PlatformBackedSocialApp`)
  - `mastodon` — real Mastodon server integration (`SocialBackendApp` directly)
  - `resource_market` — ResourceMarketApp, in-memory produce/list/buy/consume market
  - `virtual_space` — VirtualSpaceApp, in-memory rooms agents move between and talk in
  - `public_goods` — PublicGoodsApp, the reference game-theoretic backend
    (subclasses SimultaneousRoundGame)
  - `messaging` — MessagingApp, the default agent-to-agent
    direct-message/broadcast channel (`env=messaging`)
- Actions discovered via `@app_action(selectable_name=..., description=...)`
- To add custom backend: subclass `BackendApp` (or `SocialBackendApp` / `PlatformBackedSocialApp` for the social capability surface), implement action methods, and select it with `env.gm.backend.type: custom` + `class_path` — no factory edit
- **Vocabulary has one home.** `BackendApp` is domain-neutral. Social vocabulary
  (posts, verbs, display names/usernames, timelines, recsys) lives in
  `SocialBackendApp` (the interface) → `PlatformBackedSocialApp` (SQLite
  plumbing: accounts, recsys wiring) → the concrete apps, which declare data:
  `custom_verbs()` (`{verb: CustomVerb(action, arguments, needs_target)}`, from
  which `parse_and_resolve_action`, `action_aliases()`, `verb_needs_target()` and
  `post_action()` are derived), `supported_recsys_types()`, `supported_timeline_modes()`, `init_recsys()`,
  `ensure_account()`. Social GM pieces (the parsed-action resolver, timeline
  observe, recsys update, social initializer) live in
  `environments/gm/components/social_media/`. Generic code — engines,
  interventions, initializers, checkpointing, evaluations, Studio — asks the class
  for a declared capability (`required_backend`, `action_format`,
  `consumes_tool_calls`, `uses_finish_action`,
  `supported_recsys_types()`, `supported_timeline_modes()`, event semantics) and never keeps a table keyed on
  backend names or action verbs.

### 6. Runtime Orchestration
- `src/silisocs/runtime/execution/cli.py` — CLI entrypoint: subcommand dispatch,
  help screens, and the `@hydra.main` app
- `src/silisocs/runtime/execution/session.py` — `compose_config`/`run_simulation`:
  the top-down run script (build, initialize or restore, run, record). Its
  pieces live beside it: `process.py` (project root, SIGTERM, cwd/stdout restore),
  `output_dir.py` (validation, output directory, fresh vs resume, effective
  config) and `run_record.py` (metrics, health warnings, run events, manifest)
- `src/silisocs/runtime/configuration/` — Config projection, external config
  loading, and validation
- **Failure policy**: prefer failing loudly. A condition the run cannot
  legitimately continue past raises (config errors raise at build/first use, not
  behind an invented default; a framework-initiated action the backend rejects —
  a seed post, an injected intervention — raises through
  `runtime.types.require_committed`, since no agent would see the refusal); what a
  run genuinely survives — one isolated agent turn, one failed harness tool call,
  one routing call that fell back — is COUNTED
  instead, never silently swallowed. Those counters are registered once in
  `evaluations/vocabulary.py::HEALTH_COUNTERS`, which drives the run-end degraded
  warning, `run_manifest.json`'s `health` block, and `RunArtifact.health` together
  (see `docs/usage.md` → "Run Health"). Add a new counter there, and it surfaces
  everywhere; emit it with `SimMetricsCollector.get().increment_counter(...)`.
- Secrets are masked (`runtime/io/redaction.py::redact_secrets`) in
  `effective_config.yaml` (both copies), the Hydra `configs/` snapshot, and checkpoint
  object params, so a run directory stays shareable; nothing reads credentials back
  from it.
- **Run lifecycle records.** The manifest's artifact index comes from
  `evaluations.action_events.RUN_ARTIFACT_FILES` / `EVENT_STREAMS` (add a run file
  there, not in the writer); `build_run_manifest` rejects a status outside
  `RunStatus`; a supervisor whose run process died calls
  `runtime.execution.manifest.mark_run_failed(output_dir, reason)`.
- **Interactive control** (`simulation_engines/control.py`): the `control_file`
  channel has one writer, `write_control_file(path, *, target=None, stopped=False)`
  (Studio uses it), beside its one reader, `ControlFileController`. When the step gate
  blocks, the loop emits a `held` row to `run_events.jsonl`; readers key on it rather
  than inferring a pause.
- **Backend viewers** are declared data plus one public module. A backend class sets
  `visualizer = VisualizerSpec(...)` (every field optional; `requires_database=False`
  lets an in-memory backend render from `run_dir`); its `app_factory` receives a
  `ViewerSource` (`run_dir`, `game_master`, `backend_type`, `database`; call
  `source.require_database()` when you read one) and builds the app with
  `silisocs.environments.backends.viewer.build_viewer_app`; `run_standalone(spec)`
  serves it via `python -m`. `ViewerSource`/`load_viewer_factory` live in the
  dependency-free `viewer_source` module; a declared factory that cannot load
  raises `ViewerFactoryError` (never a silent fallback). Studio keys viewers by
  backend type, or by GM name when several GMs share a type. See
  [docs/studio.md](docs/studio.md) → "Optional platform visualizer".

## 3) Configuration Model

**[docs/configuration.md](docs/configuration.md) is the canonical reference for
every config key, its default, and its semantics — do not restate its tables
here.** A generated key-by-key dump of the packaged defaults (drift-tested in CI)
lives in [docs/config_reference.md](docs/config_reference.md). This section
records only what a contributor needs that the reference does not cover.

Top-level composition (`src/silisocs/conf/experiment.yaml`) defaults to
`world: default`, `agents: default`, `sim: base`, `env: twitter_like`,
`eval: base`. Each group's base file and `@package` directive:

| Group | Base file | `@package` |
|-------|-----------|------------|
| `world` | `world/default.yaml` | `_global_` (keys land at config root) |
| `agents` | `agents/default.yaml` | `agents` |
| `sim` | `sim/base.yaml` | `sim` |
| `env` | `env/twitter_like.yaml` | `env` |
| `eval` | `eval/base.yaml` | `eval` |

**The slot idiom.** Every pluggable piece — engines, loop/step/turn/participation
policies, GM components, backends, memory, checkpoint save/restore, routers,
intervention handlers — is configured as
`{built_in: <shipped> | class_path: <yours>, params: {...}}`. `class_path` wins
over `built_in`; `params` are strict constructor arguments that fail at build on
an unknown key; `params: null` clears an inherited block. The rules are written
once in [docs/configuration.md → Slots](docs/configuration.md#slots), and adding
a slot means documenting it in that table. Anything you add that a user selects
by name should be a slot, not a new config shape. Slots are resolved by
`runtime.class_loading.build_slot` (or `slot_class` when the class must be
inspected before it is built); a new slot calls it rather than re-implementing
resolution.

Note: scenario `world/default.yaml` files REPLACE the base world group (Hydra
searchpath shadowing), so every scenario must re-declare the universal run
params (`num_steps`, `seed`, `output_dir`, ...). Flat scenario
`sim.yaml`/`env.yaml` files are MERGED into the composed config instead —
except that a slot whose `built_in`/`class_path` (a backend: `type`) they change drops the base
group's `params` for the old class
(`runtime/configuration/external.py::_drop_replaced_slot_params`).
`tests/scenarios/test_bundled_scenarios_compose.py` enforces this for the repo's example
scenarios. (Example scenarios live in `scenarios/` and are repository content,
not packaged into the wheel; a pip install ships only the engine + base config.)

GM component routing is enabled with
`env.gm.class_path=silisocs.environments.gm.game_master.MultiFlowGameMaster`.

Scenario content lives under:

- `scenarios/<name>/conf/world/default.yaml` (`@package _global_`) — run params + setting/event/data
- `scenarios/<name>/conf/agents/default.yaml` (`@package agents`) — persona pipeline
- **Optional**: `scenarios/<name>/conf/sim.yaml` — partial sim overrides (merged, not replaced)
- **Optional**: `scenarios/<name>/conf/env.yaml` — partial env overrides
- **Optional**: `scenarios/<name>/conf/agents/thin.yaml` — alternate agents variant (select with `agents=thin`)

**For designing experiments via config (no code changes):** See [agent_docs/scenario_design.md](agent_docs/scenario_design.md)

**For understanding config structure deeply:** See [docs/configuration.md](docs/configuration.md)

**For extending Studio analysis panels and views:** See
[docs/analysis_panels.md](docs/analysis_panels.md)

## 4) Defining New Agent Behaviors Cleanly

Use class-level behavior **flows** plus component/policy slots instead of adding
custom branches to the game master or engine. The knobs, in the order you
usually reach for them:

| # | Knob | Purpose |
|---|------|---------|
| 1 | `agents.persona_pipeline.classes.<class>.flow_tag` | Assign a class to a flow |
| 2 | `sim.engine.step.params.flow_order` | Flows that run as a strict serial prefix |
| 3 | `sim.engine.step.params.agent_to_flow` | Per-entity override of the class mapping |
| 4 | `env.gm.components.observe.params.episode_observation_flows` | Observe specialization per flow |
| 5 | `sim.engine.step.params.flow_turn_policies` | Actions per step, per flow (`flow`/`multi_gm` only) |
| 5b | `sim.engine.step.params.gm_turn_policies` | Actions per step, per GM (any step mode) |
| 5c | `sim.engine.step.params.gm_concurrency_caps` | How many of a GM's turns run at once |
| 6 | `env.gm.components.resolve.params.flow_action_filters` | Which catalog actions a flow may execute |
| 7 | `eval.probes.deployment.include_flows` / `exclude_flows` | Probe only certain flows |
| 8 | `env.gm_orchestration.gms` + `flow_bindings.flow_to_gms` | Multi-GM chains, empty slots, branch routers |

Semantics for all of the above — precedence rules, which step modes each takes
effect under, validation errors, and the `multi_gm` / `multi_gm_serial` /
`multi_gm_staged` traversal differences — live in
[docs/configuration.md](docs/configuration.md) (§Engine Turn Policies,
§Advanced: Multi-GM Orchestration) and
[docs/multi_gm_architecture.md](docs/multi_gm_architecture.md). Do not duplicate
them here.

What a contributor needs to know beyond the config reference:

- **Every one of these keys is additive.** Each falls back to the global/default
  behavior when omitted; a change that makes one of them load-bearing for
  existing configs is a breaking change and needs a migration error.
- **The agent→flow mapping is materialized once.** Scheduling, component routing,
  probe targeting, and checkpoint reconciliation all read the same
  `agent_flow_tags`; derive from it rather than re-deriving flows.
- **New traversal = custom step strategy first.** Select a `StepStrategy` with
  `sim.engine.step.class_path`. It may compose the existing `SchedulingMixin`
  execution shapes or implement project-local scheduling itself. Escalate to
  `sim.engine.class_path` only when the whole lifecycle must change. Touch the mixin
  only to upstream a generally reusable execution primitive, never for one scenario.
- **A branch router is a plain callable**, not a subclass:
  `route(agents, gms, ctx) -> {agent name: chosen gm name}` (structural `Router`
  Protocol in `simulation_engines/policies/routers.py`, positional-only
  parameters, so your function may name them freely). The engine owns only *when*
  it runs, locking (the router call runs UNLOCKED; the follow-up per-chosen-GM
  turn selection runs under that GM's lock), and validating the returned
  assignment. Everything else — reading `gms[...].backend`, calling
  `agent.act(...)`, deciding from `ctx.seed` — the router does itself. A router
  that asks agents wraps each `agent.act(...)` in `model_turn_context(agent,
  phase=..., episode_idx=ctx.step)` (`runtime/language_models/base.py`,
  re-exported from `routers.py`) so its model calls reach usage/retry telemetry.
- **Router fallbacks are counted, never silent.** `agent_choice`'s `on_invalid`
  path (including a routing call that RAISES) increments the `routing_fallbacks`
  run-health counter, so it surfaces in the degraded-run warning,
  `sim_metrics.json`, and the manifest. Any new "we recovered" path must do the
  same (see §2 failure policy).
- **Replay caveat to preserve:** under concurrent `multi_gm`, branch hops into a
  shared GM with a STATEFUL `next_acting` (a custom component that advances per
  call; the built-ins are stateless) are not replay-stable — driver timing
  orders them. `multi_gm_serial` / `multi_gm_staged` are the exact-replay answers.

Fixed agents (`silisocs.agents.fixed.FixedAgent`) are the reference example.

Default UX rule:
- Keep users on the default `ComponentGameMaster`, with advanced Studio controls off.
- Only expose flow tags and multi-GM controls behind advanced mode.

## 4.5) Mid-Run Interventions

An optional top-level `interventions` schedule fires actions at step boundaries,
turning a controlled experiment (swap the recommender at the midpoint, ban an
agent, inject breaking news) into config instead of a checkpoint / edit / resume
cycle. The kinds, their fields, and validation rules are documented in
[docs/configuration.md](docs/configuration.md) → "Mid-Run Interventions".

The invariants a contributor must preserve:

- **Dispatch runs at the single-threaded loop boundary**
  (`simulation_engines/interventions/schedule.py`, called from
  `FixedStepsLoopStrategy`), so handlers mutate
  engine/GM/backend state without locks. Do not move dispatch into a concurrent
  phase.
- **Fired-ness is a pure function of `(schedule, step)`** — no checkpoint-schema
  change, and persistent state-setters replay on resume for
  `at_step < start_step`. One-shot event kinds (`inject_*`,
  `broadcast_observation`) are never replayed. **Live interventions keep this
  true:** a request (`control.write_intervention_request`, one action per file in
  `<output>/interventions.inbox/`, read only under the `control_file` controller)
  is a request, not a fact; the run applies it at a boundary inside
  `InterventionSchedule.apply_due` (after that step's scheduled actions), THEN
  appends it to `live_interventions.jsonl`, which the session loads into the
  schedule on every run (resume, branch inheritance of rows `< k`). Apply-then-
  record is what keeps a crash at either point replay-correct; a refused request
  is an `intervention_rejected` run event plus the `live_interventions_rejected`
  counter, never a run failure. A resume into another directory (branch or plain
  `source_run`) copies the source's record rows with `at_step < N`
  (`resume.inherit_live_interventions`, called once from
  `session._restore_checkpoint`); an in-place rewind moves rows `>= N` to the
  run's `abandoned_timelines/` archive; a resume from the latest checkpoint keeps
  them and they fire again. A recorded row is checked when it fires, not at
  `prepare`, and one the re-run refuses takes the request refusal path
  (`InterventionSchedule._refire`); configured interventions still fail loudly.
- **Bans are a participation wrapper, not a roster mutation.**
  `BanFilterParticipation` wraps the active policy (soft ban), so a banned agent
  still exists in the world.
- **Generic languages, not per-feature kinds.** `inject_action` is the injection
  language (any catalog action as a typed tool call through the GM's resolve
  component) and `inject_post` is sugar over it — it asks the GM's backend for
  `post_action(author, text, **args)` (and `ensure_account` for a non-agent
  author), so it names no backend action; `set_component_params` is the
  retuning language (it calls `gm.set_component_params(params, *, role=None,
  backend=None)`, `backend` limiting it to the components running on that one of
  several backends; a
  component opts a parameter in ONLY via its class-level `runtime_tunable`
  frozenset — a bare `set_<name>()` no longer opts in — and
  `BaseComponent.set_params` routes each declared name through `set_<name>()` or
  the same-named attribute, after `check_params`, whose override refuses a bad
  value — the GM checks every component before applying any, and `dry_run=True`
  only checks) and `set_recsys` is sugar over it. Prefer sugar
  over a new kind.
- **Check before step 0.** `InterventionSchedule.prepare` (before the first step,
  and before a resume replays persistent actions) runs each handler's
  `check(action, ctx)` against the live run, so a value no component takes fails
  at startup; a handler declaring `rebuilds_components = True`
  (`swap_component`) defers that game master's later checks to fire time. Live
  requests and their recorded replays are checked when applied.
- **Handlers retune through seams, never private state.** `set_turn_policy`
  (flow scope) and `set_router` call the active step strategy's
  `set_flow_turn_policy(flow, policy)` / `set_branch_router(flow, router)`; a
  custom step strategy opts in by defining them (absent -> a clear error).
- **`swap_component` only accepts stateless components** — refused when the
  outgoing OR incoming component has non-empty `get_state()`. `resolve` /
  `action_prompt` / `initialize` are out of scope. Its `check` dry-builds the incoming
  component (`rebuild_component(role, slot, dry_run=True)`), so a swap that cannot
  be built fails at `prepare`.
- **Adding a kind:** subclass `InterventionHandler` (declare `kind`,
  `persistent`, `allowed_keys`, `validate`, `apply`, optionally `check`; `retired_keys` maps a removed
  key to its migration hint; `turn_policy_slot` if it installs a turn policy) and
  either register it with `@register_intervention` (the built-ins do, one module
  per family under `simulation_engines/interventions/`) or reference it per action
  via `kind: custom` + `class_path` (loaded through `build_slot`; a class that is
  not an `InterventionHandler` raises `TypeError`). The package exports the target
  helpers a handler needs (`resolve_gm`, `validate_gm_target`, ...).
  Action keys are strict: an undeclared key fails validation. `ctx.config_path`
  names the action being applied, so a handler's build errors point at it.
- **Custom loops drive interventions through the helpers.** A custom
  `LoopStrategy` calls `prepare_interventions` / `apply_due_interventions`
  (`simulation_engines/policies/loops.py`); a non-empty schedule that no loop
  drove fails the run at its end.
- **Stamp the episode before logging.** Interventions fire BEFORE `run_step`
  stamps the episode index, so a custom handler that logs backend events must use
  the `InterventionContext` helpers first: `ctx.stamp_episode(gm)` (stamps the
  GM's action/exposure/harness loggers with `ctx.step`) or
  `ctx.resolve_action(gm, agent_name, output)` (stamps, then resolves an injected
  action through the GM's resolve pipeline — the seam the built-in
  `inject_action` / `inject_post` handlers use).

## 5) Agent Interface: Concordia vs Custom

All agents in silisocs implement a common interface defined by `silisocs.agents.base_agent.Agent` (ABC).

### Minimum Required Interface

Every agent (whether Concordia-based or custom) must implement:

```python
from silisocs.agents.base_agent import Agent
from silisocs.runtime.types import ActionOutput

class MyAgent(Agent):
    @property
    def name(self) -> str:
        """Return agent's display name."""
        return "Alice"
    
    def observe(self, observation: str) -> None:
        """Receive environment observation from the social app."""
        self._last_observation = observation
    
    def act(self, action_spec) -> ActionOutput:
        """Generate an action response given the action specification."""
        # action_spec provides context and constraints; the resolve component
        # (config) decides how the text is interpreted.
        return ActionOutput.from_text("some action response")
```

The resolve component and agent's configuration determine the output format expected.
Agents should not be concerned with prescribing action format—that is a platform concern.

### Optional Async Path (`sim.engine.executor: asyncio`)

Sync `act()` is and remains the required contract; the async path is purely
additive. Every agent MAY override `act_async(action_spec)` (base default: the
sync `act` on a helper thread via `asyncio.to_thread`) and route through
`_call_model_async(context, action_spec)`; every `LanguageModel` has
`sample_{text,choice,tool_calls,structured,float}_async` twins (default: the sync
method on a helper thread; OpenAI-compatible providers implement
text/choice/tool-calls natively). Custom `TurnPolicy` classes may likewise
provide an optional `run_async` (awaiting `engine.run_agent_step_async`).

Invariants to preserve when touching this path:

- Loop-native and sync-only agents/models/policies **mix freely in one step** — a
  sync-only implementation must never be able to stall the event loop, which is
  why it runs on a bounded helper thread.
- Everything that calls `agent.act(...)` synchronously (probes, seed-post
  initialization, the `agent_choice` router) stays synchronous.
- Scheduling semantics (flow chains, barriers, per-GM caps/locks, failure
  isolation, retry telemetry, `max_concurrent_actions`) are **identical across
  executors**. A change that makes them diverge is a bug. The two executors
  differ only inside `simulation_engines/executors.py` (`phase` / `turn` /
  `semaphore` / `hold` / `submit`); scheduling code must not branch on the mode.

Worked example: [docs/building_agents.md](docs/building_agents.md) →
"Optional async fast path".

### Reference Implementation: FixedAgent

`silisocs.agents.fixed.FixedAgent` is the concrete non-LLM example: it extracts
the episode index in `observe()` and returns the episode's pre-defined action
from `act()`. It reads the resolve grammar from
`ActionSpec.extra_args[ACTION_FORMAT_KEY]` (stamped by the game master after the
action-prompt component, from the agent's resolve component's `action_format`,
so custom action-prompt components need nothing), never from prompt text,
emits plan verbs verbatim, and fills tool arguments from the offered schemas
(`runtime/language_models/tool_schemas.py`). Read it before writing a new agent
runtime.

### How Custom Agents Are Loaded

1. Write an `Agent` subclass whose `__init__` takes `model` plus keyword-only
   params (see the walkthrough in
   [docs/building_agents.md](docs/building_agents.md) → "Custom Agent Runtime
   Shape").
2. Reference it from the persona pipeline:
   ```yaml
   persona_pipeline:
     classes:
       influencer:
         count: 1
         class_path: my_agents.MyCustomAgent
         params:
           name: Alice
           context: Initial persona text.
   ```
3. The runner imports the class path directly and instantiates it with `model`
   plus the configured `params` (a standard slot — unknown `params` fail at
   build).

### Concordia Integration Points

If building a **Concordia-compatible** agent (using EntityAgentWithLogging):

- Agents are context components (observe/act participate in component orchestration)
- Extend `EntityAgentWithLogging` to get logging + checkpoint support automatically
- Opt in with `compat: concordia`; the adapter calls the upstream Concordia
  prefab's `build()` method. The prefab lives in
  `silisocs.adapters.concordia.prefab` and declares `silisocs_compat = "concordia"`;
  construction reads that ClassVar (never the import path) to demand the
  `compat:` setting. `adapters` layers above `agents`.

If building a **custom (non-Concordia)** agent:

- Implement only the `Agent` interface
- Concordia integration still works (engine calls `agent.observe()` and `agent.act()`)
- Checkpoint support optional (implement `get_state()`/`set_state()` if needed)

No special ABC requirement for Concordia agents—they naturally implement the interface via activity slots.

### Tool-Calling Implementation for Entities

When **tool-calling is enabled** (`tool_calling.mode: single|multi`), the platform uses backend
actions as tools and the language model selects which action(s) to invoke.

**Architecture for tool-calling:**

1. **Detect tool-calling mode**: The GM's action-prompt component checks the
   `enable_tool_calling` flag and, when the backend provides
   `generate_tool_schemas()`, builds an `ActionSpec` with
   `output_type=OutputType.TOOL_CALLS` and the tool schemas in `extra_args["tools"]`
   (see `environments/gm/components/action_prompt.py`)
2. **Agent act layer**: `Agent._call_model()` routes `OutputType.TOOL_CALLS`
   specs to the model's `sample_tool_calls()` with the provided schemas
3. **Typed result**: The agent returns an `ActionOutput` carrying typed
   `ToolCall` entries (no string marker or JSON parsing involved)
4. **Resolve execution**: `ToolCallingResolveComponent` validates the tool calls
   and executes them via `backend.invoke_action_with_kwargs()`

### Enabling Tool-Calling

Prompt generation mode (`sim.action_mode`: `custom` | `generic`) and parsing mode
(`sim.tool_calling.mode`: `none` | `single` | `multi`) are independent. Enabling
tool-calling means pairing the mode with the `tool_calling` resolve component:

```yaml
sim:
  action_mode: custom          # custom prompt text still used
  tool_calling:
    mode: single
env:
  gm:
    components:
      resolve:
        built_in: tool_calling
```

Design contract to preserve: the **action format is a platform concern, never an
agent concern**. Agents return strings (or typed `ActionOutput`); the resolve
component and world config decide how that is interpreted. Tool-calling dispatch
lives in the entity/act layer — `Agent._call_model()` routes a
`TOOL_CALLS` spec to `sample_tool_calls` — not in resolve, which only validates
and executes what came back. Per-GM `action_mode` / `tool_calling` overrides and
their per-GM compatibility validation are in
[docs/configuration.md](docs/configuration.md).

### Adding a Custom LLM Provider

Shared provider machinery lives on the `LanguageModel` base, and generic code reads
only its public surface — `model_name`, `get_usage_counters` / `get_retry_counters`
/ `retry_history()` / `max_retries`, `set_agent_roster`, `chat_endpoint()`,
`offline` — never provider privates or `isinstance` on concrete provider classes.
One telemetry primitive (`ModelTelemetry`, `runtime/language_models/telemetry.py`)
serves every model and the harness proxy's `UsageAccumulator`; one bounded retry
loop (`LanguageModel._retry_request` / `_retry_request_async`, hooks
`_is_retryable` / `_retry_delay`) serves every provider.

Three routes, **none of which require a core edit**: a named preset
(`OPENAI_COMPATIBLE_PRESETS` in `runtime/language_models/catalog.py`), the
`@register_llm_provider("name")` registry decorator on a `LanguageModel`
subclass (import the module before the run starts — the top-level `plugins:`
config list, see docs/configuration.md → Plugins), or a
fully-qualified `sim.llm.provider: mypkg.models.MyModel`. Providers speaking an
OpenAI-compatible HTTP API should subclass `OpenAICompatibleLanguageModel` to
inherit retry/backoff and telemetry. Adding a preset must not change behavior for
an existing `provider` value. Full walkthrough:
[docs/building_agents.md](docs/building_agents.md) → "Registering a Custom LLM
Provider".

### Validation & Error Handling

Agent construction (`src/silisocs/runtime/construction/assembly.py`) validates
every built agent: a `class_path` that does not produce a native
`silisocs.agents.base_agent.Agent` raises a `TypeError` at build time (naming
the class and pointing at `compat: concordia` for Concordia-shaped agents), so
**missing methods fail fast** — before any LLM call.

### Multi-Action Support (Open-Ended Policy)

When using `sim.engine.turn_policy.built_in: open_ended`:

- Agent's `act()` method is called repeatedly within one step
- Agent should output valid actions OR the special "Finished action episode" signal
- Resolve components recognize "FINISHED" and stop iteration
- Allows agents to decide how many actions to take per step

Example:
```python
def act(self, action_spec) -> ActionOutput:
    if self._done_for_this_step():
        return ActionOutput.from_text("Finished action episode")
    return ActionOutput.from_text(self._next_action())
```

This mode works with any agent (Concordia or custom) that implements the basic interface.

### Harness Agents (real agent harnesses as silisocs agents) — EXPERIMENTAL

> **Experimental.** The deterministic core (Tool Bridge, agent/probe/checkpoint
> contract, Model Proxy) is tested with the dependency-free `FakeHarnessAgent`; Hermes
> needs the external `hermes-agent` package and is not exercised in CI; Claude Code and
> Codex need their logged-in CLIs (CI uses a stand-in CLI; an opt-in `llm_e2e` test runs
> the real ones); OpenClaw is not runnable yet (`OpenClawAgent` raises at construction —
> its gateway is unbuilt). Expect the config surface and internals to change.

A **harness agent** (`silisocs.agents.harness`) embeds a real agent harness — Hermes
(in-process), Claude Code and Codex (out-of-process CLIs) — as an `Agent`. The harness runs its own
model→tool loop inside ONE `act()` call (bounded by its `max_iterations`), so for a
harness class the effective turn policy is `single_action` around one complete run. The
design is deliberately thin at the edges:

- **Harness agents are just `Agent` subclasses** loaded via `class_path`. No engine,
  scheduler, participation, intervention, or checkpoint changes — those layers are
  duck-typed. `HarnessAgent` owns observe-buffering, ActionSpec dispatch, probes,
  checkpoint state, and telemetry.
- **Harness subclasses stay thin.** A concrete harness agent declares only its
  own params plus `**harness`; `HarnessAgent` owns and composes the persona fields
  and publishes the inherited params in the subclass signature, so strict params
  still apply. Handler-dispatched tools go through `SurfaceRegistry.bound` /
  `execute`, which count and log every refusal once.
- **One thin module — the Tool Bridge (`ToolSurface`).** Built per turn by the acting
  GM. The backend owns the catalog: `schemas()` returns
  `backend.generate_tool_schemas()` (the prefixed catalog with several backends). The
  GM owns execution: `execute()` hands each valid call to the GM's `dispatch`
  (`ComponentGameMaster.execute_tool_call`), which resolves it like a native typed tool
  call through the agent's resolve component under the GM's turn lock — so every
  resolver rule binds harness agents — and reports whether it committed (a call is
  `ok` only when it committed). Under `observe_before_act: always` the turn policy
  binds the agent's observation onto the surface (`bind_observation`, beside
  `bind_budget`), which follows each executed call's result with it. Calls the
  Bridge refuses (not in the offered tools, bad arguments, reserved/flow-filtered) count
  toward `harness_tool_failures`; a well-formed call the backend declines is recorded,
  not counted. The surface adds only the harness
  concerns: hiding what the resolve component's per-flow filter forbids (the public
  `ResolveComponent.action_allowed`, which the GM hands the surface), the episode's
  action budget, and recording `harness_events.jsonl`; resolve injects the actor. It is the single seam every adapter consumes, so harness
  agents are backend-agnostic by construction. Any spec without a Tool Bridge is a
  one-shot question (probes, seed posts, routing) and never becomes a harness turn;
  `HarnessAgent` answers it on its probe path.
- **One adapter seam — `HarnessAdapter` (Protocol).** Concrete harnesses implement only
  `run_turn` (optionally `run_turn_async`/`run_probe`/`snapshot`/`restore`/
  `bind_model_proxy`). `FakeHarnessAdapter`/`FakeHarnessAgent` are the deterministic,
  dependency-free reference (and the contract-test subject).
- **Zero GM config (self-describing).** No `harness` GM built-ins exist. The game
  master (`ComponentGameMaster.action_prompt`), not any component, binds the Tool Bridge
  into `ActionSpec.extra_args['tool_surface']` on the spec of ANY action-prompt
  component (built-in or custom) for an acting agent that declares `wants_tool_surface`
  (harness agents do; native agents don't, so non-harness runs are unchanged). A harness
  turn's `ActionOutput` carries a `harness_turn` structured payload, which
  `ComponentGameMaster.resolve_action` records before the resolve component is called —
  so ANY resolve (built-in or custom) serves harness agents, and one GM hosts mixed
  native+harness populations with no special config or validation.
- **One model plane — the Model Proxy (`agents/harness/proxy.py`).** A loopback
  OpenAI-compatible server the runtime starts when any harness class is configured
  (`setup_harness_proxy` in `agents/harness/runtime.py`, stopped in the session
  `finally`). Harness request bodies are forwarded unchanged except that upstream calls
  are forced non-streaming (a streaming client gets the reply replayed as SSE); provider
  `usage` folds into the SAME `llm_usage` as native agents via a duck-typed
  `UsageAccumulator` added to the run's `models`. Real keys live only in the proxy;
  random per-agent routing tokens are the harness-side "api key". OpenClaw's live
  gateway is unbuilt: `OpenClawAgent` raises at construction.
- **Out-of-process harnesses act over MCP.** An adapter with `bind_process` gets a
  `HarnessProcessBinding` at startup (`agents/harness/runtime.py::setup_harness_tool_server`):
  the run's loopback `McpToolServer` (`mcp_server.py`, MCP over HTTP), a per-agent bearer
  token, the shared `SurfaceRegistry`, a workspace under `<output>/harness_workspaces/`,
  and a `record_usage` callback (its model calls bypass the Model Proxy, so it books its
  own reported usage). The adapter binds the turn's surface in the registry around the
  external run; the server routes the token's calls to it, so the Tool Bridge is still
  the one execution path. `CliHarnessAdapter` (`cli.py`) is the shared base for headless
  CLIs: the per-turn binding, session resume, usage, the persona file, and the
  **fork-after-checkpoint rule** — `snapshot()` makes the next turn fork the CLI session,
  so a checkpointed session id is never appended to and restore/branch resumes exactly
  the checkpointed conversation. Keep the defaults: CLI built-in tools off unless a
  class sets `builtin_tools` / `mcp_servers`, the token only in `SILISOCS_MCP_TOKEN`,
  the CLI's environment scrubbed of every secret-looking variable but its own
  (`credential_env`), each invocation in its own process group (a timed-out turn kills
  the whole group, so nothing keeps acting under the agent's token),
  and the agent's persona as its ONLY instructions — each CLI's discovery of
  `CLAUDE.md`/`AGENTS.md` in parent directories, its cross-session memory and the
  user's own settings/config are switched off (a Codex home holding user instructions
  or skills is refused), so a run inside a repository never leaks its instructions.
  A CLI class's `sandbox` slot (`sandbox.py`: `bwrap` / `srt` / `docker`, or a
  `Sandbox` subclass) wraps every CLI process per agent and owns its lifecycle (set up
  at `bind_process`, closed with the run via `harness_adapter_closers`); the adapter
  declares what its CLI needs inside (`sandbox_profile()`), and a sandbox off the host
  network makes the MCP tool server listen on every interface (`server_host`).
- **Determinism:** harness agents are snapshot-restored, never replay-restored. Per-call
  detail is written to `harness_events.jsonl` (per-GM in multi-GM runs), indexed in the
  run manifest and exposed on `RunArtifact.iter_harness_events()`.

To add a new harness: implement a `HarnessAdapter` and a thin `HarnessAgent` subclass.
See `docs/harness_agents.md`. Non-goals of the current pass: no event-driven engine, no
MoltBook facade, no live-internet tools (surfaces expose only backend catalogs).

## 6) Checkpoints and Replay

- Checkpoints are saved as JSON under run output `checkpoints/step_{N}_checkpoint.json`.
- Runtime resume uses:
- `sim.checkpoint.source_run` (explicit prior output directory)
- `sim.checkpoint.auto_resume` (default `true`): when `source_run` is unset, resume
  from this run's own output directory if it already contains checkpoints; a fresh
  output directory still starts from scratch. Set `false` to force a fresh start
  (into a clean output directory: a fresh start refuses a directory that already
  holds a run, and auto-resume refuses config drift — see docs/configuration.md →
  "Fresh start vs resume").
- `sim.checkpoint.restore`
- Resume restores game-master and entity component state plus raw log.

**A resume never deletes records.** `resume.discard_abandoned_timeline` MOVES what
an in-place resume removes (event-log rows for episodes `>= N`; on a rewind also live
interventions `>= N` and checkpoints later than `N`) to
`<run>/abandoned_timelines/step_<N>_<UTC>/` at run-relative paths. The folder sits
two levels down, so stream resolvers never take it for a game master's folder; it is
the `abandoned_timelines` run artifact.

**Custom backend contract** (the enforced parts; full checklist in
`docs/backends.md`): implement `name()`/`description()` (abstract); expose actions
with `@app_action` and name the actor param `agent_name` for injection; return
`ActionResult(committed=False)` for rejected or idempotent calls (committed
calls are logged automatically); optionally `finalize()` for work no later step
would do (the engine calls it on every backend when the episode loop ends; a
round game resolves its last round there); accept the factory's ctor kwargs
(`app_description`, `db_path`) or not — a backend owns no logger. Validations that
now fail at build rather than mid-run: an
action filter leaving no callable action (`enabled_actions: []` is an empty
ALLOW-LIST, not "no filter"; FINISHED doesn't count); `provides_checkpoint_state=True`
with an inherited no-op `get_state`/`set_state`; and a component whose code uses a
name its backend lacks (read from the methods the component runs by
`components/backend_use.py`, which counts only the game master's backend as the
framework hands it over — `self.backend` / `self._backend`, the constructor's
`backend` / `context.backend`, `gm_context.backend`, and locals or own-method params
bound to one of these — never another object's `.backend`; a name a method reads via
`getattr(backend, "x", default)` / `hasattr` is optional in that method only; one the
backend's class could make at run time — `__getattr__`, a `self.x =` — counts as
present; a member picked at run time through `.backends` is not checked), or that declares a `required_backend` the backend is not an instance of.
An omitted slot gets the role's backend-neutral default (`app_initialize` /
`all_agents` / `default` / `app_observation` / `generic_action` / `app_update`),
which calls only `BackendApp`'s own hooks (`initialize`, `observe`, `update`) and
catalog; a backend tier implements those hooks (the social tier: accounts in the
default follow network, the chronological timeline). The social built-ins are
chosen explicitly. Backends need NO database (`db_path` belongs to the
SQLite backends; `resource_market`/`virtual_space` are in-memory references).
Open `tags` and semantic `fields` declared on `@app_action` are derived for
custom backend types and persisted in the run manifest. A class-level
`event_semantics` declaration remains available for aggregate definitions (an
`EventSemantics` or the portable `{roles, fields, labels}` mapping — the shipped
social backends declare theirs this way); resolution MERGES the declaration with
decorator-derived tags (declaration wins per entry), so decorating a new action
always reaches analysis, and a malformed class declaration raises. Event
semantics live in `environments/backends/event_semantics.py` (the declaring
layer); `evaluations/vocabulary.py` re-exports them for analysis-side readers
over the same registry. Layering is machine-enforced: import-linter contracts in
`pyproject.toml` (pre-commit hook `lint-imports`) keep the runtime kernel
(`runtime/{types,io,telemetry,class_loading,language_models,concurrency,model_fields,plugins,provenance,prompts,text}`)
free of upper-layer imports and the package layers one-directional. The contract
in `pyproject.toml` is the authority on that list; add a kernel module there, not
only here.

**Committed-only action log** (backend authors): `action_events.jsonl` is the
canonical log of actions that committed a state change or performed a deliberate
logged read. The invocation layer logs plain returns and
`ActionResult(committed=True)` automatically; return
`ActionResult(committed=False)` for rejected or idempotent calls. On the
`@app_action` decorator, `log=False` disables logging for a deliberate read and
`log_as` selects a stable label; on the returned `ActionResult`, the `data`
field supplies derived logged fields. `log_event(source_user, label, data)` (the
public seam; `_log_action_event` is its internal implementation) remains for
non-action commit points and direct dispatchers; calling it during an invoked
action suppresses the automatic row. `invoke_action_detailed(name, kwargs) ->
(committed, result)` reports the outcome to committed-counting policies.
Every committed row also lands in the game master's in-memory **committed
events** (`EventRecorder`) — the supported runtime read path so scenario code
(routers, intervention conditions, state-dependent policies) can ask "how many X
committed so far" without scraping the log file: a backend's
`count_committed_events(labels=..., agent=..., since_episode=..., before_episode=...,
text_contains_any=...)` and the `iter_committed_events(...)` generator behind it
(that backend's events). The GM checkpoints them under `committed_events` beside
the backend snapshot (`get_state()`: the backend's OWN state only) and restores
them around `set_state` (before, so a replaying backend can read its history, and
after); replay-restored backends rebuild them as they replay (the built-in replay
strategy first rewinds the record to the rows replay does not rebuild and reports
each replayed action's original episode from `current_episode()`, so an action
reading its own history sees what it saw the first time; the checkpointed record is
put back after; a replayed row the backend refuses raises). The engine stamps
the episode on the recorder; backends read it with `current_episode()`. `PlatformBackedSocialApp` owns the SQLite lifecycle: a
subclass declares `platform_class` (+ `db_path`) and gets lazy opening (on first
`self._platform` use, so `db_path` may follow `super().__init__()`), snapshot
checkpoints and shutdown, with `_extra_state()` / `_apply_extra_state()` for its
own additions.

**Backend restore contract** (backend authors): a backend supports either (or both)
of two restore paths, and **a backend implements only `get_state`/`set_state`** —
there is no backend-level replay method.

1. *Authoritative snapshot.* Set the class flag `provides_checkpoint_state = True`
   and make `get_state`/`set_state` round-trip the full state; restore applies it
   directly. Every shipped backend does this.
2. *Action-event replay.* A **mechanism owned by the pluggable
   `sim.checkpoint.restore` strategy**, not by the backend. The built-in
   `social_action_event_replay` strategy asks each backend for its event→action
   mapper: the class's `replay_mapper` ClassVar (declared like
   `replay_mapper = staticmethod(fn)`, inherited by subclasses), or one registered
   for its `backend_type` with `register_replay_mapper` (a registration wins); a
   backend "supports replay" exactly when it has one — no core edit. A custom
   `sim.checkpoint.restore` strategy implements `restore(self, context:
   RestoreContext)`; new restore inputs go on `RestoreContext`, never on the
   signature. Each backend class declares
   the labels IT logs that change no replayable state (`non_replayable_labels`,
   unioned over the MRO by `replay_skipped_labels()`: `BackendApp` owns
   `finish_action_episode`, the social bases their setup/timeline/recsys rows);
   the strategy skips those before any mapper runs, so a mapper never carries
   another layer's bookkeeping. A bespoke restore that a
   stateless mapper cannot express is a custom
   `sim.checkpoint.restore.class_path` strategy instead.

The authoritative-vs-replay decision is **per game master**: snapshot GMs restore
from their own block, the rest go to the strategy (which requires a registered
mapper). Multi-GM runs isolate each GM's backend db + `action_events.jsonl` under
`<output>/<gm_name>/`; both restore and eval discover these via
`silisocs.evaluations.action_events.resolve_action_event_files` — use that helper
rather than rediscovering the layout. Which built-ins are registered, the Mastodon
embed-and-replay exception, per-GM `restore` overrides, and restore-robustness
guarantees are documented in
[docs/configuration.md](docs/configuration.md) → "Checkpoint Restore".

**Branch capability** (backend authors): `supports_checkpoint_branching = True` (class
flag on `BackendApp`) promises that restoring the authoritative snapshot creates an
independent world — it never reconnects to, mutates, or replays into shared external
state (keep `False` for live servers such as Mastodon). Branches are validated by
capability, never by backend name, on both sides: `resolve_branch_source` (parent) and
`validate_branch_child` (inside the child, before restore), which also requires any
backend `db_path` to resolve inside the child's output directory and the child's
`effective_config.yaml` to match the parent's except launcher-owned paths and
`sim.checkpoint.branch.override_keys`. Interventions before the checkpoint step are
immutable in a branch. Branch logic lives in `runtime/execution/branching.py`; Studio
(`studio/branches.py`) only reconstructs the launch command — the parent argv minus
`BranchPlan.replaced_keys`, plus `BranchPlan.launch_overrides(...)` — and queues
ordinary runs.

**Save layout** (`sim.checkpoint.save`, mirroring the restore slot): the payload
always comes from `make_checkpoint_data` and `load_checkpoint_file` reassembles a
sharded checkpoint transparently, so **restore strategies and evaluators must
never depend on the on-disk layout**. A custom layout is a
`sim.checkpoint.save.class_path` subclassing `CheckpointSaveStrategy`
(`runtime/checkpointing/save.py`). The shipped layouts and their params are in
[docs/configuration.md](docs/configuration.md).

**Saving policy**: checkpoint saving is off by default under the `silisocs` CLI
unless `every_n_steps` or `explicit_steps` is set; `silisocs-study` injects
`every_n_steps=1` so evaluators can read the final checkpoint (tunable per study —
see [docs/study_schema.md](docs/study_schema.md)).

**For custom agents**: Checkpointing is duck-typed — every agent and game master is
checkpointed by reading its `get_state()` and applying its `set_state()` (there is no
`isinstance(EntityWithComponents)` gate). The base `Agent` provides no-op defaults, so an
agent with no episodic state needs no changes. If your custom agent *does* have episodic
state, implement BOTH `get_state()` and `set_state()`: restore now refuses to load a
checkpoint whose object saved non-empty state but only inherits the no-op `set_state()`
(it would otherwise be silently dropped). Restore also rejects a checkpoint object whose
`class_path`/`compat` no longer matches the current runtime object of the same name.

Example:
```python
class MyAgent(Agent):
    def get_state(self) -> dict[str, Any]:
        return {"episode": self._current_episode, ...}
    
    def set_state(self, state: dict[str, Any]) -> None:
        if state:
            self._current_episode = state.get("episode", 0)
```

## 7) Key Development Commands

Use uv-managed workflows (from `docs/contributing.md`):

- Sync dev env: `uv sync --group dev`
- Lint workflow: `uv run --group dev poe lint`
- Test workflow: `uv run --group dev poe test`
- Docs workflow: `uv run --group dev poe docs`
- Pre-commit hooks all files: `uv run pre-commit run --all-files --verbose`
- Commit with Commitizen: `uv run cz c`

Fast contributor workflow (coding-agent friendly):

1. `uv sync --group dev`
2. Run targeted tests for changed files first (`uv run pytest <targeted_tests>`)
3. Run full quality gate: `uv run pre-commit run --all-files --verbose`
4. Run coverage workflow: `uv run --group dev poe test`
5. Commit with Commitizen (`uv run cz c`) or a valid `cz_gitmoji` message
6. Push branch (`git push origin <branch>`)

**NEVER commit `.env` files or any file containing API keys, passwords, or secrets.**
These files (`.env`, `store.env*`, etc.) are gitignored for this reason. Staging them
accidentally (e.g. via `git add -A`) and pushing will expose credentials publicly and
trigger GitHub push protection. If you suspect a secret was staged, run
`git reset HEAD <file>` before committing.

## 8) Testing Expectations for Agents

When changing runtime behavior:

1. Run targeted tests for touched modules first.
2. Run full suite before finalizing if feasible.
3. Add tests for new config/behavior paths.
4. Avoid deleting tests unless they are obsolete due to architecture removal.

Useful tests in this repo include action parsing, worker limits, probe deployment,
backend action catalogs, and checkpoint policy tests.

## 9) Documentation Map

This guide (AGENTS.md) is for any coding agent or human contributor who is
**extending the framework** — writing new components, backends, agents, or
changing architecture. `CLAUDE.md` intentionally points here so Claude Code,
Codex, Cursor, and other repo-aware agents share one canonical map.

If instead you want to **design and run experiments via config only**:
→ See [agent_docs/scenario_design.md](agent_docs/scenario_design.md) — Scenario design guide for config-based users

**Agent-doc index**:
→ See [agent_docs/README.md](agent_docs/README.md) — discoverable map of
agent-facing guides and guided workflows

**Detailed architecture deep dive** (multi-flow, multi-GM, component routing):
→ See [agent_docs/architecture.md](agent_docs/architecture.md) — Reference for complex orchestration patterns

**Guided workflows** (interactive design workflows — readable by any coding agent):
→ [agent_docs/skills/new-scenario.md](agent_docs/skills/new-scenario.md) — Step-by-step scenario design assistant
→ [agent_docs/skills/new-study.md](agent_docs/skills/new-study.md) — Step-by-step study design assistant
→ [.agents/skills/reproduce/SKILL.md](.agents/skills/reproduce/SKILL.md) — Map a
paper or codebase into composable SiliSocs components, then recreate its experiments

**Public documentation** (for end users) — one canonical home per topic:

| Topic | Canonical page |
|---|---|
| Documentation hub | `docs/index.md` |
| Every config key, default, and semantics | `docs/configuration.md` |
| The `built_in`/`class_path`/`params` slot idiom | `docs/configuration.md` → "Slots" |
| Generated dump of packaged defaults (CI drift-tested) | `docs/config_reference.md` |
| End-to-end workflow, output files, run health | `docs/usage.md` |
| Designing a study (concepts + workflow) | `docs/study_guide.md` |
| `silisocs-study` commands, filters, presets, HPC | `docs/experiments.md` |
| `study.yaml` + generated file formats, notebooks | `docs/study_schema.md` |
| Engine/GM/component extensibility patterns | `docs/environment_layer.md` |
| Code-level extension API reference | `docs/simulation_extensibility_api.md` |
| Backend plugin patterns | `docs/backends.md` |
| Agent builder patterns | `docs/building_agents.md` |
| Studio usage / analysis panels | `docs/studio.md`, `docs/analysis_panels.md` |
| Code standards | `docs/contributing.md` |

When adding a feature, update the canonical page for it — do not restate its
tables or defaults in AGENTS.md. This file carries the architecture map,
contracts, invariants, and workflows that the user docs do not cover.

- New/changed config key → `docs/configuration.md` (+ the Slots table if it is a
  slot), and `docs/config_reference.md` regenerates
- New runtime behavior or extension seam → `docs/environment_layer.md` /
  `docs/simulation_extensibility_api.md`, plus a contract note here
- User-visible workflow change → `docs/usage.md`
- Studio behavior → `docs/studio.md`

## 10) Common Pitfalls

- Adding GM/engine bloat instead of using flow routing + component hooks
- Inventing a new config shape where a slot (§3) would do
- Breaking the action text format consumed by resolve
- Restating `docs/configuration.md` values here instead of linking (they drift)
- Forgetting to keep docs aligned with runtime defaults
- Assuming Studio run-artifact loading equals checkpoint state replay
- Relying on non-uv environment when reproducing tests
- Not understanding config composition (Hydra merges scenario-local overrides with base defaults)

## 11) PR Readiness Checklist

- Code compiles and tests pass in uv environment
- Lint/pre-commit workflow passes
- New behavior has tests
- Docs updated for config + usage + architecture
- Commit message uses the configured `cz_gitmoji` schema (see §14)

## 11.5) Branching Rules

- **Never commit code changes directly to `main`.** All code changes must go through a `dev` branch (or feature branch) and be merged via PR.
- **Documentation-only changes** (edits to `docs/`, `agent_docs/`, `AGENTS.md`, `README.md`) may be committed directly to `main`.
- When starting new work, create a branch: `git checkout -b dev` (or a descriptive feature branch name).

## 12) Entry Points for Quick Exploration

Start from these files to understand the flow:

1. **Config composition**: `src/silisocs/runtime/execution/cli.py` (`cli_main`/`main`) and `session.py` (`compose_config`) — How Hydra merges configs
2. **Simulation orchestration**: `src/silisocs/runtime/execution/session.py` — Full workflow
3. **Engine execution**: `src/silisocs/simulation_engines/base_engines.py` — Episode loop
4. **Game master**: `src/silisocs/environments/gm/game_master.py` — Simple preset
5. **Multi-flow GM**: `src/silisocs/environments/gm/game_master.py` — Advanced component routing
6. **Component slots**: `src/silisocs/environments/gm/components/` — Pluggable behavior
7. **Backend actions**: `src/silisocs/environments/backends/twitter_like/app.py` — Example backend
8. **Run loading**: `src/silisocs/evaluations/run_artifact.py` — `load_run`/`load_study`
   typed artifact loaders (they require `run_manifest.json`; there is no legacy
   fallback); Studio, analysis tools, and study evaluators load runs through this,
   never by rediscovering the file layout: named files via
   `RunArtifact.artifact_path(key)`, streams via `EVENT_STREAMS` /
   `event_files(stream)`, backend semantics via `RunArtifact.semantics_for(gm_name)`;
   an evaluator is `run_evaluator(evaluate)` (`evaluations/cli.py`). Content ids are namespaced refs from the
   declared event semantics (`evaluations/content_refs.py`,
   `analysis.content_index`) — never key content by a bare id; per-agent counts
   use `EventFrame.agent_events()` / `is_agent_event` (runtime rows use
   `SYSTEM_ACTOR`). Probe rows are self-describing (`probe_class`,
   `analysis_kind`, `choices`, stamped by `agent_speech._probe_row`); scorers type
   rows with `probe_scoring.ProbeTyping` and per-kind scoring lives in one
   `_KIND_HANDLERS` table — never derive a kind from class names

## 13) Session State

Use a `SESSION_STATE.md` file (gitignored) to maintain context across a work session.

- **At session start**: check if `SESSION_STATE.md` exists and read it to restore context.
- **After significant subtasks** (commits, refactors, feature completion): offer to update it.
- **Clear** when starting unrelated work or after a clean commit.

Template:
```markdown
# Session State

## Current Focus
Brief description of current task

## Modified Files
- path/to/file.py - what changed

## Decisions Made
- Chose approach X because Y

## Next Steps
- [ ] Pending task 1
- [ ] Pending task 2

## Open Questions
- Question for user about X?
```

## 14) Environment Notes

- Use `uv run` prefix for all commands.
- Run pre-commit before committing (see section 7 for workflow).
- Commit messages must use the configured `cz_gitmoji` schema:
  - `♻️ refactor(...):` — renames, restructuring
  - `🐛 fix(...):` — bug fixes
  - `✨ feat(...):` — new features
  - `📝 docs(...):` — documentation
  - `🧹 chore(...):` — maintenance
- **WSL users**: if imports are slow (1+ min), the venv is likely on `/mnt/c`. Use a WSL-native venv:
  ```bash
  export UV_PROJECT_ENVIRONMENT=~/venvs/simulator
  uv sync
  ```

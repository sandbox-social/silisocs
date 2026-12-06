# Upgrading

Notes for moving between releases. Each entry lists only user-affecting changes.

## Checkpoint compatibility policy

Checkpoints carry a `schema_version` (and, since 0.4.x, the
`silisocs_version` that wrote them). A checkpoint loads only into a runtime
with the **same** schema version — there is no cross-version migration. On a
mismatch, restore fails with an error naming both versions; either re-run the
simulation or restore with the release that wrote the checkpoint. Schema
bumps are listed in the release notes below when they happen.

## 0.2.x to 0.3.0

- **Study runner is a package CLI.** Use `silisocs-study` (or
  `python -m silisocs.studies.run_study`). The legacy study script shims and
  aliases were removed.
- **Scenarios resolve by name.** The scenario library is bundled and addressed by
  name, for example `--config-path election`. Example scenarios are no longer
  shipped in the installed wheel; reference a bundled scenario by name or pass an
  explicit path.
- **Class paths are validated at startup.** An invalid `class_path` now fails fast
  during construction instead of part-way through a run.
- **`num_agents` is a declared total, not a cap.** When a class needs more agents
  than it has personas, the persona records recycle with numbered suffixes, and a
  mismatch between the built agent count and `num_agents` logs a warning.
- **Checkpoint restore is atomic and checkpoint-owned.** Restore validates then
  applies state (see [ADR 0003](adr/0003-checkpoint-owned-restore.md)). Multi-GM
  runs keep per-GM logs and support per-GM restore overrides; the Mastodon backend
  self-restores from its embedded action history.
- **Auto-resume is on by default.** A run now resumes from its own output
  directory when that directory already contains checkpoints, unless you set an
  explicit `sim.checkpoint.source_run`. A fresh output directory (the usual case)
  still starts from scratch. Set `sim.checkpoint.auto_resume: false` to force a
  fresh start into a directory that already has checkpoints.
- **More built-in LLM providers.** Common providers are available as named presets
  (`anthropic`, `gemini`, `openrouter`, `groq`, `together`, `deepseek`, `mistral`,
  `fireworks`, `xai`, `ollama`). Set `sim.llm.provider` to the name; see
  [Configuration](configuration.md). Existing `openai` / `openai_compatible`
  configs are unchanged.

## 0.3.0 to 0.4.0

### Visual layer

- **Studio replaces the Streamlit and Dash apps (BREAKING).** `silisocs.dashboard`
  and `silisocs.evaluations.analysis.dashboard` are gone, along with the
  `dashboard` and `viz` extras. Install `silisocs[studio]` and run
  `silisocs-studio`. Studio covers what the two apps did — scenario browsing,
  launch, run inspection, analysis — plus study drill-down, live run control, and
  the platform viewers, which previously needed the separate `viz` extra. See
  [Studio](studio.md). `silisocs-report` renders a run's analysis panels to a
  standalone file. There is no shim: `pip install silisocs[dashboard]` and
  `pip install silisocs[viz]` both fail on this release.

### Engine and scheduling

- **Engine preset classes retired (BREAKING for `sim.engine.class_path` only).**
  `BaseRuntimeEngine`, `FlowRuntimeEngine`, `MultiGMRuntimeEngine`, and the
  `silisocs.simulation_engines.multi_gm` module were removed, and
  `BaseRuntimeEngine` is no longer re-exported from the `silisocs` namespace. All
  three were preset wrappers with no behavior of their own: each constructor only
  chose a default step strategy. That choice is now `sim.engine.step.built_in`
  (`base`, `sequential`, `flow`, `multi_gm`, `multi_gm_serial`,
  `multi_gm_staged`). **Engine subclassing is unchanged** — `RuntimeEngine` is
  still exported from `silisocs`, still subclassable, and `sim.engine.class_path`
  still builds it with the full strategy set injected. To migrate, drop
  `sim.engine.class_path` and set `sim.engine.step.built_in`; a stale path raises a
  `ValueError` naming the replacement. A subclass that overrode
  `step_strategy_class` becomes a `sim.engine.step.class_path` instead — that seam
  now receives `flow_chains` and `seed` directly rather than reading them off the
  game master.
- **`multi_gm` now traverses flow chains concurrently (BREAKING).** On 0.3.0,
  `sim.engine.step.built_in: multi_gm` ran flows row-major: each flow completed its
  whole GM chain before the next flow started. It now runs flows as independent
  pipelines that serialize only where they share a GM, with `flow_order` flows as a
  serial prefix. Throughput improves; per-step action ordering across flows no
  longer matches 0.3.0, so a run reproduced from an old seed can differ. Set
  `sim.engine.step.built_in: multi_gm_serial` for the previous traversal, or
  `multi_gm_staged` for a global per-stage barrier.
- **Activity models moved to the sim layer (BREAKING).** The config-derived
  participation models (`activity_probability`, `activity_markov`) moved out of the
  GM's `env.gm.components.next_acting` slot to `sim.engine.participation`. A config
  that names them under `next_acting` raises a build-time migration error. Set
  `sim.engine.participation.built_in: <model>` with the same `params` (minus
  `agent_names`), and leave `next_acting` on an environment-derived built-in
  (`all_agents` or `fixed_order`). Effective acting each step is participation ∩
  `next_acting`. The `ActivityProbabilityNextActing` and `ActivityMarkovNextActing`
  classes no longer exist; the equivalents are in
  `silisocs.simulation_engines.policies.participation`.
- **The bundled social env presets no longer gate participation (BREAKING, and
  silent).** `env/twitter_like.yaml`, `env/reddit_like.yaml`, and
  `env/mastodon.yaml` shipped `next_acting: activity_probability` with
  `user: {inactive_to_active: 0.3, active_to_inactive: 0.3}`, so a bare `env=`
  preset run activated roughly a third of the population each step. Those presets
  now use `next_acting: all_agents`, and `sim.engine.participation` defaults to
  `all`, so **every agent acts every step** — more LLM calls per step and different
  results, with no error to tell you. The default moved because the non-social
  presets (`resource_market`, `virtual_space`, `messaging`, the game backends) have
  no `user` role and were silently falling through to random participation. Every
  bundled *scenario* was migrated and keeps its previous behavior; a scenario of
  your own that relied on the `env=` preset default did not. To restore it, add to
  your scenario's `sim.yaml`:

  ```yaml
  sim:
    engine:
      participation:
        built_in: activity_probability
        params:
          active_probability: null
          min_active_agents: 1
          activity_transition_rates:
            user:
              inactive_to_active: 0.3
              active_to_inactive: 0.3
  ```

- **Unmatched activity rates fail the run (BREAKING for misconfigured runs).**
  Under `activity_probability` / `activity_markov`, every agent must match an
  `activity_transition_rates` entry (by agent name or sim role) declaring
  `inactive_to_active` or `active_to_inactive`. An agent matching none used to fall
  back to a 0.3 activation probability with a one-time warning; it now raises at the
  first step, naming the unmatched agents and roles. Add the missing rates, set
  `active_probability` for one global rate (`activity_probability` only), or use
  `sim.engine.participation.built_in: all`. Runs whose rates already covered their
  roles — including every bundled scenario — are unaffected.

### Backends and run artifacts

- **`action_events.jsonl` records committed actions only (BREAKING for downstream
  analysis).** The log was every invoked action; it is now the canonical log of
  actions that committed a state change or performed a deliberate logged read. A
  rejected, failed, or idempotent call — an agent liking a post twice, replying to
  a post id that does not exist — no longer produces a row. Action counts computed
  from an old log are therefore not comparable to a new one. Backend authors return
  `ActionResult(message, committed=False)` to mark a call uncommitted; plain
  returns still log automatically. Every committed row also appends to an in-memory
  mirror queryable at runtime via `count_committed_events(...)` /
  `iter_committed_events(...)`. See [Backends](backends.md).
- **`event_to_replay_action` moved off backends into a registry (BREAKING for
  custom backends).** Backends no longer carry a replay method; they implement only
  `get_state`/`set_state`. Event-to-action replay now belongs to the
  `social_action_event_replay` restore strategy, which looks up a mapper by
  `backend_type` in `runtime/checkpointing/replay_mappers.py`. A custom backend
  that implemented `event_to_replay_action` should call
  `register_replay_mapper(backend_type, mapper)` at import time with the same
  logic as a module-level function, or set `provides_checkpoint_state = True` and
  self-restore from `get_state`/`set_state`. A restore that a stateless mapper
  cannot express is a custom `sim.checkpoint.restore.class_path` strategy.
- **The `current_user` actor-argument alias is gone.** `agent_name` is the only
  runtime-injected actor parameter, and the anti-impersonation guard now covers
  exactly that name. A backend action that declared `current_user` never received
  injection anyway; an agent that supplies it now gets the ordinary
  `Unexpected argument(s): current_user` rejection.

### Health and telemetry

- **Routing fallbacks are counted.** A branch router that falls back (an unusable
  answer or a raised routing call under `on_invalid: random|first`) increments the
  new `routing_fallbacks` [run-health counter](usage.md#run-health), alongside
  `harness_tool_failures`, which now also reaches run health and the manifest.
- **`effective_config.yaml` is redacted.** Both copies are written with every
  non-empty `api_key` masked as `**redacted**`, so a run directory is shareable
  even when a key was set in config rather than the environment. Nothing reads
  credentials back from it.

### Only if you tracked `main` between releases

Both knobs below were introduced and changed *within* the 0.4.0 development
cycle. Neither ever appeared in a release, so nothing on 0.3.0 can hit them.

- **`sim.engine.step.params.chain_execution` was removed.** The multi-GM flow-chain
  traversal mode is selected by `sim.engine.step.built_in` — `multi_gm`
  (concurrent, default), `multi_gm_serial` (legacy row-major), or
  `multi_gm_staged` (column-major with a per-stage barrier). A config that still
  sets `chain_execution` raises a `ValueError` with a migration hint. Map the old
  value to the matching `built_in`.
- **Branch routers are now plain callables.**
  A custom `{branch: {router: {class_path: ...}}}` router is no longer a `Router`
  subclass. The `Router` ABC, `RouteContext`, `RouterGMView`, and the
  `reads_live_state` / `drives_agent` capability flags are gone. A router is now any
  callable `route(agents, gms, ctx) -> {agent name: chosen gm name}`: it receives the
  flow's agent objects (call `agent.act(...)` directly to involve them), `gms`
  (`{gm name: game master}`, one per choice — read `gm.backend` directly for live
  state), and `ctx` (`RouteInfo(flow, step, seed)`). `class_path` accepts a plain
  function (config `params` bound as keyword arguments) or a class (built with
  `params`). The built-in `random` and `agent_choice` configs are unchanged. Branch
  routing now runs at execution time under **all three** `multi_gm*` traversals —
  `multi_gm_serial` no longer rejects live-state/agent-driven routers. To migrate a
  custom router: drop the base class and flags, rename `route(self, ctx)` to a
  callable taking `(agents, gms, ctx)`, read `gms[name].backend` instead of
  `ctx.gm_views[name].backend`, ask agents by building an `ActionSpec` and calling
  `agent.act(...)` yourself (import `match_choice` for the same lenient answer
  matching), and return a per-agent `{name: gm}` mapping instead of one choice.

### New, opt-in, no migration required

Every addition below is off or absent unless configured, so an upgraded 0.3.0
config keeps its behavior.

- **Scale-out execution.** `sim.engine.executor: asyncio` runs turns as coroutines
  on one event loop (sync-only agents and models keep working on helper threads);
  `sim.engine.step.params.gm_concurrency_caps` throttles one GM below the global
  limit; `sim.checkpoint.save.built_in: sharded` writes manifest + NDJSON shards
  instead of one JSON per step.
- **Mid-run interventions.** A top-level `interventions` schedule fires
  participation changes, bans, component retuning, turn-policy and router swaps,
  and action/observation injection at step boundaries. See
  [Configuration](configuration.md).
- **Interactive run control.** `sim.engine.control` (`stdin` or `control_file`)
  gates the episode loop for play / pause / step / stop; Studio drives it on the
  live run view.
- **Self-describing runs.** Every run writes `run_manifest.json` (status, layout,
  health counters, LLM usage, artifact paths, git/version/lockfile provenance).
  Load runs through `silisocs.evaluations.run_artifact.load_run` / `load_study`
  rather than rediscovering the file layout. `silisocs doctor` checks an
  environment.
- **New backends and agents.** `env=messaging` (agent-to-agent direct messages),
  `env=public_goods` and the `SimultaneousRoundGame` referee base for
  simultaneous-move repeated games, and experimental
  [harness agents](harness_agents.md) that embed a real agent harness as one
  `Agent`.
- **Agent memory policies.** `sim.memory.built_in` selects `window` (the previous
  behavior, still the default), `retrieval`, or `summarizing`.
- **Probe targeting.** Per-probe `deployment` overrides, `sample_k` /
  `sample_fraction` caps, and the `at` anchor (`pre_step` / `post_step` /
  `run_end`). See [Probes](probes.md).
- **Generated config reference.** [config_reference.md](config_reference.md) lists
  the default value of every packaged config key and is verified against the YAML
  by a test.

## 0.4.0 to 0.5.0 (unreleased)

### Engine and scheduling

- **`flow_order: []` means "no serial prefix" (BREAKING, and silent).** An empty
  list used to be indistinguishable from an absent key, so it collapsed back to
  the default prefix (`["fixed_pre", "default"]`) and quietly reinstated the
  barrier the scenario had deliberately removed. An explicit `[]` is now
  preserved: every flow runs as an independent pipeline with no serial prefix. An
  absent `flow_order` still gets the default. A non-list value (a bare string, a
  number) now raises at build time instead of being coerced. If a scenario of
  yours set `flow_order: []` and relied on the default, spell the two flows out.

### Config keys

- **A scenario slot that picks another class no longer inherits the old
  class's params.** When a scenario's flat `env.yaml` / `sim.yaml` /
  `agents.yaml` / `eval.yaml` changes a slot's `built_in` or `class_path`, the
  base group's `params` for that slot are dropped (they belonged to the old
  class, which is why e.g. a `compose` over the social initializer used to fail
  on its inherited `graph`). A scenario that switched class *and* relied on an
  inherited param the new class also takes (e.g. `episode_observation_flows`
  when switching `observe` from `timeline_every_turn` to `episode_only`) repeats
  that param in its own slot.
- **A text-mode game master needs an action prompt.** With tool calling `none`
  and `action_mode: custom`, a game master whose action prompt is empty fails at
  build; write `action_prompt.params.action_prompt` or set `action_mode: generic`
  (this includes populations of only fixed-plan or harness agents, which never
  read it).
- **Scheduled retunes are checked at startup.** A `set_component_params` /
  `set_recsys` intervention that no component takes, or whose value a component
  refuses, fails before step 0 instead of at the step it fires.

- **Checkpoint schema v7.** Checkpoints persist the game master's backend config,
  which now carries `output_dir` (formerly `output_rootname`), so the schema
  version was bumped: a pre-rename (v6) checkpoint refuses to restore with a
  version error instead of silently rebuilding its backend against an empty
  output directory. Per the compatibility policy above, re-run rather than
  migrate.
- **`silisocs.studies.run_study` is now an entry-point shim.** The study runner
  lives in `silisocs.studies.plan` (pure planning), `silisocs.studies.execute`,
  and `silisocs.studies.cli`. The shim keeps `silisocs-study`,
  `python -m silisocs.studies.run_study`, and the public names (`RunSpec`,
  `EvalSpec`, `StudyConfigError`, `RUN_COMPLETE_MARKER`, ...) importable; code
  importing private `_helpers` from `run_study` must import them from their new
  module.
- **`silisocs.runtime.execution.concurrency` moved to
  `silisocs.runtime.concurrency` (BREAKING for direct importers).** The module is
  a runtime-kernel helper (`run_tasks`, `EventLoopThread`) that layers above
  `runtime.execution` already used, so it moved down to the kernel where the
  import-linter contract can hold it. The old path was removed rather than
  aliased; update the import.
- **`output_rootname` was renamed to `output_dir` (BREAKING).** The key never named
  a *root* under which run directories were created — it named the run's output
  directory itself, and the runtime stamps the resolved path straight back onto it.
  The new spelling matches the programmatic API it has always mirrored
  (`run_simulation(cfg, output_dir=...)`) and the `output_dir=` line the runner
  prints. Rename the key in every scenario's `conf/world/*.yaml` (it is one of the
  universal run params a scenario world file must re-declare) and in any override
  you pass — `output_rootname=./run` becomes `output_dir=./run`, and Studio /
  `silisocs-study` emit `++output_dir=...`. A composed config still carrying
  `output_rootname` fails validation with a message naming both spellings; it is
  never silently aliased. The study plan/run records follow the key: their
  `planned_output_rootname` field is now `planned_output_dir`. Recorded run
  artifacts under `outputs/` and
  `experiments/studies/*/generated/` keep the old key in their
  `effective_config.yaml` — they are historical records of what those runs were
  configured with, and nothing reads the key back out of them.
- **An unknown persona data `source` is a config error.** A bare `source` name
  that is not a built-in used to be treated as a JSON file path; it now fails
  validation. Use `local_json` with a `path`, or a dotted path to your own loader
  (see [Building Agents](building_agents.md#data-sources)).
- **`activity_transition_rates` entry shape is validated at config time.** The
  canonical (and only) entry shape is unchanged — a mapping naming both rates,
  `{inactive_to_active: <p>, active_to_inactive: <p>}` — but a positional pair
  (`user: [0.8, 0.1]`), a scalar, an out-of-range probability, or an entry
  declaring neither rate now fails during config validation instead of at the
  first step. Also note which rate each policy actually reads: under
  `activity_probability`, `inactive_to_active` *is* the per-step probability that
  an agent acts and `active_to_inactive` is inert (see
  [Configuration](configuration.md#social-setup-and-participation)); under
  `activity_markov` both rates drive the chain. No config change is required for
  rates that were already well-formed, including every bundled scenario's.
- **The stale `env.gm.components.next_acting.params.activity_transition_rates`
  cross-reference check was removed.** Activity rates moved to
  `sim.engine.participation.params` in 0.4.0, so the check validated a
  location nothing reads and could never fire.
- **Seed posts: the provider is a slot, and the backend makes the post
  (BREAKING).** Under `sim.initialization.simulation` (`built_in: seed_posts`),
  `params.type` / `params.params` became the standard slot `params.provider:
  {built_in: agent | csv | json | fallback | none, class_path, params}` (strict
  params; a `class_path` subclasses `SeedPostProvider`). `params: {type: agent}`
  becomes `params: {provider: {built_in: agent}}`. The per-backend tool table is
  gone: each post is the owning backend's own post action
  (`SocialBackendApp.post_action`), so `params.action_mappings` was removed — a
  custom social backend declares its post verb (`custom_verbs`) instead — and
  `params.default_subreddit` became `params.post_args: {subreddit: <name>}`
  (`post_args` overrides any argument of the post action; unset, reddit-likes use
  the backend's own `default_subreddit`). Each removed key raises a migration error
  naming its replacement. A backend with no post action now refuses seed posts
  instead of failing on a missing table entry; seed it with an `inject_action`
  intervention at step 0. With several game masters, an agent whose flow no GM
  owns is now a startup error instead of silently posting through the first GM.
- **`inject_post`: `subreddit` and `action_mapping` were removed (BREAKING).** The
  post comes from the GM backend's declared post action. `subreddit: news` becomes
  `args: {subreddit: news}` (`args` overrides any argument of that action, like
  `inject_action`'s `args`); `action_mapping` is replaced by declaring the post verb
  on your backend, or by `inject_action` with the action's name. Both raise a
  migration error naming the replacement.
- **`fully_connected_targets` is checked at startup, not in preflight.** The social
  GM initializer now validates each entry against the sim roles the built agents
  actually carry, so the check also covers custom `agents.builder.class_path`
  builders (previously skipped). The message is unchanged in spirit — it names the
  unknown role(s) and the run's roles — but it now fires when the run starts
  rather than in `silisocs-config-dry-run` preflight. A role declared by a class
  with `count: 0` (an ablation arm) still counts as declared.
- **GM initializers moved beside the GM components.** `GameMasterInitializer`,
  `NoOpGameMasterInitializer`, and `AppInitializeGameMasterInitializer` live in
  `silisocs.environments.gm.components.initialize`, and
  `SocialMediaGameMasterInitializer` in
  `silisocs.environments.gm.components.social_media.initialize`;
  `InitializationContext` is defined beside them. The old import paths
  (`silisocs.initialization.game_masters`, `silisocs.initialization.context`,
  `silisocs.environments.gm`) keep re-exporting them. The unused
  `build_game_master_initializer` builder was removed (GM initializers are built by
  the GM's `initialize` component slot).

### Backends and run artifacts

- **Unexpected backend failures are counted and re-raised (BREAKING for flaky
  backends).** The shipped social backends wrapped their custom-mode action
  dispatchers in `except Exception` and returned `Error performing <action>: ...`
  as an ordinary observation, so a database failure was indistinguishable from a
  rejected like — and `backend_action_errors` stayed at zero while nothing
  landed. Those handlers now treat only a plain `ValueError` (or `ActionError`) as
  a legitimate rejection (unknown user, missing post id). Anything else
  increments `backend_action_errors` (a run-health counter), in every action mode:
  custom-mode verbs now dispatch through the same invoke path as generic and
  tool-calling actions, so the agent sees an uncommitted error message and the
  run reports degraded health where it used to report clean health. A custom backend that raised a
  non-`ValueError` for an expected rejection should raise `ValueError` instead.
- **Social custom mode is declared, not hand-dispatched (BREAKING for custom
  social backends).** A `SocialBackendApp` declares its custom-mode verbs in
  `custom_verbs()` (`{verb: CustomVerb(action, arguments, needs_target)}`); the
  base derives `parse_and_resolve_action`, `action_aliases()`,
  `verb_needs_target()` and `post_action()` from that table. A backend that
  overrode `parse_and_resolve_action` keeps working but should declare its verbs
  instead. `ParsedActionResolveComponent` / `find_and_parse_action_data` moved to
  `silisocs.environments.gm.components.social_media.resolve` and require a social backend; an omitted `resolve` slot in
  custom mode on a non-social backend now picks `generic_action`. Custom verbs
  honour `enabled_actions` / `excluded_actions`.
- **Recommender capability is declared by the backend (BREAKING for custom
  social backends).** `supported_recsys_types()` and `init_recsys(recsys_type,
  **options)` are part of `SocialBackendApp`; the update component no longer
  receives `backend_type`, and `update_recommendations` no longer takes
  `active_user_ids`. A recommender option the backend does not take raises —
  reddit_like used to drop the like-trace options silently; remove them from
  reddit configs.
- **`perform_operations` is a Mastodon-only param (BREAKING).** It was injected
  into every backend and silently ignored off Mastodon; setting it on any other
  backend is now an unknown strict param. Remove it from non-Mastodon configs.
- **Accounts live on `PlatformBackedSocialApp`.** `_user_mapping`,
  `_get_username` and `ensure_account` moved from the concrete SQLite apps into
  the shared base; `SocialBackendApp.ensure_account` accepts only known names by
  default (Mastodon inherits it).
- **Recommender diagnostics left `action_events.jsonl`.** The
  `recsys_update_attempt/_skipped/_complete/_error` and
  `recsys_reinit_after_restore` rows were diagnostics, not committed actions; they
  are debug/info log lines now. `last_initialization_stats` is no longer written
  to checkpoints (old checkpoints still load).
- **`@app_action` rejects unannotated parameters (BREAKING for custom
  backends).** An action parameter with no type annotation used to fall back to
  `Any`, which degraded to a bare string in the generated tool schema and to an
  unparseable argument in generic mode. It now raises a `TypeError` at
  class-definition time — i.e. at import, naming the method and the parameters —
  so annotate every parameter of every `@app_action` method (`*args`/`**kwargs`
  and `self` are exempt).
- **A recommender that fails to initialize raises (BREAKING for incomplete
  installs).** `init_recsys` failures were swallowed, so a missing optional
  embedding dependency or an unsupported algorithm silently ran the whole
  scenario with no recommender — the one thing it had configured. A configured
  recsys type that cannot be initialized now raises. Install the extra, or drop
  the recsys type from the config, to keep the run going.

### Packaging

- **The `aws` extra was removed.** Nothing in silisocs imports `boto3`; install it
  yourself if your own code needs it. `silisocs[all]` now means every extra.
- **The `analysis` extra is trimmed to what silisocs imports** (matplotlib,
  pandas, jinja2). `plotly`, `scipy`, `seaborn`, `powerlaw`, `python-louvain`,
  `tiktoken` and `ipympl` were a notebook stack nothing in the package used;
  install them yourself for your own notebooks.

### Health and telemetry

- **Three more health counters, and a narrowed one.** `recsys_update_failures`
  counts scheduled recommendation refreshes that failed (the run continues on the
  previous rows, which is why this one is counted rather than raised — unlike an
  *initial* `init_recsys` failure, above); `exposure_log_failures` counts
  exposure rows that could not be written to `exposure_events.jsonl`, where a
  bare `pass` used to hide the loss; and `action_argument_coercion_failures`
  counts action arguments that did not match their declared parameter type and
  were passed through as raw strings, which used to be folded into
  `action_parse_failures` — so that counter now means only "the action was
  dropped", and a run's `action_parse_failures` may read lower than on 0.4.0 for
  the same behavior. All are ordinary
  [run-health counters](usage.md#run-health): they appear in the run-end degraded
  warning, `run_manifest.json`'s `health` block, and `RunArtifact.health`, so a
  run that hits one now ends with a degraded-health warning it did not print
  before.
- **`probe_failures`** counts probe questions that raised (the row is logged with
  `probe_error` and no answer); they used to be logged and forgotten.
- **Resumed runs keep their health.** A resume seeds the collector from the
  previous `sim_metrics.json`, so counters, usage and episode metrics cover the
  whole run rather than only the last segment.

### Runs, checkpoints, and providers

- **Checkpoint schema v8.** Checkpoints now store the Python RNG state as plain
  JSON (`runtime_metadata.rng_state`) instead of a pickled `rng_state_b64`, because
  unpickling a shared checkpoint can run arbitrary code. New runs write v8. v7
  checkpoints still resume, but their pickled RNG state is never unpickled: the
  Python RNG restore is skipped with a warning, so `random`-module draws after the
  resume will not match the original run. Seed-derived policies (participation,
  branch routers, interventions) are unaffected. Checkpoints older than v7 are
  refused as before.
- **Output directories (BREAKING).** A fresh run now refuses an `output_dir` that
  already holds run *data* (checkpoints, event logs, `prompts_and_responses.jsonl`,
  or a backend database) instead of appending to its logs and database; use a new
  directory or delete the old run. A directory holding only a failed attempt's
  config and manifest is reused. Setting `sim.checkpoint.auto_resume=false` no
  longer starts fresh inside a used directory. Auto-resume refuses a config that
  changed since the checkpoints were written, except for `num_steps`,
  `output_dir`, `sim.checkpoint.*`, `sim.engine.control.*` and interpolated values
  (a key the old config lacks, e.g. a new default, only warns); continue
  deliberately with `sim.checkpoint.source_run`. A resume whose checkpoint already
  covers `num_steps` fails with "Nothing to run" instead of rewriting the run's
  artifacts. An in-place resume or rewind trims event logs and discards later
  checkpoints only after the restore succeeds. See
  [Configuration → Fresh start vs resume](configuration.md).
- **Providers.** `provider: openai` now honours `sim.llm.api_base`.
  `openai_compatible` and keyless presets no longer fall back to `OPENAI_API_KEY`;
  set `sim.llm.api_key` if your endpoint needs a key. Permanent API errors (bad
  key, unknown model, bad request) now fail immediately instead of being retried;
  only connection errors, timeouts, 408/409/429 and 5xx are retried.
- **Run status.** Ctrl-C and SIGTERM record `status: interrupted` in
  `run_manifest.json` (they used to record `success`).
- **Secrets.** Hydra's own snapshot (`config.yaml` / `hydra.yaml` /
  `overrides.yaml`) is no longer written (`hydra.output_subdir: null`) because it
  carried CLI credentials verbatim; `configs/<run>/` holds only the redacted
  `effective_config.yaml`, and a multirun's `multirun.yaml` is redacted when each
  job starts. Re-enabling `hydra.output_subdir` opts back into an unredacted
  snapshot. Masking covers any key named like a credential (`api_key`, `token`,
  `secret`, `password`, `authorization`, ...), URL userinfo and secret query
  parameters, and checkpoint params. `silisocs.exceptions.ConfigurationError` is
  now also a `ValueError`.
- **Stricter config.** Unknown keys under `sim.checkpoint` (and `.save` /
  `.restore`) fail validation; `auto_resume` must be a boolean; `source_step`
  without `source_run` raises; an agent and a game master may no longer share a
  name; `sim.engine.params` is passed strictly to a custom engine and rejected for
  the built-in one; `flow_turn_policies` under the `base`/`sequential` step modes
  (which never read it) raises; intervention agent names must exist in the roster.

### Scheduling and turns

- **`fixed_order` is stateless.** Step `s` acts `sequence[s % n]` among the
  candidates, so per-flow and multi-GM selection no longer skip agents. It reads the
  step the engine announces through `gm.update(step=...)`; a custom whole engine
  that never announces a step gets a clear error instead of `sequence[0]` forever.
  Its old cursor in a checkpoint is ignored.
- **Turns.** An empty or `SKIP` output ends the turn under `fixed_count` and
  `open_ended` (it used to be re-prompted up to the limit); a non-empty structured
  output counts as one action. A `next_acting` that selects the same agent twice in
  one batch raises.
- **Component state.** Restoring a component that saved state but only inherits
  the no-op `set_state()` raises; override both `get_state` and `set_state`.
- **Routing.** `agent_choice` routing calls run concurrently, bounded by the step's
  worker limit across all flows. Choice answers (routers, probes, harness probes)
  share one whole-word matcher, `silisocs.runtime.text.match_choice`: longest option
  first, never a substring (`"unknown"` no longer matches `no`).
- **`verbose` is optional on custom policies.** The scheduler passes `verbose`
  to a `TurnPolicy.run` / `run_async` (and the engine to a `StepStrategy.run`)
  only when it declares the parameter, so a custom policy that omits it no longer
  fails every turn.
- **Plain-function routers are strict.** A `class_path` router function's
  `params` are checked against its signature at build (the leading
  `route(agents, gms, ctx)` parameters are the engine's), like every other slot.
- **Resolvers report `finished`.** Turn policies read `ResolveReport.finished`
  (`FINISH_TOKENS` in `silisocs.runtime.types`) to know a turn ended; every
  built-in resolve sets it. A custom resolve that returns a plain string still
  works (the policy falls back to scanning the text), but should return
  `ResolveReport(text, finished=...)`.

### Game-master components

- **Episode observations follow a declared agent capability, not the `fixed_pre`
  flow name.** The component factory used to inject
  `episode_observation_flows: [fixed_pre]` into every observe component, so any
  `fixed_pre` agent saw only `EPISODE: <n>`. Now an agent class declares
  `wants_episode_observation = True` (`FixedAgent` and its subclasses do) and every
  game master serves it `EPISODE: <n>` whatever observe component its flow uses, so
  `FixedAgent` runs behave exactly as before with no config change. What changed:
  a NON-fixed agent class tagged `fixed_pre` (a custom scripted agent) now gets the
  ordinary observation — declare `wants_episode_observation = True` on its class,
  or list the flow on the observe slot
  (`params: {episode_observation_flows: [fixed_pre]}`).
- **`episode_only` with no flows serves everyone routed to it.** It used to
  default to the `fixed_pre` flow and hand every other agent an empty string; now
  every agent routed to it sees `EPISODE: <n>`, and `episode_observation_flows`
  narrows that to the listed flows. The singular `episode_observation_flow` is gone
  (an unknown param at build); write the plural list.
- **Backend observe params are declared by the backend.**
  `AppObservationComponent(observation_params=...)` raises a migration
  `TypeError`: put the params directly in the slot's `params` (e.g. `limit: 5`).
  They are forwarded to `backend.observe(...)` and validated at build against its
  signature, so a custom backend declares the extra keyword params its `observe`
  reads (`BackendApp.observe(actor_name, *, step=None, flow_tag="default")` is
  the base signature).
- **The game master owns the harness and filter wiring.**
  `DefaultActionPromptComponent.bind_action_filter` is gone: the GM binds the
  harness Tool Bridge onto any action-prompt component's spec and records
  `harness_turn` payloads before resolve, so a custom action-prompt or resolve
  component needs no harness code. `flow_action_filters` is consumed by the GM
  and bound onto the public `ResolveComponent` base
  (`set_flow_action_filters` / `action_allowed` / `reject_filtered_action`) for
  custom resolvers too; a custom resolve no longer receives it as a constructor
  argument and should call `self.action_allowed(agent, action)` before executing.
  The resolver class flag `_literal_filter_tokens` is now `literal_filter_tokens`.
- **Component builds name the slot.** Every role builds through `ROLE_SPECS` +
  `build_slot`: an unknown built-in name, an unknown `params` key, or a `params`
  key that shadows a runtime-injected argument fails naming
  `env.gm.components.<role>` (or the GM's own components path in multi-GM).
- **Runtime retuning needs `runtime_tunable`.** The `set_component_params`
  intervention (and `set_recsys`) goes through
  `ComponentGameMaster.set_component_params(params, *, role=None)`; a component
  opts a parameter in only by listing it in `runtime_tunable`. A plain component
  exposing a bare `set_<name>()` without declaring it is no longer retuned.
- **Custom step strategies opt in to intervention retargeting.** `set_turn_policy`
  with a `flow` scope and `set_router` call the active step strategy's
  `set_flow_turn_policy(flow, policy)` / `set_branch_router(flow, router)`
  instead of mutating its attributes; a custom `StepStrategy` that should accept
  them defines those methods (otherwise the intervention raises naming them).
- **Custom intervention kinds load through `build_slot`.** A `kind: custom`
  `class_path` that is not an `InterventionHandler` raises `TypeError` (it used
  to be a `ValueError`).
- **`BaseComponent.__init__` takes no parameters.** It used to accept and discard
  `*args, **kwargs`, so a custom component without its own `__init__` silently
  swallowed any `params` (a typo built fine). Now such a component accepts none and
  a stray key fails at build; a subclass forwarding arguments to
  `BaseComponent` via `super().__init__(...)` must stop (call
  `super().__init__()`). The native observe base's unused `components=` argument
  is gone.
- **The plural per-role builders are gone.** `build_{initialize,action_prompt,
  observe,resolve,next_acting,update}_components` (which built only a
  multi-instance slot's named instances) had no callers; use
  `build_role_components(role, slot, wiring)` (primary plus instances).
- **A harness FINISHED call is not an action.** A completed harness turn's
  `ResolveReport` counts only non-finish tool calls (`committed` = successful
  ones, `attempted` = all of them), so `fixed_count` committed budgets and
  `action_count` telemetry no longer count the turn-ending control call.

### Agents

- **FixedAgent reads the spec, not the prompt (BREAKING for fixed plans using
  social aliases).** The game master stamps the resolve grammar into
  `ActionSpec.extra_args["action_format"]`; FixedAgent no longer sniffs prompt
  text or rewrites verbs through a built-in alias table (`CREATE_TWEET`,
  `UPVOTE_POST`, …). Plan verbs are emitted verbatim and the backend's declared
  verbs canonicalise them; tool-call arguments come from the plan's `tool_kwargs`
  or are filled from the offered tool schema (no `status`/`post_id` defaults). A
  plan entry without an `action_type` raises.
- **The scripted model is domain-neutral.** Its text default is `"Scripted
  dry-run response."`; with no configured `tool_calls` it calls the first
  offered tool whose required parameters are all strings (filled with
  `text_response`) and raises when none qualifies, instead of always calling
  `create_tweet`.
- **Component capabilities are declared flags.** Declare
  `required_backend = SocialBackendApp` instead of `requires_social_backend = True`
  (the old flag is gone and no longer read; `required_backend = None` opts a
  subclass of a social component out); a custom resolver that reads
  `OutputType.TOOL_CALLS` declares `consumes_tool_calls = True` (custom `class_path`
  resolves are now validated against `sim.tool_calling.mode`); a custom turn
  policy that ends turns on FINISHED declares `uses_finish_action = True`.
  `validate_resolve_tool_calling` takes `resolve_class=` instead of
  `resolve_built_in=` / `resolve_class_path=`.
- **Fixed-action-set args are passed verbatim.** Under the `parsed_action` text
  format, spell `content:` / `target_id:` (the old `status:` / `post_id:` renaming
  is gone); tool calls use the args as given. `FixedActionBuilder.
  normalize_fixed_action_plan` moved to `silisocs.agents.fixed.plan_from_action_list`.
- **Concordia prefab path.** `silisocs.agents.concordia.ConcordiaAgent` moved to
  `silisocs.adapters.concordia.prefab.ConcordiaAgent` (the old path is gone), which declares `silisocs_compat = "concordia"`.
  A Concordia result that names an invalid choice or no number now raises instead
  of silently becoming free text. `get_last_log()` was removed from the native,
  fixed and Concordia agents (nothing read it).
- **Custom LLM providers inherit telemetry and retries.** Private reads of
  `_model_name`, `_retry_history` or `_max_retries` are gone: use `model_name`,
  `retry_history()`, `max_retries`. A provider that should serve harness agents
  returns a `ChatEndpoint` from `chat_endpoint()` instead of subclassing
  `OpenAILanguageModel`.
- **Probe rows are self-describing.** New `probe_events.jsonl` rows carry
  `probe_class`, `analysis_kind` and `choices`; detailed probe payloads report
  `filter_analysis_kind` (was `filter_probe_type`). `deploy_probes` takes built
  probe objects (the `prebuilt_probes=` parameter is gone).
- **NativeAgent prompts changed — runs are not reproducible against 0.4.0.** An
  observation now enters memory only when it scrolls out of the "Recent
  observations" window (`observation_history`), so the Memory section no longer
  repeats recent observations; it shows the seeded memories and older observations
  instead. Prompt text, and therefore sampled actions, differs from 0.4.0 for every
  NativeAgent (a 3-step scripted `campus_rumor` run's action prompts shrank 22%).
  A 0.4.0 checkpoint still resumes, but its saved memory already holds the
  then-recent observations, which may appear twice until they age out.
- **Agent params.** Keys a class's own `params`/`field_map` name must be accepted
  by the class, so a typo fails at build; what `persona_pipeline.defaults` and the
  builder fill in reaches a class only if its constructor declares it. `context` is
  always the second kind: every record needs one, so a class that takes no persona
  (like `FixedAgent`) can still map it. The shipped
  agents no longer swallow unknown keys via `**extra_params`, and the
  `election_info` alias is gone — use `world_context`.
- **`shared_memories` are class-scoped** (they used to leak into every class), and
  seeded memories appear once in a native agent's prompt.
- **Data files.** A misspelled memory-file name raises instead of becoming literal
  memory text; `max_records: 0` means zero rows for every source; a `file`
  seed-post source matching none of the run's agents raises (the `fallback` source
  generates the missing posts instead).
- **Custom `MemoryPolicy`** must implement `set_state` (it is abstract now).
- **FixedAgent** no longer silently rewrites a plan action the backend doesn't
  offer into a different action; the plan action is emitted as written.
- **Harness agents.** A tool call counts toward `harness_tool_failures` only when
  the Tool Bridge refuses it (not an offered tool, bad arguments, reserved or
  flow-filtered); a well-formed call the backend declines is recorded, not
  counted. Per-flow `flow_action_filters` now apply to harness tools. Any request
  without a Tool Bridge is answered as a one-shot question. `probe_mode: harness`
  raises on an unparseable answer instead of defaulting to the first option. The
  Model Proxy forwards only to `openai`/`openai_compatible` providers (`scripted` and
  `disabled` get the scripted upstream); any other provider raises.
  **OpenClaw** harness agents raise at construction: the live gateway transport is
  not implemented yet.

### Backend behavior

- **Rejecting an action.** A backend action that raises a plain `ValueError`
  (exactly that type) or an `ActionError` is an uncommitted rejection whose message
  goes to the agent, and is not counted. Anything else — including `ValueError`
  subclasses such as `JSONDecodeError`, which signal bugs — counts in
  `backend_action_errors`. Omitted optional arguments get the method's own default
  instead of `None`.
- **Locking.** The framework serializes every action, every in-memory observation,
  custom-mode verbs (dispatched through the same invoke path), and social timeline observation through
  one backend state lock, and writes the committed log in commit order. A custom
  backend needs no lock of its own.
- **Social backends.** Recommendations keep the recommender's rank order and drop
  muted/blocked authors; two agents whose names map to the same username raise at
  setup (they used to share an account); Reddit's hot-score recency is the post's
  creation episode (sim time, replay-stable) rather than wall-clock age;
  unfollow/leave/join no-ops are no longer logged as commits; SQL `LIMIT`s are
  clamped to 1–100.
- **Reference backends.** `resource_market` produces only declared resources in
  whole quantities; `messaging` delivers a message to others at the next round;
  `virtual_space` events are visible only in their room; `public_goods` accepts
  whole tokens, requires an explicit `amount`, and rejects contributions after
  `num_rounds`.
- **Mastodon.** Credentials are written to `MASTODON_CREDENTIALS_DIR` (default
  `~/.config/silisocs/mastodon`, mode 0600), never to the working directory or the
  log; media attachments require an explicit `media_dir`; transport, auth and
  server failures are counted instead of reported as agent rejections; the
  `loguru` dependency was dropped from the `mastodon` extra.

### Studies

- **Stricter plans.** Unknown `run_defaults` keys (including the never-honoured
  `max_concurrent`, `timeout_seconds`, `scenarios`) raise; overrides of
  planner-owned keys (`seed`, `output_dir`, `run_name`, `experiment_name`, with or
  without `+`/`++`) raise; duplicate run ids or output directories raise.
- **Overrides.** Merged override maps keep the longest `+`/`++` prefix any layer
  used for a key, and the most specific layer is emitted last. Relative study
  output directories (default layout and `output_root_override`) resolve against
  `--repo-root`, not a condition's `working_directory`.
- **Summaries.** The built-in evaluators emit their full label vocabulary, so a
  count a run did not reach is a real zero; every summary stat carries
  `n_missing`; same-named metrics from two evaluators are namespaced
  `<eval_id>/<name>` instead of averaged; metric keys that would collide get a
  short hash suffix; `probe_response_rate` is omitted (not 0) for a run with no
  probe rows; records for runs no longer in `study.yaml` are left out.
- **Retries and stopping.** A failed run directory without a checkpoint is moved
  aside to `<dir>.stale-<timestamp>` before the retry; an evaluator counts as
  successful only if it exits 0 and writes its output; stopping a study (SIGTERM)
  or a timeout stops every run's process group (TERM, grace, then KILL).
  `silisocs-study run`/`organize` need a filesystem that supports `flock` for
  `generated/`.
- **Evaluator presets are strict.** `register_eval_preset(name, spec)` refuses
  keys outside `EVAL_PRESET_KEYS` (the evaluator-entry fields a study reads).
- **Probes.** Choice probes match whole option names, longest first;
  `NumericRatingProbe` reads decimals and negative numbers (`7.5`, `-3`).

### Studio

- **Every request needs the token (BREAKING).** Studio no longer trusts
  localhost: reads and writes alike need the token `silisocs-studio` prints in
  its tokenized URL (`…/?token=…`), or the `STUDIO_AUTH_TOKEN` you set. Open the
  printed URL in the browser; scripts send `Authorization: Bearer <token>`.
  Requests must also use an allowed `Host` (add names with `--allow-host`) and
  carry no foreign `Origin`. See [Studio → Access control](studio.md#access-control).
- **Viewers.** Studio builds a platform viewer only from a backend class that is
  installed or in a connected repository, never from a class path a run manifest
  names; embedded viewers load sandboxed under a per-session capability URL.
- **Viewer factories receive a `ViewerSource` (BREAKING for custom viewers).** A
  `VisualizerSpec.app_factory` is now called with a
  `silisocs.environments.backends.viewer.ViewerSource` (`run_dir`, `game_master`,
  `backend_type`, `database`) instead of a database path string; call
  `source.require_database()` to get the path. The private
  `silisocs.environments.backends._viewer_common` module is gone: build the app
  with `build_viewer_app(...)` from the public `viewer` module and serve it
  standalone with `run_standalone(spec)` (the database from the spec's `env_var`,
  or `SILISOCS_VIEWER_RUN_DIR` / `SILISOCS_VIEWER_GAME_MASTER` for a database-less
  viewer; the game master and backend type are read from the run manifest).
  `ViewerSource` and `load_viewer_factory` live in the dependency-free
  `silisocs.environments.backends.viewer_source` (re-exported from `viewer`), so a
  backend imports them on a core install. A DECLARED `app_factory` that cannot be
  imported (or is not callable) now raises `ViewerFactoryError` — Studio answers
  the viewer request with a 500 naming the import error — instead of warning and
  falling back to the subprocess module. Studio addresses a viewer by game-master
  name when two game masters share a backend type
  (`/api/viewers/<run>/<gm name>`; the backend-type URL keeps working when it is
  unique). Every `VisualizerSpec` field is optional, and `requires_database=False` gives an
  in-memory backend a Platform viewer rendered from `source.run_dir`. See
  [Studio → Optional platform visualizer](studio.md#optional-platform-visualizer).
- **One Studio per state directory** (a second one fails with a clear error); the
  session cookie is named per port, so Studios on different ports no longer log
  each other out. Every launch writes Hydra's `configs/` into its own output
  directory.

### Analysis

- **Checkpoint restore strategies take a `RestoreContext`.**
  `restore(self, *, game_masters, action_events_files, checkpoint_step,
  authoritative_gm_names=..., flow_chains=None)` is replaced by
  `restore(self, context: RestoreContext)` (`from silisocs.runtime.checkpointing
  import RestoreContext`): read `context.game_masters`,
  `context.action_events_files`, `context.checkpoint_step`,
  `context.authoritative_gm_names`, `context.flow_chains`; `context.run_dir` is the
  source run and `context.replay_game_masters()` the GMs to rebuild. A subclass
  keeping the old signature fails at import with a `TypeError` naming this.
- **Backend checkpoint contract.** `get_state()` / `set_state()` cover the
  backend's own state only — drop any `committed_events` entry and
  `_restore_committed_events` call (the reserved key now raises); the framework's
  `checkpoint_state()` / `restore_checkpoint_state()` add the mirror. A
  `PlatformBackedSocialApp` subclass declares `platform_class` (and `db_path`)
  instead of building `_platform` itself (the engine opens lazily on first use of
  `self._platform`, so `db_path` may be assigned after `super().__init__()`;
  `_platform` is now a property — a dataclass subclass must not redeclare it as a
  field); one that keeps building it must override
  `get_state` / `set_state`, because the base now snapshots. Read the episode with
  `backend.current_episode()` / `episode_index`, and log non-action commits with
  `backend.log_event(source_user, label, data)`.
- **Slot params may not shadow runtime arguments.** Setting a slot `params` key
  that the runtime injects (e.g. `config` on a custom engine) now raises instead
  of being silently overridden. The engine policy, participation, router,
  probe-schedule, memory and controller slots now build through the same
  `build_slot` path, so the same rule covers `sim_roles`, the memory slot's
  `model` / `memory_history`, and the control slot's `path` / `poll_interval`
  (set by the `sim.engine.control.control_file` / `poll_interval` siblings, not
  `params`), and their errors name the config path.
- **Run artifacts.** `RunArtifact.game_masters` returns `GameMasterRecord`
  objects (attributes, not dict keys); read named files with
  `artifact_path(key)` and event streams with `event_files(stream)`. A panel's
  `requires` must name an `EVENT_STREAMS` key. Studio no longer discovers
  `*.db` files the manifest does not declare. Rendering assets moved from
  `studio/templates` / `studio/static` to `silisocs/analysis/assets/`.
- **Content ids are namespaced refs.** The content feed, interaction network
  and exposure join resolve ids from each backend's declared event semantics
  (`evaluations.content_refs`, `analysis.content_index`), so reddit post N and
  comment N no longer collide. `exposure_action_join` now loads through
  `load_run` (a run directory needs `run_manifest.json`). So do probe scoring and
  study run metadata: a run directory without `run_manifest.json` is not scored,
  and the `evals` / `evaluations` spellings of the top-level `eval` config block
  are no longer read.
- **Run manifests.** `build_run_manifest` rejects a status that is not a
  `RunStatus` value (`running`, `success`, `failed`, `interrupted`).
- **`scenario_gen` supports the backends it can build.** `backend.type` is
  `twitter_like` or `reddit_like`; `enabled_actions` defaults to null (the full
  catalog).
- **View `layout: tabs` is rejected.** The analysis view schema accepted
  `grid`, `rows`, and `tabs`, but no tabbed renderer was ever written, so a view
  asking for `tabs` was silently rendered as a grid. `parse_view` now raises
  `View layout 'tabs' is not implemented; use grid or rows`. Change the view
  document to `layout: grid` for the layout it was actually getting. See
  [Analysis panels](analysis_panels.md).

### New, opt-in, no migration required

- **Plugins.** A top-level `plugins:` list imports your modules before validation,
  so registries such as `register_llm_provider` are reachable from YAML. See
  [Configuration](configuration.md#plugins).
- **Programmatic runs.** `from silisocs import compose_config, run_simulation` runs
  a simulation from Python without the CLI. See [Usage](usage.md).
- **Checkpoint branching.** `sim.checkpoint.source_step` continues a new run from
  any saved step of a prior run, exactly or reseeded; Studio exposes it on the run
  page. See [Configuration](configuration.md#independent-branches).
- **Per-agent and per-flow action prompts.** The default `action_prompt` component
  accepts `agent_prompt_templates` and `flow_prompt_templates`.
- **Run-control and lifecycle helpers.** `simulation_engines.control.
  write_control_file(path, *, target=None, stopped=False)` is the one writer of the
  `control_file` channel, and the loop emits a `held` row to `run_events.jsonl`
  when the step gate blocks; `runtime.execution.manifest.mark_run_failed(output_dir,
  reason)` finalizes a run whose process died; `BranchPlan.replaced_keys` /
  `launch_overrides(...)` turn a parent's launch command into a branch's.
- **Telemetry for routers.** `model_turn_context(agent, *, phase, episode_idx,
  action_tag)` (re-exported from `simulation_engines.policies.routers`) brackets a
  custom router's or policy's own `agent.act(...)` so its model calls reach usage
  and retry telemetry.
- **Provider key discovery.** `catalog.provider_api_key_env(provider)` names the
  environment variable a provider reads; a registered custom provider may declare
  `api_key_env`. `RunArtifact.llm_provider` reads the run's provider.
- **Study plugins.** `silisocs-study` loads installed `silisocs.plugins` entry points
  before planning, so plugin-registered evaluation presets resolve.

### Framework clean-up

- **Old names are gone.** Import from the new homes: `silisocs.adapters.concordia.prefab`
  (not `silisocs.agents.concordia`), `silisocs.runtime.io.json_safe` (not
  `runtime.checkpointing.serialization`), `silisocs.studio.form_schema` /
  `form_providers` / `compose` / `preflight` (not `studio.forms`),
  `gm.components.social_media.resolve` for the parsed-action resolver, and
  `evaluation_presets()` (not `BUILTIN_EVAL_PRESETS`).
- **A study file is `study.yaml`.** The `study.yml` fallback is removed.
- **Twitter has one unlike action, `unlike_tweet`.** The duplicate `unlike_post`
  action is removed; the logged label stays `unlike`, and old logs that name
  `unlike_post` still replay.
- **A custom probe runner provides `anchors_in_use()` and takes `anchor=`** in
  `deploy`; runners without them are no longer adapted.
- **Run manifests name each game master's database.** A run recorded before the
  manifest carried it no longer has one guessed from the file layout.
- **No flow name is special to the engine.** The engine's built-in step
  strategies no longer default `flow_order` to `[fixed_pre, default]`; the packaged
  `sim/base.yaml` declares that prefix as config. A scenario composing the packaged
  defaults sees no change. A config that does not (programmatic use, a custom
  `sim` group) and relied on the implicit prefix sets
  `sim.engine.step.params.flow_order: [fixed_pre, default]`.
- **Nemotron names are opt-in.** The default persona builder used to derive agent
  names for `nvidia/Nemotron-Personas-USA` by dataset name. Set
  `derive_name_from_context: true` on the class (the bundled election scenarios
  do); without it the build fails with a message naming the flag.
- **`sim.llm.temperature: null` raises.** It used to fall back to an invented
  `0.5`. The packaged default is unchanged.
- **Replay mappers are declared on the backend.** `TwitterLikeApp` declares
  `replay_mapper = staticmethod(microblog_event_to_replay_action)`; the registry
  starts empty, so a subclass of a replayable backend keeps replay under its own
  `backend_type`. `register_replay_mapper` still works and wins over the declared
  mapper. `microblog_event_to_replay_action` is no longer re-exported from
  `silisocs.runtime.checkpointing`; import it from
  `silisocs.environments.backends.twitter_like.replay`.
- **Malformed run artifacts raise.** `RunArtifact` used to skip malformed JSONL
  rows and read a corrupt `sim_metrics.json`, `plan.json`, `summary.json` or
  `repro_lock.json` as absent. Only a torn *last* row of a live JSONL stream is
  skipped now (with a warning); other corruption raises naming the file and line.
  `silisocs.runtime.io.iter_jsonl` is the shared reader.
- **Structured-output downgrades are counted.** A provider that rejects
  `json_schema` structured output is switched to `json_object` mode for the rest of
  the run (it used to retry the rejected mode on every call) and the new
  `structured_output_downgrades` run-health counter records it.
- **Interventions are a package.** `silisocs.simulation_engines.interventions`
  keeps its public names; built-in kinds now live one family per module and
  register with `@register_intervention`, which a project kind can use too. The
  module exports the target helpers (`resolve_gm`, `validate_gm_target`,
  `validate_flow_target`, `require_name_list`, `apply_component_params`,
  `step_strategy_setter`).
- **Removed duplicates.** `build_<role>_component(...)` →
  `build_component("<role>", slot, ComponentWiring(context, ...))`;
  `environments.gm.runtime.GameMasterProtocol` → `BaseGameMaster`;
  `RuntimeEngineBase` (an all-`NotImplementedError` class) is gone;
  `runtime.prompts.action_prompts.build_complete_action_prompt_for_runner` /
  `build_action_prompt_with_app_instance` →
  `runtime.construction.prompts.build_action_prompt`; the worker-cap helpers moved
  from `runtime.telemetry` to `simulation_engines.worker_cap`, and
  `runtime.telemetry.engine_metrics` is now `model_metrics`.
- **Studio reads the runner's own run events.** A job is paused when its newest
  run event is `held` (or, before the runner wrote one, when it was launched
  start-paused); the control-file and checkpoint inference is gone.
- **`BackendApp` is the contract only.** Its machinery moved to sibling modules
  (`backends.actions`, `backends.action_surface`, `backends.event_log`);
  `backends.base` still exports `BackendApp`, `app_action`, `ActionResult`,
  `ActionDescriptor`, `Parameter`, `VisualizerSpec`, `COLOR_TYPE` and
  `COMMITTED_EVENTS_KEY`. A backend no longer needs to call `super().__init__()`.
  Removed: `set_enabled_actions` / `set_excluded_actions` (use
  `set_action_filters(enabled_actions=..., excluded_actions=...)`) and
  `invoke_action(descriptor, text)` (use `invoke_action_by_name(name, text)`);
  `action_catalog()` rows now carry the same keys as `declared_action_catalog()`.
- **The social names left `backends.base`.** The lazy pointer that resolved
  `SocialBackendApp`, `PlatformBackedSocialApp`, `CustomVerb` and
  `record_invalid_action_target` from `backends.base` is gone; import them from
  `silisocs.environments.backends.social.app`. `social_event_semantics` moved to
  `silisocs.environments.backends.social.semantics` and is no longer re-exported
  from `evaluations.vocabulary`.
- **Event semantics of a custom backend type come from its class.**
  `event_semantics_for("<custom type>")` no longer reads a process-wide cache of
  backends built earlier; pass the class (`resolve_event_semantics(type, cls)`),
  as the run manifest and Studio already do.
- **One `ObservationComponent`.** The observe helper base and the abstract base
  are now one class (`gm.components.base.ObservationComponent`, still importable
  from `gm.components.observe`): implement `observe_agent(agent_name, flow)` or
  override `make_observation`. Its constructor takes `backend`, `agent_flow_tags`
  and `episode_observation_flows`; a subclass that passed `model=`/`agent_names=`
  to `super().__init__` drops them (the factory still offers both to a component
  whose own `__init__` declares them).
- **Empty component slots get backend-neutral defaults.** `app_initialize`,
  `all_agents`, `default`, `app_observation`, `generic_action` and `app_update`,
  whatever the backend: they call the backend's own `initialize` / `observe` /
  `update` hooks (a social backend's: accounts in the default follow network, its
  chronological timeline). A social config that left `observe` or `resolve` empty
  and relied on `timeline_every_turn` / `parsed_action` sets them explicitly (the
  packaged env groups already do). `BackendApp.default_components` is gone, and so
  is the requirement to set `initialize` (or a GM's `components`) at all.
- **Component compatibility is read from the component's code.** The game master
  checks, at build and hot-swap, that every attribute a component's class uses on
  its backend exists there (`gm.components.backend_use`); `required_backend` is an
  optional extra declaration. `validate_backend_compatibility` is gone and
  `required_backend()` moved to `gm.components.backend_use`.
- **Game-master internals moved.** `GameMasterComponentSlots` and the
  `component_slots=` constructor bypass are gone (configure `components=`); flow
  routing lives in `gm.routing` and the checkpoint payload in `gm.checkpoint`.
- **The engine is built from parts.** `RuntimeEngine` no longer takes `config`;
  construction passes a `recorder` and `worker_cap` (`sim.max_concurrent_actions`).
  A custom `sim.engine.class_path` engine no longer receives the raw config.
- **`session.py` is the run script.** Process setup, output-directory policy and
  the run record moved to `runtime.execution.process`, `.output_dir` and
  `.run_record`; `session` still exports `run_simulation`, `compose_config`,
  `ConfigValidationError`, `RunInterrupted`, `CONF_DIR` and `PACKAGE_ROOT`.
- **Persona builder.** `build_agent_params(record, idx, plan)` takes one
  `ClassPlan` instead of twelve positional settings.
- **`base_agent.py` is the `Agent` interface.** The model-call planner moved to
  `silisocs.agents.model_call` and the history primitives to
  `silisocs.agents.history`; `base_agent` still re-exports `plan_model_call`,
  `ModelCallPlan`, `ObservationWindow`, `history_size` and `text_items`.
- **Consumers.** `silisocs.analysis.exploration` is a package (same public
  names); `RunArtifact.supports_checkpoint_branching` answers whether every game
  master can branch; Studio reads a run's effective config through the manifest
  index only (the `configs/**` fallback is gone).


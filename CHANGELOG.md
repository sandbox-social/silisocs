## Unreleased

### 💥 BREAKING CHANGES

- **backends**: a backend acts only through a game master — invoking an action on a backend no game master owns raises (attach one with `EventRecorder().attach(backend)` in a test); backends no longer own loggers or a clock: the `action_logger` constructor field, `exposure_logger`, `harness_logger`, `episode_loggers`, `set_episode_index` and the `checkpoint_state()` / `restore_checkpoint_state()` wrappers are gone (the game master's `EventRecorder` replaces them; `current_episode()`, `log_event`, `iter_committed_events` and `count_committed_events` are unchanged for callers); older checkpoints that kept the committed events inside the backend snapshot still restore
- **agents**: `ToolSurface` requires `dispatch` (a game master's `execute_tool_call`); it no longer invokes a backend directly
- **gm**: an empty component slot gets a backend-neutral default (`app_initialize`, `all_agents`, `default`, `app_observation`, `generic_action`, `app_update`) whatever the backend; `BackendApp.default_components` is gone, so a social config that left `observe` / `resolve` empty to get `timeline_every_turn` / `parsed_action` names them; `initialize` (and a multi-GM entry's `components`) is no longer required; `validate_backend_compatibility` is gone (`required_backend()` moved to `gm.components.backend_use`)

- **framework**: one `ObservationComponent` base (implement `observe_agent`); GM routing/checkpoint code moved to `gm.routing`/`gm.checkpoint` and the `component_slots` bypass is gone; `RuntimeEngine` takes a `recorder` and `worker_cap` instead of `config`; `session.py` split into `process`/`output_dir`/`run_record`; `build_agent_params` takes a `ClassPlan`
- **backends**: `BackendApp` is the contract only — catalog/invocation/schemas live in `backends.action_surface`, loggers and the committed-events mirror in `backends.event_log`, `@app_action` and descriptors in `backends.actions` (`backends.base` re-exports the authoring names); no `super().__init__()` needed; `set_enabled_actions`/`set_excluded_actions`/`invoke_action(descriptor, text)` removed; the social-name pointer in `backends.base` and the runtime backend-class cache are gone; `social_event_semantics` moved to `backends.social.semantics`
- **framework**: generic layers ask capabilities by name (`runtime.class_loading.call_capability`) instead of importing the social tier — `backend_post_call` is gone; a backend declares its replay mapper (`replay_mapper = staticmethod(fn)`, inherited) and the replay registry starts empty; the engine has no default `flow_order` (the packaged `sim/base.yaml` declares `[fixed_pre, default]`); the default persona builder no longer derives names for `nvidia/Nemotron-Personas-USA` implicitly (set `derive_name_from_context: true`); a null `sim.llm.temperature` raises; malformed run artifacts (JSON, JSONL rows other than a torn last line) raise instead of being skipped; interventions are a package with a `@register_intervention` registry; the per-role `build_<role>_component` wrappers, `GameMasterProtocol` and `RuntimeEngineBase` are removed (use `build_component(role, slot, ComponentWiring(context))`, `BaseGameMaster`, the engine Protocols); action-prompt config reading moved to `runtime.construction.prompts.build_action_prompt` and worker-cap planning to `simulation_engines.worker_cap`
- **config**: rename `output_rootname` to `output_dir` with a migration error (checkpoint schema v7)
- **runtime**: `silisocs.runtime.execution.concurrency` moved to `silisocs.runtime.concurrency`
- **backends**: unexpected action failures re-raise and count; `@app_action` rejects unannotated parameters; a recommender that fails to initialize raises
- **engine**: an explicit `flow_order: []` means no serial prefix
- **runtime**: a fresh run refuses a used `output_dir`; auto-resume refuses config drift; checkpoint schema v8 (JSON RNG state, v7 still resumes)
- **studio**: every request needs the printed token (no localhost bypass)
- **agents**: persona params are strict (offered fields only reach classes that declare them); OpenClaw raises until its transport exists
- **studies**: unknown `run_defaults` keys and planner-owned override keys raise
- **interventions**: an unknown key on an intervention action or `{at_step, actions}` entry raises and lists the allowed keys; custom handlers declare theirs in `allowed_keys`
- **backends**: social custom mode is declared (`custom_verbs()` → `CustomVerb`); `ParsedActionResolveComponent` moved to `gm.components.social_media.resolve` and requires a social backend; recommender capability is declared (`supported_recsys_types()`, `init_recsys(**options)`; an option the backend does not take raises); `update_recommendations` drops `active_user_ids`; `perform_operations` is Mastodon-only
- **initialization**: seed posts and `inject_post` use the backend's `post_action`; the seed-post provider is a slot (`provider: {built_in|class_path, params}`); `action_mappings`, `default_subreddit`, `inject_post.subreddit`/`action_mapping` and the provider `type:` raise migration errors (use `post_args` / `args`); a multi-GM seed post whose flow no GM owns raises
- **backends**: the social tier lives in `silisocs.environments.backends.social.app` (`SocialBackendApp`, `PlatformBackedSocialApp`, `CustomVerb`); `backends.base` is domain-neutral and still re-exports the moved names; backends declare the labels replay skips (`non_replayable_labels`); a custom `update_recommendations` must accept `active_agent_names` (migration error otherwise); `bind_action_format` is gone — the GM stamps `extra_args["action_format"]`
- **components**: capability flags replace built-in-name checks — resolvers declare `consumes_tool_calls` (custom `class_path` resolves are now validated against the tool-calling mode), turn policies `uses_finish_action`, components `required_backend` (`requires_social_backend` is removed); FixedAgent builds its own plan from the `fixed_action` block and fixed-action-set `args` are no longer renamed (`status`/`post_id` → spell `content`/`target_id` under the parsed format)
- **models**: `LanguageModel` owns telemetry (`ModelTelemetry`), the bounded retry loop (`_retry_request`, `_is_retryable`/`_retry_delay` hooks), a public `model_name`, `set_agent_roster()`, and `chat_endpoint()` / `offline` — any OpenAI-compatible provider can serve harness agents; the harness proxy no longer checks concrete classes or reads private keys
- **agents**: Concordia prefab moved to `silisocs.adapters.concordia.prefab` (the class declares `silisocs_compat`); `HarnessAgent` owns the persona fields; `probe_mode: harness` without `run_probe` fails at construction; one `typed_output_from_text` validates Concordia choice/float results (they raise instead of degrading to text); `get_last_log` removed
- **probes**: rows are self-describing (`probe_class`, `analysis_kind`, `choices`); `probe_<kind>` presets select by `analysis_kind` (custom classes included); entries accept `class_path:`; the detailed payload's `filter_probe_type` is `filter_analysis_kind`; `deploy_probes` takes built probes
- **checkpoints**: restore strategies take one `RestoreContext` (`restore(self, context)`); the old keyword signature is refused when the class is defined
- **backends**: `PlatformBackedSocialApp` owns the SQLite lifecycle (subclasses declare `platform_class`; one that builds `_platform` by hand must declare it or override `get_state`/`set_state`); a backend's `get_state` must not return the reserved `committed_events` key
- **runs**: `RunArtifact.game_masters` returns typed `GameMasterRecord`s; event semantics resolve per game master, manifest first (`RunArtifact.semantics_for`); `Panel.requires` names outside `EVENT_STREAMS` raise; Studio viewers come from manifest-declared databases; analysis rendering assets moved to `silisocs/analysis/assets/`
- **slots**: every slot resolves through `runtime.class_loading.build_slot`; a `params` key that shadows a runtime-injected argument raises
- **agents**: FixedAgent reads `ActionSpec.extra_args["action_format"]` instead of sniffing prompts, emits plan verbs verbatim (no built-in social aliases), fills tool arguments from the offered schema, and rejects plan entries without `action_type`; the scripted model is domain-neutral (first offered all-string tool; neutral text default)
- **analysis**: `exposure_action_join` loads through `load_run`; `scenario_gen` backend type is `twitter_like | reddit_like`
- **evaluations**: action metrics and agent-facing panels count agent actions only — `system` rows (seed posts, setup, scheduled updates) no longer inflate `num_active_agents`, `actions_<label>` or per-agent counts
- **gm**: observe components no longer get `fixed_pre` injected; agents declaring `Agent.wants_episode_observation` (FixedAgent) get `EPISODE: <n>` from the game master under any observe component, other flows list `episode_observation_flows`; `episode_only` with no flows serves every routed agent; singular `episode_observation_flow` is a deprecated alias; `observation_params=` raises (backends declare observe params in their `observe` signature, validated at build)
- **gm**: the GM binds the harness Tool Bridge on any action-prompt spec, records `harness_turn` before resolve, and binds `flow_action_filters` onto the public `ResolveComponent` base (`action_allowed`); `bind_action_filter` removed, `_literal_filter_tokens` → `literal_filter_tokens`; component build errors name the slot path
- **interventions**: `set_component_params` retunes only `runtime_tunable` names (a bare `set_<name>` no longer opts in); flow-scoped `set_turn_policy` / `set_router` need the step strategy's `set_flow_turn_policy` / `set_branch_router`; a custom kind that is not an `InterventionHandler` raises `TypeError`
- **engine**: policy, participation, router, probe-schedule, memory and controller slots build through `build_slot` (params may not shadow `sim_roles`, `model`/`memory_history`, `path`/`poll_interval`)
- **viewers**: `VisualizerSpec.app_factory` receives a `ViewerSource` (was a database path; now in the dependency-free `backends.viewer_source`, re-exported from `backends.viewer`); `_viewer_common` removed in favour of `silisocs.environments.backends.viewer`; a declared `app_factory` that cannot load raises `ViewerFactoryError` (Studio answers 500) instead of falling back; standalone viewers derive the game master from the run manifest and serve `requires_database=False` viewers from `SILISOCS_VIEWER_RUN_DIR`; Studio keys viewers by GM name when two GMs share a backend type
- **gm**: `BaseComponent.__init__` takes no parameters (a component without its own `__init__` refuses every `params` key at build); the observe base's `components=` argument and the plural `build_<role>_components` builders are removed; a harness turn's FINISHED call no longer counts as a committed/attempted action
- **engine**: plain-function router `params` are validated against the function at build
- **studies**: `register_eval_preset` rejects spec keys outside `EVAL_PRESET_KEYS`
- **backends**: `PlatformBackedSocialApp` opens its platform lazily on first `self._platform` use (so `db_path` may be set after `super().__init__()`; `_platform` is a property, dataclass subclasses must not redeclare it)
- **runs**: probe scoring and study metadata read runs through `load_run` (`run_manifest.json` required; `evals`/`evaluations` config aliases gone); `build_run_manifest` rejects statuses outside `RunStatus`
- See [docs/upgrading.md](docs/upgrading.md) → "0.4.0 to 0.5.0" for migrations

- **cleanup**: shims for old names are removed — `silisocs.agents.concordia`, `runtime.checkpointing.serialization`, `studio.forms`, `BUILTIN_EVAL_PRESETS`, the moved-name import errors in `gm.components.resolve` and `initialization.game_masters`, the `study.yml` fallback, the singular `episode_observation_flow`, `requires_social_backend` (opt out with `required_backend = None`), the native `memory_text` branch, anchor-less probe runners, and the layout-guessed game-master database; Twitter keeps `unlike_tweet` only (`unlike_post` removed; old logs still replay)

### ✨ Features

- **interventions**: live interventions — an interactive run takes intervention requests while it runs (`control.write_intervention_request`, `<output>/interventions.inbox/`), applies each at the next episode boundary with every check a scheduled action gets, and records it in `live_interventions.jsonl`, which resume and branches replay like the configured schedule; a refused request is an `intervention_rejected` run event and a `live_interventions_rejected` health count, never a run failure; `set_turn_policy` refuses a FINISHED-ending policy on a game master without FINISHED; Studio's live view gains an *Intervene* panel, and the run page lists live interventions and exports them as an `interventions:` schedule
- **studio**: the composer edits game masters with several backends (`env.gm.backends`, writing the per-backend `compose` slots they need), action mode and tool calling, the action prompt, every component role's `params`, seed posts and the `interventions` schedule; preflight refuses a one-entry `backends`; a dropdown's *Default* inherits the packaged value instead of writing `""`
- **gm**: several backends in one game master (`gm.backends: {<name>: <backend block>}` instead of `gm.backend`): every component gets them all: one catalog of `<backend>__<action>` names (one unprefixed `FINISHED`), executed on that backend; custom resolve/update components couple backends through `backend.backends`; `inject_post` takes a `backend:` key; the manifest records each backend (`<gm>.<backend>`); an `autonomous` budget spans all of them
- **gm**: `compose`, a built-in of initialize / observe / update whose `parts` are ordinary slots of the role, run in order (an observation joins theirs); a part may name the backend it runs on (`backend: feed`, its observation headed `[feed]`) — the one place a component is tied to a backend; one component to the game master (flow routing, retuning, hot-swap, checkpoint, each part's state saved with its class and backend so a reshaped compose is refused on restore), each update part getting the roster it declares (a compose overriding `update` runs its parts itself); `set_component_params` / `set_recsys` take an optional `backend` limiting a retune to the components running on that backend, and an intervention naming a `backend` its game master lacks fails before the first step
- **gm**: component compatibility is read from the component's code — at build and hot-swap the game master checks that every attribute a component class uses on its backend exists there (`getattr(backend, "x", default)` / `hasattr` reads are optional); with several backends the same reading gives a component written for one backend that backend, so it is reused unchanged, and refuses an ambiguous one — except `resolve` / `action_prompt`, which must handle every backend's actions, so one fitting a single backend fails the build; `required_backend` remains an optional declaration
- **backends**: the social tier implements the neutral hooks — `initialize` (accounts in the default follow network) and `observe` (the chronological timeline); a game master's several backends run each backend's own `initialize` / `observe` / `update` through the set
- **engine**: `observe_before_act: always` reaches harness agents — the Tool Bridge follows each executed tool call's result with the agent's current observation (`ToolSurface.bind_observation`); the `autonomous` step strategy takes `observe_before_act` too
- **gm**: the game master records what happens — an `EventRecorder` per game master (`gm.recorder`) owns the action, exposure and harness logs, the episode clock and the committed events (checkpointed by the game master under `committed_events`); with several backends it writes one log whose rows name their `backend` and `backend_type`
- **gm**: a harness agent's tool calls run through the game master's resolve component mid-turn (`ComponentGameMaster.execute_tool_call`, under the GM's own `turn_lock`, which the engine now uses too), so a custom resolver's rules bind harness agents exactly as native ones
- **agents**: a harness agent's own tools (shell, web, file edits; marked `side` in Claude Code and Codex transcripts) are recorded as `side_tool_used` rows in `harness_events.jsonl`, apart from its backend actions
- **backends**: `default_components` also declares the `initialize` and `update` built-ins an empty slot gets (`app_initialize` / `app_update`; the social tier `social_media` / `social_recommendation`)
- **backends**: `BackendApp.finalize()`, a run-end hook the engine calls on every backend when the episode loop ends; `SimultaneousRoundGame` uses it to resolve the final round (its payoffs and `round_resolved` row were never produced before)
- **runtime**: a run ended early by interactive control (Studio Stop, the control file) records `status: stopped` instead of `success`
- **agents**: Claude Code and Codex as harness agents (`claude_code.ClaudeCodeAgent`, `codex.CodexAgent`): one headless CLI run per turn, acting only through the run's new MCP tool server (`McpToolServer`, MCP over HTTP, per-agent bearer tokens) and the agent's Tool Bridge; CLI built-in tools and user settings off by default; sessions resume each turn and fork after a checkpoint, so resume and branches continue from the checkpointed conversation; usage booked into `llm_usage`; turn transcripts in `harness_events.jsonl`; `command_prefix` runs agents in containers; `builtin_tools` (names or `[default]`) and `mcp_servers` open up the CLI's own tools per class; the persona is an agent's only instructions (parent-directory `CLAUDE.md`/`AGENTS.md`, CLI memory and user settings are off; a Codex home with user instructions or skills is refused, `codex_home` selects a clean one); `CliHarnessAdapter` is the base for further CLIs
- **engine**: `sim.engine.step.built_in: autonomous` — agents free-run concurrently, each at its own pace, until an action budget (`actions_per_agent`, `actions_per_episode`, per-flow overrides), a deadline (`episode_seconds`) or an act cap ends the episode; the episode boundary stays the checkpoint / probe / intervention point, so budgets set the level of control from one long autonomous episode to tightly checkpointed ones; the Tool Bridge enforces a harness agent's budget inside its turn (`ToolSurface.bind_budget`, `budget-exhausted` refusals are logged, not counted as failures); per-episode `autonomous` telemetry and an `autonomous_episode` run event
- **agents**: Claude Code `builtin_tools` entries may be permission rules (`Bash(git *)`, `WebFetch(domain:arxiv.org)`); an agent with side tools is told they change nothing in the environment
- **agents**: `sandbox` slot on the CLI harness agents (`bwrap` on Linux with a per-agent home, `srt` — Anthropic's sandbox-runtime with a network allowlist — on macOS/Linux/Windows, `docker` with one container per agent, or a `Sandbox` subclass); the adapter declares its CLI's needs (`sandbox_profile()`), sandboxes are set up at bind and closed with the run, a container off the host network gets the MCP tool server on every interface; Codex's own shell sandbox mode is now `shell_sandbox`; `silisocs doctor` reports available sandboxes
- **viewers**: public `silisocs.environments.backends.viewer` (`ViewerSource`, `build_viewer_app`, `run_standalone`, `load_viewer_factory`); `VisualizerSpec` fields optional and `requires_database=False` gives in-memory backends a Platform viewer
- **runtime**: `model_turn_context` telemetry bracket for custom routers/policies; `write_control_file` and a `held` run event; `mark_run_failed`; `BranchPlan.replaced_keys`/`launch_overrides`; `provider_api_key_env` (providers may declare `api_key_env`); `RunArtifact.llm_provider`
- **gm**: `ResolveReport.finished` / `FINISH_TOKENS` end turns from the resolver's verdict; `ComponentGameMaster.set_component_params(params, *, role=None)`
- **studies**: `silisocs-study` loads plugin entry points before planning
- **evaluations**: `silisocs.evaluations.cli.run_evaluator(evaluate)` — an evaluator is one function of a `RunArtifact`; `register_eval_preset(name, spec)` / `EVAL_PRESETS` for custom presets
- **interventions**: `inject_post` can post as any account; a name no agent has posts from a backend-only account (the optional backend `ensure_account` hook)
- **runtime,studio**: checkpoint branching from any saved step (`sim.checkpoint.source_step`), per-agent/per-flow action prompt templates, and the `reproduce` agent workflow
- **demo**: add scenario and study product tours
- **studio**: optimistic-concurrency saves that keep the author's YAML
- **evaluations**: registry-driven probe scoring + out-of-tree seam tests
- **runtime**: YAML-reachable extensibility — plugins, custom sources, control, health counters
- **runtime**: programmatic run API — compose_config + run_simulation
- **runtime,studio**: runner-emitted run_events.jsonl replaces liveness inference
- **studio**: surface run failures, honest archive, remote-read auth, UI test hooks
- **cli**: list human subcommands under --help and point tutorial at the docs site
- **demo**: scripted production pipeline for the demo videos
- **scenarios,studies**: bundled misinformation demo view, CTA study, and HTTP e2e

### 🐛🚑️ Fixes

- **config**: `sim.preflight` (Studio's estimate inputs) is accepted by the runtime, so a config that tunes the estimate can also launch
- **studio**: preflight runs the runtime's own backend action checks (aliases, `enabled_actions` / `excluded_actions`, empty allow-lists, conflicts) instead of a copy, so it no longer rejects a filter naming a configured alias; it also refuses `env.gm.backends` beside an inherited `backend` and backend names the runtime refuses
- **interventions**: an unknown `timeline_mode` (config or `set_component_params`) fails at build / before step 0 — social backends declare their modes (`supported_timeline_modes()`; `None` = unchecked, e.g. Mastodon); `swap_component` is checked before step 0 by dry-building the incoming component (`rebuild_component(..., dry_run=True)`, which a custom game master's method must accept)
- **gm**: a flow instance of the action-prompt slot shows its own `action_prompt` (the game master's template used to replace it); `sim.prompt_additions.action_count_guidance: false` now also applies under `action_mode: generic`
- **studio**: editing the backends list keeps what you set on a backend's `compose` part (merged by backend name) and an explicit `action_mode`
- **runtime**: the text-mode "needs an action prompt" check runs per agent after agents are built — against the action-prompt component serving each agent's flow (per-agent / per-flow templates count), and `FixedAgent` (`reads_action_prompt = False`) needs none
- **gm**: the code-reading backend check counts only the game master's backend as the framework hands it over (`self.backend` / `self._backend`, the constructor's `backend` / `context.backend`, `gm_context.backend`, and locals or the class's own helper params bound to one of these), so another object's `.backend` and a loop over `backend.backends.items()` no longer fail the build, while an alias (`b = self.backend; b.x`) and a member reached through a local (`feed = backend.backends["feed"]`) are now checked; a `hasattr` / `getattr(..., default)` guard makes a name optional only in the method that guards it, only the methods a class actually runs are read (an overridden base method no longer counts), and a name the backend could create at run time (`__getattr__`, a `self.x =` in its class) is not refused; the compose initializer reaches a named part's backend as plain `gm_context.backend.backends[name]`
- **runtime**: a resume never deletes records — what an in-place resume removes from the working files (event-log rows the re-run replaces; on a rewind also the abandoned timeline's live interventions and later checkpoints) is moved to `<output>/abandoned_timelines/step_<N>_<UTC>/` (a `timeline_archived` run event names it), and a rewind no longer re-fires the abandoned timeline's live interventions
- **interventions**: a resume into a new output directory (`sim.checkpoint.source_run` without a branch id) copies the source run's live interventions before the checkpoint, so persistent live settings replay like configured ones; a recorded live intervention the re-run refuses is reported (`intervention_rejected`) and counted instead of failing the run
- **checkpoints**: replay restore re-executes each logged action against the committed history it originally saw (the replayed game master's committed events are rewound first and put back after; `current_episode()` reports the replayed action's original episode), and a replayed action the backend refuses fails the resume instead of silently under-restoring the backend
- **replications**: the echo-chambers components read the episode from the backend's `current_episode()` (they read a removed attribute and always saw episode 0)
- **interventions**: an append to `live_interventions.jsonl` after a torn last line (the run died mid-write) cuts the torn text off first, so the next row is no longer glued onto it and lost; a request applied and recorded just before a crash is not reported rejected on restart; a request still waiting when the run ends is rejected (`intervention_rejected`, "the run ended before applying it") instead of left unanswered; a flow-scoped `set_turn_policy` and a `set_router` are checked against the step strategy before step 0; the recommendation update component refuses a non-positive `update_every_n_steps` / `max_posts` and a non-boolean `lazy` in that check
- **config**: a flat scenario `env.yaml` that changes a backend's `type` drops the base backend's `params` (a market no longer inherits the Twitter-like `app_description`), like a slot whose `built_in` / `class_path` changes
- **gm**: `initialize: {built_in: compose}` builds on a game master with one backend
- **gm**: on a game master with several backends, an initialize / observe / update slot that runs on only some of them fails the build, naming the `compose` parts to write — a single-backend component alone in its slot (e.g. a social env's components kept under `backends:`) left the other backends never set up, shown or advanced while the run reported success; `{backend: <name>, built_in: none}` leaves one out on purpose (`observe` gains a `none` built-in)
- **initialization**: seed posts take a `backend` param, choosing among several backends that take posts (they failed before), and skip agents whose flow may not post (a moderators' flow failed the run); the game master answers `action_allowed(agent, action)` for the flow filter serving an agent
- **runtime**: the scripted model's `behavior_class_path` object now overrides `sample_choice` and `sample_float` too, as documented (choice-based routers and probes ignored it)
- **studio**: preflight reports a scenario setting both `env.gm.backend` and `env.gm.backends`
- **interventions**: `set_component_params` / `set_recsys` are checked against the live run before step 0 (and before a resume replays them): a parameter no component takes or a value a component refuses (an unsupported `recsys_type`) fails at startup, not at the step it fires; handlers gain an optional `check(action, ctx)`; a retune a component refuses no longer half-applies (components check values first via `BaseComponent.check_params`; `set_component_params(..., dry_run=True)` only checks)
- **gm**: a game master acting in text with `action_mode: custom` and no action prompt fails at build instead of running with agents never shown which actions exist
- **config**: a scenario flat group file that changes a slot's `built_in` / `class_path` no longer inherits the base group's params for the old class (a `compose` over the social initializer failed on its inherited `graph`)
- **studio**: analysis filters tell apart two backends of one type (two feeds of one game master, two arms' game masters): the Environment choices are their names (`town.north`) when types collide, and a type still selects all of its backends (`Event.in_backend`, `analysis.backend_choices`)
- **checkpoint**: a replay restore no longer doubles the committed events — the replayed actions re-recorded themselves on top of the record the checkpoint restored, so `count_committed_events` read twice the history after a resume; the record is now left exactly as checkpointed
- **checkpoint**: a run that saves checkpoints it could not resume (a game master whose backends lack snapshots, under the built-in replay strategy) is warned about at startup, naming the backends; resuming one still raises, now naming them too
- **runtime**: run end shuts down every backend of a game master with several (their SQLite writer threads and connections were left open)
- **analysis**: content refs are keyed by the backend whose ids they are (its run record, `<gm>` or `<gm>.<backend>`) instead of its type, so two backends of one type — two game masters, or two backends of one — no longer merge posts that share an id (`content_refs.id_space`)
- **agents**: the `bwrap` sandbox binds a symlinked path (a virtualenv linked into a project, a linked data directory) at its target and recreates the link under the private home; bwrap cannot mount onto a symlink, so such a path failed every sandboxed turn
- **interventions**: an `inject_action`/`inject_post` the backend rejects (unknown action, bad argument, flow filter) and a rejected seed post now fail the run (`runtime.types.require_committed`) instead of being dropped while telemetry recorded them as fired
- **runtime**: a torn last line in an event log (a run killed mid-write) no longer breaks auto-resume and replay restore — `rewrite_jsonl` and the replay reader drop it with a warning; corruption elsewhere still raises naming the file
- **runtime**: relaunching a finished run (`status: success`) with the same `num_steps` is refused instead of auto-resuming from its last checkpoint and re-running the tail over the finished result
- **runtime**: the terminal `run_manifest.json` is written before `sim_metrics.json`, so a failure while recording the run can no longer leave the manifest at `running`
- **engine**: the asyncio executor no longer hangs the step forever when a turn raises `SystemExit`/`KeyboardInterrupt`; the turn's future re-raises it, as under threads
- **backends**: auto-log suppression is scoped to the innermost action of the same backend — an action that invokes another action logs both rows, and `log_event` on another backend no longer erases the calling action's row and mirror entry
- **models**: the retry loop re-asks only unusable replies (`ValueError`/`InvalidResponseError`) and transient provider errors; a programming or configuration error (`TypeError`, bad kwargs) raises at once instead of retrying for up to 50 attempts; a tool call with malformed JSON arguments, a non-object payload or no name is re-asked instead of silently becoming `{}`; backoff jitter uses a private RNG so network flakiness no longer moves the seeded, checkpointed `random` state; retries are logged, not printed
- **models**: a nested `model_turn_context` restores the outer context on exit instead of clearing it
- **probes**: `StructuredProbe` works — it reads the agent's structured output and is asked on its own (`ProbeBase.batchable = False`) instead of inside the text questionnaire, where it could never parse
- **agents**: a timed-out CLI harness turn kills the CLI's whole process group, so a survivor cannot keep acting under the agent's token in its next turn; the CLI's environment drops every secret-looking variable except its own login variables (`credential_env`); a failed turn keeps the observations it drained; a failed invocation's usage is still booked; the Codex session fork reports an early app-server exit instead of leaking `BrokenPipeError`; the MCP tool server answers non-object `params` with a JSON-RPC error instead of dropping the connection
- **gm**: a `harness_turn` payload is honoured only from an agent that declared `wants_tool_surface`; a native agent's structured output with that key is ordinary resolver input
- **backends**: `view_profile` (twitter/reddit) and `search_posts` are declared non-replayable reads; the reddit subreddit feed has the `(subreddit_id, id DESC)` index its query orders by; a string-valued `EventSemantics` role/field/label raises instead of exploding into characters
- **config**: unknown keys under `eval.probes` (e.g. `enabled`, which belongs under `deployment`), `sim.tool_calling`, `sim.prompt_additions` and the `sim.initialization.*` slots fail validation instead of being ignored; `action_flow_filtered` joins the run-health counters
- **gm**: seed posts and `inject_post`/`inject_action` were silently dropped under a text resolver (`parsed_action`, the social default, or `generic_action`); the game master now executes typed tool calls through the shared `execute_tool_calls` path, under the resolver's flow filter
- **tests**: the opt-in `llm_e2e` suites write their world keys to `world/default.yaml` and agents to `agents/default.yaml`, enable seed posts explicitly, and check seed posts by their rows
- **agents**: FixedAgent (any class declaring `Agent.wants_episode_observation`) observes `EPISODE: <n>` again under every observe component — without it, `fixed_pre` agents got the timeline and drifted off their episode-keyed plans
- **engine**: a custom `TurnPolicy.run` / `StepStrategy.run` without a `verbose` parameter no longer fails every turn (`verbose` is passed only where declared)
- **runtime,studio**: resume truncation and Studio's run-cache fingerprint cover every registered event stream (`EVENT_STREAMS`); Studio ignores a previous attempt's stale `held` row when a run resumes
- **backends**: a `PlatformBackedSocialApp` subclass that sets `db_path` after `super().__init__()` no longer writes a stray database in the working directory

- **runs**: two `type: custom` backends in one run no longer share event semantics; the style_diversity example's probe diversity was always empty and picked its latest checkpoint by string sort
- **agents**: under the `parsed_action` format a fixed action whose args the text cannot carry (anything but `content`/`target_id`/`reasoning`) raises instead of running with empty CONTENT; Hermes' default model id comes from the model's chat endpoint (`gpt-4o-mini` for offline models)
- **models**: run summaries tolerate counter methods without a `phase` argument; `set_agent_roster` stores `agent_names` by default
- **probes**: unstamped rows keep their inferred class names in `per_type`; a shared bare probe name with one kind scores; unstamped rows of `class_path:` entries import their class
- **gm**: config build reads `uses_finish_action` without constructing turn policies (`turn_policy_class`); `required_backend = None` on a social subclass opts out
- **probes**: `builtin.probe_summary` counts `responses_present` as non-empty answers and the `probe_trends` panel applies `hold_last_response` carry-forward, both matching the detailed evaluators
- **harness**: tool refusals outside a turn and non-object arguments are counted once; harness proxy calls appear in retry samples
- **analysis**: content feed, interaction network and exposure join no longer confuse reddit post N with comment N (namespaced content refs from declared semantics)
- **backends**: custom-mode verbs honour `enabled_actions`/`excluded_actions` and dispatch through the invoke path (lock, rejection handling, counting, auto-log); recommender diagnostics no longer land in the committed-only action log
- **backends**: custom-mode dispatch holds the backend state lock; reddit `upvote` and `upvote_comment` filter independently; bio updates match `text_contains_any` again; a filtered verb reports "'<verb>' is not enabled on this platform"; logs from before this release with recsys diagnostic rows resume
- **agents**: FixedAgent generic mode no longer emits a `reasoning:` argument the action rejects; the scripted model's default tool skips id/target parameters
- **gm**: FixedAgent on a generic-mode GM writes the grammar that GM's resolve parses (resolve components declare `action_format`)
- **engine**: a `class_path` step strategy is built like a built-in (engine-level keys consumed, `flow_turn_policies` built, `flow_order`/`flow_chains`/`seed` passed when declared); a custom loop that never drives a non-empty intervention schedule fails the run (`prepare_interventions` / `apply_due_interventions` helpers)
- **telemetry**: harness model-proxy calls reach engine retry telemetry (canonical `calls_total` keys)
- **gm**: resolve components are covered by the restore guard again
- **interventions**: `inject_post` refuses an author whose username belongs to another account and warns about non-agent authors; reddit seed and injected posts use the backend's `default_subreddit`
- **studio**: classes subclassing shipped intermediates (`NativeAgent`, `PlatformBackedSocialApp`, `SimultaneousRoundGame`, concrete components) are discovered; study run counts honour per-condition scenarios/seeds; connected-repo scenarios get their views, baseline and reproduce command
- **backends**: the manifest and Studio merge a declared `event_semantics` with decorator-derived tags (`resolve_event_semantics`)
- **security**: Studio no longer executes viewer code named by a run manifest; Host/Origin allowlist blocks DNS rebinding; sandboxed viewers; checkpoints never unpickle; secrets masked in Hydra snapshots and checkpoints; harness proxy tokens are random; `.dockerignore` keeps `.env` out of images; OpenAI keys never sent to other endpoints
- **backends**: omitted optional arguments get their defaults; `ValueError` rejects an action without counting it; one backend state lock serializes actions and in-memory observation; recommender rank order kept; username collisions raise; reddit hot score; counter/commit fixes across twitter, reddit, mastodon and the reference backends
- **engines**: hash-seed-independent component order; stateless `fixed_order`; executor seam keeps thread/asyncio semantics identical; empty output ends a turn; per-flow filters reach harness tool bridges
- **runtime**: permanent LLM errors fail fast; interrupted runs record `interrupted`; run lifecycle restores cwd/stdout and closes writers and backends; durable JSONL flush; old checkpoints resume again
- **agents**: harness tool failures are counted; probes never run full harness turns; proxy streams SSE; class-scoped shared memories; Concordia tool/structured specs reach the agent
- **studies,evaluations**: unbiased cross-seed means (`n_missing`); filtered and parallel runs merge instead of overwriting; exact Hydra override round-trip and precedence; one shared answer normalizer; submitit keeps filters; process-group timeouts
- **studio**: async SSE with keepalive; queue and monitors survive errors; atomic job claims; PID-reuse safe; bounded caches; one job→run lookup
- **branching**: capability and database-isolation checks run in the child; config drift is refused; branch-from-final-step refused
- **hardening**: adversarial review of the fix program — Studio capability map (no manifest-driven imports), sandboxed viewers accept `Origin: null`, Hydra snapshot no longer written (`hydra.output_subdir: null`), broader secret masking, in-place rewind discards the abandoned timeline, resumed runs keep their health, one config-drift checker, exact-`ValueError` rejection rule, proxy cannot hang, one shared answer matcher (`silisocs.runtime.text`), studies stop their runs on SIGTERM
- **agents**: NativeAgent prompts no longer repeat recent observations in the memory section (-22% prompt tokens on a scripted campus_rumor run)
- **tooling**: mypy `check_untyped_defs`; ruff tests exemptions and 27 drained rules (frozen debt 2719 -> 1074); trimmed `analysis` extra
- **mastodon**: never log generated credentials
- **scenario-gen,studies,runtime**: creation workflows work end-to-end and fail loudly
- **backends,gm,evaluations**: every silent failure now raises or counts
- **studio**: surface every failure instead of a blank 500 or silence
- **cli**: make --help safe and config errors exit cleanly
- **config**: real cross-reference validation and loud construction errors
- **config**: accept OpenAI-compatible preset providers in validation
- **packaging,scenarios,demo**: honest dependencies, election assets, demo exits
- **engines**: keep a control command that races engine startup
- **backends**: name the entity and action in not-found errors
- **studio,runtime**: policy-aware preflight activity estimate, atomic manifest write
- **evaluations**: surface study metrics and completed runs on StudyArtifact
- **studio**: make interactive holds, finished runs, and preflight honest
- close findings from three adversarial branch reviews (runtime, studio, analysis, studies)

### ♻️  Refactorings

- **engine**: the three `SchedulingMixin` execution shapes share one private routine (prep, peak, serial prefix, telemetry envelope); behaviour unchanged
- **harness**: `FakeHarnessAdapter` picks its read from the backend's declared `reads` role (`BackendApp.read_actions()`, `ToolSurface.read_actions()`) and its write with the scripted model's rule (`tool_schemas.first_text_call`) instead of a list of social tool names
- **architecture (wave 4, part 2)**: one GM component role table (`ROLE_SPECS`, `build_component`/`build_role_components`); the plain `ComponentGameMaster` is the flow-routing GM with an empty flow map (`routes_flows`); one observe base; per-flow filters in `components/action_filter.py::FlowActionFilter`; manifest artifact index from `RUN_ARTIFACT_FILES`/`EVENT_STREAMS`; Studio builds branch commands from `BranchPlan` and loads pages via `load_entry_points`; shared viewer view-stack JS in `design/components/viewer.js`; `build_slot(args=...)`; `verbose` optional on `run_agent_step`/`run_step`
- **architecture (wave 4)**: one checkpoint wrapper for the committed-events mirror (`checkpoint_state`/`restore_checkpoint_state`), `set_episode_index`/`episode_loggers`, public `log_event`; `build_slot`/`slot_class`; `runtime.io.write_json_atomic`/`write_text_atomic`/`open_atomic` and `runtime.plugins.load_entry_points` replace copies; ActionSpec `extra_args` key constants; `EVENT_STREAMS`/`RUN_ARTIFACT_FILES` layout registry with `RunArtifact.artifact_path`/`event_files`/`effective_config`/`is_complete`/`backend_types`; `RunStatus`; `matrix_cells`; `generic_component_defaults` used by Studio; Studio loads `silisocs.plugins` at warm-up
- **architecture**: social vocabulary out of generic layers — per-backend post/recsys/replay/text-key tables replaced by capabilities declared on `SocialBackendApp`; accounts and recsys wiring folded into `PlatformBackedSocialApp`; GM initializers moved into `environments.gm.components` (two import-linter exemptions removed); follow-graph validation owned by the social initializer; backends log their own `initialize` row; Studio hides classes declaring `unavailable_reason` (OpenClaw)
- **backends**: SocialBackendApp is a pure interface again
- **backends**: push twitter/reddit duplication into the base classes
- **runtime**: one strict instantiation contract for every class_path seam
- **runtime**: kernel concurrency module, full layer contracts, blocking lint
- **runtime,environments**: machine-enforced layering via import-linter
- **studies**: split run_study into plan, execute, and cli modules
- **studies,evaluations**: one copy of everything, dead code deleted
- **engine,studio**: policies own their preflight estimates
- **studio**: split app.py into per-area routers on app.state
- **studio**: move inline template JS to static modules, two renderers
- **studio**: split forms by startup cost, type the app state, slice routers by domain
- **studio**: one client composer, one viewer poll, slim JSON islands
- **tests**: tier the flat test directory into domain subpackages
- **checkpointing**: the twitter_like replay mapper lives next to its backend as a table
- **runtime**: `OutputType` and `RuntimeRole` are `StrEnum`s (persisted values unchanged)
- **all**: every function under the complexity limits (C901/PLR091x unfrozen); the CLI
  leaves `session.py` for `execution/cli.py`, `validation.py` becomes a package, and
  game-master backend wiring moves to `backends/factory.py::build_game_master_backend`

### ⚡️ Performance

- **studio**: fast bind with a warming screen for cold workspaces

### ✅🤡🧪 Tests

- **studio**: browser-level smoke over the full launch flow

### 🧱 Infrastructure

- **ci**: cross-OS smoke job and install-from-wheel job
- **deps**: lock openai 2.x; Hermes installs into the same environment
- **release**: wheel invariant test, checkpoint version honesty, docs on PRs, navigable docs

### 📝💡 Documentation

- every audited claim now matches the code, with drift guards
- make every first-run claim true, with a drift guard
- consolidate study docs, one canonical slot idiom, slim AGENTS.md
- glossary, correct golden-path facts, discoverable generators, AGENTS.md drift
- end-to-end demo tutorial with bundled CLI and Studio videos

## v0.4.0 (2026-07-30)

### ✨ Features

- **studio,analysis**: close the journey gaps — study drill-down, live controls, study-scope parity
- **scenarios**: talk_then_contribute — the multi-GM reference scenario
- **studio,analysis**: per-backend reading of multi-GM runs
- **runtime,studio**: live run pages via a provisional manifest
- **studio**: wire the study comparison controls — compare-by-seed and baseline
- **backends**: messaging inbox honors the observe component's limit param
- **backends**: default agent-to-agent messaging backend
- **backends**: public-goods game backend + capability-ladder reproduction study
- **studio**: unified exploration workspace, capability-gated analysis, and interactive run control
- **studio**: unify all visual surfaces
- **studio**: complete unified visual framework
- **studio**: checkpoint unified visual framework
- **eval**: per-probe deployment overrides + named loop anchors
- **backends**: committed-events mirror + query API on SocialBackendApp
- **agents**: harness agents + committed-only action log, count_committed, phase/model fixes
- **runtime**: silisocs tutorial, generated config reference, dashboard artifact loading
- **runtime**: run artifact loader, silisocs doctor, run history view
- **runtime**: run manifest, provenance, dashboard console commands
- **runtime**: memory policies, interventions, run telemetry
- **engine**: scalable execution — async turn executor, participation policy, sharded checkpoints
- **engine**: branch routing over flow chains with a plain-callable Router contract
- **config**: fail loudly on unknown engine/GM config keys
- **engine**: sim-level participation layer + branch-node flow routing
- **engine**: per-GM turn policies (gm_turn_policies)
- **engine**: concurrent multi-GM chain execution by default

### 🐛🚑️ Fixes

- **backends,studio**: log only what really happened, retire dead controls
- **runtime,engine**: fail loudly, count what a run survives
- **backends,config**: fail-loud gates, committed-only log, self-described semantics
- **engine**: propagate chain-driver failures in concurrent multi_gm
- **studio**: wire the study explore lens nav — buttons were decorative
- **control**: discard stale control files at launch; apply fields independently
- **public-goods**: reject malformed contributions; score only executed rounds
- **backends**: sort generated follow lists for cross-process determinism
- **test**: resume-planning fixture uses a tuple for shared_memories (mypy)
- **test**: _KeepOnly participation double uses Sequence[str] (Liskov)
- **engine**: keep _run_tasks_with_limit's return map (used by isolation test)
- **backends**: hoist view_dms_with into SqliteSocialEngineBase with mark-as-read
- **dashboard**: emit sim.engine.participation params from activity sliders
- **llm**: honor multi tool-calling mode end-to-end

### ♻️  Refactorings

- **backends**: extract SimultaneousRoundGame referee base from public_goods
- **analysis**: two-tier panel gating predicate; shared bar_figure in market panel

### ✅🤡🧪 Tests

- multi-GM talk-then-move chain + audit-flagged coverage gaps
- add tests/conftest.py with a shared replay-registry isolation fixture
- probe-metrics coverage + drop dead --doctest-modules
- **infra**: subprocess marker + deterministic reddit wait
- **engine**: cover branch-restore + staged×participation intersections

### 💄🚸 UI & UIX

- **studio**: explain unavailable panels, respect OS theme, frame Analyze vs Explore

### 📝💡 Documentation

- file the unreleased upgrade notes under their own version
- document run health, config redaction, and the failure policy
- round-game base, messaging backend, and non-social reference updates
- align participation default, control-file ownership, panel gating tiers
- add scalability analysis and phased plan (SCALABILITY_PLAN.md)
- **engine**: document the per-GM semaphore head-of-line-blocking envelope
- correct stale participation locations and default consistency
- rename project to Silicon Society Sandbox

### 🦺 Validation

- **backends**: reject non-player payoffs from resolve_round

### 🧹 chore

- **evaluations**: drop the empty analysis package
- **experiments**: untrack generated study artifacts
- untrack scratch planning docs from the branch
- remove dead design code; cap BLAS threads in tests
- **engine**: give probe-schedule policies a Protocol; document seam convention
- micro-cleanups across engine/runtime/backends
- **runtime**: dedupe class-loading/instantiation plumbing
- ignore local audit-plan scratch file

## v0.3.0 (2026-06-26)

### ✨ Features

- **agents**: bound native-agent memory growth
- **checkpoint**: auto-resume from the run's own output directory by default
- **llm**: add built-in OpenAI-compatible provider presets
- **runtime**: flexible agent counts and robust per-GM checkpoint restore
- **engine**: per-flow turn policy, action filters, and probe targeting
- **dashboard**: Slate & Teal theme and a run Results viewer
- **gm**: multi-GM flow routing, checkpoint replay, and strict config validation
- **packaging**: move study runner into the package; add silisocs-study CLI
- **packaging**: bundle scenario library in the wheel; resolve scenarios by name
- **study+config**: study reproducibility upgrades; startup class-path validation; LLM provider registry
- **study**: record environment provenance + scripted e2e study test
- **checkpoint**: make restore atomic via validate-then-apply
- **runtime**: surface silent failures as run-health signals

### 🐛🚑️ Fixes

- **backends,runtime**: address code-review findings
- **scenarios**: make every bundled scenario runnable as documented

### ♻️  Refactorings

- **study**: finish moving the study runner into the package; drop legacy shims and aliases
- **packaging**: keep example scenarios out of the wheel

### 📝💡 Documentation

- document provider presets and auto-resume; fix virtual_space example
- frame as general social simulation; add async-engine ADR and upgrade notes
- refresh site theme, generalize framing, and drop em-dashes
- document per-flow controls; correct reddit action list
- add CLAUDE.md and align contributor workflow commands with the dev group
- brand the documentation site (Slate & Teal) and restructure the landing page
- reconcile AGENTS.md with code; document pip-install scenario flow

### 🧹 chore

- simplify comments and drop boilerplate docstrings

## v0.2.0 (2026-06-12)

### ♻️  Refactorings

- **scenarios**: renamed scenarios to be object that holds configs together
- **config**: rename scenario→world throughout codebase

### fix

- **config**: fix missed evals->eval renames in evaluators and study artifacts

### refactor

- **config**: rename evals config group to eval

### 📝💡 Documentation

- **AGENTS**: add branching rules and gitmoji commit style

## v0.1.0 (2026-06-01)

### ⚡️ Performance

- **backends,-runtime**: removed agents having to pass their own names when executing funcitons, made agent names requires by the end of builder procedure

### docs

- **agents**: merge CLAUDE.md into AGENTS.md, generalize skills docs

### fix

- **docs**: restore silisocs package name stripped by case-change commit

### 📝💡 Documentation

- **election,-building_agents-docs**: update docs

## v0.1.0-alpha (2026-05-31)

### ✨ Features

- **backends**: made generic backends more ffeature complete for release
- **replications/**: added replciaiton of echo chamber sim study, made minor changes in src/ to improve extensibility
- **fixed_entity,-backends,-engine,-gm**: fixed logic across files, updated fixed_entity logic, multi-flow logic
- **social_media_backends**: added two local social media backends and generalized usage
- Incremental updates to version functioning - added different network initializations, new visualization dashboard, timing statistics
- **social-media-files**: added 2-state Markov process for user activity >>> ⏰ 1h
- **main,-simulation,-gm_social_act,-agent-models**: added ability to use multiple language models in sim
- **dashboard**: dashboard working >>> ⏰ 3h
- **social_media_engine.py;-gm_social_act.py**: added next_acting to select active agents and added next_game_master to cycle through game masters >>> ⏰ 2h
- moved to structured configs; removed example from sim code; mastodon_sim based on top-level apps.py >>> ⏰ 5h
- **all-main**: streamlined main.py by making a set_app_state function in social_media_game_master >>> ⏰ 2h
- **all-main**: streamlined main.py by making a set_app_state function in social_media_game_master >>> ⏰ 2h
- **main_new.py;social_media_game_master;-dashboard-file**: added model prompts and responses logging; cosmetic lift to main.py; fixed use_server typo >>> ⏰ 1h
- **social_media_engine.py**: added in the survey probe code directly while loop >>> ⏰ 1h
- **app_side_only_gamemaster_wo_thought**: added a game master without outer thought loop to improve performance
- **analysis.py,-replay_actions,-single_agent**: added a simple analysis app, changes to replay agent funcitonality to select agent and episode
- **replay_actions,-single_agent_testing**: added save,load. fixed minor bugs, created single agent setting
- **lots**: plans now in output/dashboard; call to actions/max steps in input >>> ⏰ 4h
- **main.py-gen_config.py**: combines existing work on image-augmented news_agent >>> ⏰ 1h
- **dashboard-basic.py**: Improved dashbaord presentation and changed graph
- **dashboard-basic.py**: updated dashboard structure and simplified usage
- **agent_pop_utils.py;main.py**: added N=100 agent config generation; also added exp as input arg to main.py >>> ⏰ 1h
- **scene.py-triggering.py-apps.py-Concordia+Mastodon_100.ipynb**: attempted to make triggering less dependent on the players, added boost feature and removed view_profile feature
- **Concordia+Mastodon_100.ipynb**: added code for parallelization and saving player states
- **Concordia+Mastodon_100.ipynb,-independent_configs.json**: added Gayatri's config file and edited to add fields, added policy proposal to context in agent building
- **Concordia+Mastodon_100.ipynb**: added config features and customization to notebook
- **Concordia+Mastodon_100.ipynb**: Added a config file and method to load personas into sim + Updated polling/voting feature
- add calendar example; update mastodon example
- add Mastodon API throttling modification scripts
- update concordia+mastodon example; update concordia to main
- add Mastodon phone app and notebook example
- add graph generation sample notebook
- add util to write all code to single markdown file
- add pyvis follow graph; fix get users from env; parallelize reset users
- add timeline filters; add mute/unmute operation
- add notifications operations
- **mastodon_ops**: add reply/media/poll/DM/sensitive/warning posts; add delete posts; add reset user
- add create_env_file.py and create_users.py; update readme and notebook example
- **mastodon_ops**: added update and read display_name and bio operations

### 🐛🚑️ Fixes

- **experiments/**: changed runner path to silisocs from mastodon-sim
- **resolve.py-backends,-other-minor-changes**: fixed tool calling, made general bug fixes
- **fix**: dashboard >>> ⏰ dashboard
- **simulation.py;-main.py**: fixed small bug; now runs >>> ⏰ 10m
- **configs**: fixed previous commit where I forgot to add scenario.yaml >>> ⏰ 15m
- **configs**: fixed call to action formatting >>> ⏰ 1h
- **config-files**: config naming/structure >>> ⏰ 1h
- **config-and-storing**: fixed and updated output storage >>> ⏰ 1h
- fixing merge conflicts
- **gm_social_act**: fixed username, parsing bug
- **new-files**: fixed some bugs. Code now terminates. call to action still buggy >>> ⏰ 3h
- **dashboard-withthoughts.py**: updated dashboard to work with new output structure
- **plotting/**: fixed plotting scripts to accept input arguments
- **base_agent.py**: fixed bugs with loading agent, improved efficiency of replay_actions
- **main.py;-dashboard;-others**: fixed bug in main.py in logging action plans; beautified dashboard; updated readme >>> ⏰ 5h
- **lots**: improved storing locations, names, and hydra options >>> ⏰ 3h
- **lots**: forgot to add in the last commit >>> ⏰ 5m
- **concordia_utils.py**: fixed agent config "role" attribute as the agent class >>> ⏰ 1h
- **gen_config.py**: aded root path to reddit json >>> ⏰ 5m
- **dashboard-basic.py**: fixed normalization and added episode -1 in dashboard plots. Also made small naming changes elsewhere >>> ⏰ 1h
- **main.py-gen_config.py**: aligned news agent post times to sim times >>> ⏰ 1h
- **dashboard-basic.py**: added check for first name only agent label error and toot_id type as int error. also fixed display to show episode=-1 >>> ⏰ 1h (#22)
- **main.py-concordia_utils.py**: fixed issues iwht Opinion component and election components
- **examples/election**: fixed candidate/opponent mislabel in PublicOpinion classes >>> ⏰ 1h
- **main.py**: merge conflict >>> ⏰ 5m
- **main.py**: fixed bug with previous commit
- **examples/election**: added to check vote prompt to promote correct spelling of candidate names >>> ⏰ 1h
- **Concordia+Mastodon_100ipynb,-scene.py-triggering.py-apps.py**: added capability to catch duplicates, and fixed minor bugs in updated architecture >>> ⏰ 3h
- **Concordia+Mastodon_100.ipynb**: minor issue with toot writing fixed >>> ⏰ 10m
- **notebook,-configs,-and-apps.py**: Added back previously deleted independent_configs.json an
- **Concordia+Mastodon_100.ipynb**: fixed simple bugs with getting info from config
- **Concordia+Mastodon_100.ipynb**: fixed logic bug in check_vote
- improve reset_user functionality

### ♻️  Refactorings

- **engine,-gm-components,-dashboards**: refactored engine policies, gm components, removed legacy code from dashboards
- **gm,-configs,-backend**: rewrote GM logic to include wiring in base classes, moved backend to be owned by gm in config
- **full-repo**: moving off concordia based implementations, into a more minimalist and less opinionated structure
- **-**: general pre-commit fix push to previous push that introduces multi-tool calling , improvements
- **configs**: moved configuration from functions to yaml files >>> ⏰ 3h
- **config**: split apart social media config and tidied format >>> ⏰ 3
- **lots**: created structured configs and scenario-generic sim code. agent models not finished >>> ⏰ 10h
- **main_new.py;-concordia_utils_new.py;-social_media_game_master.py**: streamlined main function in main_new.py; emptied concordia_utils_new.py >>> ⏰ 2h
- **analysis_utils/**: removed fixed paths from analysis files and added code to accept input args
- **main.py-and-others**: moved functions out of main.py and added hydra >>> ⏰ 3h
- **many-files**: fixed bugs, added conf folder, improved naming >>> ⏰ 5h
- **lots**: added checkpoint saving and started (not finished) implement loading >>> ⏰ 4h
- **many-files**: made a single stream of agent processing. roles are used for role-specific computation >>> ⏰ 4h
- **main.py;gen_config.py**: streamlined and organized configration structure, logic, and names >>> ⏰ will add hydra back later
- **all-election-example-code**: pulled out sim code into src/sim; leaving election specific code in examples/election >>> ⏰ 5h
- **gen_config.py-and-related**: brought all configuration into gen_config.py to make 4 config files; news agent treated like other agents >>> ⏰ 4h
- **dashboard-withthoughts.py**: pulled out election example info from bulk of dashboard code >>> ⏰ 1h
- **query-scripts**: pulled query types into a file and took out details from agent_speech_utils.py >>> ⏰ 2h
- **various**: setup file system for news_agent headlines and images >>> ⏰ 4h
- **concordia_utils.py**: removed duplicated class defs by adding name field and get_component_name >>> ⏰ 1h
- **main.py,-gen_config.py,-concordia_utils.py**: added print of Concordia location; removed explicit name of candidate in Opinion class instantiation >>> ⏰ 10m
- **examples/election/src/**: moved config generation into its own files; fixed small bugs >>> ⏰ 3h
- **examples/election**: refactored run_basic.py into a structured package >>> ⏰ 20h
- **Concordia+Mastodon_100.ipynb-and-apps.py**: added agent_config generation in notebook. Updated apps.py to use first+last name as Mastodon usernames >>> ⏰ 1h

### ⚡️ Performance

- **scene.py-triggering.py-basic_sim.ipynb**: created a simple version of the main game master to enable parallelization

### BREAKING CHANGE

- Default simulation preset changed from custom action_mode
to tool_calling, and from mastodon to twitter_like platform.
- Default simulation preset changed from custom action_mode
to tool_calling, and from mastodon to twitter_like platform.

### chore

- checkpoint before pre-release improvements
- checkpoint before concordia migration
- checkpoint before docs coverage execution
- checkpoint before backend boundary refactor
- add SESSION_STATE.md to .gitignore
- remove egg-info from tracking, add to .gitignore
- merge feature/tool-calling into v2_refactor
- ignore transient sqlite test artifacts
- ignore oversized local hf cache artifact
- finalize uv migration and include pending refactor updates

### ci

- add GitHub Pages docs deployment workflow
- fix Python version matrix and ruff lint errors in election entity lib

### config

- refactor defaults to use tool-calling and twitter_like

### docs

- add optional extras reference table to installation guide
- add user-facing scenario and study guides
- **style_diversity**: add inter-agent distinctiveness definition to metrics section
- document default checkpointing behaviour in AGENTS.md and study_schema.md
- **configuration**: rewrite for current config structure
- add study schema reference document
- reorganize for dual LLM/human audiences with clear entry points
- expand configuration guide with multi-flow/multi-gm, engine policies, scenarios, and seed posts
- cleanup scenarios and fix action names documentation
- comprehensive multi-flow/multi-gm and preset documentation
- comprehensive architecture documentation and config defaults

### feat

- **skills**: add fast-path option to /new-scenario skill
- **style_diversity**: replace NLI CDF with strip plot in paper figure panel (c)
- **study**: wire 4 new scenarios into style_diversity study
- **scenarios**: add style-diversity suite of 4 scenarios
- **scenario_gen**: add scenario and study generation backend
- **commands**: add /new-scenario and /new-study assisted generation skills
- **style_diversity**: H4 style-diversity eval and notebook rewrite
- **run_study**: enable checkpointing by default for all new runs
- **eval**: standardize eval.py interface and add builtin.study_eval preset
- **style_diversity**: add H4 CTA phrasing analysis to notebook
- add scenario generation skills and scenario READMEs
- **config**: Hydra SearchPathPlugin for scenario search path priority
- **experiments**: add study runner scripts and style_diversity study
- pre-study refactor and eval pipeline updates
- implement GM and engine multi-flow selection with enable flags
- implement multi-flow GM with component routing (Phase 1 & 2)
- add factory support for multi-component instances
- refactor backend recommendation system for multi-algorithm support
- clean multi-flow architecture improvements
- add ConcatAct wrapper for tool-calling and update GM/resolve; add smoke test
- add fixed-entity flow routing and checkpoint replay support
- finalize environment refactor and dashboard docs alignment
- improve docs, initialization flow, and dashboard UX

### fix

- **style_diversity**: relocate h6_cta_phrasing runs into study tree
- **run_study**: rename mastodon_sim→silisocs modules; migrate study.yaml to schema v1 with h4 results
- **run_study**: correct stale sim.* key references in CLI override generation
- **runner**: filter config group overrides from _merge_external_group_overrides re-apply
- **tests**: exclude llm_e2e tests from default pytest run via addopts
- pin concordia <2.2.0 to preserve concordia.utils.html API across Python versions
- update tests for refactored config keys and add poe ci task
- pandas>=2.2 for Python 3.12, fix test engine imports, add poe ci task
- **llm**: conditionally include extra_body only for qwen3.5 models
- track episodes in RecommendationComponent, clean conf structure
- wire timeline_strategy to observation component

### refactor

- **docs**: reorganize into user docs/ and agent agent_docs/
- **style_diversity**: rename h4_cta_phrasing to h6_cta_phrasing
- inline Hydra SearchPathPlugin into runner, remove hydra_plugins package
- rename package mastodon_sim→silisocs, restructure config groups, fix CLI entry point
- **config**: rename agent_situation→agents, introduce scenario group
- introduce simulator/ package — engines/ and simulation.py from runtime/
- **config**: dissolve sim group — move run params to root, setting/event to agent_situation
- **config**: split sim into llm/simulator/agent_situation groups
- harden timeline mode, flow routing, and recsys validation

### ⏪️ Reversions

- re-add cleaned files

### ✅🤡🧪 Tests

- **pyproject.toml;-poetry.lock**: added yaml library stubs >>> ⏰ 10m

### 🎨🏗️ Style & Architecture

- **social_media_engine**: adding typing
- **configs**: set up model config. structured config with version 2 of code now completes >>> ⏰ 2h
- **main,-engines,-game_master/game_master-components**: Updating code for switch to Concordia v2 backbone
- **concordia_utils.py,-gen_config.py**: created a map from agent type to agent file, separated game_runner to online_gamemaster
- **dashboard-basic.py**: polished style and added selected name highlight >>> ⏰ 2h
- **Concordia+Mastodon_100.ipynb-scene.py-triggering.py**: changed to entity agent and redid whole agent structure introducing new candidate opinion components >>> ⏰ 10h
- **configs.json**: cahnged toots merging
- **Mastodon.ipynb**: add markdown notes

### 💚👷 CI & Build

- add default workflows

### 📌➕⬇️ ➖⬆️  Dependencies

- **poetrylock**: adding hydra to pyproject >>> ⏰ 5m
- **src/sim/main.py**: hardcoded module path >>> ⏰ 5m
- **pyproject.toml,-poetry.lock**: added omegaconf and yaml packages >>> ⏰ 5m
- **Concordia+Mastodon_100.ipynb-scene.py-triggering.py-pyproject.toml**: updated concordia and made all relevant changes >>> ⏰ 2h
- update lock file for concordia mainline
- update dependencies
- add dependencies

### 📝💡 Documentation

- **README**: adding position paper
- **README**: updated references
- **docs,-mastodon**: updating docs, correcting mastodon backend issues and adding scenarios for backends
- fixed pre-commit hook failed tests, reverted backends folder to avoid conflict with app_action decorator
- **ReadMe.md**: update readme and also removed the old scneario configs >>> ⏰ 30m
- **README.md-and-others**: updated readme and cleaned up deprecated files >>> ⏰ 1h
- update api rate limit docs (#14)
- add note
- remove warning
- update contributing
- add components readme
- add poetry install note
- add comment
- hide readme sections
- add architecture diagram to infrastructure readme
- start adding Sphinx docs
- add ci badge to readme
- **README.md**: Add WIP warning to readme

### 📱💫 Design

- **graph.py**: update graph edge coloring

### 🔊🔇 Logs

- **apps.py**: logs username of target user being replied to

### 🔐🚧📈✏️ 💩👽️🍻💬🥚🌱🚩🥅🩺 Others

- resolving merge conflicts from the analysis merge to main
- **agent_lib**: update agent files fo v2, add simple agent
- **plotting-agent_belief_testing**: added internal validity tests and code to visualize opinion change
- **README.md,-main.py,-concordia_utils.py**: load sim_setting as a module; updated readme >>> ⏰ 2h

### 🔥⚰️  Clean up

- **infrastructure,-legacy**: cleaning up legacy code
- **find_lock**: removed unnecessary code

### 🔧🔨📦️ Configuration, Scripts, Packages

- **main.py-and-others**: pulled main input arguments into hydra-processed yaml; removed abs_path env var >>> ⏰ 2h
- **updated-config-file-with-malicious-agent**: update config file with the malicous agent and in format

### 🚚🍱 Resources & Assets

- rename reset_user.py to reset_users.py

### 🚨 Linting

- clear lint/type issues and finalize uv workflow cleanup

### 🧱 Infrastructure

- increase api limits
- add readme, package and scripts for AWS CloudFormation deployment

### 🧵 Threading

- **main.py-concordia_utils.py**: added code to improve parallelism
- **basic_sim.ipynb,-scene.py-apps.py**: made minor changes to improve performance, stop threading related bugs

### 🧹 chore

- **configs,-env**: cleaned up to more intuitive config set-up
- clear notebook outputs

### 🩹 fix-simple

- **scene.py-basic_sim.ipynb**: fixed minor bugs to run basic_sim.ipynb
- add issue templates

# Building Agents

For API-level contracts for runtime agents and builder hooks, see
[Simulation Extensibility API](simulation_extensibility_api.md).

!!! agent "The agent contract"
    Every agent (native, fixed, or custom) implements the same small interface:
    `name`, `observe(observation)`, and `act(action_spec)`. The platform decides
    *what* an agent perceives and *how* its output is resolved; the agent just
    reasons and responds.

There are two ways to produce agent specs for your simulation:

1. **YAML Pipeline** (recommended for most cases): define agent classes
   declaratively in your scenario YAML
2. **Custom Builder**: write a Python class for full programmatic control

The default `PersonaPipelineAgentBuilder` reads the YAML pipeline config. If a
world needs programmatic logic, set `agents.builder.class_path` explicitly.
Builders return `AgentConfig` records; the runtime still owns live agent
construction and model injection.

Builder output contract:

- return `list[AgentConfig]`;
- set `class_path` to the runtime agent class;
- put constructor kwargs under `params`;
- do not construct live `Agent` instances;
- do not attach a `LanguageModel`; runtime assembly injects it.

---

## Method 1: YAML Pipeline (Declarative)

Define a `persona_pipeline` section in your scenario YAML. The builder
reads class definitions, loads data from various sources, and maps fields
to agent parameters: no Python code needed.

### Minimal Example

```yaml
# scenarios/my_world/conf/agents/default.yaml
builder:
  class_path: null
  params: {}

persona_pipeline:
  defaults:
    params:
      world_context: "A community discussion platform."
    shared_memories:
      - "Users are active on a social media platform."
  classes:
    user:
      count: 2
      class_path: silisocs.agents.native.NativeAgent
      data:
        source: inline
        records:
          - name: Alex
            persona: Alex follows local policy and posts practical updates.
          - name: Blair
            persona: Blair follows technology news and likes concise debates.
      field_map:
        name: name
        context: persona
```

### Data Sources

| Source | Config keys | Description |
|--------|------------|-------------|
| `local_json` | `path` | Local JSON file (array of objects) |
| `inline` | `records` | Records defined directly in YAML |
| `config_path` | `path` | Dot-path into another config section (e.g. `candidates`) |
| `csv` | `path` | Local CSV file (one record per row) |
| `jsonl` | `path` | Local JSONL file (one record per line) |
| `hf_dataset` | `dataset`, `split`, `subset` | Hugging Face dataset; requires `silisocs[hf]` |
| a dotted path | (yours) | Custom source: a callable `(data_cfg, max_records=None) -> records` — e.g. `source: mypkg.sources.load_cohort` |

An unrecognized bare source name is a config error (it is never treated as a
file path).

### Field Mapping

Map data record fields to agent parameters:

```yaml
field_map:
  name: full_name              # Simple dot-path into the record
  context: persona             # Maps "persona" field → agent "context"
  bio: "{role}\n{interests}"   # Template combining multiple fields
```

`context` is required. The final `AgentConfig` records must also contain a
unique `name`; SiliSocS uses agent names as runtime identities for observations,
backend state, flows, probes, logs, and checkpoints. Most data sources should map
`field_map.name` explicitly; a source with persona text but no name field (such
as `nvidia/Nemotron-Personas-USA`) sets `derive_name_from_context: true`. Custom builders may
derive names however they need, but runtime construction rejects unnamed or
duplicate specs.

Supported target fields: `name`, `context`, `style`, `goal`, `bio`, `seed_post`.

### Defaults and Overrides

Pipeline-level defaults apply to all classes. Per-class settings override:

```yaml
persona_pipeline:
  defaults:
    params:
      goal: "Have a productive discussion."
    field_map:
      context: persona
    shared_memories:
      - "A shared memory for all agents."
  classes:
    admin:
      count: 2
      params:
        goal: "Moderate the discussion."  # overrides default
      shared_memories:
        - "Admins have moderation powers."  # appended to defaults
```

---

## Method 2: Custom Builder (Programmatic)

For worlds that need logic beyond what YAML can express, create an importable
Python builder class and point `agents.builder.class_path` at it.

### Config Slot

```yaml
agents:
  builder:
    class_path: scenarios.my_world.builders.MyWorldAgentBuilder
    params:
      cohort: pilot
```

`class_path: null` uses `PersonaPipelineAgentBuilder`. The runner puts the
project root on `sys.path`, so a builder living at
`scenarios/my_world/builders.py` resolves as
`scenarios.my_world.builders.<Class>` (implicit namespace packages — no
`__init__.py` needed) from a plain `silisocs` invocation and from Studio
alike. Any other importable module works too (e.g. an installed package,
optionally imported via the top-level `plugins:` config list).

### Example

```python
# scenarios/my_world/builders.py
from silisocs.runtime.construction.agent_builders import AgentBuilder
from silisocs.runtime.construction.specs import AgentConfig

class MyScenarioAgentBuilder(AgentBuilder):
    def build_agent_configs(self) -> list[AgentConfig]:
        agents = []
        for i in range(3):
            agents.append(AgentConfig(
                class_path="silisocs.agents.native.NativeAgent",
                params={
                    "name": f"Participant {i}",
                    "context": "A participant in the simulation.",
                    "sim_role": {"name": "participant"},
                },
            ))
        return agents
```

Every agent spec needs a `name` and a `sim_role` (`{"name": <role>}`, the role the
activity rates and follow graph key on). A custom builder's params are all passed to
the class and must be accepted by it.

### Mixing Both Methods

A custom builder can call `PersonaPipelineAgentBuilder` internally for the
ordinary YAML-defined cohorts, then append custom `AgentConfig` records for
special cases. That keeps bespoke logic explicit without hiding it behind
world-name auto-detection.

### Available Helpers in PersonaPipelineAgentBuilder

These helpers are useful when a custom builder wants to reuse the default
persona-pipeline behavior. If your builder only needs ordinary records and field
mapping, prefer instantiating `PersonaPipelineAgentBuilder` and appending to its
result.

| Method | Description |
|--------|-------------|
| `self._resolve_file_path(path)` | Resolve path relative to world dir |
| `self.load_news_data(news_file)` | Load news headlines from JSON |
| `self._load_memories(value)` | Load memories from string, file path, or list |
| `self._coerce_text(value)` | Normalize any value to a trimmed string |
| `self._normalize_memories(value)` | Normalize to `list[str]` |
| `self._extract_path(record, "a.b.c")` | Extract nested value from dict |
| `self._resolve_source(record, spec)` | Resolve dot-path or `{template}` |
| `self._derive_name(context, words=2)` | Derive a compact name when a source intentionally has persona text but no name field |

---

## Custom Agent Runtime Shape

All runtime agents are constructed with a `LanguageModel`. Custom agents should
keep `act()` responsible for deciding what context the agent needs, then use the
protected `_call_model(context, action_spec)` helper to route the requested
output type to the correct model method.

The native 0.x runtime exposes the concrete `Agent` base class as the custom
agent contract. Older aliases such as `AgentLike` and formative-initializer
shim names are intentionally removed rather than kept as compatibility paths.

```python
from silisocs.agents.base_agent import Agent, ObservationWindow
from silisocs.runtime.language_models import LanguageModel
from silisocs.runtime.types import ActionOutput, ActionSpec


class JournalAgent(Agent):
    def __init__(self, *, name: str, model: LanguageModel, persona: str) -> None:
        super().__init__(model)
        self._name = name
        self._persona = persona
        self._observations = ObservationWindow(5)  # the last 5; blanks ignored

    @property
    def name(self) -> str:
        return self._name

    def observe(self, observation: str) -> None:
        self._observations.add(observation)

    def act(self, action_spec: ActionSpec) -> ActionOutput:
        context = "\n\n".join(
            [
                f"Persona: {self._persona}",
                "Recent observations:",
                self._observations.text(),
            ]
        )
        return self._call_model(context, action_spec)
```

`silisocs.agents.base_agent` also holds the other primitives the shipped agents
share: `history_size(value, default)` (the `observation_history`/`memory_history`
rule: `null` takes the default, `0` clamps to 1), `text_items(value)` (normalize a
memory/observation payload to a list of strings), and `plan_model_call(context,
spec)` — the planner behind `_call_model`, returning a `ModelCallPlan` whose
`run(model)` / `run_async(model)` execute it, for code that samples a model
outside an `Agent` (the Concordia act component uses it).

Declare only the constructor params your agent uses. What the persona pipeline
fills in for every class — `persona_pipeline.defaults` (`params`, `field_map`) and
its own fields (`context`, `sim_role`, memories, …) — reaches a class only if its
constructor declares it. What the class's own `params`/`field_map` name (such as
`persona` above) must be accepted, so a typo there fails at build.

`_call_model()` handles text, choices, floats, tool calls, structured outputs,
and skip actions. It fails loudly when a spec is missing required typed data,
such as `extra_args["tools"]` for tool calls or `extra_args["schema"]` for
structured outputs.

When an answer arrives as free text instead (a harness, a legacy entity),
`silisocs.runtime.text.typed_output_from_text(spec, text)` reads it as the typed
output the spec asks for, raising `ValueError` when it is not a valid choice,
number, or JSON object.

Compatibility-layer classes that must not be built as native agents declare the
bridge they need as a `silisocs_compat` ClassVar (the Concordia prefab declares
`silisocs_compat = "concordia"`; the name is namespaced so an unrelated class
attribute called `compat` is never read as one); construction reads it and refuses the class unless the
config sets the matching `compat:`.

### Deterministic agents: read the spec, not the prompt

An agent that answers without a model (a scripted bot, a replayed plan) should
take everything it needs from the `ActionSpec`, never from the prompt text or a
table of backend-specific names:

- `extra_args["tools"]` holds the schemas of the tools the GM offers this turn.
  `silisocs.runtime.language_models.tool_schemas` reads them:
  `find_tool_schema(tools, name)`, `required_parameters(schema)`, and
  `fill_required_args(schema, text=..., target=...)` (id/target-named and
  non-string parameters take the target, other string parameters the text;
  nothing is invented).
- `extra_args[ACTION_FORMAT_KEY]` (`silisocs.runtime.types`) names the text
  grammar the GM's resolve component reads, an `ActionFormat`: `parsed_action`
  (an `ACTION TYPE:` / `TARGET ID:` / `CONTENT:` / `REASONING:` block),
  `generic_action` (`ACTION: <name>` followed by `<param>: <value>` lines), or
  `tool_calling` (a tool-call spec, `output_type == TOOL_CALLS`).

`silisocs.agents.fixed.FixedAgent` is the reference. It emits each plan entry's
`action_type` exactly as written, since the backend's own verbs and
`action_aliases` canonicalise names. A tool call's arguments are the entry's
`tool_kwargs`, or, when an entry has no `tool_kwargs`, the offered tool's
required parameters filled from `content`/`target_id`. With
`action_output_mode: auto` (the default) it writes the stamped format. The game
master stamps it after any action-prompt component (custom ones included) from
the agent's resolve component's `action_format`; a spec with no format (a custom
resolve declaring none) gets the `parsed_action` block.

The `scripted` provider follows the same rule. `sample_text` returns
`text_response` (default `"Scripted dry-run response."`). A tool-call spec gets
the configured `tool_calls` if there are any. Otherwise it gets the first
offered tool that `text_response` alone completes: every required parameter is
free text (a string not named like a reference — `id`, `*_id`, `target*` take a
target the model does not have), and a tool that takes the text is preferred over
one with no arguments. If no offered tool qualifies, the call raises. That
default is a **plumbing check**, not a meaningful action — which tool it picks
follows the backend's catalog order (on a reddit-like it posts to a subreddit
named after the text) — so configure `tool_calls` per backend for a smoke run
that exercises real actions, or pass a `behavior_class_path` for anything smarter.

`fill_required_args` (`runtime/language_models/tool_schemas.py`) is the rule both
the scripted model and `FixedAgent` use: a reference-named parameter gets the
target (`target_id`), any other string parameter the text (`content`), any other
typed parameter the target.

### Optional async fast path

Sync `act()` is the required contract. When the engine runs with
`sim.engine.executor: asyncio` (see the configuration reference), each turn is a
coroutine on one event loop instead of a pool thread. An agent that only
implements `act()` still works — the base class runs it on a helper thread — but
an agent can act loop-native (letting thousands of model calls overlap on a
handful of threads) by overriding `act_async()` and routing through
`_call_model_async()`, the async twin of `_call_model()`:

```python
    def act(self, action_spec: ActionSpec) -> ActionOutput:        # required
        return self._call_model(self._context(), action_spec)

    async def act_async(self, action_spec: ActionSpec) -> ActionOutput:  # optional
        return await self._call_model_async(self._context(), action_spec)
```

`_call_model_async` awaits the model's `sample_*_async` methods (native on the
OpenAI-compatible providers, a thread-wrapped default elsewhere). Async and sync
agents mix freely in the same step, so overriding `act_async` is purely additive.

## Per-Class LLM Models

Assign different LLM models per agent class:

```yaml
classes:
  voter:
    count: 100
    model: gpt-4o-mini      # Cheaper model for background agents
  candidate:
    count: 2
    model: gpt-4o            # Better model for key agents
```

`model` accepts either a scalar model name (above) or a full LLM block that
overrides `sim.llm` per-field:

```yaml
classes:
  candidate:
    count: 2
    model:
      name: gpt-4o
      temperature: 0.2       # Each present field overrides the matching
      provider: openai       # sim.llm field; unset fields fall back to global.
      api_base: null
      api_key: null
      extra_kwargs: {}       # REPLACE (not deep-merged) over sim.llm.extra_kwargs
      disabled: false
```

The seven block fields are `name`, `temperature`, `provider`, `api_base`,
`api_key`, `extra_kwargs`, and `disabled`. Models are deduped by **effective**
config: two classes sharing a name but differing in (say) temperature get
distinct model objects, while a run with no overrides still builds one shared
model.

Or per-agent via field mapping (your data source must include a model field):

```yaml
field_map:
  name: name
  context: persona
  model: model_name          # Maps data field → per-agent model
```

See [Usage Overview](usage.md#per-agent-llm-models) for the full priority chain.

---

## Registering a Custom LLM Provider

`sim.llm.provider` selects which language-model backend agents call. There are
three ways to point it at a model, none of which require editing core code:

1. **Registry decorator.** Decorate a `LanguageModel` subclass (or a factory
   returning one) and import the module before the runner builds models:

    ```python
    from silisocs.runtime.language_models.registry import register_llm_provider
    from silisocs.runtime.language_models import LanguageModel

    @register_llm_provider("my_provider")
    class MyModel(LanguageModel):
        ...
    ```

    ```yaml
    sim:
      llm:
        provider: my_provider
    ```

2. **Fully-qualified class path.** Skip registration and name the class
   directly; the factory imports and instantiates it:

    ```yaml
    sim:
      llm:
        provider: mypkg.models.MyModel
    ```

3. **Built-in OpenAI-compatible presets.** Common providers ship as named
   presets — `anthropic`, `gemini`, `openrouter`, `groq`, `together`,
   `deepseek`, `mistral`, `fireworks`, `xai`, `ollama`. Set the provider to the
   preset name and supply the key via the provider's env var (for example
   `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`; `ollama` is local and needs none):

    ```yaml
    sim:
      llm:
        provider: openrouter
        name: anthropic/claude-3.5-sonnet
    ```

Providers that speak an OpenAI-compatible HTTP API should subclass
`OpenAICompatibleLanguageModel`, which implements the sampling methods on top of
the shared machinery below.

Every provider inherits that shared machinery from `LanguageModel` (no
`super().__init__()` required):

- **`model_name`** — defaults to the class name; assignable.
- **Telemetry** — `get_usage_counters(phase)` / `get_retry_counters(phase)` feed
  `llm_usage`, sim metrics, and adaptive concurrency. Record a call's tokens with
  `self._record_token_usage(prompt_tokens, completion_tokens)`, or
  `self._record_missing_usage()` when the provider reports none.
- **Retries** — wrap each request in
  `self._retry_request(lambda attempt: client.call(...), label="My call")` (or
  `await self._retry_request_async(...)`) for the same bounded
  exponential-backoff loop the OpenAI provider uses (`SIM_LLM_MAX_RETRIES`,
  `SIM_LLM_BACKOFF_BASE_SECONDS`, `SIM_LLM_BACKOFF_MAX_SECONDS`), with every
  outcome counted. Override `_is_retryable(exc, *, catch_all)` to name your
  client's transient errors (the default retries `ConnectionError`/`TimeoutError`)
  and `_retry_delay(attempt)` to change the backoff. HTTP client libraries raise
  their own types, which are *not* builtin `ConnectionError`/`TimeoutError`
  subclasses, so an HTTP provider names them:

  ```python
  import httpx

  class MyHttpModel(LanguageModel):
      def _is_retryable(self, exc: Exception, *, catch_all: bool) -> bool:
          if isinstance(exc, httpx.TransportError):  # connect/read timeouts, resets
              return True
          if isinstance(exc, httpx.HTTPStatusError):  # 429 and 5xx are transient
              return exc.response.status_code == 429 or exc.response.status_code >= 500
          return super()._is_retryable(exc, catch_all=catch_all)
  ```

  (With `requests`, the equivalents are `requests.ConnectionError`/`requests.Timeout`.)
- **Agent roster** — the run's agent names land on `self.agent_names` once agents
  are built; override `set_agent_roster(names)` (calling `super()`) to index them.
- **API key** — set a class attribute `api_key_env = "MY_PROVIDER_API_KEY"` on a
  registered provider so Studio's preflight can warn when the key is missing
  (`catalog.provider_api_key_env`).
- **Harness agents** — a provider that speaks OpenAI-compatible HTTP serves
  harness agents by returning `ChatEndpoint(base_url, api_key, model)` from
  `chat_endpoint()`: the Model Proxy forwards to it and the key stays in the
  proxy. A deterministic in-process model sets `offline = True`, and harness
  agents get a scripted upstream.

The factory calls a provider with the standard kwargs (`model_name`, `log_file`,
`debug`, `api_base`, `api_key`, `temperature`, `extra_kwargs`). Kwargs the
provider does not declare are dropped — *except* `api_base`, `api_key`, and
`extra_kwargs`: if one of those is actually set in `sim.llm` (their defaults are
unset) and the provider cannot accept it, the run fails at build naming the
provider and the field, instead of quietly ignoring the configured endpoint,
credential, or request body (see [Configuration](configuration.md#llm)).
`model_name` always carries a default (`sim.llm.name`), so a fixed-model provider
that does not declare it still builds. Declare the ones your provider honors;
declare `**kwargs` to opt out of the check entirely. Inside a sampling method,
`self.runtime_context()` gives the calling turn's `agent_name`/`episode_idx`/`phase`
— per thread and asyncio task, so concurrent turns never see each other's.

---

## Runtime Memory (`sim.memory`)

A NativeAgent's prompt has two history sections that never repeat an item:
"Recent observations" shows the last `observation_history` (default 100)
observations verbatim, and "Memory" renders the memory store — the seeded
memories plus each observation recorded as it scrolls out of the recent window.
(`observation_history: 0` clamps to 1.)

How a NativeAgent renders its prompt's Memory section at runtime is a swappable
policy: `window` (default, last-N), `retrieval` (a recent-window floor plus the
most relevant older memories), or `summarizing` (rolling summaries + retrieved
older memories + a recent window). This is
distinct from *seeding* memories at step 0 (`sim.initialization.agents`). A
custom policy is a `MemoryPolicy` subclass (`record` / `render` / `all_memories`
/ `set_state` are required, so a policy that could not resume fails at build;
`get_state` defaults to `{"memories": all_memories()}`; subclass `BoundedMemory`
instead to inherit a bounded `memory_history` store and implement only `render`) referenced via
`sim.memory.class_path`; the engine
injects it only into agents whose constructor accepts a `memory_policy` param, so
non-NativeAgent agents are unaffected. See
[Configuration → Agent Memory](configuration.md#agent-memory-simmemory).

## Wrapping your own harness (experimental)

A **harness agent** embeds a real agent harness (its own model→tool loop) as a silisocs
agent. The framework side is fully generic — you only implement a thin `HarnessAdapter`
that runs one harness turn; `HarnessAgent` owns observe-buffering, ActionSpec dispatch,
probes, checkpoint state, and telemetry. See [Harness Agents](harness_agents.md) for the
full picture; the seam is:

```python
from silisocs.agents.harness import HarnessAgent, HarnessTurnResult
from silisocs.agents.harness.adapter import HarnessTurnRequest

class MyHarnessAdapter:
    def __init__(self, *, knob: int = 1) -> None:
        self._knob = knob
        self._persona = ""

    def bind_persona(self, persona: str) -> None:  # optional: the composed persona
        self._persona = persona

    def run_turn(self, request: HarnessTurnRequest) -> HarnessTurnResult:
        # Drive your harness with request.message (observations + action prompt).
        # Execute each tool it picks through the Tool Bridge:
        #   call = request.surface.execute(action_name, arguments)   # -> real backend result
        # request.surface.schemas() lists the actions this agent may call (already
        # filtered to the backend catalog + the agent's flow).
        final_text = ...  # the harness's closing message
        return HarnessTurnResult(final_text=final_text, finished=True)

    # Optional: run_turn_async (loop-native), run_probe (answer request.instruction),
    # snapshot/restore, bind_model_proxy(base_url, api_key) to route model calls
    # through the Model Proxy.

class MyHarnessAgent(HarnessAgent):
    def __init__(self, model, *, name, knob=1, **harness):
        super().__init__(model, name=name, adapter=MyHarnessAdapter(knob=knob), **harness)
```

Declare only your own params and forward `**harness`: `HarnessAgent` owns the
persona-pipeline fields (`context`, `persona_context`, `world_context`, `bio`, `goal`,
`style`, `instructions`, memories, an explicit `persona`), `probe_mode`, and
`observation_history`, composes the persona, and hands it to the adapter's optional
`bind_persona`. It also publishes those inherited params in your class's signature, so
the persona pipeline's strict-params check treats them as declared (a typo still fails
at build). `probe_mode: harness` requires the adapter to implement `run_probe`.

If your harness's tool handlers are process-global and called back on its own threads
(as Hermes' are), bind the per-turn surface in a `SurfaceRegistry` and dispatch through
it: `with registry.bound(key, request.surface): ...` around the turn, and
`registry.execute(key, action_name, arguments)` in the handler — it parses JSON-string
arguments and counts (and logs) every refusal once.

A harness that runs in another process (a CLI, a server) cannot call the backends
directly. Give its adapter a `bind_process(binding)` method: the runtime then starts
the run's MCP tool server and hands the adapter a `HarnessProcessBinding` with the
server URL, the agent's bearer token, the `SurfaceRegistry` to bind each turn in, the
agent's workspace directory, and a `record_usage` callback for the usage the harness
reports itself. For a headless CLI, subclass `CliHarnessAdapter`
(`silisocs.agents.harness.cli`): it owns the subprocess, the per-turn binding, session
resume and fork-after-checkpoint, usage and the persona file, so a new CLI only builds
its command line and parses its event stream. `ClaudeCodeAdapter` and `CodexAdapter`
are the references.

A harness turn always carries a Tool Bridge (`request.surface`); probes, seed-post
requests, and routing questions never reach `run_turn` — `HarnessAgent` answers them on
its probe path (`probe_mode`). A tool call counts as successful only when the backend
committed it.

Reference it via `persona_pipeline.classes.<class>.class_path` — no game-master config is
needed (the default GM binds the Tool Bridge and records the self-describing harness
turn). `FakeHarnessAdapter` / `FakeHarnessAgent` are the dependency-free reference
implementation and the subject of the contract tests
(`tests/agents/test_harness_agent_contract.py`) — the tests are the public spec.

## Related

- [Memory Initialization](memory_initialization.md): How agents get their starting knowledge
- [Configuration Reference](configuration.md): Full persona_pipeline config options
- [Election Walkthrough](tutorials/election.md): Real-world multi-class world
- [Usage Overview](usage.md#developer-customization-guide): Engine/GM/backend customization map

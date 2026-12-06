# Silisocs Studio

Studio is the supported visual product for scenario design, launch, live
monitoring, platform inspection, analysis, study comparison, and report export.

```sh
pip install "silisocs[studio]"
silisocs-studio --output-root outputs --port 8765
```

Open the tokenized URL it prints (`http://127.0.0.1:8765/?token=…`). The API is
available at `/api/docs`. Every request — reads and writes, localhost included —
needs that token; see [Access control](#access-control).

## Product workflow

Studio organizes the complete workflow around filesystem-backed objects. The
object names below — **scenario**, **run**, **step**, **flow** — mean exactly
what they mean everywhere else; the [Glossary](glossary.md) defines each once
(including why Studio's API paths say "job" where the UI says "run").

1. **Scenarios**: edit setting, agents, backend capabilities, probes, and views.
   The form and YAML mirror are bidirectional; the YAML files under
   `scenarios/<name>/conf/` remain the source of truth.
2. **Preflight**: validate config semantics, provider requirements, action names,
   and estimated calls/tokens before launching. Scale estimates come from the
   real runtime policies — preflight builds the configured participation and
   turn policies and asks them (`expected_active_share()` /
   `expected_actions_per_turn()`), so a custom `class_path` policy can supply
   its own estimate by implementing the same method.
3. **Live**: follow queued or running jobs, process logs, artifact growth, steps,
   and usage. Non-interactive runs automatically open in Watch mode; an
   **interactive launch** stays on the live view (its run starts paused) and
   shows Step / Play / Pause / End-run controls that drive the simulation one
   episode at a time (see below) — the same control bar also appears on the
   run page's Watch tab, so following the run there never loses the controls.
   The runner writes a provisional manifest (status `running`) at launch, so a
   run's page — including live Watch panels — is available while it executes,
   with event streams discovered live; the final manifest replaces it on
   completion. In a multi-GM run the Watch ribbon's action counter breaks down
   per game master. The job stream (`GET /api/jobs/<id>/stream`) resumes the
   process log at `?log_offset=` — pages render the log's tail and stream from
   its end, so no line appears twice. Each event's `id` is the log offset it
   follows, so a reconnecting browser (`Last-Event-ID`) resumes rather than
   replays, and the log arrives in chunks of at most 256 KiB. The stream carries
   server-worded labels (episodes are shown 1-based) and sends a keepalive
   comment while idle. Live panels
   refresh at most every few seconds. A study job's stream counts every
   replicate's events below the study directory, which drives the live board.
   `GET /api/jobs/<id>` names the job's run (`run_id`) once its manifest exists.
4. **Runs**: inspect manifest health (the [run-health counters](usage.md#run-health))
   and provenance, open a backend-declared platform visualizer, render analysis
   views, compare the effective config to the scenario baseline (rendered from the
   run's `effective_config.yaml`, whose `api_key` values are stored redacted), and
   export a self-contained report. The catalog also
   indexes study replicate runs (under `/runs/studies/...` ids), and a run that
   belongs to a study links back to it from its heading.
   A Studio-managed run with checkpoints also offers **Branch from here**:
   choose a historical checkpoint, preserve or reseed the future trajectory,
   and apply ordinary Hydra configuration changes. The child is queued
   as an ordinary run and carries a link back to its parent.
5. **Studies**: author `study.yaml`, fan conditions and seeds through the same
   queue, watch the progress board, compare results, and inspect hypotheses.
   Completed board rows link to their replicate's run page, closing the
   aggregate → drill-down loop in both directions.

Press `Ctrl+K` from any page to navigate to an object. Object pages also register
contextual commands such as launch, switch tab, and select an analysis view.

## General extension model

Studio does not branch on backend names or manually encode backend actions.
Generic surfaces consume:

- run and study artifacts;
- backend action catalogs discovered from `@app_action` declarations;
- backend visualizer capabilities;
- declarative panel/view and form contracts;
- job records and SSE events.

A custom backend becomes launchable when it is registered through the backend
factory or referenced through the supported class-path configuration. Studio
obtains its action picker from `BackendApp.declared_action_catalog()` without
constructing the backend.

### Trusted project repositories

Connect any number of local projects directly from **Scenarios**, **Studies**, or
Settings, or pass a repeatable CLI option:

```sh
silisocs-studio --scenario-repo ../my-simulation-project
```

Each connected project has a unique nickname. Scenario origins and discovered
implementation choices use that nickname (for example,
`Policy lab -> CustomObservation`), while the saved scenario still contains the
unmodified runtime value `mypkg.components.CustomObservation`. Connected paths
and nicknames persist in `.silisocs/repositories.yaml` under the workspace root;
the `.silisocs/` directory is gitignored by this repository. This workspace
configuration stays local even when `SILISOCS_STUDIO_STATE` or `--state-dir`
redirects job databases and logs.

The project may contain `scenarios/` plus importable packages at its root or
under `src/`. Studio statically classifies class bases and structural method
signatures against the runtime contracts, without executing project modules
during discovery. A base is matched against the installed framework class
tree, so a subclass of any shipped class (`NativeAgent`,
`PlatformBackedSocialApp`, `SimultaneousRoundGame`, `AppObservationComponent`,
...) is classified under its extension root, not only a direct subclass of the
root; inheritance between project classes is followed within one module.
Abstract classes, and classes that declare an `unavailable_reason` (a reserved
class path that raises at construction), are not offered. A
run's scenario-shipped views, baseline config, and reproduce command are found
in whichever connected repository ships that scenario. The existing class-path seam imports only an implementation
the user selects. Agent, builder, backend, game-master, component, and policy
class paths then appear in free-entry composer controls. No Studio list
duplicates runtime built-ins; built-in names come from the factories that
construct them.

An optional `silisocs-studio.yaml` can publish metadata that cannot be inferred
from a class shape. Settings shows the detected contract, class path, origin,
and any discovery notice. Refresh discovery after changing project code.

Scenario saves remain in their source repository. Launches include every
connected project's root and `src/` on `PYTHONPATH`, and execute from the
scenario's project root: `POST /api/launch` with `{"scenario": <name>, "source":
<repository id>}` runs that repository's own `conf/`. A launch's `output_dir`
(payload field or override) must lie inside Studio's output root — a relative
path is relative to it — because Studio indexes only that root. It must be a
literal path (no `${...}` interpolation); Studio passes it quoted as both
`output_dir` and `hydra.run.dir`, so each launch keeps Hydra's own files in its
own directory. Credentials in a launch command are masked in the job API and in
Studio's job snapshots; the state directory is owner-only, and only one Studio
may use a state directory at a time. Inside Studio's
own process a connected project is *appended* to `sys.path`, so it can never
shadow an installed package, and disconnecting it removes it again. Study scenario selection also derives its config path
and generic `working_directory` from that source, so project-relative data
continues to resolve.

### Optional platform visualizer

A backend can publish a read-only platform viewer without a Studio code change.
Declare it on the backend class and write one factory with the public helpers in
`silisocs.environments.backends.viewer`:

```python
# my_world/app.py
from silisocs.environments.backends.base import BackendApp, VisualizerSpec


class MyWorld(BackendApp):
    visualizer = VisualizerSpec(
        app_factory="my_world.viewer:create_viewer_app",  # Studio mounts it in-process
        env_var="MY_WORLD_DB",  # optional: the standalone server's database variable
        default_port=8100,  # optional: its port (override with SILISOCS_VIEWER_PORT)
    )
```

```python
# my_world/viewer.py
from pathlib import Path

from fastapi import FastAPI

from silisocs.environments.backends.viewer import ViewerSource, build_viewer_app, run_standalone


def create_viewer_app(source: ViewerSource) -> FastAPI:
    store = MyStore(source.require_database(), read_only=True)

    def routes(app: FastAPI) -> None:
        @app.get("/api/stats")
        def stats():  # plain `def`: blocking reads run off Studio's event loop
            return store.stats()

    return build_viewer_app(
        title="My world",
        template_dir=Path(__file__).parent / "templates",  # holds index.html
        register_routes=routes,
        on_close=store.close,
    )


if __name__ == "__main__":  # MY_WORLD_DB=run/my_world.db python -m my_world.viewer
    from my_world.app import MyWorld

    run_standalone(MyWorld.visualizer)
```

The factory receives a `ViewerSource`: the run directory, the game master's name
and backend type, and its recorded database (checked to lie inside the run), so
one viewer instance shows one game master. Studio mounts the app inside its own
process under `/viewers/`, so the Platform tab opens immediately: no subprocess,
no port to allocate, no waiting for a second copy of the web stack to import.
`build_viewer_app` serves `index.html` at `/` plus the shared
`assets/design.css`, `assets/viewer.js`, and `assets/manrope.woff2`. The page must
address them — and its own API (`fetch('api/...')`) — **relatively**, so it
resolves both standalone and under the mount prefix. `viewer.js` provides the
theme bootstrap, the `esc`/`escAttr`/`timeSince`/`viewerIcon` helpers,
`wireActions` click delegation, and the view stack: `showView(name)` activates
`#view-stack > #view-<name>`, `goBack()` returns to the previous pane (or home,
running the reload registered with `setViewHome(fn)`), and `activateNav(el)`
highlights a sidebar `.nav-item`.

A backend with **no database** (an in-memory backend that snapshots its state)
declares `VisualizerSpec(app_factory=..., requires_database=False)` and renders
from `source.run_dir` instead: its checkpoints or event logs, read through
`silisocs.evaluations.run_artifact.load_run(source.run_dir)`. `source.database`
is then `None`; a viewer that does need one calls `source.require_database()`,
which fails with the reason.

`run_standalone(spec)` serves the same factory without Studio: it opens the
database named by `spec.env_var` (the run directory and game master come from
the run manifest beside it; a `requires_database=False` viewer reads
`SILISOCS_VIEWER_RUN_DIR`, plus `SILISOCS_VIEWER_GAME_MASTER` when the run has
several game masters) and listens on `spec.port_env` (default
`SILISOCS_VIEWER_PORT`), else `spec.default_port`, bound to loopback unless
`SILISOCS_VIEWER_HOST` says otherwise. `VisualizerSpec.module` names a
`python -m` server; Studio launches it as a subprocess only for a viewer that
declares no `app_factory`, and the page then polls
`/api/viewers/<run id>/<backend or game master>/status`, which reports `starting` until the port
actually accepts connections and `failed` (with the exit code) if the process
dies.

The visualizer is always read from a backend **class** the operator installed —
a built-in type, or a class discovered in a connected project repository (see
[Trusted project repositories](#trusted-project-repositories)). A run's manifest
only names the backend and its database (which must lie inside the run
directory); a class path it names is imported only when it is one of those
installed classes, and it can never supply the factory or module itself. A shared
or downloaded run directory therefore cannot make Studio import or execute
anything. Declaring `visualizer = VisualizerSpec(...)` on your backend class is
still all a custom viewer needs; its class just has to live in a connected
repository.

The Platform tab shows an embedded viewer in a sandboxed (opaque-origin) iframe:
viewer pages never share Studio's origin or session cookie. Starting a viewer
(`POST /api/viewers/<run id>/<backend>`, token-gated) mints a random capability
and returns its mount URL, `/viewers/<capability>/`. That capability authorizes
read-only `GET`/`HEAD` requests of that one viewer — they are exempt from the
Origin check, since a sandboxed page sends `Origin: null` — and responses allow
cross-origin reads so the page can fetch its own API. A request naming any other
capability is refused before Studio touches the filesystem. Capabilities live in
memory: a restarted Studio mints new ones when the tab is reopened.

A subprocess viewer (no `app_factory`) is a separate, unauthenticated server
bound to `127.0.0.1` on its own port: anyone who can reach that loopback port on
the Studio host can read that run's database. Prefer `app_factory` viewers on a
shared machine.

A backend that has no database or visualizer remains fully usable; the Platform
tab shows a capability-aware empty state.

### Interactive stepping

Choose **Interactive** beside Launch in the scenario editor (or send
`interactive: true` in the launch payload) to run the simulation under
episode-boundary control. Studio injects the runner's
`sim.engine.control` overrides and a `run.control` file path both processes agree
on. An interactive launch stays on the live view (the run holds before episode
0), and both that view and the run page's Watch tab render four controls:

- **Step** — advance exactly one episode, then hold.
- **Play** — run freely to `num_steps`.
- **Pause** — hold at the next episode boundary (an in-flight episode finishes).
- **End run** — stop cleanly after the current episode (writes the final
  checkpoint and manifest).

The buttons `POST /api/jobs/<id>/control`, which writes the run's control file;
the runner's `control_file` controller polls it and gates the loop. The client
derives the absolute target episode from the `step_started` / `step_finished`
events the existing SSE stream already emits, so no new stream is introduced.
An interactive run takes one `--max-concurrent-runs` slot while it runs, and
releases it while **paused** at an episode boundary (a Pause/Step hold, or a
start-paused launch that has not been played): a held run costs no compute, and
counting it would let a paused parent starve the start-paused branches queued
behind it. A study job takes one slot per concurrent replicate. Pressing
**End run** while an interactive run is still queued simply never starts it.
Controls exist only while a job is live: they are not rendered for a job that has
already finished, they disappear when the stream's `done` event arrives, and a
control `POST` against a terminal job is refused with `422` rather than writing to
a control file nobody reads.
Because control acts at boundaries and every paused loop still checkpoints per
step, a paused or ended interactive run is resume-stable. Studio launches remain
backend-neutral: the control channel names no backend action and adds no
scheduler branch — it only decides *whether* the next episode runs.

**Intervene.** Under the control bar, an interactive run has an *Intervene* panel:
pick an intervention kind, edit the YAML skeleton Studio fills in from the kind's
declared keys, and send it (`POST /api/jobs/<id>/intervene`, `{"action": {...}}`
or `{"action_yaml": "..."}`; `GET /api/interventions/templates` lists the
skeletons). Studio refuses an unknown kind or key, or a missing/unknown `gm`,
before anything is sent; the run checks the rest against the live world. A request
sent while the run is held before episode N applies at N when you press Step or
Play; one sent while it runs applies at the next episode boundary. The panel
marks each request *applied* or *rejected* (with the reason) from the run's
`intervention_applied` / `intervention_rejected` events. A rejected request
changes nothing and the run continues. The run page's Overview lists the live
interventions applied and offers **Export as `interventions:` YAML** (`GET
/api/interventions/export?run=<id>`): the configured schedule merged with the
live entries at their exact steps, which reproduces the run. See
[Mid-Run Interventions → Live interventions](configuration.md#live-interventions)
for the runtime contract.

### Checkpoint branches

The run page's **Branch from here** dialog creates an independent child from any
saved checkpoint. The parent can remain paused, continue running, or already be
complete. The HTTP surface separates validation from launch:

- `POST /api/runs/{run_id}/branches/plan` checks the source checkpoint, branch
  mode, and override syntax without launching a process.
- `POST /api/runs/{run_id}/branches` plans the complete batch, then queues one
  or more children. A batch of up to 32 branches is accepted; the checkpoint is
  resolved once, so every sibling starts from the same step even while the
  parent is still writing checkpoints.

Requests use `checkpoint_step`, `mode` (`exact` or `resample`), and Hydra
`overrides`. The launch endpoint also accepts `branches: [...]`, `interactive`,
and `start_paused`. Compatibility is expressed through checkpoint/component
contracts and `BackendApp.supports_checkpoint_branching`, never backend names.

The dialog accepts ordinary Hydra configuration changes rather than a
feature-specific tuning language. Only launcher-owned paths are reserved. The
child is composed normally and, before checkpoint restore, its object roster and
classes, backend types and implementation classes, GM routing identity, and
component states are checked against the checkpoint. Existing component
parameters can change directly; component-class changes are accepted only when
both sides are stateless. This makes new custom configuration branchable without
editing Studio or the branch
planner. This authoritative runtime check happens inside the child process after
normal config composition, and also rejects config that drifted from the parent's
`effective_config.yaml` without a matching override (for example, a scenario file
edited since the parent ran); see
[Independent branches](configuration.md#independent-branches). A branch run's Overview tab shows its parent,
siblings, and current trajectory without scanning unrelated output directories.

### Analysis panels and views

Analysis is artifact-driven. Register a panel with `@register_panel`, a package
entry point, or a configured class path. Views are YAML arrangements of panels
and can ship with a scenario under `conf/views/*.yaml` — including study-scope
views (`scope: study`), which every study declaring that scenario can select
via `?view=<name>` on its page and on `/api/studies/{id}/compare`.

Studio shows a run only the panels its backend can feed: a panel declares the
semantic roles it reads (`Panel.semantics`) and the event streams it needs
(`Panel.requires`), and one that satisfies neither is left out rather than
rendered empty — with a footnote naming what was omitted and why. A view whose
subject panels all fail disappears from the run's navigation, and the scenario
composer applies the same rule to its view builder. See
[Analysis panels](analysis_panels.md) for the contract and a worked example.

A shipped view that does not parse (an unimplemented `layout`, a missing
`scope`, malformed YAML) is not "not found": every surface that resolves it —
the run page, `/api/runs/{id}/views/{name}`, the report export, the study page
and `/api/studies/{id}/compare` — answers `422` with the parser's own message.
It is also dropped from the run page's view navigation rather than 500-ing every
tab, and the Studio server log names the file and the reason each time.

Changing a panel control (an episode slider, an agent picker) refreshes that one
panel in place through `/api/runs/{id}/panels/{name}` and updates the URL, so the
view stays linkable without reloading the page — and without re-fetching the
vendored plot bundles, which are served with long-lived validators. Study pages
share the same machinery: panel controls render there too, `p.<panel>.<param>`
query args drive study panels exactly as run panels, and in-place refresh goes
through `/api/studies/{id}/panels/{name}`.

### Unified exploration

`/explore/run/<run-id>` and `/explore/study/<study-id>` provide one
capability-gated workspace for Pulse, Entities, Events, declared environment
viewers, and study comparison. The initial page reads only the manifest and
capability declarations; event streams are queried only after their scene is
selected. Time, actor, label, tag, entity, event, and comparison selections
live in the URL.

Scenes register through `register_scene`, the `silisocs.scenes` entry-point
group, or an `ExplorationScene` class-path contract. Connected project
repositories statically inventory `Panel` and `ExplorationScene` subclasses
alongside runtime components without importing the repository during scanning.
Studio gates every scene from declared features, never from a backend-name
branch.

### Composer fields

Register a dynamic choice source when a field's options come from runtime
capabilities:

```python
register_choice_provider("my_backend.objects", discover_objects, deferred=True)

Field(
    key="env.backend.params.object_types",
    widget="chips",
    label="Object types",
    group="Backend",
    choices_from="my_backend.objects",
    choices_depend_on=("env.backend.class_path",),
)
```

Deferred providers load after the form shell and rerun only when a declared
dependency changes. A genuinely custom control can use
`widget="class_path:mypkg.MyWidget"`; it implements
`render(field, value, files)`. Unknown YAML keys survive round trips.

`Field`, `FormSchema`, and the `register_*` functions live in
`silisocs.studio.form_schema` (the framework — it imports no engine code); the
shipped scenario schema and its providers live in `silisocs.studio.form_providers`,
document read/write in `silisocs.studio.compose`, and validation plus the scale
estimate in `silisocs.studio.preflight`.

**The components follow the backend.** A composed scenario runs against the
default (social) env group, whose GM components call `SocialBackendApp`-only
methods. Selecting a non-social backend therefore writes an explicit generic
pipeline (`app_initialize`/`app_observation`/`update: none`, plus
`action_mode: generic`) into the scenario's `env.yaml`, with `params: null` on
each slot so the social group's params are replaced rather than merged over.
Selecting a social backend again removes the block. A backend Studio cannot
import is left alone and reported by preflight.

**Several backends.** The Platform group's *Backends* field edits
`env.gm.backends` (each key a backend name, each value its slot: `type`,
`class_path`, `params`, `enabled_actions`). Listing backends writes
`env.gm.backend: null` (and `action_mode: generic` when the draft sets no action
mode of its own), and gives `initialize` /
`observe` / `update` slots that reach every backend: with a social backend among
them, a `compose` whose parts give each social backend the default env group's
own component (its timeline, recommender, follow graph) and every other backend
its own hooks; without one, the backend-neutral defaults. As with a backend-type
edit, only slots the composer wrote (or inherited) change — a per-backend
`compose` is merged by backend name, so what you set on one backend's part
survives adding, removing or retyping another — and emptying the field restores
the single backend. The panel picker offers every panel any listed
backend can feed. Other fields expose the rest of the run surface: action mode
and tool calling, the action prompt, each component role's `params` (compose
`parts`, `flow_action_filters`), seed posts (`sim.initialization.simulation`,
including its `backend`), and the `interventions` schedule. Choosing *Default* in
a dropdown removes the key so the packaged default applies.

Run pages need nothing special: the manifest records each backend of a game
master as `<gm>.<backend>`, so the topology, viewers (one per backend database)
and branching work per backend, and analysis filters offer backend names when
two backends share a type.

**Scenario shapes.** The composer lists and edits both scenario layouts: the
default-variant shape (`world/default.yaml`, flat `env.yaml`, …) and
config-group variants named after the scenario (`world/resource_market.yaml`,
selected with `world=resource_market`). Editing a variant scenario writes back to
its own group file rather than creating a second option in the same group.

### Complete Studio pages

Installed packages can add navigation surfaces through the
`silisocs.studio_pages` entry-point group. The entry point returns a
`StudioPage(name, label, href, router)`. Settings inventories discovered pages,
panels, views, form schemas, and choice/preview providers.

A page's router reaches Studio's shared state exactly the way the built-in
routers do — through the accessor, never through a module-level singleton:

```python
from fastapi import APIRouter, Request

from silisocs.studio.state import studio_state

router = APIRouter()

@router.get("/my-page")
def my_page(request: Request):
    state = studio_state(request)          # a frozen StudioState
    return state.templates.TemplateResponse(request, "...", {"runs": state.scenarios.list()})
```

`studio_state(request)` returns the frozen `StudioState` stored as
`request.app.state.studio`, carrying `output_root`, `repo_root`, `studio_state`,
`jobs`, `workspace`, `scenarios`, `studies`, `plugin_pages`, `templates`,
`warmup`, `assets`, and `viewers`. The individual flat `app.state.*` attributes
an earlier Studio exposed (`app.state.output_root`, `app.state.jobs`, …) are
gone: one typed record means a mistyped name is a type error rather than an
`AttributeError` at request time, and one process can host several Studio apps
with different roots.

## URLs and API

Every workflow object has a stable URL:

- `/scenarios/<name>`
- `/runs/<run-id>?tab=analyze&view=network`
- `/explore/run/<run-id>?lens=events&tag=create`
- `/studies/<id>?tab=board`
- `/explore/study/<id>?lens=compare&compare=condition`
- `/live?job=<job-id>`

The control plane exposes launch, stop, study, and viewer operations under
`/api`. Job liveness uses server-sent events at `/api/jobs/<id>/stream`; panel
refreshes are invalidated by artifact stream rather than backend type.
`GET /api/ready` reports warm-up state as `{"ready": <bool>, "phase": <text>}`
(see [Startup](#startup)).

### Concurrent editing

Scenario documents and `study.yaml` carry a **fingerprint** — the sha256 of
their raw bytes on disk — returned with every load (`fingerprints` per scenario
file, `fingerprint` for a study). `POST /api/scenarios` and
`POST /api/studies/<id>` echo the fingerprint the edit was based on; the server
recomputes it before writing and answers `409` when it no longer matches, with
`{"error", "file", "fingerprint", "diff"}` — the current fingerprint plus a
compact unified diff against the client's `baselines`/`baseline` text when it
sends one, or against the submitted text otherwise. Nothing is written on a
conflict, not even the documents that did not diverge. The Studio editors always
send the fingerprint and offer the two honest ways out (reload their version, or
overwrite with the fingerprint the conflict reported); a request that omits it
— an older client, a script, `curl` — keeps the plain overwrite behaviour. This
is a conflict *check*, not a lock: it reports divergence, it does not serialize
writers.

**Comment preservation.** A raw-text edit is written byte for byte: the YAML
mirror's documents and `study.yaml` keep their comments, key order, and blank
lines exactly as authored (a scenario document missing its `# @package`
directive gains one, and that is the only change a save makes). A **form** edit
is composed by re-serializing the document, which keeps every key — including
ones Studio does not model — but not the comments inside it; only the leading
comment block (where the Hydra directives live) is carried over. Edit a
commented document through its YAML mirror, not the form, when the comments
matter.

## Startup

Two pieces of first-launch work used to sit in front of the first page render,
which is invisible on a local disk and takes a minute or more when the
workspace or the environment lives on a networked filesystem:

- **The composer's preflight layer** (`silisocs.studio.preflight`), which imports
  the engine — roughly 110 modules, the largest block of module loads at startup
  — because it reads its scale estimate off the real turn/participation
  policies. Only the one handler that answers `/api/preflight` imports it, so
  binding the server no longer pays for it. Backend action config (aliases,
  enabled / excluded actions) is checked by the runtime's own setters on an
  unconstructed backend, so preflight and the run refuse the same things. The rest of the composer
  (`form_schema`, `form_providers`, `compose`) costs nothing to import and is
  imported by the routers directly.
- **Extension indexing** (`WorkspaceCatalog.extension_catalog`), which reads
  every project module in every connected repository to classify the
  implementations the composer offers.

Both now run on a background warm-up thread started when the app is created, so
the server answers as soon as it binds. The warm-up first imports installed
`silisocs.plugins` entry points (`silisocs.runtime.plugins.load_plugins`), so the
panels, event semantics, providers and evaluator presets a plugin registers
appear in Studio exactly as they do in a run; a broken plugin warns and is
skipped. Known limitation: API requests are not held during warm-up, so one that
arrives before the plugins finish importing (the first second or so after
startup) may not yet see a plugin's registrations; reload once `/api/ready`
reports ready. While the warm-up is in flight, browser
navigations (`GET` requests that accept `text/html`, outside `/api`) get a
self-contained warming screen that shows the current phase, polls `/api/ready`,
and reloads when it turns ready. Everything else is served normally: API
clients, static assets, and `/api/ready` itself are never held. A workspace
small enough to index within a short grace period never shows the screen at
all.

The warming screen is served *behind* the authorization middleware, so an
unauthorized request is answered with `401` whether Studio is warm or not.

## Templates and client assets

Studio's pages are Jinja templates under `silisocs/studio/templates/`; its
client code is plain classic scripts under `silisocs/studio/static/`, served
(and ETag-cached, read once at startup) from `/assets/<name>`. Every `.js` file
in `static/` is published automatically, so adding a module is one file. The
PanelOutput renderers and chart runtimes are not Studio's: they live in the
analysis layer (`silisocs/analysis/assets/` — the `_output.html` macro,
`panels.js`, and the vendored Plotly/Cytoscape bundles), which Studio serves
and the static report (`silisocs-report`) inlines, so both surfaces render one
implementation.

A template contains **no JavaScript**. It carries one JSON data island plus the
page modules it needs — one for most pages, two for the composer pages, which
add the shared `composer.js` alongside `scenario.js` / `study.js`.

```html
<script type="application/json" id="studio-page-data">{{ {
  'page': 'run', 'viewerApi': '/api/viewers/' ~ record.id,
  'paletteCommands': [...],
}|tojson }}</script>
<script src="/assets/runs.js"></script>
```

`|tojson` escapes `<`, `>`, `&` and `'`, so run data can never close the island
or inject markup; the module reads it with `studioPageData()`. Every URL a
module calls is built by the server and passed through the island — the client
never reconstructs a route from an id.

| Asset | Loaded by | Owns |
|-------|-----------|------|
| `boot.js` | every page (`<head>`) | theme before first paint, palette-command queue, `studioPageData()` |
| `panels.js` | every page (`<head>`) | the one **client** panel renderer + hydration of server-rendered figures/networks |
| `studio.js` | every page (`<head>`) | shell: `apiFetch`/`apiError`/`withBusy`, viewer-iframe sandboxing, theme toggle, toasts, command palette, repositories/settings, home observatory |
| `runs.js` | run archive, run page, live page | platform viewer, process log, Watch stream, interactive run control |
| `composer.js` | scenario composer, study page | the half both editors are the same program in: dirty state + unload guard, the compose round trip, the optimistic save/409-conflict flow |
| `scenario.js` | scenario composer | form ⇄ YAML mirror, deferred choices, preflight, launch, history |
| `study.js` | study page | study composer, live board refresh |
| `explore.js` | all three Explore surfaces | run explore, study explore, run comparison |

The three shared assets load blocking in `<head>` and defer all DOM work to
`DOMContentLoaded`; page modules load where their markup ends. That order is
what lets a page module's first response already reach `notify()` and
`renderPanel()`.

**Nothing fails quietly.** Every call goes through `apiFetch(url, options)`,
which turns a non-ok response into a danger toast carrying the server's own
`detail` and returns `null` so the caller stops rather than continuing on a body
it never received. The API always answers `{"detail": ...}`, unhandled errors
included — a global handler logs the traceback server-side and answers with the
exception TYPE plus a pointer to that log, in the same envelope, instead of a
bare "Internal Server Error" (the message itself can carry host paths and config
values, so it stays in the log). Danger toasts persist until dismissed (success
toasts still fade), a panel that cannot refresh says so in place of its previous
render rather than leaving a stale chart looking fresh, and
Save/Preflight/Launch hold their button (`withBusy`: disabled + `aria-busy`) for
the round trip. Saves are the one deliberate exception to `apiFetch`: a 409 is
the conflict dialog, not a toast.

A **panel** 409 is not a failure either. The Watch tab renders a placeholder for
a panel skipped only because an event stream is not yet recorded, and refreshes
it when that stream grows; a panel needing two streams answers 409 until the
second one lands. `refreshPanel` renders that 409's reason as the same
awaiting-style note rather than an error, so the placeholder keeps saying what
it is waiting for and stays refreshable.

Page-level palette entries are declared as `paletteCommands` **data** in the
island (an `action` names a global on the page's module), so their labels stay
in the server-rendered HTML.

Because none of that executes during an HTTP test, a dropped script tag or a
syntax error in one module would leave the API suite green. `tests/e2e/test_studio_browser_smoke.py`
is the guard: it serves Studio over a throwaway offline workspace and drives a
real Chromium from home through the scenario editor, a launched run, and the
run page's tabs, failing on any `console.error` or uncaught page error. It
**skips** unless `SILISOCS_SMOKE_CHROME`/`CHROME` (or `demo/chrome-wrapper.sh`)
names a working browser — `demo/README.md` in the repository covers how to run
it locally.

## Access control

Launching a run executes code, so Studio trusts no request for where it comes
from — on a shared machine every other user is "localhost" too.

- **A token on every request.** `silisocs-studio` uses `STUDIO_AUTH_TOKEN` when
  set, otherwise generates a random token at startup, and prints the tokenized
  URL (`http://127.0.0.1:8765/?token=…`). Opening it trades the token for an
  httponly session cookie (named per port, `studio_token_<port>`, so two Studios
  on one host never clobber each other) and redirects to the same URL without
  the token, so the secret never lands in history or copied links. Scripts send
  `Authorization: Bearer <token>` instead. Launched runs never inherit
  `STUDIO_AUTH_TOKEN`. Programmatic `create_app()` callers
  pass `auth_token=` or read the generated one from `app.state.studio.auth_token`.
- **A Host allowlist.** Studio answers only to `localhost`, `127.0.0.1`, `::1`,
  the `--host` it was bound to (plus the machine's own names when bound to
  `0.0.0.0`/`::`), and any `--allow-host <name>`; other `Host` headers get `400`
  (naming the `--allow-host` to add).
  This is what defeats DNS rebinding, where a hostile page re-points its own name
  at `127.0.0.1` to look same-origin.
- **Same-origin only.** A request whose `Origin` is not Studio's own
  (another site, or another port on this machine) gets `403`.

For a shared lab host:

```sh
export STUDIO_AUTH_TOKEN="$(openssl rand -hex 24)"
silisocs-studio --host 0.0.0.0 --port 8765 --allow-host lab.example.org
```

Put TLS and identity at the reverse proxy (add its public name with
`--allow-host`). Studio deliberately does not add an account or tenancy model.

## Visual consistency

`silisocs.design` owns light/dark tokens, bundled typography, generated CSS,
shared viewer icons, and the canonical Plotly and Matplotlib styling. Static
reports embed the same font and variables, while backend viewers consume the
shared design assets without inheriting backend-specific behavior. New charts
should return Plotly JSON through the panel contract so the template is applied
consistently by the renderer.

The visual source and reference images are documented in
[`docs/design/README.md`](design/README.md).

/* Run surfaces: the run archive, the run detail page (platform viewer, process
 * log, Watch ribbon) and the live job page — plus the interactive run-control
 * bar the last two share.
 *
 * They live together because they are one story (launch -> watch -> inspect)
 * and share the log renderer, the SSE plumbing and the control bar. Every URL
 * this file calls comes from the page's data island: the server owns route
 * construction, the client owns behaviour. */

/* ---- run archive: pick two runs, compare them ---------------------------- */
function initRunsArchive() {
  const archive = document.querySelector("[data-archive]");
  if (!archive) return;
  const open = document.querySelector("[data-compare-open]");
  const count = document.querySelector("[data-compare-n]");
  const selected = () => [...archive.querySelectorAll(".run-check:checked")].map(box => box.value);
  archive.addEventListener("change", () => {
    const ids = selected();
    count.textContent = ids.length;
    open.hidden = ids.length < 2;
  });
  open.addEventListener("click", () => {
    const ids = selected();
    if (ids.length >= 2) location.href = "/explore/compare?" + ids.map(id => "runs=" + encodeURIComponent(id)).join("&");
  });
}

/* ---- process log --------------------------------------------------------- */
function logSeverity(line) {
  if (/\b(error|exception|traceback|critical|fatal)\b/i.test(line)) return "error";
  if (/\b(warn|warning)\b/i.test(line)) return "warning";
  if (/\b(debug|trace)\b/i.test(line)) return "debug";
  return "info";
}
// One log view, two hosts: the run page's #run-log and the live page's #live-log.
function logView(rootId, followId) {
  const root = document.getElementById(rootId);
  const follow = () => document.getElementById(followId)?.checked;
  return {
    root,
    append(line) {
      if (!root) return;
      root.querySelector(".muted")?.remove();
      const row = document.createElement("span");
      row.className = `log-${logSeverity(line)}`;
      row.textContent = line;
      root.append(row);
      if (follow()) root.scrollTop = root.scrollHeight;
    },
    // Server-rendered history arrives unclassified; colour it and jump to the end.
    hydrate() {
      if (!root) return;
      root.querySelectorAll("span:not(.muted)").forEach(row => {
        row.className = `log-${logSeverity(row.textContent)}`;
      });
      if (follow()) root.scrollTop = root.scrollHeight;
    },
  };
}

/* ---- interactive run control (Step / Play / Pause / End run) -------------
 * Episode-boundary control. The SSE stream already reports step boundaries;
 * the client tracks them to translate Step/Play/Pause into an absolute target
 * (first episode to hold before) the server writes to the run's control file. */
/* ---- live interventions (the Intervene panel under the control bar) -------
 * One action per request; the run applies it at its next step boundary and
 * reports intervention_applied / intervention_rejected on the same stream. */
function initIntervene(url, events) {
  const kind = document.getElementById("intervene-kind");
  const editor = document.getElementById("intervene-action");
  const log = document.getElementById("intervene-log");
  if (!kind || !editor || !log) return;
  // Flat YAML for a skeleton: each value as JSON, which YAML reads as-is.
  const asYaml = action => Object.entries(action)
    .map(([key, value]) => `${key}: ${value === null || value === undefined ? "" : JSON.stringify(value)}`)
    .join("\n");
  let templates = {};
  const fill = () => {
    const entry = templates[kind.value] || {};
    editor.value = asYaml(entry.action || {kind: kind.value});
    kind.title = entry.summary || "";
  };
  fetch("/api/interventions/templates").then(response => response.ok ? response.json() : {}).then(found => {
    templates = found || {};
    for (const name of Object.keys(templates).sort()) {
      const option = document.createElement("option");
      option.value = name;
      option.textContent = templates[name].persistent ? `${name} (persistent)` : name;
      kind.append(option);
    }
    fill();
  });
  kind.addEventListener("change", fill);
  const entries = new Map();
  const note = (id, text, status) => {
    let item = entries.get(id);
    if (!item) {
      item = document.createElement("li");
      entries.set(id, item);
      log.prepend(item);
    }
    item.className = `intervene-${status}`;
    item.textContent = text;
  };
  window.ctlIntervene = button => withBusy(button, async () => {
    const response = await apiFetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action_yaml: editor.value}),
    });
    if (!response) return;
    const result = await response.json();
    const when = typeof result.applies_at === "number" ? `episode ${result.applies_at + 1}` : result.applies_at;
    note(result.request.id, `${kind.value}: queued for ${when}`, "pending");
  });
  events.addEventListener("intervention_applied", event => {
    const row = JSON.parse(event.data);
    note(row.id, `${row.action_kind}: applied at episode ${row.step + 1}`, "applied");
  });
  events.addEventListener("intervention_rejected", event => {
    const row = JSON.parse(event.data);
    note(row.id, `${row.action_kind || "intervention"}: rejected — ${row.reason}`, "rejected");
  });
}

function initRunControl({url, interveneUrl = null, initialEpisode = -1}, events) {
  if (interveneUrl) initIntervene(interveneUrl, events);
  let started = initialEpisode;
  let finished = initialEpisode;
  const state = document.getElementById("control-state");
  const done = () => finished + 1;
  const inFlight = () => started > finished;
  const render = () => {
    if (state) state.textContent = inFlight() ? `running episode ${started + 1}` : `paused · ${done()} done`;
  };
  // Through apiFetch: a rejected command (401 without a token, 422 on a job
  // that already ended) used to be a button that simply did nothing.
  const send = body =>
    apiFetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  window.ctlStep = () => send({target: done() + 1});
  window.ctlPlay = () => send({target: null});
  window.ctlPause = () => send({target: inFlight() ? started + 1 : done()});
  window.ctlStop = () => send({stopped: true});
  events.addEventListener("step_started", event => {
    started = Math.max(started, JSON.parse(event.data).step);
    render();
  });
  events.addEventListener("step_finished", event => {
    finished = Math.max(finished, JSON.parse(event.data).step);
    render();
  });
  // A finished job's control file is dead — remove the bar rather than leave
  // clickable controls that silently do nothing.
  events.addEventListener("done", () => {
    document.querySelector(".control-bar")?.remove();
    document.querySelector(".intervene-panel")?.remove();
  });
  render();
}

/* ---- run page: platform viewer ------------------------------------------- */
function initPlatformTab(data) {
  const platformEmpty = () => document.getElementById("platform-empty");
  function showViewer(url, {embedded = false} = {}) {
    const frame = document.getElementById("platform-frame");
    const target = new URL(url, location.origin);
    target.searchParams.set("theme", document.documentElement.dataset.theme);
    platformEmpty().classList.add("hidden");
    sandboxViewerFrame(frame, embedded);
    frame.src = target;
    frame.classList.remove("hidden");
  }
  function viewerFailed(backend, detail) {
    const empty = platformEmpty();
    empty.classList.remove("skeleton", "loading", "hidden");
    empty.removeAttribute("aria-busy");
    empty.replaceChildren();
    const title = document.createElement("b");
    title.textContent = "Viewer did not start";
    const note = document.createElement("p");
    note.textContent = detail;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "button";
    retry.textContent = "Retry";
    retry.onclick = () => startViewer(backend);
    empty.append(title, note, retry);
  }
  // The startup poll itself is the shell's awaitViewerUrl; this panel owns only
  // how the wait and its failure are shown.
  const showStartupProgress = seconds =>
    platformEmpty().replaceChildren(
      Object.assign(document.createElement("b"), {textContent: "Starting viewer"}),
      Object.assign(document.createElement("p"), {
        textContent: `Waiting for the viewer server — ${seconds}s elapsed.`,
      })
    );
  window.startViewer = async backend => {
    const empty = platformEmpty();
    empty.classList.remove("hidden");
    empty.classList.add("skeleton", "loading");
    empty.setAttribute("aria-busy", "true");
    const response = await fetch(`${data.viewerApi}/${encodeURIComponent(backend)}`, {method: "POST"});
    if (!response.ok) {
      // Reported in the panel that owns Retry, not as a toast that outlives it.
      viewerFailed(backend, await apiError(response));
      return;
    }
    const result = await response.json();
    // Embedded viewers are mounted inside Studio — already serving, nothing to await.
    if (result.mode === "embedded") {
      showViewer(result.url, {embedded: true});
      return;
    }
    try {
      showViewer(await awaitViewerUrl(result.status_url, {onWaiting: showStartupProgress}));
    } catch (error) {
      viewerFailed(backend, error.message);
    }
  };
  if (data.autoStartViewer) startViewer(data.autoStartViewer);
}

/* ---- run page: Watch ribbon --------------------------------------------- */
function initWatchStream(data, log) {
  const watch = data.watch;
  const events = new EventSource(watch.stream);
  const updateElapsed = () => {
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - watch.started));
    document.getElementById("watch-elapsed").textContent =
      `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} elapsed`;
  };
  // Growth can arrive every poll; refresh the panels that read a stream at most
  // this often, so a long run is not re-parsed on every appended row.
  const stale = new Set();
  let refreshTimer = null;
  const scheduleRefresh = stream => {
    stale.add(stream);
    refreshTimer ??= setTimeout(() => {
      refreshTimer = null;
      for (const name of stale) document.querySelectorAll(`[data-requires*="${name}_events"]`).forEach(refreshPanel);
      stale.clear();
    }, 3000);
  };
  updateElapsed();
  const clock = setInterval(updateElapsed, 1000);
  // Every label below is worded by the server (the same functions that render
  // the ribbon), so the page and the stream never disagree.
  const label = (id, event) => {
    document.getElementById(id).textContent = JSON.parse(event.data).label;
  };
  events.addEventListener("log_line", event => log.append(JSON.parse(event.data).line || ""));
  events.addEventListener("artifact_grown", event => {
    const payload = JSON.parse(event.data);
    if (payload.stream === "action") label("watch-actions", event);
    scheduleRefresh(payload.stream);
  });
  events.addEventListener("step_started", event => label("watch-step", event));
  events.addEventListener("step_finished", event => label("watch-step", event));
  events.addEventListener("status_changed", event => {
    document.getElementById("watch-status").textContent = JSON.parse(event.data).status;
  });
  events.addEventListener("done", () => {
    clearInterval(clock);
    events.close();
    // The final manifest (status, usage) is rendered by the server.
    setTimeout(() => location.reload(), 700);
  });
  window.stopWatchJob = () => apiFetch(watch.stopUrl, {method: "POST"});
  return events;
}

/* ---- checkpoint branching ---------------------------------------------- */
function initRunBranching(data) {
  if (!data.branch) return;
  const dialog = document.getElementById("branch-run-dialog");
  const checkpointInput = document.getElementById("branch-checkpoint");
  const totalInput = document.getElementById("branch-num-steps");
  const syncMinimum = () => {
    const minimum = Number(checkpointInput.value) + 1;
    totalInput.min = minimum;
    if (Number(totalInput.value) < minimum) totalInput.value = minimum;
  };
  checkpointInput.addEventListener("change", syncMinimum);
  syncMinimum();
  window.openBranchDialog = () => dialog?.showModal();
  window.createRunBranch = event => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("[data-branch-submit]");
    return withBusy(button, async () => {
      const checkpoint = Number(document.getElementById("branch-checkpoint").value);
      const total = Number(document.getElementById("branch-num-steps").value);
      const extra = document.getElementById("branch-overrides").value
        .split("\n").map(line => line.trim()).filter(Boolean);
      const response = await apiFetch(data.branch.url, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          checkpoint_step: checkpoint,
          name: document.getElementById("branch-name").value,
          mode: document.getElementById("branch-mode").value,
          overrides: [`num_steps=${total}`, ...extra],
          interactive: true,
          start_paused: document.getElementById("branch-start-paused").checked,
        }),
      });
      if (!response) return;
      const result = await response.json();
      const job = result.items?.[0];
      if (job) location.href = `/live?job=${encodeURIComponent(job.id)}&autowatch=1`;
    });
  };
}

function initRunPage(data) {
  initRunBranching(data);
  if (data.tab === "platform") initPlatformTab(data);
  const log = logView("run-log", "logs-follow");
  if (data.wireLog) log.hydrate();
  let events = null;
  if (data.watch) events = initWatchStream(data, log);
  if (data.control && events) initRunControl(data.control, events);
  // The Logs tab of a running job tails process output live (the Watch tab's
  // stream carries much more; this one wires only log lines).
  if (data.logStream && !events) {
    const tail = new EventSource(data.logStream);
    tail.addEventListener("log_line", event => log.append(JSON.parse(event.data).line || ""));
    tail.addEventListener("done", () => tail.close());
  }
}

/* ---- live job page ------------------------------------------------------- */
function initLivePage(data) {
  const log = logView("live-log", "live-follow");
  log.hydrate();
  const autoWatch = new URL(location).searchParams.has("autowatch");
  const events = new EventSource(data.stream);
  events.addEventListener("log_line", event => log.append(JSON.parse(event.data).line || ""));
  events.addEventListener("status_changed", event => {
    document.getElementById("job-status").textContent = JSON.parse(event.data).status;
  });
  // The job API names the run once its manifest exists; ask until it does,
  // then offer (or take) the handoff to the run page.
  let runHref = null;
  async function attachRun() {
    if (runHref) return;
    const job = await (await fetch(data.jobApi)).json();
    if (!job.run_id) return;
    runHref = `/runs/${job.run_id}?tab=watch&view=overview`;
    const link = document.getElementById("run-link");
    link.href = runHref;
    link.classList.remove("hidden");
    if (autoWatch) location.replace(runHref);
  }
  events.addEventListener("output_discovered", attachRun);
  events.addEventListener("artifact_grown", attachRun);
  events.addEventListener("done", () => {
    events.close();
    attachRun().then(() => setTimeout(() => location.reload(), 700));
  });
  attachRun();
  window.stopJob = () => apiFetch(data.stopUrl, {method: "POST"});
  if (data.control) initRunControl(data.control, events);
}

const runsPageData = studioPageData();
initRunsArchive();
if (runsPageData.page === "run") initRunPage(runsPageData);
if (runsPageData.page === "live") initLivePage(runsPageData);

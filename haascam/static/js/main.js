// Boot, URL hash, polling, top bar, tabs, status strip and the actions panels call.
// Deep links: #job=<id>&tab=<tab> plus optional line, program, feature, findings=1, tools=<id|1>, scrub=0..1

import { api } from "./api.js";
import { h, append, clear, count, tierBadge, state as stateTag } from "./dom.js";
import {
  state, set, subscribe, resetJobState, isRunning, opsDirty, settingsDirty, findingCounts, exportBlock,
  toolByNumber, programKey,
} from "./store.js";
import { createViewerUI } from "./viewer_ui.js";
import { createEmpty } from "./panels/empty.js";
import { createPartPanel } from "./panels/part.js";
import { createFeaturesPanel } from "./panels/features.js";
import { createOperationsPanel } from "./panels/operations.js";
import { createSetupPanel, renderPrintSheet } from "./panels/setup.js";
import { createGcodePanel } from "./panels/gcode.js";
import { createRunlogPanel, statusTag } from "./panels/runlog.js";
import { createDrawer } from "./panels/findings.js";
import { createAsk } from "./panels/ask.js";
import { createToolsDialog } from "./tools_dialog.js";
import { initTheme } from "./theme.js";
import { createGuides } from "./guides.js";

const TABS = [
  ["part", "1 Part"], ["features", "2 Features"], ["operations", "3 Operations"],
  ["setup", "4 Tool setup"], ["gcode", "5 G-code"], ["log", "6 Run log"],
];
const POLL_MS = 700;
const $ = (id) => document.getElementById(id);

initTheme($("theme-toggle"));

// ---------------- header overflow menu ----------------

const topbar = document.querySelector(".topbar");
const menuButton = $("topbar-more");
const topbarMenu = $("topbar-menu");
let menuOpen = false;

function setMenu(open, { returnFocus = false } = {}) {
  if (!menuButton || !topbarMenu || menuOpen === open) return;
  menuOpen = open;
  topbar?.classList.toggle("is-menu-open", open);
  menuButton.setAttribute("aria-expanded", String(open));
  if (open) {
    topbarMenu.querySelector("button:not(:disabled)")?.focus({ preventScroll: true });
  } else if (returnFocus) {
    const active = document.activeElement;
    if (!active || active === document.body || active === menuButton || topbarMenu.contains(active)) {
      menuButton.focus({ preventScroll: true });
    }
  }
}

menuButton?.addEventListener("click", () => setMenu(!menuOpen));
topbarMenu?.addEventListener("click", (e) => {
  if (menuOpen && e.target.closest("button")) setMenu(false, { returnFocus: true });
});
document.addEventListener("keydown", (e) => {
  if (!menuOpen || e.key !== "Escape") return;
  e.preventDefault();
  setMenu(false, { returnFocus: true });
});
document.addEventListener("pointerdown", (e) => {
  if (!menuOpen) return;
  if (topbarMenu.contains(e.target) || menuButton.contains(e.target)) return;
  setMenu(false, { returnFocus: true });
});
window.matchMedia?.("(min-width: 861px)").addEventListener?.("change", (e) => {
  if (e.matches) setMenu(false);
});

const actions = {};
const ctx = { actions };
let panels = null;

const viewerUI = createViewerUI($("viewer"), { toolByNumber, onLine: (line) => panels.gcode.follow(line) });
ctx.viewerUI = viewerUI;
document.addEventListener("haascam:theme", () => {
  if (viewerUI.viewer?.ok) viewerUI.viewer.retheme();
});

panels = {
  part: createPartPanel(ctx),
  features: createFeaturesPanel(ctx),
  operations: createOperationsPanel(ctx),
  setup: createSetupPanel(ctx),
  gcode: createGcodePanel(ctx),
  log: createRunlogPanel(ctx),
};
const empty = createEmpty(ctx, $("empty"));
const drawer = createDrawer(ctx, $("findings"));
const ask = createAsk($("ask"));
const toolsDialog = createToolsDialog($("tools-dialog"), {
  onChanged: () => {
    set();
    if (state.jobId) refresh(); // the server flags tools-changed on jobs planned with the old library
  },
});
const guides = createGuides($("guides"), { button: $("open-guides"), getJob: () => state.job });

// ---------------- tabs ----------------

const tabButtons = new Map();
for (const [key, title] of TABS) {
  const [num, ...rest] = title.split(" ");
  const button = h("button", { type: "button", role: "tab", id: `tab-${key}`, "aria-controls": "panel", onclick: () => actions.setTab(key) },
    h("span", { class: "step-n" }, num), " ", h("span", { class: "step-name" }, rest.join(" ")));
  tabButtons.set(key, button);
  $("tabs").append(button);
}
$("tabs").addEventListener("keydown", (e) => {
  const i = TABS.findIndex(([k]) => k === state.tab);
  const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: TABS.length - 1 }[e.key];
  if (to === undefined) return;
  e.preventDefault();
  const key = TABS[(to + TABS.length) % TABS.length][0];
  actions.setTab(key);
  tabButtons.get(key).focus();
});

// ---------------- status strip ----------------

const findingsButton = h("button", { type: "button", class: "findings-button", "aria-controls": "findings", onclick: () => actions.toggleFindings(!state.findingsOpen) });
const modeSelect = h("select", { "aria-label": "What to export", onchange: () => { state.exportMode = modeSelect.value; } },
  h("option", { value: "combined" }, "Combined program"),
  h("option", { value: "per_tool" }, "One file per tool"));
const exportButton = h("button", { type: "button", class: "primary", "aria-describedby": "export-reason", onclick: () => actions.exportJob(state.exportMode) }, "Export");
const exportReason = h("p", { id: "export-reason", class: "export-reason" });
$("status-strip").append(findingsButton, h("div", { class: "export" }, modeSelect, exportButton), exportReason);
$("status-strip").prepend($("ask")); // one docked bar: Ask and the findings/export row

// Steps that are honestly finished, from the job's own state.
function tabDone(key, job) {
  if (!job) return false;
  if (key === "part") return !!job.part && job.status !== "analyzing";
  if (key === "gcode") return job.status === "ready" && !!job.programs && !!job.validation
    && !(job.findings || []).some((f) => f.code === "tools-changed");
  return false;
}
const DONE_TITLE = { part: "Part analysed", gcode: "G-code generated" };

// ---------------- rendering ----------------

let jobsSignature = "";
let progressSignature = "";
let lastPanelTab = null;
let enterTimer = 0;

function renderTopbar() {
  const status = $("ai-status");
  const health = state.health;
  let next = ["", ""];
  if (state.healthError) next = ["down", "Server unreachable"];
  else if (health) next = health.ai_available ? ["on", "Claude connected"] : ["off", "Rules only, no AI calls"];
  if (status.dataset.state !== next[0]) {
    status.dataset.state = next[0];
    clear(status);
    if (next[0] === "down") status.append(stateTag("error", next[1]));
    else status.append(next[1]);
  }
  const models = health?.models;
  status.title = state.healthError || [health?.ai_detail, health?.ai_available && models ? `${models.sonnet}, ${models.haiku}` : ""].filter(Boolean).join(" ");

  $("current-file").textContent = state.job?.filename || "";
  const known = state.jobs.some((j) => j.id === state.jobId);
  const signature = JSON.stringify([state.jobs, state.jobId, state.job?.filename]);
  const select = $("job-select");
  if (signature !== jobsSignature && document.activeElement !== select) {
    jobsSignature = signature;
    const options = [h("option", { value: "" }, state.jobs.length ? "Recent jobs" : "No recent jobs")];
    if (state.jobId && !known) options.push(h("option", { value: state.jobId }, state.job?.filename || state.jobId));
    options.push(...state.jobs.map((j) => h("option", { value: j.id }, `${j.filename} (${j.status}, ${shortTime(j.created_at)})`)));
    clear(select).append(...options);
  }
  if (document.activeElement !== select) select.value = state.jobId || "";
}

function shortTime(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function renderProgress() {
  const box = $("progress");
  const job = state.job;
  const running = isRunning();
  const failed = job?.status === "failed";
  box.hidden = !running && !failed;
  if (box.hidden) {
    progressSignature = "";
    return;
  }
  const signature = JSON.stringify([job.status, job.error, job.log]);
  if (signature === progressSignature) return;
  progressSignature = signature;
  clear(box);
  if (failed) {
    box.append(h("p", null, stateTag("error", "This job failed")), h("p", null, job.error || "No reason was given."));
    return;
  }
  const log = job.log || [];
  box.append(
    h("p", null, stateTag("running", job.status === "analyzing" ? "Analyzing the part" : "Generating G-code")),
    h("ol", null, log.slice(-6).map((t) => h("li", null,
      statusTag(t.status), tierBadge(t.tier), h("span", null, `${t.agent}: ${t.task.replace(/_/g, " ")}`)))));
}

function renderStrip() {
  const job = state.job;
  const c = findingCounts(job);
  clear(findingsButton);
  if (!job) return;
  append(findingsButton, [
    c.errors || c.warnings
      ? [stateTag(c.errors ? "error" : "ok", count(c.errors, "error")),
        stateTag(c.warnings ? "warning" : "ok", count(c.warnings, "warning")),
        c.unacked ? h("span", { class: "muted" }, `${c.unacked} to acknowledge`) : null].filter(Boolean)
      : stateTag(job.programs ? "ok" : "info", job.programs ? "No errors or warnings" : "No errors or warnings yet")]);
  findingsButton.setAttribute("aria-expanded", String(state.findingsOpen));
  findingsButton.title = "Show findings and safety checks";
  const block = exportBlock();
  exportButton.disabled = !!block || state.busy;
  modeSelect.value = state.exportMode;
  exportReason.textContent = block ? `Export blocked. ${block}` : "Ready to export.";
}

const keepEdits = (e) => e.preventDefault();

function loadingPanel() {
  const status = h("p", { class: "loading-status", role: "status" }, "Loading job...");
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  const skeleton = h("div", { class: "skeleton", "aria-hidden": "true" },
    h("div", { class: "skeleton-row" }, line("head")),
    h("div", { class: "skeleton-row" }, line("wide"), line("mid")),
    h("div", { class: "skeleton-row" }, line("mid"), line("narrow")),
    h("div", { class: "skeleton-row" }, line("wide"), line("short")));
  return h("div", { class: "loading" }, status, skeleton);
}

function render() {
  // ask before leaving only while there is something to lose
  if (opsDirty() || settingsDirty()) window.addEventListener("beforeunload", keepEdits);
  else window.removeEventListener("beforeunload", keepEdits);
  const open = !!state.jobId;
  $("empty").hidden = open;
  $("workspace").hidden = !open;
  renderTopbar();
  guides.update();
  if (!open) {
    lastPanelTab = null;
    empty.update();
    return;
  }
  for (const [key, button] of tabButtons) {
    const on = key === state.tab;
    button.setAttribute("aria-selected", String(on));
    button.tabIndex = on ? 0 : -1;
    const done = tabDone(key, state.job);
    button.classList.toggle("is-done", done);
    if (done) button.title = DONE_TITLE[key];
    else button.removeAttribute("title");
  }
  const panel = $("panel");
  const view = panels[state.tab];
  const swapped = panel.firstChild !== view.el;
  if (swapped) {
    panel.replaceChildren(view.el);
    panel.setAttribute("aria-labelledby", `tab-${state.tab}`);
    panel.dataset.tab = state.tab;
    panel.scrollTop = 0;
    if (lastPanelTab !== null && lastPanelTab !== state.tab) {
      // entry motion once per tab change, never on a poll re-render
      panel.dataset.enter = "";
      clearTimeout(enterTimer);
      enterTimer = setTimeout(() => { delete panel.dataset.enter; }, 340);
    }
    if (lastPanelTab !== state.tab) { // on phones the step bar scrolls sideways: show the current step
      const bar = $("tabs"), tab = tabButtons.get(state.tab);
      if (tab) bar.scrollLeft = tab.offsetLeft - bar.offsetLeft - (bar.clientWidth - tab.offsetWidth) / 2;
    }
    lastPanelTab = state.tab;
  }
  if (state.job) {
    view.update();
    if (swapped) view.shown?.();
  } else if (state.error) clear(panel);
  else clear(panel).append(loadingPanel());

  const banner = $("banner");
  const message = state.error || state.notice;
  banner.hidden = !message;
  if (message && banner.dataset.message !== message) {
    banner.dataset.message = message;
    banner.className = `banner ${state.error ? "is-error" : "is-notice"}`;
    clear(banner).append(
      stateTag(state.error ? "error" : "warning", message),
      h("button", { type: "button", onclick: () => set(state.error ? { error: null } : { notice: null }) }, "Dismiss"));
  }
  if (!message) delete banner.dataset.message;

  renderProgress();
  drawer.update();
  ask.update();
  renderStrip();
}

subscribe(render);

// ---------------- job loading and polling ----------------

let pollTimer = 0;
let pollToken = 0;
let extraPolls = 0;       // a few more polls after a change, in case the status flips late
let pollFailed = false;
let meshKey = null;
let pathText = null;

function schedule(ms) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(refresh, ms);
}

async function refresh() {
  const id = state.jobId;
  if (!id) return;
  const token = ++pollToken;
  clearTimeout(pollTimer);
  let job;
  try {
    job = await api.job(id);
  } catch (err) {
    if (token !== pollToken) return;
    pollFailed = true;
    set({ error: err.message });
    if (err.status !== 404) schedule(2500);
    return;
  }
  if (token !== pollToken) return;
  if (pollFailed) {
    pollFailed = false;
    state.error = null;
  }
  accept(job);
  if (isRunning()) schedule(POLL_MS);
  else if (extraPolls > 0) {
    extraPolls--;
    schedule(POLL_MS);
  }
  await syncAssets(id);
}

/** Take a new JobView without losing anything the user is editing. */
function accept(job) {
  const previous = state.job;
  if (state.opsDraft) {
    const baseSig = JSON.stringify(job.plan?.operations || null);
    if (baseSig !== state.opsDraft.baseSig) {
      if (opsDirty()) state.notice = "The plan changed on the server, so your unapplied operation edits were discarded.";
      state.opsDraft = null;
    } else if (!opsDirty()) state.opsDraft = null;
  }
  for (const [key, value] of Object.entries(state.settingsDraft)) {
    if (job.settings[key] === value) delete state.settingsDraft[key];
  }
  if (previous && previous.programs?.combined.text !== job.programs?.combined.text) state.codeLine = null;
  if (state.program !== "combined" && !job.programs?.per_tool[Number(state.program)]) state.program = "combined";
  set({ job });
  if (previous?.status !== job.status) loadJobs();
}

/** Fetch the mesh and toolpath when the things they come from have changed. */
async function syncAssets(id) {
  const job = state.job;
  if (!job || id !== state.jobId) return;
  try {
    if (job.status === "analyzing") {
      meshKey = null;
      pathText = null;
      viewerUI.clearToolpath();
      return;
    }
    if (job.part) {
      const s = job.settings;
      const key = JSON.stringify([id, job.part.size, job.part.stock, s.up_axis, s.rotate_z, s.margin_xy, s.top_allowance, s.fixture_height, s.spoilboard_thickness, s.workholding, s.grip_depth]);
      if (key !== meshKey) {
        meshKey = key;
        const mesh = await api.mesh(id);
        if (id !== state.jobId || meshKey !== key) return;
        viewerUI.viewer.setScene(mesh, job.part, job.settings, state.health?.limits);
        const feature = job.part.features.find((f) => f.id === state.featureId);
        viewerUI.viewer.highlight(feature?.face_ids || []);
      }
    } else {
      meshKey = null;
      viewerUI.viewer.clearScene();
    }

    const text = job.status === "generating" ? null : job.programs?.combined.text ?? null;
    if (text === null) {
      pathText = null;
      viewerUI.clearToolpath();
    } else if (text !== pathText) {
      pathText = text;
      const data = await api.toolpath(id);
      if (id !== state.jobId || pathText !== text) return;
      viewerUI.setToolpath(data?.segments || []);
      if (state.codeLine) panels.gcode.show(state.codeLine);
    }
  } catch (err) {
    meshKey = null;
    pathText = null;
    if (id === state.jobId) set({ error: err.message });
  }
}

async function loadJobs() {
  try {
    set({ jobs: (await api.jobs()) || [] });
  } catch {
    // the switcher keeps the old list; job requests report server trouble
  }
}

async function openJob(id) {
  pollToken++;
  clearTimeout(pollTimer);
  meshKey = null;
  pathText = null;
  viewerUI.clear();
  resetJobState();
  set({ jobId: id || null });
  writeHash();
  if (id) await refresh();
  else loadJobs();
}

/** Run a request that changes the job, then reload it. */
async function mutate(request, onSuccess) {
  if (state.busy) return;
  const id = state.jobId;
  set({ busy: true, error: null, notice: null });
  try {
    await request(id);
    if (id !== state.jobId) return;
    onSuccess?.();
    meshKey = null;
    pathText = null;
    extraPolls = 3;
    await refresh();
  } catch (err) {
    if (id === state.jobId) set({ error: err.message });
  } finally {
    set({ busy: false });
  }
}

// ---------------- actions ----------------

Object.assign(actions, {
  render: () => set(),
  fail: (message) => set({ error: message }),
  setTab(tab) {
    set({ tab, findingsOpen: false });
    writeHash();
  },
  toggleFindings(open) {
    set({ findingsOpen: open });
    if (!open) findingsButton.focus({ preventScroll: true });
  },
  async createJob(input) {
    if (state.busy) return;
    set({ busy: true, error: null });
    try {
      const { id } = await api.createJob(input);
      set({ busy: false, tab: "part" });
      extraPolls = 3;
      await openJob(id);
      loadJobs();
    } catch (err) {
      set({ busy: false, error: err.message });
    }
  },
  applySettings: (settings) => mutate((id) => api.patchSettings(id, settings), () => {
    state.settingsDraft = {};
    state.opsDraft = null;
  }),
  generate: () => mutate((id) => api.generate(id)),
  applyOperations: (operations) => mutate((id) => api.putOperations(id, operations), () => { state.opsDraft = null; }),
  acknowledge: (code) => mutate((id) => api.acknowledge(id, [...new Set([...(state.job.acknowledged || []), code])])),
  async exportJob(mode) {
    if (exportBlock()) return;
    try {
      await api.exportJob(state.jobId, mode);
      set({ error: null });
    } catch (err) {
      set({ error: err.message });
      refresh();
    }
  },
  async report() {
    try {
      await api.report(state.jobId);
    } catch (err) {
      set({ error: err.message });
    }
  },
  showFeature(id) {
    const feature = state.job?.part?.features.find((f) => f.id === id);
    viewerUI.viewer.highlight(feature?.face_ids || []);
    set({ featureId: id, tab: "features", findingsOpen: false });
    writeHash();
  },
  showOperation(id) {
    actions.setTab("operations");
    const item = document.querySelector(`[data-op="${CSS.escape(id)}"]`);
    item?.scrollIntoView({ block: "center" });
    item?.querySelector("input")?.focus({ preventScroll: true });
  },
  calibrateTool(id) {
    toolsDialog.open(id, { calibrate: true });
  },
  openGuide: (tab) => guides.open(tab),
  showProgram(key) {
    set({ program: key, codeLine: null });
  },
  gotoLine(line, programName) {
    set({ program: programKey(programName), codeLine: line, tab: "gcode", findingsOpen: false });
    writeHash();
    panels.gcode.show(line);
  },
});

// ---------------- hash, boot, global events ----------------

function readHash() {
  return new URLSearchParams(location.hash.slice(1));
}

function writeHash() {
  const params = new URLSearchParams();
  if (state.jobId) {
    params.set("job", state.jobId);
    params.set("tab", state.tab);
  }
  const hash = params.toString();
  history.replaceState(null, "", hash ? `#${hash}` : location.pathname);
}

async function applyHash() {
  const params = readHash();
  const id = params.get("job");
  const tab = panels[params.get("tab")] ? params.get("tab") : "part";
  const tools = params.get("tools");
  state.tab = tab;
  if (id !== state.jobId) await openJob(id);
  else set();
  if (state.job) {
    if (params.get("program")) actions.showProgram(programKey(params.get("program")));
    if (params.get("feature")) actions.showFeature(params.get("feature"));
    if (params.get("line")) actions.gotoLine(Number(params.get("line")), params.get("program"));
    if (params.get("scrub")) viewerUI.seek(Number(params.get("scrub")));
    if (params.get("findings")) set({ findingsOpen: true });
  }
  if (tools) toolsDialog.open(tools);
}

async function loadHealth() {
  try {
    set({ health: await api.health(), healthError: null });
  } catch (err) {
    set({ healthError: err.message });
  }
}

/** Leaving a job drops its unapplied edits, so ask first. */
function mayLeave() {
  return !(opsDirty() || settingsDirty()) || window.confirm("Discard your unapplied edits to this job?");
}

$("job-select").addEventListener("change", (e) => {
  if (!e.target.value) return;
  if (mayLeave()) openJob(e.target.value);
  else e.target.value = state.jobId || "";
});
$("new-part").addEventListener("click", () => mayLeave() && openJob(null));
$("open-tools").addEventListener("click", () => toolsDialog.open());
window.addEventListener("hashchange", applyHash);
// a file dropped outside the drop zone must not navigate away from the job
for (const type of ["dragover", "drop"]) window.addEventListener(type, (e) => e.preventDefault());
window.addEventListener("beforeprint", () => renderPrintSheet($("print-root")));
setInterval(loadHealth, 30000);

(async () => {
  set();
  api.samples().then((list) => empty.setSamples(list), (err) => empty.setSamples(null, err.message));
  await Promise.all([
    loadHealth(),
    loadJobs(),
    api.tools().then((tools) => set({ tools }), (err) => set({ error: err.message })),
  ]);
  await applyHash();
})();

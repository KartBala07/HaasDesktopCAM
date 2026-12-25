// The Guides sidebar: two interactive checklists, saved in localStorage.
// createGuides(root, { button, getJob }) -> { open(tab), close(), update() }

import { h, clear, icon, state as stateTag } from "./dom.js";
import { term } from "./glossary.js";
import { GUIDES, CONFIRM_TEXT } from "./guide_content.js";

const OPEN_KEY = "haascam.guide.open";
const TAB_KEYS = ["website", "machine"];

function readOpen() {
  try {
    const value = localStorage.getItem(OPEN_KEY);
    return TAB_KEYS.includes(value) ? value : "";
  } catch {
    return "";
  }
}

function writeOpen(value) {
  try {
    if (value) localStorage.setItem(OPEN_KEY, value);
    else localStorage.removeItem(OPEN_KEY);
  } catch {
    // private window or full storage: the guide still works, it just forgets
  }
}

function checkKey(tab, jobId) {
  return tab === "website" ? "haascam.guide.website" : `haascam.guide.machine.${jobId || "none"}`;
}

function loadChecks(key) {
  try {
    const list = JSON.parse(localStorage.getItem(key) || "[]");
    return new Set(Array.isArray(list) ? list.filter((x) => typeof x === "string") : []);
  } catch {
    return new Set();
  }
}

function saveChecks(key, checks) {
  try {
    localStorage.setItem(key, JSON.stringify([...checks]));
  } catch {
    // storage unavailable: the checks just do not survive a reload
  }
}

/** Inline runs: strings, { t: glossary key, label? } and { b: bold }. */
function runs(content) {
  const list = typeof content === "string" ? [content] : content;
  return list.map((run) => {
    if (typeof run === "string") return run;
    if (run.t) return term(run.t, run.label);
    if (run.b) return h("strong", null, run.b);
    return null;
  });
}

/** Step body: paragraphs and grouped sub-points, optionally gated on workholding. */
function renderBody(items, whens) {
  const out = [];
  let list = null;
  const flush = () => {
    if (list) {
      out.push(list);
      list = null;
    }
  };
  for (const raw of items) {
    const spec = typeof raw === "string" || Array.isArray(raw) ? { p: raw } : raw;
    if (spec.sub) {
      if (!list) list = h("ul", { class: "guide-sub" });
      const li = h("li", null, runs(spec.sub));
      if (spec.when) {
        li.dataset.when = spec.when;
        whens.push(li);
      }
      list.append(li);
    } else {
      flush();
      const p = h("p", null, runs(spec.p));
      if (spec.when) {
        p.dataset.when = spec.when;
        whens.push(p);
      }
      out.push(p);
    }
  }
  flush();
  return out;
}

function renderLive(el, data) {
  clear(el);
  if (!data) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  for (const line of data.lines || []) el.append(h("p", null, runs(line)));
  if (data.list?.length) {
    el.append(h("ul", { class: "guide-live-list" }, data.list.map((item) => h("li", null, runs(item)))));
  }
}

export function createGuides(root, { button = null, getJob = () => null } = {}) {
  root.classList.add("guides");
  clear(root);

  const panels = {};
  const tabButtons = {};
  let tab = "website";
  let isOpen = false;
  let jobId = null;
  let signature = null;

  const tabList = h("div", { class: "guide-tabs", role: "tablist", "aria-label": "Guide topics" });
  for (const key of TAB_KEYS) {
    const tabEl = h("button", {
      type: "button", role: "tab", id: `guide-tab-${key}`, "aria-controls": `guide-panel-${key}`,
      "aria-selected": "false", tabindex: "-1",
      onclick: () => selectTab(key, { focus: true }),
    }, GUIDES[key].tab);
    tabButtons[key] = tabEl;
    tabList.append(tabEl);
    panels[key] = buildPanel(key, GUIDES[key], tabEl);
  }

  root.append(
    h("div", { class: "guide-top" },
      h("div", { class: "guide-head" },
        h("h2", { class: "guide-title" }, "Guides"),
        h("button", { type: "button", class: "guide-close", onclick: () => close() }, "Close")),
      tabList),
    ...TAB_KEYS.map((key) => panels[key].el),
  );

  function buildPanel(key, guide, tabEl) {
    const inputs = [];
    const lives = [];
    const whens = [];
    const rows = [];
    const openIds = new Set();

    const steps = guide.steps.map((step, index) => {
      const input = h("input", { type: "checkbox", id: `guide-${key}-${step.id}` });
      input.addEventListener("change", () => {
        const storageKey = checkKey(key, jobId);
        const checks = loadChecks(storageKey);
        if (input.checked) checks.add(step.id);
        else checks.delete(step.id);
        saveChecks(storageKey, checks);
        if (input.checked) {
          const next = guide.steps[index + 1];
          if (next) openIds.add(next.id);
        }
        syncProgress(key);
        syncOpen(key);
      });
      inputs.push({ step, input });

      const bodyId = `guide-${key}-${step.id}-body`;
      const btn = h("button", {
        type: "button", class: "guide-step-toggle", "aria-expanded": "false", "aria-controls": bodyId,
        onclick: () => toggleStep(key, step.id),
      },
        h("span", { class: "guide-step-title" }, step.title),
        step.warn ? h("span", { class: "guide-warn-mark" }, icon("warning"), h("span", null, "Warning")) : null,
        h("span", { class: "guide-chevron", "aria-hidden": "true" }));

      const liveEl = step.live ? h("div", { class: "guide-live", "aria-live": "polite" }) : null;
      if (liveEl) lives.push({ step, el: liveEl });
      const body = h("div", { class: "guide-body", id: bodyId, hidden: true },
        ...renderBody(step.body || [], whens),
        liveEl,
        step.confirm ? h("p", { class: "guide-confirm" }, icon("info"), h("span", null, CONFIRM_TEXT)) : null,
        step.warn
          ? h("div", { class: "guide-warn", role: "note" }, stateTag("warning", "Warning"), h("span", null, " ", runs(step.warn)))
          : null);

      const badge = h("span", { class: "guide-num", "aria-hidden": "true" }, String(index + 1));
      const li = h("li", { class: "guide-step", dataset: { step: step.id } },
        badge,
        h("div", { class: "guide-step-head" },
          btn,
          h("label", { class: "guide-check" }, input, h("span", { class: "sr-only" }, `Mark done: ${step.title}`))),
        body);
      rows.push({ step, li, btn, body, badge, index });
      return li;
    });

    const countEl = h("span", { class: "guide-count", "aria-live": "polite" });
    const fill = h("span", { class: "guide-bar-fill" });
    const bar = h("div", {
      class: "guide-bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": String(guide.steps.length),
      "aria-valuenow": "0", "aria-label": `${guide.tab} checklist progress`,
    }, fill);
    const expandBtn = h("button", { type: "button", class: "guide-expand", onclick: () => toggleExpandAll(key) }, "Expand all");
    const el = h("section", {
      class: "guide-panel", role: "tabpanel", id: `guide-panel-${key}`, "aria-labelledby": tabEl.id, hidden: true,
    },
      h("p", { class: "guide-intro" }, guide.intro),
      h("div", { class: "guide-progress" },
        countEl,
        h("div", { class: "guide-progress-actions" }, expandBtn,
          h("button", { type: "button", class: "guide-reset", onclick: () => resetChecks(key) }, "Reset checklist")),
        bar),
      h("ol", { class: "guide-steps" }, steps));
    return { key, el, inputs, lives, whens, rows, openIds, countEl, fill, bar, expandBtn };
  }

  function syncOpen(key) {
    const panel = panels[key];
    let openCount = 0;
    for (const row of panel.rows) {
      const open = panel.openIds.has(row.step.id);
      if (open) openCount += 1;
      row.li.classList.toggle("is-open", open);
      row.btn.setAttribute("aria-expanded", String(open));
      row.body.hidden = !open;
    }
    const all = panel.rows.length > 0 && openCount === panel.rows.length;
    panel.expandBtn.textContent = all ? "Collapse all" : "Expand all";
    panel.expandBtn.setAttribute("aria-expanded", String(openCount > 0));
  }

  function toggleStep(key, stepId) {
    const panel = panels[key];
    if (panel.openIds.has(stepId)) panel.openIds.delete(stepId);
    else panel.openIds.add(stepId);
    syncOpen(key);
  }

  function toggleExpandAll(key) {
    const panel = panels[key];
    const all = panel.rows.length > 0 && panel.rows.every((row) => panel.openIds.has(row.step.id));
    if (all) panel.openIds.clear();
    else for (const row of panel.rows) panel.openIds.add(row.step.id);
    syncOpen(key);
  }

  function syncProgress(key) {
    const panel = panels[key];
    const total = panel.inputs.length;
    let done = 0;
    for (const pair of panel.inputs) {
      const on = pair.input.checked;
      if (on) done += 1;
      pair.input.closest(".guide-step")?.classList.toggle("is-done", on);
    }
    for (const row of panel.rows) {
      clear(row.badge);
      if (panel.inputs[row.index].input.checked) row.badge.append(icon("ok"));
      else row.badge.append(String(row.index + 1));
    }
    panel.countEl.textContent = `${done} of ${total} done`;
    panel.fill.style.width = total ? `${(done / total) * 100}%` : "0%";
    panel.bar.setAttribute("aria-valuenow", String(done));
  }

  function syncChecks(key) {
    const panel = panels[key];
    const checks = loadChecks(checkKey(key, key === "machine" ? jobId : null));
    for (const pair of panel.inputs) pair.input.checked = checks.has(pair.step.id);
    panel.openIds.clear();
    const first = panel.inputs.find((pair) => !pair.input.checked);
    if (first) panel.openIds.add(first.step.id);
    syncProgress(key);
    syncOpen(key);
  }

  function resetChecks(key) {
    saveChecks(checkKey(key, key === "machine" ? jobId : null), new Set());
    const panel = panels[key];
    for (const pair of panel.inputs) pair.input.checked = false;
    panel.openIds.clear();
    if (panel.inputs[0]) panel.openIds.add(panel.inputs[0].step.id);
    syncProgress(key);
    syncOpen(key);
  }

  function selectTab(key, opts = {}) {
    const next = TAB_KEYS.includes(key) ? key : "website";
    tab = next;
    for (const k of TAB_KEYS) {
      const on = k === next;
      tabButtons[k].setAttribute("aria-selected", String(on));
      tabButtons[k].tabIndex = on ? 0 : -1;
      panels[k].el.hidden = !on;
    }
    if (opts.write !== false && isOpen) writeOpen(next);
    syncProgress(next);
    if (opts.focus) tabButtons[next].focus({ preventScroll: true });
  }

  function applyLive(job) {
    for (const key of TAB_KEYS) {
      for (const ref of panels[key].lives) {
        let data = null;
        try {
          data = ref.step.live(job);
        } catch {
          data = null;
        }
        renderLive(ref.el, data);
      }
    }
  }

  function applyWhen(job) {
    const mode = job?.settings?.workholding;
    for (const key of TAB_KEYS) {
      for (const item of panels[key].whens) item.hidden = !!mode && item.dataset.when !== mode;
    }
  }

  function update() {
    const job = getJob?.() || null;
    const id = job?.id || "none";
    if (button) button.setAttribute("aria-expanded", String(isOpen));
    if (id !== jobId) {
      jobId = id;
      syncChecks("machine");
      signature = null;
    }
    const settings = job?.settings;
    const sig = JSON.stringify([
      id,
      job?.part?.size ?? null,
      job?.part?.stock ?? null,
      settings ? [settings.workholding, settings.grip_depth, settings.fixture_height, settings.material, settings.output_units, settings.spoilboard_thickness] : null,
      job?.programs?.combined ? [job.programs.combined.name, job.programs.combined.number ?? null] : null,
      job?.setup ? job.setup.map((s) => [s.t, s.h, s.title]) : null,
    ]);
    if (sig === signature) return;
    signature = sig;
    applyLive(job);
    applyWhen(job);
  }

  function open(tabArg) {
    const next = TAB_KEYS.includes(tabArg) ? tabArg : tab || "website";
    isOpen = true;
    root.hidden = false;
    if (button) button.setAttribute("aria-expanded", "true");
    selectTab(next, { focus: true });
    update();
  }

  function close() {
    if (!isOpen) return;
    isOpen = false;
    root.hidden = true;
    writeOpen("");
    if (button) {
      button.setAttribute("aria-expanded", "false");
      if (button.isConnected) button.focus({ preventScroll: true });
    }
  }

  function toggle(tabArg) {
    if (isOpen) close();
    else open(tabArg);
  }

  // Escape closes when focus is inside, unless a glossary popover is open to close first.
  root.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (document.querySelector(".term[aria-describedby]")) return;
    e.preventDefault();
    close();
  });

  tabList.addEventListener("keydown", (e) => {
    const i = TAB_KEYS.indexOf(tab);
    const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: TAB_KEYS.length - 1 }[e.key];
    if (to === undefined) return;
    e.preventDefault();
    const next = TAB_KEYS[(to + TAB_KEYS.length) % TAB_KEYS.length];
    selectTab(next, { focus: true });
  });

  if (button) button.addEventListener("click", () => toggle());

  syncChecks("website");
  syncChecks("machine");

  const saved = readOpen();
  if (saved) {
    isOpen = true;
    root.hidden = false;
    selectTab(saved, { focus: false });
  } else {
    isOpen = false;
    root.hidden = true;
    selectTab(tab, { focus: false });
  }
  if (button) button.setAttribute("aria-expanded", String(isOpen));
  update();

  return {
    open,
    close,
    toggle,
    update,
    get isOpen() {
      return isOpen;
    },
  };
}

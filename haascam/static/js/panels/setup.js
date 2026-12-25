// Tab 4: the Tool Setup & Touch-Off sheet, one block per manual tool load. Also used for printing.

import { h, clear, count, shortHash, tierBadge, state as stateTag } from "../dom.js";
import { state, toolById } from "../store.js";
import { term } from "../glossary.js";
import { calibrateButton, uncalibratedTool } from "./findings.js";

const storageKey = () => `haascam.setup.${state.jobId}.${shortHash(JSON.stringify([state.job?.programs?.combined.text, state.job?.setup]))}`;

function loadChecks(key) {
  try {
    return new Set(JSON.parse(localStorage.getItem(key) || "[]"));
  } catch {
    return new Set();
  }
}

function saveChecks(key, checks) {
  try {
    localStorage.setItem(key, JSON.stringify([...checks]));
  } catch {
    // private window or full storage: the checks just do not survive a reload
  }
}

const SKELETON = ["wide", "mid", "narrow", "wide"];

function skeleton(status) {
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  return h("div", { class: "loading" },
    h("p", { class: "loading-status", role: "status" }, status),
    h("div", { class: "skeleton", "aria-hidden": "true" },
      SKELETON.map((width, i) => h("div", { class: "skeleton-row" },
        line(width), line(i % 2 ? "narrow" : "short")))));
}

/** Build the sheet. `onCheck` and `ctx` are null for the print copy, which has no buttons. */
function sheet(job, checks, onCheck, ctx) {
  return job.setup.map((step, i) => {
    const tool = toolById(step.tool_id);
    const known = ["sonnet", "haiku", "rules"].includes(step.written_by);
    const split = step.title.indexOf(": ");
    const label = split > 0 ? step.title.slice(0, split) : "";
    const name = split > 0 ? step.title.slice(split + 2) : step.title;
    return h("section", { class: "setup-step sheet-section" },
      h("div", { class: "setup-head" },
        h("div", { class: "setup-title" },
          label ? h("p", { class: "setup-step-label muted" }, label) : null,
          h("h2", { class: "card-title setup-name" }, name)),
        h("dl", { class: "slots mono" },
          [["T", step.t], ["H", step.h], ["D", step.d]].map(([k, v]) => h("div", null,
            h("dt", null, ctx && k === "H" ? term("tlo", "H") : k), h("dd", null, v)))),
        tool ? h("p", { class: "muted" }, `${tool.name}: diameter ${tool.diameter} in, ${tool.flutes} flutes, `,
          ctx ? term("stickout", "stickout") : "stickout", ` ${tool.stickout} in`) : null),
      step.warnings.length
        ? h("ul", { class: "setup-warnings" }, step.warnings.map((w) => h("li", null, stateTag("warning"), " ", w)))
        : null,
      ctx && job.findings.some((f) => uncalibratedTool(f) === step.t) ? calibrateButton(step.t, ctx) : null,
      h("ol", { class: "setup-list" }, step.steps.map((text, j) => {
        const id = `${i}.${j}`;
        return h("li", { class: checks.has(id) ? "done" : null }, h("label", null,
          h("input", {
            type: "checkbox", checked: checks.has(id), dataset: { check: id },
            onchange: onCheck ? (e) => {
              e.target.closest("li").classList.toggle("done", e.target.checked);
              onCheck(id, e.target.checked);
            } : null,
          }),
          h("span", null, text)));
      })),
      h("p", { class: "written-by muted" }, "Wording by ", known ? tierBadge(step.written_by) : step.written_by));
  });
}

export function renderPrintSheet(root) {
  clear(root);
  const job = state.job;
  if (!job?.setup?.length) {
    root.append(h("p", null, "There is no tool setup sheet yet. Generate G-code first."));
    return;
  }
  root.append(
    h("h1", null, "Tool setup and touch-off"),
    h("p", null, `${job.filename}. Program ${job.programs?.combined.name || ""}. Material ${job.settings.material}. G-code units ${job.settings.output_units}.`),
    ...sheet(job, loadChecks(storageKey()), null, null));
}

export function createSetupPanel(ctx) {
  const el = h("div", { class: "setup stack" });
  let signature = "";

  function render(job) {
    const active = document.activeElement;
    let focusKey = null;
    if (active && el.contains(active)) {
      if (active.dataset?.check) focusKey = `check:${active.dataset.check}`;
      else if (active.dataset?.focus) focusKey = active.dataset.focus;
    }
    const panel = el.closest(".panel");
    const panelScroll = panel ? panel.scrollTop : null;
    const restore = () => {
      if (focusKey) {
        const target = focusKey.startsWith("check:")
          ? el.querySelector(`input[data-check="${CSS.escape(focusKey.slice(6))}"]`)
          : el.querySelector(`[data-focus="${CSS.escape(focusKey)}"]`);
        target?.focus({ preventScroll: true });
      }
      if (panel && panelScroll !== null) panel.scrollTop = panelScroll;
    };

    clear(el);
    if (!job.setup?.length) {
      if (job.status === "failed") {
        el.append(h("div", { class: "setup-state" },
          h("p", null, stateTag("error", "This job failed"), " ",
            h("span", { class: "muted" }, job.error || "No reason was given."))));
      } else if (job.status === "generating" || job.status === "analyzing") {
        el.append(h("div", { class: "setup-state" },
          skeleton(job.status === "generating" ? "Writing the setup sheet..." : "Loading the setup sheet...")));
      } else {
        el.append(h("p", { class: "muted setup-state" }, "The setup sheet appears after G-code is generated."));
      }
      restore();
      return;
    }
    const key = storageKey();
    const checks = loadChecks(key);
    const total = job.setup.reduce((n, s) => n + s.steps.length, 0);
    const progress = h("p", { class: "hint" });
    const fill = h("div", { class: "progress-fill" });
    const say = () => {
      progress.textContent = `${checks.size} of ${count(total, "step")} checked.`;
      fill.style.width = total ? `${Math.round((checks.size / total) * 100)}%` : "0";
    };
    const onCheck = (id, on) => {
      if (on) checks.add(id);
      else checks.delete(id);
      saveChecks(key, checks);
      say();
    };
    say();
    const stale = job.findings.some((f) => f.severity === "error");
    el.append(
      h("section", { class: "setup-progress sheet-section" },
        h("div", { class: "setup-head-row" },
          h("h2", { class: "card-title" }, "Tool setup"),
          h("div", { class: "setup-progress-row" },
            h("div", { class: "progress-track", role: "progressbar", "aria-label": "Setup steps checked", "aria-valuemin": "0", "aria-valuemax": String(total), "aria-valuenow": String(checks.size) }, fill),
            progress)),
        h("div", { class: "guide-callout", role: "note" },
          h("span", { class: "guide-callout-text" }, "Before cutting, work through the machine checklist: hold the stock, set G54, touch off every tool and prove the program out."),
          h("button", { type: "button", class: "link", dataset: { focus: "guide" }, onclick: () => ctx.actions.openGuide?.("machine") }, "Open the machine checklist")),
        h("div", { class: "toolbar" },
          h("button", { type: "button", dataset: { focus: "print" }, onclick: () => window.print() }, "Print sheet"),
          h("button", { type: "button", dataset: { focus: "clear" }, onclick: () => { saveChecks(key, new Set()); render(state.job); } }, "Clear checks")),
        h("p", { class: "hint setup-terms" }, "Terms: ",
          term("tlo", "H offset"), ", ", term("touch_off", "touch off"), ", ", term("stickout"), ", ",
          term("collet"), ", ", term("parallels"), ", ", term("m00", "M00"), ".")),
      stale ? h("div", { class: "setup-error" }, h("p", null, stateTag("error", "This job has errors. Do not set up the machine from this sheet until they are fixed."))) : "",
      ...sheet(job, checks, onCheck, ctx));
    restore();
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      const next = JSON.stringify([state.jobId, job.status, job.setup, job.programs?.combined.text.length,
        job.findings.some((f) => f.severity === "error"), job.findings.filter((f) => f.code === "tool-uncalibrated"),
        job.tools, state.tools.map((t) => [t.id, t.name, t.stickout]), job.error]);
      if (next !== signature) {
        signature = next;
        render(job);
      }
    },
  };
}

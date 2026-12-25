// Tab 3: operation order and cutting parameters. Edits live in state.opsDraft until applied.

import { h, clear, icon, count, isNum, tierBadge, state as stateTag } from "../dom.js";
import { state, isRunning, opsDirty, settingsDirty, toolLabel } from "../store.js";

const PARAMS = [
  ["rpm", "RPM"],
  ["feed", "Feed (ipm)"],
  ["plunge", "Plunge (ipm)"],
  ["stepdown", "Stepdown (in)"],
  ["stepover", "Stepover (in)"],
  ["peck", "Peck (in)"],
];

const KIND = {
  face: "Face", spot: "Spot drill", drill: "Drill", bore: "Helical bore", pocket: "Pocket",
  pocket_rest: "Rest machining", contour: "Contour", chamfer: "Chamfer", surface: "Surface",
};

const SKELETON = ["wide", "mid", "narrow", "wide", "short"];

function skeleton(status) {
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  return h("div", { class: "card loading" },
    h("p", { class: "loading-status", role: "status" }, status),
    h("div", { class: "skeleton", "aria-hidden": "true" },
      SKELETON.slice(0, 4).map((width, i) => h("div", { class: "skeleton-row" },
        line(i % 2 ? "mid" : "wide"), line(i % 2 ? "narrow" : "short")))));
}

export function createOperationsPanel(ctx) {
  const list = h("div", { class: "stack-plain" });
  const apply = h("button", { type: "button", class: "primary", onclick: submit }, "Apply and re-check");
  const discard = h("button", { type: "button", onclick: () => { state.opsDraft = null; signature = ""; ctx.actions.render(); } }, "Discard changes");
  const reason = h("p", { class: "action-reason" });
  const footer = h("div", { class: "actions sticky" }, apply, discard, reason);
  const el = h("div", { class: "operations stack" }, list, footer);
  let signature = "";
  let changes = null;

  const shownOps = () => state.opsDraft?.ops || state.job?.plan?.operations || [];

  function draft() {
    if (!state.opsDraft) {
      const ops = state.job.plan.operations;
      state.opsDraft = { baseSig: JSON.stringify(ops), ops: structuredClone(ops) };
    }
    return state.opsDraft;
  }

  const invalid = (key, v, op) => {
    if (key === "peck" && v === null) return op.kind === "drill" && false;
    if (!isNum(v)) return true;
    if (key === "stepover") return v < 0;
    if (key === "rpm" && !Number.isInteger(v)) return true;
    return v <= 0;
  };

  const problems = () => shownOps().some((op) => PARAMS.some(([key]) => invalid(key, op.params[key], op)));

  function original(opId) {
    return state.job.plan.operations.find((o) => o.id === opId);
  }

  function edit(opId, key, input) {
    const op = draft().ops.find((o) => o.id === opId);
    const text = input.value.trim();
    if (text === "" && key === "peck") op.params.peck = null;
    else op.params[key] = text !== "" && Number.isFinite(Number(text)) ? Number(text) : text;
    input.closest(".field").classList.toggle("changed", op.params[key] !== original(opId).params[key]);
    input.setAttribute("aria-invalid", String(invalid(key, op.params[key], op)));
    ctx.actions.render();
  }

  function move(opId, by) {
    const ops = draft().ops;
    const i = ops.findIndex((o) => o.id === opId);
    const j = i + by;
    if (j < 0 || j >= ops.length) return;
    [ops[i], ops[j]] = [ops[j], ops[i]];
    ctx.actions.render();
    const item = list.querySelector(`[data-op="${CSS.escape(opId)}"]`);
    const button = item?.querySelector(by < 0 ? ".move-up" : ".move-down");
    (button?.disabled ? item.querySelector(by < 0 ? ".move-down" : ".move-up") : button)?.focus();
  }

  function submit() {
    if (!opsDirty() || problems()) return;
    ctx.actions.applyOperations(state.opsDraft.ops);
  }

  // A poll re-render keeps the focused input, its caret and the panel scroll position.
  function captureFocus() {
    const a = document.activeElement;
    const item = a?.closest?.("[data-op]");
    const key = a?.dataset?.key;
    if (!item || !key) return null;
    const panel = el.closest(".panel");
    return { op: item.dataset.op, key, start: a.selectionStart, end: a.selectionEnd, scroll: panel ? panel.scrollTop : null };
  }

  function restoreFocus(saved) {
    if (!saved) return;
    const input = list.querySelector(`[data-op="${CSS.escape(saved.op)}"] [data-key="${CSS.escape(saved.key)}"]`);
    if (!input) return;
    input.focus({ preventScroll: true });
    if (saved.start !== null && input.setSelectionRange) {
      try { input.setSelectionRange(saved.start, saved.end); } catch { /* number inputs have no caret API */ }
    }
    const panel = el.closest(".panel");
    if (panel && saved.scroll !== null) panel.scrollTop = saved.scroll;
  }

  function renderOp(op, i, total) {
    const base = original(op.id);
    const findings = (state.job.findings || []).filter((f) => f.op_id === op.id);
    return h("li", { class: "op", dataset: { op: op.id } },
      h("div", { class: "op-head" },
        h("span", { class: "op-num mono" }, i + 1),
        h("div", { class: "op-title" },
          h("p", { class: "op-line" },
            h("strong", { class: "op-name" }, KIND[op.kind] || op.kind), " ",
            h("span", { class: "op-code mono muted" }, op.id), " ",
            h("span", { class: "op-features" }, op.feature_ids.map((id) => h("button", { type: "button", class: "link mono", onclick: () => ctx.actions.showFeature(id) }, id))),
            h("span", { class: "op-tool" }, toolLabel(op.tool_id)))),
        h("div", { class: "op-move" },
          h("button", { type: "button", class: "icon-button move-up", "aria-label": `Move ${op.id} up`, title: "Move up", disabled: i === 0 || isRunning(), onclick: () => move(op.id, -1) }, icon("up")),
          h("button", { type: "button", class: "icon-button move-down", "aria-label": `Move ${op.id} down`, title: "Move down", disabled: i === total - 1 || isRunning(), onclick: () => move(op.id, 1) }, icon("down")))),
      findings.map((f) => h("p", { class: "op-finding" }, stateTag(f.severity), " ", h("span", null, f.message))),
      h("div", { class: "op-params" }, PARAMS.filter(([key]) => key !== "peck" || op.kind === "drill" || base.params.peck !== null).map(([key, label]) => {
        const value = op.params[key];
        return h("label", { class: `field${value !== base.params[key] ? " changed" : ""}` },
          h("span", null, label),
          h("input", {
            type: "number", step: key === "rpm" ? "100" : "any", class: "mono", value: value === null ? "" : String(value),
            placeholder: key === "peck" ? "none" : null, disabled: isRunning(), "aria-invalid": String(invalid(key, value, op)),
            dataset: { key },
            oninput: (e) => edit(op.id, key, e.target),
          }));
      })),
      h("p", { class: "op-why" }, tierBadge(op.decided_by), " ", h("span", null, op.rationale || "No reason recorded.")));
  }

  function render(job) {
    const saved = captureFocus();
    clear(list);
    if (!job.plan) {
      if (job.status === "failed") {
        list.append(h("div", { class: "card state-block" },
          h("p", null, stateTag("error", "This job failed"), " ", h("span", { class: "muted" }, job.error || "No reason was given."))));
      } else if (job.status === "analyzed") {
        list.append(h("div", { class: "card state-block" },
          h("p", { class: "muted" }, "No operations yet. They are planned when you generate G-code."),
          h("button", { type: "button", class: "primary", disabled: settingsDirty() || state.busy, onclick: () => ctx.actions.generate() }, "Generate G-code")));
      } else {
        list.append(skeleton(job.status === "generating" ? "Planning operations..." : "Loading operations..."));
      }
      return;
    }
    const ops = shownOps();
    const limits = state.health?.limits;
    changes = h("p", { class: "op-summary" });
    list.append(
      h("div", { class: "card" },
        changes,
        limits ? h("p", { class: "hint" }, `Spindle ${limits.rpm_min} to ${limits.rpm_max} RPM, feed up to ${limits.feed_max} ipm. Values are checked and limited when you apply.`) : null),
      ops.length
        ? h("ol", { class: "ops" }, ops.map((op, i) => renderOp(op, i, ops.length)))
        : h("div", { class: "card state-block" }, h("p", { class: "muted" }, "The plan has no operations.")));
    restoreFocus(saved);
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      const next = JSON.stringify([state.jobId, job.plan?.operations, shownOps().map((o) => o.id), job.status,
        job.tools, state.tools.map((t) => [t.id, t.name, t.t]), job.findings.filter((f) => f.op_id), !!state.health,
        job.plan ? null : [state.busy, settingsDirty()]]);
      if (next !== signature) {
        signature = next;
        render(job);
      }
      footer.hidden = !job.plan;
      if (!job.plan) return;
      const ops = shownOps();
      const switches = ops.reduce((n, op, i) => n + (i > 0 && op.tool_id !== ops[i - 1].tool_id ? 1 : 0), 0);
      if (changes) {
        changes.textContent = ops.length
          ? `${count(ops.length, "operation")}. ${count(switches, "manual tool change")} after loading the first tool.`
          : "The plan has no operations.";
      }
      const dirty = opsDirty();
      const bad = problems();
      discard.disabled = !state.opsDraft;
      apply.disabled = !dirty || bad || state.busy || isRunning() || settingsDirty();
      reason.textContent = bad ? "Fix the marked values first."
        : settingsDirty() ? "Re-analyze or discard your settings changes first."
          : dirty ? "Edits are not in the G-code yet." : "No unapplied edits.";
    },
  };
}

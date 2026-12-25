// Tab 1: detected part, orientation advisor, minimum stock, preflight, settings, generate.

import { h, clear, fix, mm, isNum, tierBadge, state as stateTag, MATERIALS, count } from "../dom.js";
import { state, isRunning, settingsDirty, opsDirty, toolById } from "../store.js";
import { findingItem, bySeverity } from "./findings.js";
import { api } from "../api.js";
import { createAdvisor } from "./advisor.js";
import { stockCard } from "../stock.js";

const NOSE_TO_TABLE = 3.2; // Haas Desktop Mill, spindle nose to table maximum (DESIGN.md section 6)

// DESIGN.md section 10: fallback when /api/health has not loaded yet
const WH_FALLBACK = {
  board: { margin_xy: 0.35, fixture_height: 0.5, tabs: 4 },
  vise: { margin_xy: 0.1, fixture_height: 1.0, tabs: 0 },
};
const whDefaults = (mode) => state.health?.workholding_defaults?.[mode] || WH_FALLBACK[mode] || {};
const FIXTURE_HINTS = {
  vise: "Vise bed plus parallels. Measure yours: a low vise leaves more room for tools.",
  board: "Includes the spoilboard thickness.",
};

const GROUPS = [
  ["Material and orientation", [
    { key: "material", label: "Material", options: MATERIALS },
    { key: "up_axis", label: "Model axis that points up", options: ["+Z", "-Z", "+X", "-X", "+Y", "-Y"].map((v) => [v, v]) },
    { key: "rotate_z", label: "Rotate on the table", options: [[0, "0 deg"], [90, "90 deg"]], number: true },
  ]],
  ["Stock and fixture", [
    { key: "workholding", label: "Held in", options: [["vise", "Vise"], ["board", "Sacrificial board"]] },
    { key: "margin_xy", label: "Stock margin per side", unit: "in", min: 0, max: 3 },
    { key: "top_allowance", label: "Top allowance", unit: "in", min: 0, max: 1 },
    { key: "fixture_height", label: "Table to stock underside", unit: "in", min: 0, above: true, max: 3, hint: FIXTURE_HINTS.vise },
    { key: "spoilboard_thickness", label: "Spoilboard thickness", unit: "in", min: 0, above: true, max: 2 },
    { key: "grip_depth", label: "Grip depth below jaw tops", unit: "in", min: 0, above: true, max: 1, hint: "Vise only: how much stock is clamped below the jaw tops. The jaws are assumed to be beside the stock." },
  ]],
  ["Planes and tabs", [
    { key: "clearance_z", label: "Clearance plane", unit: "in", min: 0, above: true, max: 2, hint: "Rapid height above stock top. Must be higher than the retract plane." },
    { key: "retract_z", label: "Retract (R) plane", unit: "in", min: 0, above: true, max: 1 },
    { key: "tabs", label: "Holding tabs (0 for none)", integer: true, min: 0, max: 12 },
    { key: "tab_width", label: "Tab width", unit: "in", min: 0, above: true, max: 1 },
    { key: "tab_height", label: "Tab height", unit: "in", min: 0, above: true, max: 0.5 },
  ]],
  ["Output", [
    { key: "output_units", label: "G-code units", options: [["inch", "Inch (G20)"], ["mm", "Millimetre (G21)"]] },
    { key: "program_number", label: "Program number", integer: true, min: 1, max: 8999 },
  ]],
];

const ADVANCED = [
  { key: "emit_m06", label: "Send T/M06 after the pause", check: true, hint: "Turn off only if your control alarms on M06." },
  { key: "spot_drill", label: "Spot drill holes before drilling", check: true },
];

const FIELDS = [...GROUPS.flatMap(([, f]) => f), ...ADVANCED];

/** Which fields make sense for the chosen workholding. Hidden fields never block anything. */
function isVisible(spec, v) {
  if (spec.key === "grip_depth") return v.workholding === "vise";
  if (["spoilboard_thickness", "tabs", "tab_width", "tab_height"].includes(spec.key)) return v.workholding !== "vise";
  return true;
}

const FEATURE_KINDS = [
  ["hole", "holes", "hole"], ["pocket", "pockets", "pocket"], ["step", "steps", "step"],
  ["contour", "contours", "contour"], ["chamfer", "chamfers", "chamfer"],
  ["surface", "surfaces", "surface"], ["unreachable", "unreachable", "unreachable"],
];

const STACK_NAMES = { fixture: "Fixture", stock: "Stock", clearance: "Clearance", stickout: "Stickout" };

function skeletonLines() {
  const line = (width) => h("span", { class: `sp-skel sp-skel-${width}` });
  return h("div", { class: "sp-skeleton", "aria-hidden": "true" },
    h("div", { class: "sp-skeleton-row" }, line("head")),
    h("div", { class: "sp-skeleton-row" }, line("wide"), line("short")),
    h("div", { class: "sp-skeleton-row" }, line("mid"), line("narrow")),
    h("div", { class: "sp-skeleton-row" }, line("wide"), line("mid")));
}

export function createPartPanel(ctx) {
  const summary = h("div", { class: "sp-sections sp-main" });
  const extra = h("div", { class: "sp-sections" });
  const form = h("form", { class: "settings sp-form sp-sec", novalidate: true, onsubmit: (e) => { e.preventDefault(); reanalyze(); } });
  const stockSlot = h("div", { class: "sp-stock-slot" });
  const inputs = new Map();
  const errorSlots = new Map();
  const hintSlots = new Map();
  const advisor = createAdvisor(ctx, { use: (o) => use(o) });

  const discard = h("button", { type: "button", onclick: () => { state.settingsDraft = {}; ctx.actions.render(); } }, "Discard changes");
  const reButton = h("button", { type: "button", onclick: () => reanalyze() }, "Re-analyze");
  const genButton = h("button", { type: "button", onclick: () => ctx.actions.generate() }, "Generate G-code");
  const reason = h("p", { class: "action-reason" });
  const actions = h("div", { class: "actions sticky" }, genButton, reButton, discard, reason);
  const empty = h("div", { class: "sp-state" });
  const el = h("div", { class: "part stack sheet-part" }, empty, summary, form, extra, actions);

  let signature = "";
  let emptyKey = "";
  let builtFor = null;
  let stockKey = null;
  let stockPlan = null;
  let stockError = null;
  let stockPending = false;
  let stockSeq = 0;
  let stockRendered = null;

  function field(spec) {
    const id = `set-${spec.key}`;
    const error = h("p", { class: "field-error", id: `${id}-error`, hidden: true });
    const hint = spec.hint ? h("p", { class: "hint", id: `${id}-hint` }, spec.hint) : null;
    if (hint) hintSlots.set(spec.key, hint);
    const described = `${spec.hint ? `${id}-hint ` : ""}${id}-error`;
    let input;
    if (spec.options) {
      input = h("select", { id, "aria-describedby": described }, spec.options.map(([v, t]) => h("option", { value: v }, t)));
    } else if (spec.check) {
      input = h("input", { id, type: "checkbox", "aria-describedby": described });
    } else {
      input = h("input", { id, type: "number", step: spec.integer ? "1" : "any", inputmode: "decimal", class: "mono", "aria-describedby": described });
    }
    input.addEventListener(spec.options || spec.check ? "change" : "input", () => edit(spec, input));
    inputs.set(spec.key, input);
    errorSlots.set(spec.key, error);
    const label = h("label", { for: id }, spec.label, spec.unit ? h("span", { class: "unit" }, ` (${spec.unit})`) : null);
    return h("div", { class: spec.check ? "field field-check" : "field" },
      spec.check ? [input, label] : [label, input], hint, error);
  }

  form.append(
    h("div", { class: "sp-head" }, h("h2", { class: "sp-heading" }, "Settings")),
    ...GROUPS.map(([title, fields]) => h("fieldset", null,
      h("legend", null, title),
      h("div", { class: "field-grid" }, fields.map(field)))),
    h("details", { class: "advanced" }, h("summary", null, "Advanced"), h("div", { class: "field-grid" }, ADVANCED.map(field))),
  );

  function edit(spec, input) {
    let value;
    if (spec.check) value = input.checked;
    else if (spec.options) value = spec.number ? Number(input.value) : input.value;
    else value = input.value.trim() === "" || !Number.isFinite(Number(input.value)) ? input.value : Number(input.value);
    if (value === state.job.settings[spec.key]) delete state.settingsDraft[spec.key];
    else state.settingsDraft[spec.key] = value;
    if (spec.key === "workholding") {
      // switching workholding brings in that mode's defaults (DESIGN.md section 10)
      for (const [k, dv] of Object.entries(whDefaults(value))) {
        if (dv === state.job.settings[k]) delete state.settingsDraft[k];
        else state.settingsDraft[k] = dv;
      }
    }
    ctx.actions.render();
  }

  const values = () => ({ ...state.job.settings, ...state.settingsDraft });
  const vHint = (applied, draft) => FIXTURE_HINTS[(draft.workholding ?? applied.workholding) === "vise" ? "vise" : "board"];

  function problems() {
    const v = values();
    const out = new Map();
    for (const spec of FIELDS) {
      if (spec.options || spec.check) continue;
      if (!isVisible(spec, v)) continue;
      const x = v[spec.key];
      if (!isNum(x)) out.set(spec.key, "Enter a number.");
      else if (spec.integer && !Number.isInteger(x)) out.set(spec.key, "Enter a whole number.");
      else if (spec.above && x <= spec.min) out.set(spec.key, `Must be more than ${spec.min}.`);
      else if (x < spec.min) out.set(spec.key, `Must be at least ${spec.min}.`);
      else if (x > spec.max) out.set(spec.key, `Must be ${spec.max} or less.`);
    }
    // the spoilboard rule only applies to a sacrificial board
    if (v.workholding === "board" && !out.has("fixture_height") && isNum(v.spoilboard_thickness) && v.fixture_height < v.spoilboard_thickness) {
      out.set("fixture_height", `Must be at least the spoilboard thickness (${v.spoilboard_thickness} in).`);
    }
    if (isVisible({ key: "clearance_z" }, v) && !out.has("clearance_z") && isNum(v.retract_z) && v.clearance_z <= v.retract_z) {
      out.set("clearance_z", `Must be higher than the retract plane (${v.retract_z} in).`);
    }
    return out;
  }

  function reanalyze() {
    if (!settingsDirty() || problems().size || opsDirty() || isRunning() || state.busy) return;
    ctx.actions.applySettings(values());
  }

  function use(o) {
    for (const key of ["up_axis", "rotate_z"]) {
      const input = inputs.get(key);
      if (!input) continue;
      input.value = String(o[key]);
      edit(FIELDS.find((f) => f.key === key), input);
    }
  }

  function holdOnBoard() {
    const mode = "board";
    if (state.job.settings.workholding === mode) delete state.settingsDraft.workholding;
    else state.settingsDraft.workholding = mode;
    for (const [k, dv] of Object.entries(whDefaults(mode))) {
      if (dv === state.job.settings[k]) delete state.settingsDraft[k];
      else state.settingsDraft[k] = dv;
    }
    ctx.actions.render();
  }

  // ---------------- loading and error states ----------------

  function renderEmpty(job) {
    const key = `${job.status}|${job.part ? 1 : 0}`;
    if (key === emptyKey) return;
    emptyKey = key;
    clear(empty);
    empty.hidden = !!job.part;
    if (job.part) return;
    if (job.status === "failed") {
      empty.append(h("p", { class: "sp-state-line" }, stateTag("error", "No part could be read from this file.")));
      return;
    }
    empty.append(
      h("p", { class: "sp-state-line", role: "status" }, "Reading the part..."),
      skeletonLines());
  }

  // ---------------- detected part ----------------

  function featureCounts(part) {
    const counts = new Map(FEATURE_KINDS.map(([k]) => [k, 0]));
    for (const f of part.features) counts.set(f.kind, (counts.get(f.kind) || 0) + 1);
    const present = FEATURE_KINDS.filter(([k]) => counts.get(k) > 0);
    if (!present.length) return h("p", { class: "sp-features muted" }, "No features detected.");
    const children = [];
    present.forEach(([kind, plural, one], i) => {
      if (i) children.push(", ");
      children.push(h("button", {
        type: "button",
        class: "link",
        title: `Show ${plural} in the Features tab`,
        onclick: () => ctx.actions.setTab("features"),
      }, count(counts.get(kind), one, plural)));
    });
    return h("p", { class: "sp-features" }, children);
  }

  function travelInfo(part) {
    const limits = state.health?.limits || { x: 6, y: 10, z: 3 };
    const axes = ["x", "y", "z"].map((axis, i) => {
      const travel = limits[axis];
      const size = part.size[i];
      const stock = part.stock[i];
      const scale = Math.max(travel, stock);
      const over = stock > travel;
      const pct = (v) => `${Math.min(100, (v / scale) * 100)}%`;
      return { axis, travel, size, stock, over, pct };
    });
    return { axes, over: axes.some((a) => a.over) };
  }

  function travelTable(info) {
    const row = ({ axis, travel, size, stock, over, pct }) => {
      const tooltip = `Part ${fix(size, 3)} in (${mm(size)} mm) / Stock ${fix(stock, 3)} in (${mm(stock)} mm) / Travel ${fix(travel, 2)} in`;
      return h("tr", { class: over ? "over" : null, title: tooltip },
        h("th", { scope: "row", class: "sp-axis" }, axis.toUpperCase()),
        h("td", { class: "sp-bar-cell" },
          h("div", { class: "bar", role: "img", "aria-label": `${axis.toUpperCase()}: part ${fix(size, 3)} inch, stock ${fix(stock, 3)} inch, travel ${travel} inch` },
            h("span", { class: "bar-travel", style: `width:${pct(travel)}` }),
            h("span", { class: "bar-stock", style: `width:${pct(stock)}` }),
            h("span", { class: "bar-part", style: `width:${pct(size)}` }),
            over ? h("span", { class: "bar-limit", style: `left:${pct(travel)}` }) : null)),
        h("td", { class: "num mono" }, fix(size, 3)),
        h("td", { class: "num mono" }, fix(stock, 3)),
        h("td", { class: "num mono" }, fix(travel, 2)),
        h("td", { class: "sp-result" }, over ? stateTag("error", "Exceeds travel") : stateTag("ok", "Fits")));
    };
    return h("table", { class: "sp-travel", "aria-label": "Travel check, sizes in inches" },
      h("thead", null, h("tr", null,
        h("th", { scope: "col", class: "sp-axis" }, "Axis"),
        h("th", { scope: "col", class: "sp-bar-cell" }, h("span", { class: "sr-only" }, "Part inside stock inside travel")),
        h("th", { scope: "col", class: "num" }, "Part (in)"),
        h("th", { scope: "col", class: "num" }, "Stock"),
        h("th", { scope: "col", class: "num" }, "Travel"),
        h("th", { scope: "col", class: "sp-result" }, h("span", { class: "sr-only" }, "Result")))),
      h("tbody", null, info.axes.map(row)));
  }

  function heightInfo(job) {
    const nose = state.health?.limits?.nose_to_table ?? NOSE_TO_TABLE;
    const s = job.settings;
    const base = s.fixture_height + job.part.stock[2] + s.clearance_z;
    const used = (job.plan?.operations || []).map((op) => toolById(op.tool_id)).filter(Boolean);
    const longest = used.reduce((a, t) => (!a || t.stickout > a.stickout ? t : a), null);
    const total = base + (longest?.stickout || 0);
    const scale = Math.max(nose, total);
    const pct = (v) => `${(v / scale) * 100}%`;
    const codes = new Set((job.findings || []).filter((f) => /^z-(stack|reach)/.test(f.code)).map((f) => `${f.code}|${f.severity}`));
    const flagged = [...codes].map((c) => c.split("|"));
    const bad = total > nose || flagged.some(([, sev]) => sev === "error");
    const tight = !bad && flagged.some(([, sev]) => sev === "warning");
    const parts = [["fixture", s.fixture_height], ["stock", job.part.stock[2]], ["clearance", s.clearance_z]];
    if (longest) parts.push(["stickout", longest.stickout]);
    return { nose, longest, total, flagged, bad, tight, parts, pct };
  }

  function mono(v) {
    return h("span", { class: "mono" }, v);
  }

  function heightStack(info) {
    const { nose, longest, total, flagged, bad, tight, parts, pct } = info;
    let tag;
    if (bad) tag = stateTag("error", "Too tall");
    else if (tight) tag = stateTag("warning", "Tight");
    else if (longest) tag = stateTag("ok", "Clears");
    else tag = stateTag("info", "Stickout not added");

    const sum = [];
    parts.forEach(([name, v], i) => {
      if (i) sum.push(" + ");
      sum.push(`${name} `, mono(fix(v, 3)));
    });
    sum.push(" = ", mono(fix(total, 3)), " of ", mono(fix(nose, 2)), " in");

    const explain = longest
      ? ["Longest tool used: T", mono(String(longest.t)), ", stickout ", mono(fix(longest.stickout, 3)),
        " in. Spindle nose to table is ", mono(String(nose)), " in at most."]
      : total > nose
        ? ["Already over ", mono(String(nose)), " in (spindle nose to table) before any tool stickout."]
        : ["Tool stickout is still to be added: ", mono(fix(nose - total, 3)), " in is left for it."];

    return h("div", { class: `sp-hstack${bad ? " is-over" : ""}` },
      h("div", { class: "sp-subhead" },
        h("h3", null, "Height stack"),
        tag),
      h("div", { class: "hstack-bar", role: "img", "aria-label": `Height stack ${fix(total, 3)} of ${nose} inch` },
        parts.map(([name, v]) => h("span", { class: `hseg hs-${name}`, style: `width:${pct(v)}`, title: `${name} ${fix(v, 3)} in` })),
        total > nose ? h("span", { class: "bar-limit", style: `left:${pct(nose)}` }) : null),
      h("ul", { class: "hstack-legend" }, parts.map(([name, v]) => h("li", null,
        h("span", { class: `hswatch hs-${name}`, "aria-hidden": "true" }),
        h("span", { class: "hstack-name" }, STACK_NAMES[name] || name),
        h("span", { class: "hstack-val" }, fix(v, 3))))),
      h("p", { class: "sp-explain" },
        h("span", { class: "sp-sum" }, sum),
        h("span", { class: "muted" }, explain),
        flagged.length ? h("span", null, `See findings: ${flagged.map(([code]) => code).join(", ")}`) : null));
  }

  function renderSummary(job) {
    const active = document.activeElement;
    const focusKey = active && summary.contains(active) && active.dataset ? active.dataset.focus || "" : "";
    clear(summary);
    clear(extra);
    const part = job.part;
    if (!part) return;
    const findings = [...part.findings].sort(bySeverity);
    const headroom = (job.findings || []).find((f) => f.code === "vise-headroom");
    const headroomNote = headroom
      ? h("div", { class: "headroom-callout", role: "note" },
        h("p", null, headroom.message),
        h("button", { type: "button", dataset: { focus: "hold-board" }, onclick: holdOnBoard }, "Hold on the sacrificial board instead"),
        state.settingsDraft.workholding === "board"
          ? h("p", { class: "hint" }, "Press Re-analyze to apply.")
          : null)
      : null;
    const travel = travelInfo(part);
    const height = heightInfo(job);
    const verdict = travel.over
      ? stateTag("error", "Exceeds travel")
      : height.bad
        ? stateTag("error", "Too tall")
        : stateTag("ok", "Fits the machine");

    summary.append(
      h("section", { class: "sp-sec", "aria-labelledby": "part-heading" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading", id: "part-heading" }, "Detected part")),
        h("div", { class: "part-size-big" },
          h("span", { class: "size-in" },
            `${fix(part.size[0], 3)} x ${fix(part.size[1], 3)} x `,
            h("span", { class: "nowrap" }, `${fix(part.size[2], 3)} in`)),
          h("span", { class: "size-mm" }, `${mm(part.size[0])} x ${mm(part.size[1])} x ${mm(part.size[2])} mm`)),
        h("p", { class: "sp-verdict" }, verdict),
        featureCounts(part),
        travelTable(travel),
        heightStack(height),
        h("p", { class: "hint" }, `The STEP file declares its units as ${part.source_units}. Values here are converted to inches.`)),
      h("section", { class: "sp-sec" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading", id: "orientation-heading" }, "Best orientation")),
        advisor.el),
      h("section", { class: "sp-sec" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading" }, "Minimum stock")),
        headroomNote,
        stockSlot),
      h("section", { class: "sp-sec" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading" }, "Preflight")),
        findings.length
          ? h("ul", { class: "findings" }, findings.map((f) => findingItem(f, ctx)))
          : h("p", null, stateTag("ok", "No preflight findings"))),
    );

    // review.ran_on says which models answered; without it, read the agent log
    const ran = job.review?.ran_on
      || (job.log || []).filter((t) => t.agent === "Geometry & Preflight" && t.status === "done");
    const models = [...new Map(ran.filter((r) => r.tier !== "rules").map((r) => [`${r.tier} ${r.model || ""}`, r])).values()];
    const bytes = { in3: fix(part.volume, 3), cm3: fix(part.volume * 16.387064, 2) };
    extra.append(
      h("section", { class: "sp-sec" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading" }, "Review")),
        h("p", { class: "review-by" }, models.length
          ? ["Models used for this review: ", models.map((r) => h("span", { class: "ran-on" }, tierBadge(r.tier), r.model ? h("span", { class: "mono" }, r.model) : null))]
          : ["No AI review ran. ", tierBadge("rules")]),
        job.review?.summary ? h("p", null, job.review.summary) : null,
        job.review?.unit_note ? h("p", null, job.review.unit_note) : null),
      h("section", { class: "sp-sec" },
        h("div", { class: "sp-head" }, h("h2", { class: "sp-heading" }, "STEP file")),
        h("dl", { class: "meta" },
          [["File", part.filename], ["Source unit", part.source_units], ["Solids", part.solids],
            ["Volume", `${bytes.in3} in3 / ${bytes.cm3} cm3`],
            ...Object.entries(part.metadata || {}).map(([k, v]) => [k.replace(/_/g, " "), v || "not given"])]
            .map(([k, v]) => [h("dt", null, k), h("dd", null, v)]))),
    );

    if (focusKey) {
      const next = [...summary.querySelectorAll("[data-focus]")].find((n) => n.dataset.focus === focusKey);
      if (next) next.focus({ preventScroll: true });
    }
  }

  // ---------------- minimum stock ----------------

  function stockKeyFor(job) {
    const s = job.settings;
    return JSON.stringify([state.jobId, job.part.size, s.workholding, s.margin_xy, s.top_allowance, s.grip_depth, s.fixture_height, s.up_axis]);
  }

  function syncStock(job) {
    if (!job.part) {
      stockKey = null;
      stockRendered = null;
      clear(stockSlot);
      return;
    }
    const key = stockKeyFor(job);
    if (key !== stockKey) {
      stockKey = key;
      stockPlan = null;
      stockError = null;
      stockPending = true;
      stockRendered = null;
      const seq = ++stockSeq;
      const id = state.jobId;
      api.stockPlan(id).then((plan) => {
        if (seq !== stockSeq) return;
        stockPending = false;
        stockPlan = plan;
        if (state.jobId === id && state.job?.part && stockKeyFor(state.job) === key) {
          stockRendered = null;
          renderStock(state.job);
        }
      }, (err) => {
        if (seq !== stockSeq) return;
        stockPending = false;
        stockError = err.message;
        if (state.jobId === id && state.job?.part && stockKeyFor(state.job) === key) {
          stockRendered = null;
          renderStock(state.job);
        }
      });
    }
    renderStock(job);
  }

  function renderStock(job) {
    if (stockRendered === stockKey) return;
    stockRendered = stockKey;
    clear(stockSlot);
    if (stockError) stockSlot.append(h("p", { class: "field-error" }, stateTag("error", stockError)));
    else if (stockPlan) {
      stockSlot.append(stockCard(stockPlan, {
        up_axis: job.settings.up_axis,
        fixture_height: job.settings.fixture_height,
        showDiagram: false,
      }));
    } else if (stockPending) {
      stockSlot.append(
        h("p", { class: "muted sp-state-line" }, "Working out the stock size..."),
        skeletonLines());
    }
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      if (builtFor !== state.jobId) {
        builtFor = state.jobId;
        signature = "";
        emptyKey = "";
        stockKey = null;
        stockPlan = null;
        stockError = null;
        stockPending = false;
        stockRendered = null;
        stockSeq++;
      }
      const next = JSON.stringify([state.jobId, job.part && [job.part.size, job.part.stock, job.part.findings, job.part.metadata, job.part.source_units, job.part.features],
        job.review, job.settings, job.plan?.operations.map((o) => o.tool_id), job.tools?.map((t) => [t.id, t.stickout]), job.findings.filter((f) => f.code.startsWith("z-") || f.code === "vise-headroom"), state.settingsDraft.workholding,
        (job.log || []).filter((t) => t.agent === "Geometry & Preflight").map((t) => [t.tier, t.status]),
        state.tools.map((t) => [t.id, t.stickout]), state.health?.limits]);
      if (next !== signature) {
        signature = next;
        renderSummary(job);
      }
      renderEmpty(job);

      const hint = hintSlots.get("fixture_height");
      if (hint) hint.textContent = vHint(job.settings, state.settingsDraft);
      if (job.part) {
        syncStock(job);
        advisor.update(job);
      } else {
        clear(stockSlot);
        stockRendered = null;
        advisor.update(job);
      }
      const oHeading = summary.querySelector("#orientation-heading");
      if (oHeading) oHeading.textContent = advisor.el.dataset.fit === "none" ? "Orientation options" : "Best orientation";

      const bad = problems();
      const running = isRunning();
      const vNow = values();
      for (const spec of FIELDS) {
        const input = inputs.get(spec.key);
        const shown = isVisible(spec, vNow);
        input.closest(".field").hidden = !shown;
        // never overwrite a field the user has edited or is typing in
        if (!(spec.key in state.settingsDraft) && document.activeElement !== input) {
          if (spec.check) input.checked = !!job.settings[spec.key];
          else input.value = String(job.settings[spec.key]);
        } else if (!(spec.key in state.settingsDraft) && spec.check) input.checked = !!job.settings[spec.key];
        if (spec.key in state.settingsDraft) {
          const v = state.settingsDraft[spec.key];
          if (spec.check) input.checked = v;
          else if (document.activeElement !== input) input.value = String(v);
        }
        input.disabled = running || !shown;
        input.closest(".field").classList.toggle("changed", shown && spec.key in state.settingsDraft);
        const slot = errorSlots.get(spec.key);
        const error = shown ? bad.get(spec.key) : "";
        slot.textContent = error || "";
        slot.hidden = !error;
        input.setAttribute("aria-invalid", error ? "true" : "false");
      }

      const dirty = settingsDirty();
      discard.hidden = !dirty;
      reButton.hidden = !dirty;
      reButton.disabled = running || state.busy || bad.size > 0 || opsDirty();
      genButton.textContent = job.programs ? "Regenerate G-code" : "Generate G-code";
      let why = "";
      if (running) why = "Working...";
      else if (bad.size) why = "Fix the marked settings first.";
      else if (opsDirty()) why = "Apply or discard your operation edits first.";
      else if (dirty) why = "Re-analyze or discard your settings changes first.";
      else if (!job.part) why = "There is no analyzed part.";
      genButton.disabled = !!why || state.busy;
      genButton.title = job.programs ? "Plan the operations again and write new G-code" : "";
      genButton.classList.toggle("primary", !dirty && !job.programs);
      reButton.classList.toggle("primary", dirty);
      reason.textContent = why || (job.programs ? "Regenerating plans again and replaces your operation edits." : "");
    },
  };
}

// Tab 1: size against the machine, preflight findings, job settings, generate.

import { h, clear, fix, mm, isNum, tierBadge, state as stateTag, MATERIALS } from "../dom.js";
import { state, isRunning, settingsDirty, opsDirty, toolById } from "../store.js";
import { findingItem, bySeverity } from "./findings.js";
import { api } from "../api.js";

const NOSE_TO_TABLE = 3.2; // Haas Desktop Mill, spindle nose to table maximum (DESIGN.md section 6)

const GROUPS = [
  ["Material and orientation", [
    { key: "material", label: "Material", options: MATERIALS },
    { key: "up_axis", label: "Model axis that points up", options: ["+Z", "-Z", "+X", "-X", "+Y", "-Y"].map((v) => [v, v]) },
    { key: "rotate_z", label: "Rotate on the table", options: [[0, "0 deg"], [90, "90 deg"]], number: true },
  ]],
  ["Stock and fixture", [
    { key: "margin_xy", label: "Stock margin per side", unit: "in", min: 0, max: 3 },
    { key: "top_allowance", label: "Top allowance", unit: "in", min: 0, max: 1 },
    { key: "fixture_height", label: "Fixture height", unit: "in", min: 0, above: true, max: 3, hint: "Table to stock bottom. Includes the spoilboard, so it cannot be less than the spoilboard thickness." },
    { key: "spoilboard_thickness", label: "Spoilboard thickness", unit: "in", min: 0, above: true, max: 2 },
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

export function createPartPanel(ctx) {
  const summary = h("div");
  const extra = h("div");
  const form = h("form", { class: "settings", novalidate: true, onsubmit: (e) => { e.preventDefault(); reanalyze(); } });
  const suggestions = h("div", { class: "suggestions" });
  const inputs = new Map();
  const errorSlots = new Map();

  const discard = h("button", { type: "button", onclick: () => { state.settingsDraft = {}; ctx.actions.render(); } }, "Discard changes");
  const reButton = h("button", { type: "button", class: "primary", onclick: () => reanalyze() }, "Re-analyze");
  const genButton = h("button", { type: "button", onclick: () => ctx.actions.generate() }, "Generate G-code");
  const reason = h("p", { class: "action-reason" });
  const actions = h("div", { class: "actions sticky" }, discard, reButton, genButton, reason);
  const empty = h("p", { class: "muted pad" });
  const el = h("div", { class: "part" }, empty, summary, form, extra, actions);

  let signature = "";
  let builtFor = null;

  function field(spec) {
    const id = `set-${spec.key}`;
    const error = h("p", { class: "field-error", id: `${id}-error`, hidden: true });
    const hint = spec.hint ? h("p", { class: "hint", id: `${id}-hint` }, spec.hint) : null;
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
    h("h2", null, "Setup"),
    ...GROUPS.map(([title, fields], i) => h("fieldset", null,
      h("legend", null, title),
      h("div", { class: "field-grid" }, fields.map(field)),
      i === 0 ? [h("button", { type: "button", class: "suggest", onclick: suggest }, "Suggest orientation"), suggestions] : null)),
    h("details", { class: "advanced" }, h("summary", null, "Advanced"), h("div", { class: "field-grid" }, ADVANCED.map(field))),
  );

  function edit(spec, input) {
    let value;
    if (spec.check) value = input.checked;
    else if (spec.options) value = spec.number ? Number(input.value) : input.value;
    else value = input.value.trim() === "" || !Number.isFinite(Number(input.value)) ? input.value : Number(input.value);
    if (value === state.job.settings[spec.key]) delete state.settingsDraft[spec.key];
    else state.settingsDraft[spec.key] = value;
    ctx.actions.render();
  }

  const values = () => ({ ...state.job.settings, ...state.settingsDraft });

  function problems() {
    const v = values();
    const out = new Map();
    for (const spec of FIELDS) {
      if (spec.options || spec.check) continue;
      const x = v[spec.key];
      if (!isNum(x)) out.set(spec.key, "Enter a number.");
      else if (spec.integer && !Number.isInteger(x)) out.set(spec.key, "Enter a whole number.");
      else if (spec.above && x <= spec.min) out.set(spec.key, `Must be more than ${spec.min}.`);
      else if (x < spec.min) out.set(spec.key, `Must be at least ${spec.min}.`);
      else if (x > spec.max) out.set(spec.key, `Must be ${spec.max} or less.`);
    }
    if (!out.has("fixture_height") && isNum(v.spoilboard_thickness) && v.fixture_height < v.spoilboard_thickness) {
      out.set("fixture_height", `Must be at least the spoilboard thickness (${v.spoilboard_thickness} in).`);
    }
    if (!out.has("clearance_z") && isNum(v.retract_z) && v.clearance_z <= v.retract_z) {
      out.set("clearance_z", `Must be higher than the retract plane (${v.retract_z} in).`);
    }
    return out;
  }

  function reanalyze() {
    if (!settingsDirty() || problems().size || opsDirty() || isRunning() || state.busy) return;
    ctx.actions.applySettings(values());
  }

  async function suggest() {
    const id = state.jobId;
    clear(suggestions).append(h("p", { class: "muted" }, "Checking orientations..."));
    try {
      const list = await api.orientations(id);
      if (id !== state.jobId) return;
      renderSuggestions(list || []);
    } catch (err) {
      if (id === state.jobId) clear(suggestions).append(h("p", { class: "field-error" }, err.message));
    }
  }

  function renderSuggestions(list) {
    clear(suggestions);
    if (!list.length) return suggestions.append(h("p", { class: "muted" }, "No orientation suggestions."));
    suggestions.append(
      h("p", { class: "hint" }, "Best first. Choose one, then Re-analyze."),
      h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Up"), h("th", null, "Rotate"), h("th", null, "Size (in)"), h("th", null, "Travel"), h("th", { class: "num" }, "Unreachable"), h("th", null, h("span", { class: "sr-only" }, "Use")))),
        h("tbody", null, list.map((o) => h("tr", null,
          h("td", { class: "mono" }, o.up_axis),
          h("td", { class: "mono" }, `${o.rotate_z}`),
          h("td", { class: "mono" }, o.size.map((n) => fix(n, 3)).join(" x ")),
          h("td", null, o.fits ? stateTag("ok", "Fits") : stateTag("error", "Too big")),
          h("td", { class: "num mono" }, o.unreachable_count),
          h("td", null, h("button", { type: "button", onclick: () => use(o) }, "Use")))))));
  }

  function use(o) {
    for (const key of ["up_axis", "rotate_z"]) {
      inputs.get(key).value = String(o[key]);
      edit(FIELDS.find((f) => f.key === key), inputs.get(key));
    }
  }

  // ---------------- size and height ----------------

  function sizeBars(part) {
    const limits = state.health?.limits || { x: 6, y: 10, z: 3 };
    return h("div", { class: "bars" }, ["x", "y", "z"].map((axis, i) => {
      const travel = limits[axis];
      const size = part.size[i];
      const stock = part.stock[i];
      const scale = Math.max(travel, stock);
      const over = stock > travel;
      const pct = (v) => `${Math.min(100, (v / scale) * 100)}%`;
      return h("div", { class: `bar-row${over ? " over" : ""}` },
        h("span", { class: "bar-axis" }, axis.toUpperCase()),
        h("div", { class: "bar", role: "img", "aria-label": `${axis.toUpperCase()}: part ${fix(size, 3)} inch, stock ${fix(stock, 3)} inch, travel ${travel} inch` },
          h("span", { class: "bar-stock", style: `width:${pct(stock)}` }),
          h("span", { class: "bar-part", style: `width:${pct(size)}` }),
          over ? h("span", { class: "bar-limit", style: `left:${pct(travel)}` }) : null),
        over ? stateTag("error", "Exceeds travel") : stateTag("ok", "Fits"),
        h("p", { class: "bar-text mono" },
          h("span", null, `Part ${fix(size)} in / ${mm(size)} mm`),
          h("span", { class: "muted" }, `Stock ${fix(stock)} in / ${mm(stock)} mm, travel ${fix(travel, 2)} in`)));
    }));
  }

  function heightStack(job) {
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
    let tag;
    if (bad) tag = stateTag("error", "Too tall");
    else if (tight) tag = stateTag("warning", "Tight");
    else if (longest) tag = stateTag("ok", "Clears");
    else tag = stateTag("info", "Stickout not added");

    const parts = [["fixture", s.fixture_height], ["stock", job.part.stock[2]], ["clearance", s.clearance_z]];
    if (longest) parts.push(["stickout", longest.stickout]);

    return h("div", { class: `bar-row stack${bad ? " over" : ""}` },
      h("span", { class: "bar-axis" }, "Height stack"),
      h("div", { class: "bar", role: "img", "aria-label": `Height stack ${fix(total, 3)} of ${nose} inch` },
        parts.map(([name, v]) => h("span", { class: `seg seg-${name}`, style: `width:${pct(v)}`, title: `${name} ${fix(v, 3)} in` })),
        total > nose ? h("span", { class: "bar-limit", style: `left:${pct(nose)}` }) : null),
      tag,
      h("p", { class: "bar-text mono" },
        h("span", null, `${parts.map(([name, v]) => `${name} ${fix(v, 3)}`).join(" + ")} = ${fix(total, 3)} of ${fix(nose, 2)} in`),
        h("span", { class: "muted" }, longest
          ? `Longest tool used: T${longest.t}, stickout ${fix(longest.stickout, 3)} in. Spindle nose to table is ${nose} in at most.`
          : total > nose
            ? `Already over ${nose} in (spindle nose to table) before any tool stickout.`
            : `Tool stickout is still to be added: ${fix(nose - total, 3)} in is left for it.`),
        flagged.length ? h("span", null, `See findings: ${flagged.map(([code]) => code).join(", ")}`) : null));
  }

  function renderSummary(job) {
    clear(summary);
    clear(extra);
    const part = job.part;
    if (!part) return;
    const findings = [...part.findings].sort(bySeverity);
    summary.append(
      h("section", null,
        h("h2", null, "Size against the machine"),
        sizeBars(part),
        heightStack(job),
        h("p", { class: "hint" }, `The STEP file declares its units as ${part.source_units}. Values here are converted to inches.`)),
      h("section", null,
        h("h2", null, "Preflight"),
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
      h("section", null,
        h("h2", null, "Review"),
        h("p", { class: "review-by" }, models.length
          ? ["Models used for this review: ", models.map((r) => h("span", { class: "ran-on" }, tierBadge(r.tier), r.model ? h("span", { class: "mono" }, r.model) : null))]
          : ["No AI review ran. ", tierBadge("rules")]),
        job.review?.summary ? h("p", null, job.review.summary) : null,
        job.review?.unit_note ? h("p", null, job.review.unit_note) : null),
      h("section", null,
        h("h2", null, "STEP file"),
        h("dl", { class: "meta" },
          [["File", part.filename], ["Source unit", part.source_units], ["Solids", part.solids],
            ["Volume", `${bytes.in3} in3 / ${bytes.cm3} cm3`],
            ...Object.entries(part.metadata || {}).map(([k, v]) => [k.replace(/_/g, " "), v || "not given"])]
            .map(([k, v]) => [h("dt", null, k), h("dd", null, v)]))),
    );
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      if (builtFor !== state.jobId) {
        builtFor = state.jobId;
        clear(suggestions);
        signature = "";
      }
      const next = JSON.stringify([state.jobId, job.part && [job.part.size, job.part.stock, job.part.findings, job.part.metadata, job.part.source_units],
        job.review, job.settings, job.plan?.operations.map((o) => o.tool_id), job.tools?.map((t) => [t.id, t.stickout]), job.findings.filter((f) => f.code.startsWith("z-")),
        (job.log || []).filter((t) => t.agent === "Geometry & Preflight").map((t) => [t.tier, t.status]),
        state.tools.map((t) => [t.id, t.stickout]), state.health?.limits]);
      if (next !== signature) {
        signature = next;
        renderSummary(job);
      }
      empty.hidden = !!job.part;
      empty.textContent = job.status === "failed" ? "No part could be read from this file." : "Reading the part...";

      const bad = problems();
      const running = isRunning();
      for (const spec of FIELDS) {
        const input = inputs.get(spec.key);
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
        input.disabled = running;
        input.closest(".field").classList.toggle("changed", spec.key in state.settingsDraft);
        const slot = errorSlots.get(spec.key);
        slot.textContent = bad.get(spec.key) || "";
        slot.hidden = !bad.has(spec.key);
        input.setAttribute("aria-invalid", bad.has(spec.key) ? "true" : "false");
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
      genButton.classList.toggle("primary", !dirty);
      reason.textContent = why || (job.programs ? "Regenerating plans again and replaces your operation edits." : "");
    },
  };
}

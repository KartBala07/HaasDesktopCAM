// Tool library: list by type, edit a tool and its cutting data, record calibration.
// Unsaved edits are kept per tool until saved or discarded, even if the dialog is closed.

import { h, clear, state as stateTag, MATERIALS, TOOL_KINDS } from "./dom.js";
import { state } from "./store.js";
import { api } from "./api.js";

const ER11_MAX = 0.276;
const FIELDS = [
  ["name", "Name", "text"],
  ["kind", "Type", "kind"],
  ["diameter", "Diameter (in)", "num"],
  ["shank_diameter", "Shank diameter (in)", "num"],
  ["flutes", "Flutes", "int"],
  ["flute_length", "Flute length (in)", "num"],
  ["stickout", "Stickout (in)", "num"],
  ["tip_angle", "Tip angle (deg)", "opt"],
  ["tip_diameter", "Tip diameter (in)", "num"],
  ["t", "Tool slot T", "int"],
  ["h", "Length offset H", "int"],
  ["d", "Diameter offset D", "int"],
];
const CUTTING = [["rpm", "RPM"], ["feed", "Feed ipm"], ["plunge", "Plunge ipm"], ["stepdown", "Stepdown in"], ["stepover", "Stepover in"], ["peck", "Peck in"]];
const METHODS = [["", "Not set"], ["paper", "Paper"], ["gauge_block", "Gauge block"], ["touch_probe", "Touch probe"]];
const CAL_NUMBERS = [["gauge_thickness", "Gauge thickness (in)"], ["measured_length", "Measured length, H geometry (in)"], ["measured_diameter", "Measured diameter (in)"], ["runout", "Runout (in)"]];

const toText = (v) => (v === null || v === undefined ? "" : String(v));

function toDraft(tool) {
  const draft = Object.fromEntries(FIELDS.map(([k]) => [k, toText(tool[k])]));
  draft.enabled = tool.enabled !== false;
  draft.cutting = Object.fromEntries(MATERIALS.map(([m]) => [m, Object.fromEntries(CUTTING.map(([k]) => [k, toText(tool.cutting?.[m]?.[k])]))]));
  return draft;
}

function calDraft(tool) {
  const c = tool.calibration || {};
  return {
    method: c.method || "", notes: c.notes || "",
    ...Object.fromEntries(CAL_NUMBERS.map(([k]) => [k, toText(c[k])])),
  };
}

/** Draft -> Tool; throws with a sentence naming the first bad field. */
function fromDraft(id, draft, calibration) {
  const number = (text, label, { optional = false, integer = false } = {}) => {
    const s = String(text).trim();
    if (!s) {
      if (optional) return null;
      throw new Error(`${label} is required.`);
    }
    const n = Number(s);
    if (!Number.isFinite(n) || (integer && !Number.isInteger(n))) throw new Error(`${label} must be ${integer ? "a whole number" : "a number"}.`);
    return n;
  };
  const tool = { id, enabled: draft.enabled, calibration };
  for (const [key, label, type] of FIELDS) {
    if (type === "text" || type === "kind") tool[key] = draft[key].trim();
    else tool[key] = number(draft[key], label, { optional: type === "opt", integer: type === "int" });
  }
  if (!tool.name) throw new Error("Name is required.");
  tool.cutting = {};
  for (const [m, title] of MATERIALS) {
    const row = draft.cutting[m];
    if (CUTTING.every(([k]) => !row[k].trim())) continue;
    tool.cutting[m] = Object.fromEntries(CUTTING.map(([k, label]) =>
      [k, number(row[k], `${title} ${label}`, { optional: k === "peck", integer: k === "rpm" })]));
  }
  return tool;
}

export function createToolsDialog(dialog, { onChanged }) {
  const drafts = new Map(); // id -> draft
  const calDrafts = new Map();
  const unsaved = new Map(); // new tools not yet on the server: id -> Tool
  let selected = null;
  let status = null; // {kind, text}
  let confirmDelete = false;
  let busy = false;

  const list = h("nav", { class: "tool-list", "aria-label": "Tools by type" });
  const editor = h("div", { class: "tool-editor" });
  dialog.append(
    h("header", { class: "dialog-head" },
      h("h2", { id: "tools-title" }, "Tool library"),
      h("button", { type: "button", onclick: addTool }, "New tool"),
      h("button", { type: "button", onclick: () => dialog.close() }, "Close")),
    h("div", { class: "dialog-body" }, list, editor));

  const all = () => [...state.tools, ...unsaved.values()];
  const current = () => all().find((t) => t.id === selected) || null;

  function addTool() {
    const id = `user-${Date.now().toString(36)}`;
    const used = new Set(all().map((t) => t.t));
    let slot = 1;
    while (used.has(slot)) slot++;
    unsaved.set(id, {
      id, name: "New tool", kind: "flat", diameter: 0.125, shank_diameter: 0.125, flutes: 2,
      flute_length: 0.5, stickout: 0.8, tip_angle: null, tip_diameter: 0, t: slot, h: slot, d: slot,
      cutting: {}, calibration: {}, enabled: true,
    });
    choose(id);
    editor.querySelector("input")?.select();
  }

  function choose(id) {
    selected = id;
    status = null;
    confirmDelete = false;
    renderList();
    renderEditor();
  }

  function renderList() {
    clear(list);
    for (const [kind, , plural] of TOOL_KINDS) {
      const tools = all().filter((t) => (unsaved.has(t.id) ? drafts.get(t.id)?.kind || t.kind : t.kind) === kind).sort((a, b) => a.t - b.t);
      if (!tools.length) continue;
      list.append(h("h3", null, plural), h("ul", null, tools.map((t) => h("li", null,
        h("button", { type: "button", "aria-current": t.id === selected ? "true" : null, onclick: () => choose(t.id) },
          h("span", { class: "mono slot" }, `T${t.t}`),
          h("span", null, t.name,
            h("span", { class: "tool-flags" },
              t.calibration?.calibrated_at ? stateTag("ok", "Calibrated") : stateTag("warning", "Not calibrated"),
              t.enabled === false ? h("span", null, "Disabled") : null,
              unsaved.has(t.id) || drafts.has(t.id) || calDrafts.has(t.id) ? h("span", null, "Unsaved") : null)))))));
    }
    if (!list.childElementCount) list.append(h("p", { class: "muted pad" }, "The library is empty."));
  }

  async function run(action, done) {
    if (busy) return;
    busy = true;
    status = { kind: "info", text: "Saving..." };
    renderEditor();
    try {
      await action();
      state.tools = await api.tools();
      status = { kind: "ok", text: done };
      onChanged();
    } catch (err) {
      status = { kind: "error", text: err.message };
    }
    busy = false;
    renderList();
    renderEditor();
  }

  function save() {
    const tool = current();
    let next;
    try {
      next = fromDraft(tool.id, drafts.get(tool.id) || toDraft(tool), tool.calibration || {});
    } catch (err) {
      status = { kind: "error", text: err.message };
      return renderStatus();
    }
    run(async () => {
      if (unsaved.has(tool.id)) {
        const created = await api.createTool(next);
        unsaved.delete(tool.id);
        selected = created?.id || tool.id;
      } else await api.saveTool(next);
      drafts.delete(tool.id);
    }, "Tool saved.");
  }

  function remove() {
    const tool = current();
    if (unsaved.has(tool.id)) {
      unsaved.delete(tool.id);
      drafts.delete(tool.id);
      return choose(null);
    }
    if (!confirmDelete) {
      confirmDelete = true;
      return renderEditor();
    }
    confirmDelete = false;
    run(async () => {
      await api.deleteTool(tool.id);
      drafts.delete(tool.id);
      calDrafts.delete(tool.id);
      selected = null;
    }, "Tool deleted.");
  }

  function calibrate() {
    const tool = current();
    const draft = calDrafts.get(tool.id) || calDraft(tool);
    const body = { method: draft.method || null, notes: draft.notes, calibrated_at: new Date().toISOString() };
    let problem = draft.method ? "" : "Choose the calibration method.";
    for (const [key, label] of CAL_NUMBERS) {
      const s = draft[key].trim();
      body[key] = s ? Number(s) : null;
      if (s && !Number.isFinite(body[key])) problem = `${label} must be a number.`;
    }
    if (!problem && body.measured_length === null) problem = "Enter the measured length.";
    if (problem) {
      status = { kind: "error", text: problem };
      return renderStatus();
    }
    run(async () => {
      await api.calibrate(tool.id, body);
      calDrafts.delete(tool.id);
    }, "Calibration saved.");
  }

  function clearCalibration() {
    const tool = current();
    run(async () => {
      await api.saveTool({ ...tool, calibration: {} });
      calDrafts.delete(tool.id);
    }, "Calibration cleared.");
  }

  let statusSlot = null;
  function renderStatus() {
    if (!statusSlot) return;
    clear(statusSlot);
    if (status) statusSlot.append(stateTag(status.kind, status.text));
  }

  function renderEditor() {
    const scroll = editor.scrollTop;
    const focused = editor.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    clear(editor);
    const tool = current();
    if (!tool) {
      statusSlot = h("p", { role: "status" });
      editor.append(h("p", { class: "muted pad" }, "Choose a tool on the left, or add a new one."), statusSlot);
      return renderStatus();
    }
    const draft = drafts.get(tool.id) || toDraft(tool);
    const cal = calDrafts.get(tool.id) || calDraft(tool);
    const hints = h("ul", { class: "tool-hints" });
    const showHints = () => {
      clear(hints);
      if (draft.h.trim() !== draft.t.trim()) hints.append(h("li", null, stateTag("warning", "H differs from T. Haas setting 15 needs them equal, and a program with H other than T is rejected.")));
      if (Number(draft.shank_diameter) > ER11_MAX) hints.append(h("li", null, stateTag("error", `An ER11 collet takes shanks up to ${ER11_MAX} in.`)));
    };
    const edit = (apply) => {
      const first = !drafts.has(tool.id);
      apply(draft);
      drafts.set(tool.id, draft);
      showHints();
      if (first) renderList();
    };
    const editCal = (key, value) => {
      const first = !calDrafts.has(tool.id);
      cal[key] = value;
      calDrafts.set(tool.id, cal);
      if (first) renderList();
    };
    const input = (key, value, onInput, type = "number", extra = {}) =>
      h("input", { type, step: type === "number" ? "any" : null, class: type === "number" ? "mono" : null, value, dataset: { key }, oninput: (e) => onInput(e.target.value), ...extra });
    const select = (key, value, options, onChange) =>
      h("select", { dataset: { key }, value, onchange: (e) => onChange(e.target.value) }, options.map(([v, t]) => h("option", { value: v }, t)));

    const form = h("form", { novalidate: true, onsubmit: (e) => { e.preventDefault(); save(); } },
      h("div", { class: "field-grid wide" },
        FIELDS.map(([key, label, type]) => h("label", { class: "field" },
          h("span", null, label),
          type === "kind"
            ? select(key, draft[key], TOOL_KINDS.map(([v, t]) => [v, t]), (v) => edit((d) => { d[key] = v; }))
            : input(key, draft[key], (v) => edit((d) => { d[key] = v; }), type === "text" ? "text" : "number"))),
        h("label", { class: "field field-check" },
          h("input", { type: "checkbox", checked: draft.enabled, dataset: { key: "enabled" }, onchange: (e) => edit((d) => { d.enabled = e.target.checked; }) }),
          h("span", null, "Enabled for planning"))),
      hints,
      h("h3", null, "Cutting data by material"),
      h("p", { class: "hint" }, "Leave a material's row blank to get starting values when you save."),
      h("table", { class: "cutting" },
        h("thead", null, h("tr", null, h("th", null, "Material"), CUTTING.map(([, label]) => h("th", { class: "num" }, label)))),
        h("tbody", null, MATERIALS.map(([m, title]) => h("tr", null,
          h("th", { scope: "row" }, title),
          CUTTING.map(([k, label]) => h("td", null,
            input(`${m}.${k}`, draft.cutting[m][k], (v) => edit((d) => { d.cutting[m][k] = v; }), "number", { "aria-label": `${title} ${label}` }))))))),
      h("div", { class: "actions" },
        h("button", { type: "submit", class: "primary", disabled: busy }, unsaved.has(tool.id) ? "Add tool" : "Save tool"),
        drafts.has(tool.id) && !unsaved.has(tool.id)
          ? h("button", { type: "button", onclick: () => { drafts.delete(tool.id); status = null; renderList(); renderEditor(); } }, "Discard changes") : null,
        h("button", { type: "button", class: "danger", disabled: busy, onclick: remove },
          unsaved.has(tool.id) ? "Discard new tool" : confirmDelete ? `Confirm: delete ${tool.name}` : "Delete tool")));

    const calibrated = tool.calibration?.calibrated_at;
    const when = calibrated ? new Date(calibrated) : null;
    statusSlot = h("p", { role: "status", class: "tool-status" });
    const calibration = unsaved.has(tool.id) ? null : h("form", {
      class: "calibration", novalidate: true, onsubmit: (e) => { e.preventDefault(); calibrate(); },
    },
      h("h3", null, "Calibration"),
      h("p", null, calibrated
        ? stateTag("ok", `Calibrated ${Number.isNaN(when.getTime()) ? calibrated : when.toLocaleString()}`)
        : stateTag("warning", "Not calibrated")),
      h("div", { class: "field-grid wide" },
        h("label", { class: "field" }, h("span", null, "Method"), select("method", cal.method, METHODS, (v) => editCal("method", v))),
        CAL_NUMBERS.map(([key, label]) => h("label", { class: "field" }, h("span", null, label), input(key, cal[key], (v) => editCal(key, v))))),
      h("label", { class: "field" }, h("span", null, "Notes"),
        h("textarea", { rows: 2, dataset: { key: "notes" }, value: cal.notes, oninput: (e) => editCal("notes", e.target.value) })),
      h("div", { class: "actions" },
        h("button", { type: "submit", class: "primary", disabled: busy }, "Save calibration"),
        calibrated ? h("button", { type: "button", disabled: busy, onclick: clearCalibration }, "Clear calibration") : null));

    showHints();
    editor.append(statusSlot, form, calibration || h("p", { class: "muted" }, "Save the tool before calibrating it."));
    renderStatus();
    editor.scrollTop = scroll;
    if (focused) editor.querySelector(`[data-key="${CSS.escape(focused)}"]`)?.focus();
  }

  function pick(id) {
    if (!id || id === selected || !all().some((t) => t.id === id)) return;
    selected = id;
    status = null;
    confirmDelete = false;
  }

  function showCalibration(id) {
    if (selected !== id) {
      status = { kind: "error", text: "That tool is no longer in the library. Generate G-code again to plan with the current tools." };
      return renderStatus();
    }
    const form = editor.querySelector("form.calibration");
    form?.scrollIntoView({ block: "start" });
    form?.querySelector('[data-key="method"]')?.focus({ preventScroll: true });
  }

  return {
    /** Show the library, optionally at one tool, and with `calibrate` at that tool's calibration form. */
    async open(id, { calibrate: toCalibration = false } = {}) {
      if (!dialog.open) dialog.showModal();
      pick(id);
      renderList();
      renderEditor();
      try {
        state.tools = await api.tools();
        pick(id);
        renderList();
        renderEditor();
        if (toCalibration) showCalibration(id);
      } catch (err) {
        status = { kind: "error", text: err.message };
        renderStatus();
      }
    },
  };
}

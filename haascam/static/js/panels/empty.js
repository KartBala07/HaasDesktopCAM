// Start screen: drop a STEP file or open a sample (with workholding and quick stock size).

import { h, clear, MATERIALS, fix } from "../dom.js";
import { state } from "../store.js";
import { api } from "../api.js";

// DESIGN.md section 10: fallback numbers when /api/health has not loaded yet
const FALLBACK_DEFAULTS = {
  board: { margin_xy: 0.35, fixture_height: 0.5, tabs: 4 },
  vise: { margin_xy: 0.1, fixture_height: 1.0, tabs: 0 },
};
const WH_LABEL = { vise: "Vise", board: "Sacrificial board" };
const WH_NOTE = {
  vise: "Clamps the stock in the vise jaws with grip stock under the part.",
  board: "Fixes the stock to a sacrificial board with tabs instead of a vise.",
};

const SVG_NS = "http://www.w3.org/2000/svg";

function svg(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== null && v !== undefined && v !== false) el.setAttribute(k, String(v));
  }
  for (const kid of kids) {
    if (kid !== null && kid !== undefined) el.append(kid);
  }
  return el;
}

function uploadIcon() {
  return svg("svg", { class: "empty-drop-icon", viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" },
    svg("path", { d: "M12 16V4.5" }),
    svg("path", { d: "M7.5 9 12 4.5 16.5 9" }),
    svg("path", { d: "M4 15.5v3A1.5 1.5 0 0 0 5.5 20h13a1.5 1.5 0 0 0 1.5-1.5v-3" }));
}

// Small line icons: each fits the part it stands for.
const SAMPLE_SHAPES = {
  mounting_plate: [
    ["rect", { x: 3, y: 6, width: 18, height: 12, rx: 1.5 }],
    ["circle", { cx: 7, cy: 10, r: 1.1 }],
    ["circle", { cx: 16, cy: 10, r: 1.1 }],
    ["circle", { cx: 11.5, cy: 14, r: 1.4 }],
    ["path", { d: "M14.5 14h3" }],
  ],
  sensor_housing: [
    ["rect", { x: 4, y: 5, width: 16, height: 14, rx: 3 }],
    ["rect", { x: 8, y: 9, width: 8, height: 6, rx: 1 }],
    ["circle", { cx: 7, cy: 8, r: 0.7 }],
    ["circle", { cx: 17, cy: 16, r: 0.7 }],
  ],
  domed_knob: [
    ["path", { d: "M4 17v-2a8 8 0 0 1 16 0v2" }],
    ["path", { d: "M3 17h18" }],
    ["path", { d: "M12 7v3" }],
  ],
  undercut_bracket: [
    ["path", { d: "M4 5h6v9h10v5H4z" }],
    ["path", { d: "M10 8h4" }],
    ["circle", { cx: 16, cy: 11, r: 1.1 }],
  ],
  oversize_rail: [
    ["rect", { x: 2, y: 9, width: 20, height: 6, rx: 1.2 }],
    ["circle", { cx: 6, cy: 12, r: 0.9 }],
    ["circle", { cx: 12, cy: 12, r: 0.9 }],
    ["circle", { cx: 18, cy: 12, r: 0.9 }],
    ["path", { d: "M2 6.5h20 M2 17.5h20" }],
  ],
  mm_plate: [
    ["rect", { x: 4, y: 6, width: 16, height: 12, rx: 1.5 }],
    ["rect", { x: 7, y: 10, width: 5, height: 4, rx: 0.8 }],
    ["circle", { cx: 16, cy: 10, r: 1 }],
    ["path", { d: "M15 14h4 M15 16h4" }],
  ],
};

const PROBLEM_SAMPLES = new Set(["undercut_bracket", "oversize_rail"]);

function sampleIcon(name) {
  const shapes = SAMPLE_SHAPES[name] || SAMPLE_SHAPES.mounting_plate;
  return svg("svg", { class: "sample-svg", viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" },
    ...shapes.map(([tag, attrs]) => svg(tag, attrs)));
}

function cleanTitle(title) {
  return String(title || "").replace(/\s*\((?:should|will)[^)]*\)\s*$/i, "");
}

function defaultsFor(mode) {
  return state.health?.workholding_defaults?.[mode] || FALLBACK_DEFAULTS[mode];
}

function nonStepMessage(fileName) {
  const ext = fileName.includes(".") ? fileName.split(".").pop().toLowerCase() : "";
  if (ext === "stl") {
    return "STL files hold only triangles: no exact curves, hole sizes or faces to machine from. Export STEP from your CAD program and drop that here instead.";
  }
  if (ext === "dxf") {
    return "DXF files are 2D drawings, not solids. Export STEP from your CAD program and drop that here instead.";
  }
  return `${fileName} is not a .step or .stp file. STEP is the only file type this app can turn into G-code.`;
}

export function createEmpty(ctx, root) {
  let samples = null;
  let samplesError = null;
  let workholding = "vise"; // DESIGN.md section 10: new jobs start in the vise
  let unit = "in";
  let quickSeq = 0;
  let quickTimer = 0;
  let quickPlan = null;
  let quickError = null;
  let quickNote = "";

  const material = h("select", { id: "new-material" }, MATERIALS.map(([v, t]) => h("option", { value: v }, t)));
  material.value = "acetal";

  const whButtons = ["vise", "board"].map((mode) => h("button", {
    type: "button",
    role: "tab",
    id: `wh-${mode}`,
    "aria-selected": "false",
    dataset: { workholding: mode },
    onclick: () => setWorkholding(mode),
  }, WH_LABEL[mode]));
  const whTabs = h("div", { class: "seg-switch", id: "workholding", role: "tablist", "aria-label": "Held in" }, whButtons);
  const holdNote = h("p", { class: "empty-hold-note" });

  const fileInput = h("input", {
    type: "file", accept: ".step,.stp", class: "drop-file-input", id: "step-file",
    onchange: () => {
      take(fileInput.files);
      fileInput.value = "";
    },
  });
  const message = h("p", { class: "empty-message", role: "alert" });
  const drop = h("label", { class: "dropzone", for: "step-file" },
    uploadIcon(),
    h("strong", null, "Drop a .step or .stp file here"),
    h("span", { class: "drop-hint" }, "or click to choose a file (50 MB at most)"),
    fileInput);

  // ---------- quick stock size ----------
  const qx = h("input", { id: "quick-x", type: "number", step: "any", min: "0", inputmode: "decimal", class: "mono", oninput: scheduleQuick });
  const qy = h("input", { id: "quick-y", type: "number", step: "any", min: "0", inputmode: "decimal", class: "mono", oninput: scheduleQuick });
  const qz = h("input", { id: "quick-z", type: "number", step: "any", min: "0", inputmode: "decimal", class: "mono", oninput: scheduleQuick });
  const unitButtons = [["in", "Inch"], ["mm", "mm"]].map(([u, label]) => h("button", {
    type: "button", "aria-pressed": "false", dataset: { unit: u },
    onclick: () => setUnit(u),
  }, label));
  const unitSwitch = h("div", { class: "seg-switch", role: "group", "aria-label": "Quick stock units" }, unitButtons);
  const quickHint = h("p", { class: "quick-hint" });
  const quickResult = h("div", { class: "quick-result", "aria-live": "polite" });
  const quickStock = h("section", { class: "card quick-stock", "aria-labelledby": "quick-title" },
    h("h3", { id: "quick-title", class: "card-title" }, "Quick stock size"),
    h("div", { class: "quick-grid" },
      h("div", { class: "quick-inputs" },
        h("div", { class: "quick-row" },
          h("div", { class: "field" }, h("label", { for: "quick-x" }, "Part X"), qx),
          h("div", { class: "field" }, h("label", { for: "quick-y" }, "Part Y"), qy),
          h("div", { class: "field" }, h("label", { for: "quick-z" }, "Part Z"), qz),
          h("div", { class: "q-units" }, h("span", { class: "lab" }, "Units"), unitSwitch)),
        quickHint),
      quickResult));

  const cards = h("div", { class: "samples" });

  const hero = h("header", { class: "empty-hero" },
    h("h1", { class: "empty-hero-title" }, "Turn a STEP file into ", h("span", { class: "empty-nowrap" }, "G-code")),
    h("p", { class: "empty-hero-sub" }, "For the Haas Desktop Mill. Checks the part, plans the tools and cuts, and lists what to verify before cutting."),
    h("ol", { class: "empty-steps", "aria-label": "Three steps" },
      [["1", "Drop your part"], ["2", "Check setup and stock"], ["3", "Download the G-code"]]
        .map(([n, text]) => h("li", { class: "empty-step" },
          h("span", { class: "empty-step-num", "aria-hidden": "true" }, n),
          h("span", null, text)))));

  const mainCard = h("section", { class: "card empty-main", "aria-label": "Open a part" },
    h("div", { class: "empty-main-grid" },
      drop,
      h("div", { class: "empty-opts" },
        h("div", { class: "empty-field" }, h("label", { for: "new-material" }, "Material"), material),
        h("div", { class: "empty-field" }, h("span", { class: "lab" }, "Held in"), whTabs, holdNote))),
    message);

  root.append(h("div", { class: "empty-inner" },
    hero,
    mainCard,
    quickStock,
    h("section", { class: "empty-samples", "aria-labelledby": "samples-title" },
      h("h2", { id: "samples-title", class: "empty-samples-title" }, "Or try a sample part"),
      cards)));

  for (const type of ["dragenter", "dragover"]) {
    root.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.add("over");
    });
  }
  root.addEventListener("dragleave", (e) => {
    if (!root.contains(e.relatedTarget)) drop.classList.remove("over");
  });
  root.addEventListener("drop", (e) => {
    e.preventDefault();
    drop.classList.remove("over");
    take(e.dataTransfer.files);
  });

  function settings() {
    return { material: material.value, workholding, ...defaultsFor(workholding) };
  }

  function take(files) {
    if (!files?.length || state.busy) return;
    if (files.length > 1) return ctx.actions.fail("Open one STEP file at a time.");
    const file = files[0];
    if (!/\.(step|stp)$/i.test(file.name)) return ctx.actions.fail(nonStepMessage(file.name));
    if (file.size > 50 * 1024 * 1024) return ctx.actions.fail(`${file.name} is larger than 50 MB.`);
    ctx.actions.createJob({ file, settings: settings() });
  }

  function renderSamples() {
    clear(cards);
    if (samplesError) return cards.append(h("p", { class: "field-error" }, samplesError));
    if (!samples) return cards.append(h("p", { class: "muted" }, "Loading samples..."));
    if (!samples.length) return cards.append(h("p", { class: "muted" }, "No sample parts are installed."));
    cards.append(...samples.map((s) => h("button", {
      type: "button", class: "sample",
      onclick: () => ctx.actions.createJob({ sample: s.name, settings: settings() }),
    },
      h("span", { class: "sample-top" },
        h("span", { class: "sample-icon" }, sampleIcon(s.name)),
        h("span", { class: "sample-head" },
          h("strong", null, cleanTitle(s.title)),
          PROBLEM_SAMPLES.has(s.name) ? h("span", { class: "pill" }, "Shows a problem") : null)),
      h("span", { class: "sample-desc" }, s.description),
      h("span", { class: "sample-file mono" }, `${s.name}.step`))));
  }

  // ---------- workholding + units + quick stock ----------

  function setWorkholding(mode) {
    if (workholding === mode) return;
    workholding = mode;
    syncTabs();
    scheduleQuick();
    ctx.actions.render(); // updates disabled state / notes without losing input
  }

  function setUnit(next) {
    if (unit === next) return;
    const factor = next === "mm" ? 25.4 : 1 / 25.4;
    for (const input of [qx, qy, qz]) {
      if (input.value.trim() !== "" && Number.isFinite(Number(input.value))) {
        const v = Number(input.value) * factor;
        input.value = String(Number(v.toFixed(next === "mm" ? 2 : 4)));
      }
    }
    unit = next;
    syncTabs();
    scheduleQuick();
    ctx.actions.render();
  }

  function syncTabs() {
    for (const b of whButtons) {
      const on = b.dataset.workholding === workholding;
      b.setAttribute("aria-selected", String(on));
      b.classList.toggle("active", on);
    }
    for (const b of unitButtons) b.setAttribute("aria-pressed", String(b.dataset.unit === unit));
    for (const input of [qx, qy, qz]) {
      input.step = "any";
      input.title = unit === "mm" ? "Millimetres" : "Inches";
    }
    holdNote.textContent = WH_NOTE[workholding];
    const d = defaultsFor(workholding);
    quickHint.textContent = `Smallest block for this part, held in the ${workholding === "vise" ? "vise" : "sacrificial board"} chosen above (margin ${fix(d.margin_xy, 3)} in per side, top allowance 0.020 in).`;
  }

  function quickSizeInches() {
    const vals = [qx, qy, qz].map((input) => Number(input.value));
    if ([qx, qy, qz].some((input) => input.value.trim() === "") || vals.some((v) => !Number.isFinite(v) || v <= 0)) return null;
    const f = unit === "mm" ? 1 / 25.4 : 1;
    return vals.map((v) => Number((v * f).toFixed(6)));
  }

  function scheduleQuick() {
    clearTimeout(quickTimer);
    quickTimer = setTimeout(runQuick, 250);
  }

  async function runQuick() {
    const size = quickSizeInches();
    const seq = ++quickSeq;
    if (!size) {
      quickPlan = null;
      quickError = null;
      quickNote = "Enter the part size in X, Y and Z to see the stock size.";
      renderQuick();
      return;
    }
    if (state.busy) return;
    quickNote = "Checking stock size...";
    renderQuick();
    try {
      const plan = await api.stockPlanFor(size, settings());
      if (seq !== quickSeq) return; // stale reply
      quickPlan = plan;
      quickError = null;
      quickNote = "";
    } catch (err) {
      if (seq !== quickSeq) return;
      quickPlan = null;
      quickError = err.message;
      quickNote = "";
    }
    renderQuick();
  }

  function renderQuick() {
    clear(quickResult);
    const plan = quickError ? null : quickPlan;
    const vals = plan?.minimum || null;
    const stats = h("div", { class: `quick-stats${vals ? "" : " is-empty"}` },
      [["X", 0], ["Y", 1], ["Z", 2]].map(([axis, i]) => h("div", { class: "quick-stat" },
        h("span", { class: "stat-label" }, `${axis} stock minimum (in)`),
        h("span", { class: "stat-value" }, vals ? fix(vals[i], 3) : "—"))));
    quickResult.append(stats);
    if (quickError) {
      quickResult.append(h("p", { class: "field-error" }, quickError));
      return;
    }
    if (!plan) {
      if (quickNote) quickResult.append(h("p", { class: "quick-note" }, quickNote));
      return;
    }
    if (!plan.ok) {
      const short = (plan.short || [])
        .map((x) => `${String(x.axis).toUpperCase()} needs ${fix(x.need, 3)} in, set ${fix(x.have, 3)} in`)
        .join("; ");
      quickResult.append(h("p", { class: "quick-note is-warn" }, short || "This block is too small for the part."));
    } else {
      quickResult.append(h("p", { class: "quick-note" }, `Cut a block at least this size, in the ${workholding === "vise" ? "vise" : "board"}.`));
    }
  }

  renderSamples();
  syncTabs();
  renderQuick();

  return {
    setSamples(list, error) {
      samples = list;
      samplesError = error || null;
      renderSamples();
    },
    update() {
      message.textContent = state.busy ? "Uploading..." : state.error || "";
      message.classList.toggle("is-error", !state.busy && !!state.error);
      for (const b of cards.querySelectorAll("button")) b.disabled = state.busy;
      for (const b of whButtons) b.disabled = state.busy;
      for (const input of [qx, qy, qz]) input.disabled = state.busy;
      fileInput.disabled = state.busy;
    },
  };
}

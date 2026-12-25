// Start screen: drop a STEP file or open a sample (with workholding and quick stock size).

import { h, clear, MATERIALS, fix } from "../dom.js";
import { state } from "../store.js";
import { api } from "../api.js";
import { stockCard } from "../stock.js";

// DESIGN.md section 10: fallback numbers when /api/health has not loaded yet
const FALLBACK_DEFAULTS = {
  board: { margin_xy: 0.35, fixture_height: 0.5, tabs: 4 },
  vise: { margin_xy: 0.1, fixture_height: 1.0, tabs: 0 },
};
const WH_LABEL = { vise: "Vise", board: "Sacrificial board" };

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

  const fileInput = h("input", {
    type: "file", accept: ".step,.stp", class: "sr-only", id: "step-file",
    onchange: () => {
      take(fileInput.files);
      fileInput.value = "";
    },
  });
  const message = h("p", { class: "empty-message", role: "alert" });
  const drop = h("label", { class: "dropzone", for: "step-file" },
    h("strong", null, "Drop a .step or .stp file here"),
    h("span", null, "or click to choose a file (50 MB at most)"),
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
  const quickStock = h("section", { class: "quick-stock", "aria-labelledby": "quick-title" },
    h("h3", { id: "quick-title" }, "Quick stock size"),
    h("div", { class: "quick-row" },
      h("div", { class: "field" }, h("label", { for: "quick-x" }, "Part X"), qx),
      h("div", { class: "field" }, h("label", { for: "quick-y" }, "Part Y"), qy),
      h("div", { class: "field" }, h("label", { for: "quick-z" }, "Part Z"), qz),
      h("div", { class: "q-units" }, h("span", { class: "lab quick-hint" }, "Units"), unitSwitch)),
    quickHint,
    quickResult);

  const cards = h("div", { class: "samples" });

  root.append(h("div", { class: "empty-inner" },
    h("p", { class: "empty-lead" }, "Turn a STEP file into G-code for a Haas Desktop Mill."),
    h("p", { class: "empty-intro muted" }, "Checks the part against the machine, plans the tools and cuts, and lists what to verify before cutting."),
    h("h2", null, "Open a part"),
    h("div", { class: "empty-row" },
      h("div", { class: "empty-col" }, h("label", { for: "new-material" }, "Material"), material),
      h("div", { class: "empty-col" }, h("span", { class: "lab" }, "Held in"), whTabs)),
    drop, message,
    quickStock,
    h("h2", null, "Sample parts"),
    cards));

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
      h("strong", null, s.title),
      h("span", null, s.description),
      h("span", { class: "mono muted" }, `${s.name}.step`))));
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
    const d = defaultsFor(workholding);
    quickHint.textContent = `Shows the smallest block to cut for a part this size, held in the ${workholding === "vise" ? "vise" : "sacrificial board"} chosen above (margin ${fix(d.margin_xy, 3)} in, top allowance 0.020 in).`;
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
    if (quickError) return quickResult.append(h("p", { class: "field-error" }, quickError));
    if (!quickPlan) return quickResult.append(h("p", { class: "muted quick-hint" }, quickNote));
    const d = defaultsFor(workholding);
    quickResult.append(stockCard(quickPlan, { up_axis: "+Z", fixture_height: d.fixture_height, compact: true }));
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

// Start screen: drop a STEP file or open a sample (with workholding and quick stock size).

import { h, clear, MATERIALS, fix, icon } from "../dom.js";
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
const QUICK_PROMPT = "Enter the part size in X, Y and Z to see the stock size.";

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

// Top-view line drawings of the sample parts, in true proportion (fit in 64 x 44).
const SAMPLE_SHAPES = {
  mounting_plate() {
    const { s, x, y } = fit(4, 3);
    const shapes = [
      svg("rect", { x: x(0), y: y(0), width: 4 * s, height: 3 * s }),
      svg("line", { x1: x(0), y1: y(2.6), x2: x(4), y2: y(2.6) }),
      svg("rect", { x: x(1), y: y(0.6), width: 2 * s, height: 1.4 * s, rx: 0.1875 * s }),
      svg("circle", { cx: x(2), cy: y(1.3), r: 0.25 * s }),
    ];
    for (const hx of [0.35, 3.65]) for (const hy of [0.35, 2.25]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(hy), r: 0.125 * s }));
    }
    for (const hx of [0.65, 3.35]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(1.3), r: 0.1005 * s }));
    }
    return shapes;
  },
  sensor_housing() {
    const { s, x, y } = fit(2.25, 1.75);
    const shapes = [
      svg("rect", { x: x(0), y: y(0), width: 2.25 * s, height: 1.75 * s, rx: 0.3 * s }),
      svg("rect", { x: x(0.475), y: y(0.3), width: 1.3 * s, height: 1.15 * s, rx: 0.07 * s }),
    ];
    for (const hx of [0.24, 2.01]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(0.875), r: 0.125 * s }));
      shapes.push(svg("circle", { cx: x(hx), cy: y(0.875), r: 0.068 * s }));
    }
    return shapes;
  },
  domed_knob() {
    const { s, x, y } = fit(1.5, 1.5);
    return [
      svg("circle", { cx: x(0.75), cy: y(0.75), r: 0.75 * s }),
      svg("circle", { cx: x(0.75), cy: y(0.75), r: 0.4 * s }),
    ];
  },
  undercut_bracket() {
    const { s, x, y } = fit(2.5, 1.5);
    const shapes = [
      svg("rect", { x: x(0), y: y(0), width: 2.5 * s, height: 1.5 * s }),
      // slot opening (neck) and the wider undercut below it, hidden in a top view
      svg("line", { x1: x(0), y1: y(0.625), x2: x(2.5), y2: y(0.625) }),
      svg("line", { x1: x(0), y1: y(0.875), x2: x(2.5), y2: y(0.875) }),
      svg("line", { x1: x(0), y1: y(0.5), x2: x(2.5), y2: y(0.5), class: "sample-hidden" }),
      svg("line", { x1: x(0), y1: y(1.0), x2: x(2.5), y2: y(1.0), class: "sample-hidden" }),
    ];
    for (const hx of [0.35, 2.15]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(1.25), r: 0.1005 * s }));
    }
    return shapes;
  },
  oversize_rail() {
    const { s, x, y } = fit(11, 1);
    const shapes = [svg("rect", { x: x(0), y: y(0), width: 11 * s, height: 1 * s })];
    for (const hx of [0.5, 5.5, 10.5]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(0.5), r: Math.max(0.8, 0.125 * s) }));
    }
    return shapes;
  },
  mm_plate() {
    const { s, x, y } = fit(80, 50);
    const shapes = [
      svg("rect", { x: x(0), y: y(0), width: 80 * s, height: 50 * s }),
      svg("rect", { x: x(25), y: y(15), width: 30 * s, height: 20 * s, rx: 3 * s }),
    ];
    for (const hx of [6, 74]) for (const hy of [6, 44]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(hy), r: 1.6 * s }));
    }
    for (const hx of [14, 66]) {
      shapes.push(svg("circle", { cx: x(hx), cy: y(25), r: 2.5 * s }));
    }
    return shapes;
  },
};

function fit(W, D, vw = 64, vh = 44) {
  const s = Math.min(56 / W, 36 / D);
  const ox = (vw - W * s) / 2;
  const oy = (vh - D * s) / 2;
  return { s, x: (v) => ox + v * s, y: (v) => oy + v * s };
}

const PROBLEM_SAMPLES = new Set(["undercut_bracket", "oversize_rail"]);

function sampleIcon(name) {
  const build = SAMPLE_SHAPES[name] || SAMPLE_SHAPES.mounting_plate;
  return svg("svg", { class: "sample-svg", viewBox: "0 0 64 44", "aria-hidden": "true", focusable: "false" },
    ...build());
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

function sampleSkeletonRows() {
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  return h("div", { class: "skeleton sample-skeleton", "aria-hidden": "true" },
    h("div", { class: "skeleton-row" }, line("wide"), line("short")),
    h("div", { class: "skeleton-row" }, line("mid"), line("short")),
    h("div", { class: "skeleton-row" }, line("wide"), line("narrow")),
    h("div", { class: "skeleton-row" }, line("mid"), line("short")));
}

// ---------- dimensioned stock drawing ----------

// The drawing is sized to its container (1 SVG unit = 1 CSS px) so 12px labels
// stay 12px on phones and desktop, within limits that stay readable.
const DRAW_MIN = 300;
const DRAW_MAX = 480;
const TOP_MAX = 150;
const FRONT_MAX = 90;
const TOP_Y = 4;
const X0 = 1; // stock left edge lines up with the text below the drawing
const CHAR_W = 7.3; // Geist Mono at 12px, with a little slack
let hatchSeq = 0;

function clampDrawWidth(px) {
  return Math.max(DRAW_MIN, Math.min(DRAW_MAX, Math.round(Number(px) || 0)));
}

function stockDrawing(plan, vals, width) {
  const W = clampDrawWidth(width);
  const kids = [];
  const line = (x1, y1, x2, y2, cls) => svg("line", { x1, y1, x2, y2, class: cls || "dim-line" });
  const arrowX = (x, y, len, dir) => svg("polygon", {
    points: `${x},${y} ${x + len * dir},${y - len * 0.45} ${x + len * dir},${y + len * 0.45}`,
    class: "dim-arrow",
  });
  const arrowY = (x, y, len, dir) => svg("polygon", {
    points: `${x},${y} ${x - len * 0.45},${y + len * dir} ${x + len * 0.45},${y + len * dir}`,
    class: "dim-arrow",
  });
  const text = (x, y, value, anchor, cls) => svg("text", {
    x, y, "text-anchor": anchor, class: cls || "dim-text",
  }, value);

  const hasVals = Array.isArray(vals) && vals.length === 3 && vals.every((v) => Number.isFinite(v) && v > 0);
  const xLabel = hasVals ? `X ${fix(vals[0], 3)}` : "X";
  const yLabel = hasVals ? `Y ${fix(vals[1], 3)}` : "Y";
  const zLabel = hasVals ? `Z ${fix(vals[2], 3)}` : "Z";
  const labelCls = hasVals ? "dim-text" : "dim-text is-muted";
  const labelChars = Math.max(xLabel.length, yLabel.length, zLabel.length);
  // Room on the right for the Y/Z dimension line and its label.
  const maxW = Math.max(40, W - X0 - (14 + 8 + labelChars * CHAR_W + 4));
  const rightLabel = (dimX, y, value) => {
    const est = String(value).length * CHAR_W;
    if (dimX + 8 + est > W - 4) return text(W - 4, y, value, "end", labelCls);
    return text(dimX + 8, y, value, "start", labelCls);
  };

  let s = 1;
  let wS, hT, hF, clamped = false;
  if (hasVals) {
    const [sx, sy, sz] = vals;
    s = Math.min(maxW / sx, TOP_MAX / sy, FRONT_MAX / sz);
    wS = sx * s; hT = sy * s; hF = sz * s;
    if (wS < 8) { wS = 8; clamped = true; }
    if (hT < 8) { hT = 8; clamped = true; }
    if (hF < 8) { hF = 8; clamped = true; }
  } else {
    wS = maxW;
    hT = Math.min(TOP_MAX, Math.max(40, Math.round(maxW * 0.62)));
    hF = Math.min(FRONT_MAX, Math.max(24, Math.round(maxW * 0.36)));
  }

  const yTop = TOP_Y;
  const dimY = yTop + hT + 14;
  const xLabelY = dimY + 14;
  const yFront = xLabelY + 4 + 24; // X label descent + 24px gap to the front view

  if (hasVals) {
    const p = Array.isArray(plan?.part) && plan.part.length === 3 ? plan.part : vals;
    const pp = p.map((v, i) => (Number.isFinite(v) && v > 0 ? v : vals[i]));
    const wP = Math.min(wS, Math.max(2, pp[0] * s));
    const hTP = Math.min(hT, Math.max(2, pp[1] * s));
    const hFP = Math.min(hF, Math.max(2, pp[2] * s));
    const px = X0 + (wS - wP) / 2; // centred in X and Y
    const pTopY = yTop + (hT - hTP) / 2;
    // Front view: part top sits below the stock top by the z_parts above "part".
    let topOffset = 0;
    if (Array.isArray(plan?.z_parts)) {
      let sum = 0;
      for (const seg of plan.z_parts) {
        if (!seg) continue;
        if (seg.key === "part") { topOffset = sum; break; }
        if (Number.isFinite(seg.value)) sum += seg.value;
      }
    }
    const pFrontY = yFront + Math.max(0, Math.min(hF - hFP, topOffset * s));
    const hatchId = `dim-hatch-${++hatchSeq}`;
    kids.push(svg("defs", null, svg("pattern", {
      id: hatchId, class: "dim-hatch", width: 5, height: 5,
      patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)",
    }, svg("line", { x1: 0, y1: 0, x2: 0, y2: 5, class: "dim-hatch-line" }))));
    kids.push(svg("rect", { x: X0, y: yTop, width: wS, height: hT, class: "dim-stock" }));
    kids.push(svg("rect", { x: px, y: pTopY, width: wP, height: hTP, class: "dim-part", fill: `url(#${hatchId})` }));
    kids.push(svg("rect", { x: X0, y: yFront, width: wS, height: hF, class: "dim-stock" }));
    kids.push(svg("rect", { x: px, y: pFrontY, width: wP, height: hFP, class: "dim-part", fill: `url(#${hatchId})` }));
  } else {
    kids.push(svg("rect", { x: X0, y: yTop, width: wS, height: hT, class: "dim-stock is-empty" }));
    kids.push(svg("rect", { x: X0, y: yFront, width: wS, height: hF, class: "dim-stock is-empty" }));
  }

  const lx = Math.min(5, Math.max(2, wS / 3));
  const ly = Math.min(5, Math.max(2, hT / 3));
  const lz = Math.min(5, Math.max(2, hF / 3));
  const dimX = X0 + wS + 12;

  // X: shared horizontal dimension line under the top view.
  kids.push(line(X0, yTop + hT + 3, X0, dimY + 3), line(X0 + wS, yTop + hT + 3, X0 + wS, dimY + 3));
  kids.push(line(X0, dimY, X0 + wS, dimY), arrowX(X0, dimY, lx, 1), arrowX(X0 + wS, dimY, lx, -1));
  const half = (xLabel.length * CHAR_W) / 2;
  let cx = X0 + wS / 2;
  if (cx + half > W - 4) cx = W - 4 - half;
  if (cx - half < 4) cx = 4 + half;
  kids.push(text(cx, xLabelY, xLabel, "middle", labelCls));
  // Y: right of the top view.
  kids.push(line(X0 + wS + 3, yTop, dimX + 3, yTop), line(X0 + wS + 3, yTop + hT, dimX + 3, yTop + hT));
  kids.push(line(dimX, yTop, dimX, yTop + hT), arrowY(dimX, yTop, ly, 1), arrowY(dimX, yTop + hT, ly, -1));
  kids.push(rightLabel(dimX, yTop + hT / 2 + 4, yLabel));
  // Z: right of the front view, same X alignment and scale.
  kids.push(line(X0 + wS + 3, yFront, dimX + 3, yFront), line(X0 + wS + 3, yFront + hF, dimX + 3, yFront + hF));
  kids.push(line(dimX, yFront, dimX, yFront + hF), arrowY(dimX, yFront, lz, 1), arrowY(dimX, yFront + hF, lz, -1));
  kids.push(rightLabel(dimX, yFront + hF / 2 + 4, zLabel));

  let contentBottom = Math.max(yFront + hF, yFront + hF / 2 + 8);
  if (clamped) {
    const noteY = yFront + hF + 16;
    kids.push(text(X0, noteY, "Not to scale", "start", "dim-note"));
    contentBottom = Math.max(contentBottom, noteY + 4);
  }
  const H = Math.ceil(contentBottom + 2);
  const aria = hasVals
    ? `Stock size drawing: stock minimum ${fix(vals[0], 3)} x ${fix(vals[1], 3)} x ${fix(vals[2], 3)} in, with the part inside the stock in top and front views.`
    : "No part size entered. Stock size drawing with X, Y and Z dimensions.";

  return svg("svg", {
    class: "stock-svg", viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": aria,
  }, ...kids);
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
  let quickNote = QUICK_PROMPT;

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
  const corner = (pos) => h("span", { class: `dz-corner dz-${pos}`, "aria-hidden": "true" });
  const drop = h("label", { class: "dropzone", for: "step-file" },
    corner("tl"), corner("tr"), corner("bl"), corner("br"),
    h("strong", null, "Drop a .step or .stp file here"),
    h("span", { class: "drop-hint" }, "50 MB at most"),
    h("span", { class: "dz-choose" }, "Choose file"),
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
  const quickDrawing = h("div", { class: "quick-drawing" });
  let drawWidth = clampDrawWidth(0);
  const quickResult = h("div", { class: "quick-result", "aria-live": "polite" });
  const quickStock = h("section", { class: "sheet-section quick-stock", "aria-labelledby": "quick-title" },
    h("div", { class: "sheet-head" }, h("h2", { id: "quick-title" }, "Quick stock size")),
    h("div", { class: "quick-grid" },
      h("div", { class: "quick-inputs" },
        h("div", { class: "quick-row" },
          h("div", { class: "field" }, h("label", { for: "quick-x" }, "Part X"), qx),
          h("div", { class: "field" }, h("label", { for: "quick-y" }, "Part Y"), qy),
          h("div", { class: "field" }, h("label", { for: "quick-z" }, "Part Z"), qz),
          h("div", { class: "q-units" }, h("span", { class: "lab" }, "Units"), unitSwitch)),
        quickHint),
      h("div", { class: "quick-visual" }, quickDrawing, quickResult)));

  const cards = h("div", { class: "samples" });

  const hero = h("header", { class: "empty-hero" },
    h("h1", { class: "empty-hero-title" }, "Turn a STEP file into ", h("span", { class: "nowrap" }, "G-code")),
    h("p", { class: "empty-hero-sub" }, "For the Haas Desktop Mill. Checks the part, plans the tools and cuts, and lists what to verify before cutting."));

  const openPart = h("section", { class: "sheet-section open-part", "aria-label": "Open a part" },
    h("div", { class: "open-part-grid" },
      drop,
      h("div", { class: "empty-opts" },
        h("div", { class: "empty-field" }, h("label", { for: "new-material" }, "Material"), material),
        h("div", { class: "empty-field" }, h("span", { class: "lab" }, "Held in"), whTabs, holdNote))),
    message);

  root.append(h("div", { class: "empty-inner" },
    hero,
    openPart,
    quickStock,
    h("section", { class: "sheet-section empty-samples", "aria-labelledby": "samples-title" },
      h("div", { class: "sheet-head" }, h("h2", { id: "samples-title" }, "Or try a sample part")),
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
    if (!samples) {
      cards.append(h("p", { class: "loading-status" }, "Loading samples..."), sampleSkeletonRows());
      return;
    }
    if (!samples.length) return cards.append(h("p", { class: "muted" }, "No sample parts are installed."));
    cards.append(...samples.map((s) => h("button", {
      type: "button", class: "sample",
      onclick: () => ctx.actions.createJob({ sample: s.name, settings: settings() }),
    },
      h("span", { class: "sample-fig" }, sampleIcon(s.name)),
      h("span", { class: "sample-main" },
        h("span", { class: "sample-head" },
          h("strong", null, cleanTitle(s.title)),
          PROBLEM_SAMPLES.has(s.name) ? h("span", { class: "tag" }, "Shows a problem") : null),
        h("span", { class: "sample-desc" }, s.description)),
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
      quickNote = QUICK_PROMPT;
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

  function drawQuick() {
    const plan = quickError ? null : quickPlan;
    const vals = plan?.minimum || null;
    if (quickDrawing.clientWidth > 0) drawWidth = clampDrawWidth(quickDrawing.clientWidth);
    clear(quickDrawing);
    quickDrawing.append(stockDrawing(plan, vals, drawWidth));
  }

  function renderQuick() {
    const plan = quickError ? null : quickPlan;
    const vals = plan?.minimum || null;
    drawQuick();
    clear(quickResult);
    if (quickError) {
      quickResult.append(h("p", { class: "quick-note is-error" }, icon("error"), h("span", null, quickError)));
      return;
    }
    if (!plan) {
      if (quickNote) quickResult.append(h("p", { class: "quick-note" }, quickNote));
      return;
    }
    if (vals) {
      quickResult.append(h("p", { class: "quick-min mono" },
        `Stock minimum ${fix(vals[0], 3)} x ${fix(vals[1], 3)} x ${fix(vals[2], 3)} in`));
    }
    if (!plan.ok) {
      const short = (plan.short || [])
        .map((x) => `${String(x.axis).toUpperCase()} needs ${fix(x.need, 3)} in, set ${fix(x.have, 3)} in`)
        .join("; ");
      quickResult.append(h("p", { class: "quick-note is-warn" }, icon("warning"),
        h("span", null, short || "This block is too small for the part.")));
    } else {
      quickResult.append(h("p", { class: "quick-note" },
        `Cut a block at least this size, in the ${workholding === "vise" ? "vise" : "board"}.`));
    }
  }

  renderSamples();
  syncTabs();
  renderQuick();

  // Redraw the drawing only when the clamped container width changes.
  let resizeFrame = 0;
  const resizeObserver = new ResizeObserver((entries) => {
    if (!quickDrawing.isConnected) {
      resizeObserver.disconnect();
      return;
    }
    const next = clampDrawWidth(entries[0].contentRect.width);
    if (next === drawWidth) return;
    drawWidth = next;
    // Redraw outside the observer callback so the height change does not
    // trigger a ResizeObserver loop notification.
    if (!resizeFrame) {
      resizeFrame = requestAnimationFrame(() => {
        resizeFrame = 0;
        drawQuick();
      });
    }
  });
  resizeObserver.observe(quickDrawing);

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

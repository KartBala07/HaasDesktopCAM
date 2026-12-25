// Stock plan card and the dimensioned stock/part drawing (DESIGN.md section 10).
// Everything is drawn with CSS-variable colours; lengths are inches.
// The drawing uses the same language as the Home quick-stock drawing:
// 1.5px stock outline, hatched part, thin dimension lines, mono labels.

import { h, clear, fix, mm, state as stateTag, icon } from "./dom.js";
import { term, GLOSSARY } from "./glossary.js";

const NS = "http://www.w3.org/2000/svg";

function s(tag, attrs, ...kids) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v !== null && v !== undefined && v !== false) el.setAttribute(k, String(v));
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

/** Glossary term when the key exists, else plain text. */
function tip(key, text) {
  return key && GLOSSARY[key] ? term(key, text) : text;
}

const Z_TIPS = {
  top: ["facing_allowance", "Facing allowance"],
  part: [null, "Finished part height"],
  gap: [null, "Clear stock above the jaws"],
  grip: ["vise_grip", "Held in the vise"],
};

function axisNames(short) {
  return short.map((x) => String(x.axis).toUpperCase());
}

/**
 * Stock plan card. plan comes from GET /api/jobs/{id}/stock-plan or POST /api/stock-plan.
 * opts: { up_axis, fixture_height, showDiagram }
 */
export function stockCard(plan, opts = {}) {
  const min = plan.minimum;
  const cur = plan.current;
  const shortAxes = new Set(plan.short.map((x) => x.axis));
  const larger = [0, 1, 2].some((i) => cur[i] > min[i] + 1e-6);
  const differs = [0, 1, 2].some((i) => Math.abs(cur[i] - min[i]) > 1e-6);
  const vise = plan.workholding === "vise";
  const grip = plan.z_parts.find((z) => z.key === "grip")?.value ?? 0;
  const top = plan.z_parts.find((z) => z.key === "top")?.value ?? 0;

  const dim = (axis, i) => h("div", { class: `stock-dim${shortAxes.has(axis) ? " short" : ""}` },
    h("span", { class: "axis" }, `${axis.toUpperCase()} minimum`),
    h("span", { class: "in" }, `${fix(min[i], 3)} in`),
    h("span", { class: "mm" }, `${mm(min[i])} mm`));

  const dims = h("div", { class: "stock-dims" }, dim("x", 0), dim("y", 1), dim("z", 2));

  const margin = plan.margin_min;
  const xy = h("div", { class: "stock-xy" },
    h("p", { class: "xy" },
      "X = ", fix(plan.part[0], 3), " part + 2 x ", fix(margin, 3), " ", tip("stock_margin", "margin per side"),
      " = ", h("strong", null, `${fix(min[0], 3)} in`)),
    h("p", { class: "xy" },
      "Y = ", fix(plan.part[1], 3), " part + 2 x ", fix(margin, 3), " ", tip("stock_margin", "margin per side"),
      " = ", h("strong", null, `${fix(min[1], 3)} in`)));

  // vertical stack, top to bottom; each band is at least tall enough to read
  const totalZ = plan.z_parts.reduce((a, p) => a + p.value, 0) || 1;
  const stack = h("div", { class: "stock-z-stack", role: "img", "aria-label": `Z stock from top to bottom: ${plan.z_parts.map((p) => `${p.label} ${fix(p.value, 3)} in`).join(", ")}` },
    plan.z_parts.map((p) => {
      const px = Math.max(15, Math.round((p.value / totalZ) * 76));
      return h("div", { class: `stock-z-seg seg-${p.key}`, style: `height:${px}px`, title: `${p.label} ${fix(p.value, 3)} in` });
    }));

  const zTable = h("div", { class: "stock-z-table" },
    h("ul", null, plan.z_parts.map((p) => {
      const [key, fallback] = Z_TIPS[p.key] || [p.key, p.label];
      return h("li", null,
        h("span", { class: "z-name" }, h("span", { class: `swatch sw-${p.key}`, "aria-hidden": "true" }), tip(key, p.label || fallback)),
        h("span", { class: "v" }, `${fix(p.value, 3)} in / ${mm(p.value)} mm`));
    })),
    h("p", { class: "muted z-total" }, `Z = ${fix(min[2], 3)} in`));

  const verdict = plan.ok
    ? stateTag("ok", "This job is set up for this block")
    : stateTag("warning", `Short on ${axisNames(plan.short).join(" and ")}: ${plan.short.map((x) => `${String(x.axis).toUpperCase()} needs ${fix(x.need, 3)} in, set ${fix(x.have, 3)} in`).join("; ")}`);

  const sizeLine = (size) => `${size.map((v) => fix(v, 3)).join(" x ")} in (${size.map((v) => mm(v)).join(" x ")} mm)`;

  const currentLine = differs
    ? h("p", { class: "stock-current" },
      larger ? "Minimum: " : "Current settings: ",
      larger ? `${sizeLine(min)}. ` : "",
      h("strong", null, larger ? `Your stock: ${sizeLine(cur)}` : sizeLine(cur)),
      larger ? ". The program assumes the current size above, not the minimum." : ". The program assumes this size.")
    : null;

  const notes = plan.notes?.length
    ? h("ul", { class: "stock-notes" }, plan.notes.map((n) => h("li", null, n)))
    : null;

  const warning = vise
    ? h("p", { class: "stock-warning", role: "note" },
      icon("warning"),
      h("span", null, "Check that the jaw tops sit below the finished part before you run."))
    : null;

  const copied = h("span", { class: "stock-copied", role: "status" });
  const copyButton = h("button", {
    type: "button",
    onclick: async () => {
      const text = `Stock: ${sizeLine(plan.ok ? cur : min)}`;
      try {
        await navigator.clipboard.writeText(text);
        copied.textContent = "Copied.";
      } catch {
        copied.textContent = text;
      }
      setTimeout(() => { copied.textContent = ""; }, 2000);
    },
  }, "Copy stock size");

  const diagram = opts.showDiagram === false ? null : stockDiagram({
    stock: plan.ok ? cur : min,
    part: plan.part,
    workholding: plan.workholding,
    grip,
    top,
    upAxis: opts.up_axis ?? null,
    fixtureHeight: opts.fixture_height ?? null,
  });

  return h("div", { class: "stock-card" },
    h("p", { class: "stock-headline" }, "Cut your stock to at least"),
    dims,
    h("p", { class: "stock-verdict" }, verdict),
    currentLine,
    h("div", { class: "stock-z" }, stack, zTable),
    h("div", { class: "stock-breakdown" }, xy, notes),
    warning,
    diagram ? h("figure", { class: "advisor-figure" }, diagram) : null,
    h("div", { class: "stock-actions" }, copyButton, copied));
}

// ---------------- dimensioned stock drawing ----------------

const CHAR_W = 7.3; // Geist Mono at 12px, with a little slack
let diagramSeq = 0;

/**
 * Top and front views of the stock with the part inside, G54-style dimension
 * lines like the Home drawing, the workholding in the front view and mono labels.
 * opts: { stock:[x,y,z], part:[x,y,z], workholding, grip, top, upAxis, fixtureHeight }
 */
export function stockDiagram(opts) {
  const stock = opts.stock || [1, 1, 1];
  const part = opts.part || [1, 1, 1];
  const vise = opts.workholding === "vise";
  const sx = Math.max(0.001, stock[0] || 0);
  const sy = Math.max(0.001, stock[1] || 0);
  const sz = Math.max(0.001, stock[2] || 0);
  const grip = vise ? Math.max(0, opts.grip ?? 0.2) : 0;
  const top = Math.max(0, opts.top ?? 0.02);

  const W = 240;
  const X0 = 10; // room for the left vise jaw
  const TOP_Y = 4;
  const TOP_MAX = 64;
  const FRONT_MAX = 48;
  const JAW_W = 7;
  const BED_H = 6;
  const BOARD_H = 8;
  const FRONT_GAP = 22;
  const NOTE_LINE = 16;

  const kids = [];
  const line = (x1, y1, x2, y2, cls) => s("line", { x1, y1, x2, y2, class: cls || "dim-line" });
  const arrowX = (x, y, len, dir) => s("polygon", {
    points: `${x},${y} ${x + len * dir},${y - len * 0.45} ${x + len * dir},${y + len * 0.45}`,
    class: "dim-arrow",
  });
  const arrowY = (x, y, len, dir) => s("polygon", {
    points: `${x},${y} ${x - len * 0.45},${y + len * dir} ${x + len * 0.45},${y + len * dir}`,
    class: "dim-arrow",
  });
  const text = (x, y, value, anchor, cls) => s("text", {
    x, y, "text-anchor": anchor, class: cls || "dim-text",
  }, value);

  const xLabel = `X ${fix(sx, 3)}`;
  const yLabel = `Y ${fix(sy, 3)}`;
  const zLabel = `Z ${fix(sz, 3)}`;
  const labelChars = Math.max(xLabel.length, yLabel.length, zLabel.length);
  // Room on the right for the Y/Z dimension line and its label.
  const maxW = Math.max(40, W - X0 - (12 + 8 + labelChars * CHAR_W + 4));

  let scale = Math.min(maxW / sx, TOP_MAX / sy, FRONT_MAX / sz);
  let wS = sx * scale;
  let hT = sy * scale;
  let hF = sz * scale;
  let clamped = false;
  if (wS < 8) { wS = 8; clamped = true; }
  if (hT < 8) { hT = 8; clamped = true; }
  if (hF < 8) { hF = 8; clamped = true; }

  const yTop = TOP_Y;
  const dimY = yTop + hT + 14;
  const xLabelY = dimY + 14;
  const yFront = xLabelY + 4 + FRONT_GAP;
  const frontBottom = yFront + hF;
  const fixtureBottom = frontBottom + (vise ? BED_H : BOARD_H);

  const notes = [];
  if (vise && grip > 0) notes.push(`Grip ${fix(grip, 3)} in`);
  if (opts.upAxis) notes.push(`Up: model ${opts.upAxis}`);
  if (clamped) notes.push("Not to scale");
  const notesTop = fixtureBottom + 14;
  const contentBottom = notes.length ? notesTop + (notes.length - 1) * NOTE_LINE + 5 : fixtureBottom;
  const H = Math.ceil(contentBottom + 2);

  // fixture first, so the stock outline sits on top of it
  if (vise) {
    const gripPx = Math.min(hF, grip * scale);
    const jawTop = frontBottom - gripPx;
    const jawH = fixtureBottom - jawTop;
    kids.push(s("rect", { x: X0 - JAW_W, y: jawTop, width: JAW_W, height: jawH, class: "sd-fixture" }));
    kids.push(s("rect", { x: X0 + wS, y: jawTop, width: JAW_W, height: jawH, class: "sd-fixture" }));
    if (gripPx > 0) kids.push(line(X0, jawTop, X0 + wS, jawTop, "sd-grip-line"));
  } else {
    kids.push(s("rect", { x: X0 - 6, y: frontBottom, width: wS + 12, height: BOARD_H, class: "sd-fixture" }));
  }

  // part inside the stock, centred in X and Y, below the top face by the facing allowance
  const wP = Math.min(wS, Math.max(2, (part[0] || 0.001) * scale));
  const hTP = Math.min(hT, Math.max(2, (part[1] || 0.001) * scale));
  const hFP = Math.min(hF, Math.max(2, (part[2] || 0.001) * scale));
  const px = X0 + (wS - wP) / 2;
  const pTopY = yTop + (hT - hTP) / 2;
  const topOffset = Math.min(Math.max(0, hF - hFP), top * scale);
  const pFrontY = yFront + topOffset;

  const hatchId = `adv-hatch-${++diagramSeq}`;
  kids.push(s("defs", null, s("pattern", {
    id: hatchId, class: "dim-hatch", width: 5, height: 5,
    patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)",
  }, s("line", { x1: 0, y1: 0, x2: 0, y2: 5, class: "dim-hatch-line" }))));
  kids.push(s("rect", { x: X0, y: yTop, width: wS, height: hT, class: "dim-stock" }));
  kids.push(s("rect", { x: px, y: pTopY, width: wP, height: hTP, class: "dim-part", fill: `url(#${hatchId})` }));
  kids.push(s("rect", { x: X0, y: yFront, width: wS, height: hF, class: "dim-stock" }));
  kids.push(s("rect", { x: px, y: pFrontY, width: wP, height: hFP, class: "dim-part", fill: `url(#${hatchId})` }));

  // dimension lines
  const lx = Math.min(5, Math.max(2, wS / 3));
  const ly = Math.min(5, Math.max(2, hT / 3));
  const lz = Math.min(5, Math.max(2, hF / 3));
  const dimX = X0 + wS + 12;
  const extX = X0 + wS + (vise ? JAW_W + 2 : 3);
  const rightLabel = (dimLineX, y, value) => {
    const est = String(value).length * CHAR_W;
    if (dimLineX + 8 + est > W - 4) return text(W - 4, y, value, "end");
    return text(dimLineX + 8, y, value, "start");
  };

  // X: shared horizontal dimension line under the top view.
  kids.push(line(X0, yTop + hT + 3, X0, dimY + 3), line(X0 + wS, yTop + hT + 3, X0 + wS, dimY + 3));
  kids.push(line(X0, dimY, X0 + wS, dimY), arrowX(X0, dimY, lx, 1), arrowX(X0 + wS, dimY, lx, -1));
  const half = (xLabel.length * CHAR_W) / 2;
  let cx = X0 + wS / 2;
  if (cx + half > W - 4) cx = W - 4 - half;
  if (cx - half < 4) cx = 4 + half;
  kids.push(text(cx, xLabelY, xLabel, "middle"));
  // Y: right of the top view.
  kids.push(line(extX, yTop, dimX + 3, yTop), line(extX, yTop + hT, dimX + 3, yTop + hT));
  kids.push(line(dimX, yTop, dimX, yTop + hT), arrowY(dimX, yTop, ly, 1), arrowY(dimX, yTop + hT, ly, -1));
  kids.push(rightLabel(dimX, yTop + hT / 2 + 4, yLabel));
  // Z: right of the front view, same X alignment and scale.
  kids.push(line(extX, yFront, dimX + 3, yFront), line(extX, frontBottom, dimX + 3, frontBottom));
  kids.push(line(dimX, yFront, dimX, frontBottom), arrowY(dimX, yFront, lz, 1), arrowY(dimX, frontBottom, lz, -1));
  kids.push(rightLabel(dimX, yFront + hF / 2 + 4, zLabel));

  notes.forEach((note, i) => kids.push(text(X0, notesTop + i * NOTE_LINE, note, "start", "dim-note")));

  const aria = `Stock drawing of a ${fix(sx, 3)} x ${fix(sy, 3)} x ${fix(sz, 3)} inch stock block held in ${vise ? "a vise" : "on a flat sacrificial board"}, `
    + `with the ${fix(part[0], 3)} x ${fix(part[1], 3)} x ${fix(part[2], 3)} inch part inside, shown from the top and the front`
    + (vise && grip > 0 ? ` and ${fix(grip, 3)} inch of grip stock held between the jaws below it` : "")
    + (opts.upAxis ? `, model ${opts.upAxis} face up` : "")
    + ". Dimension lines give the stock size.";

  return s("svg", {
    viewBox: `0 0 ${W} ${H}`,
    role: "img",
    "aria-label": aria,
    class: "stock-diagram",
  }, ...kids);
}

/** Clear and re-fill a container with the stock card. */
export function renderStockCard(container, plan, opts) {
  clear(container).append(stockCard(plan, opts));
  return container;
}

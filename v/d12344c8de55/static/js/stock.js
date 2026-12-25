// Stock plan card and the isometric stock/part diagram (DESIGN.md section 10).
// Everything is drawn with CSS-variable colours; lengths are inches.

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
 * opts: { up_axis, fixture_height, compact }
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
  const xy = h("div", { class: "stock-breakdown" },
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
      return h("div", { class: `stock-z-seg seg-${p.key}`, style: `height:${px}px`, title: `${p.label} ${fix(p.value, 3)} in` },
        `${p.key === "top" ? "face" : p.key === "part" ? "part" : p.key === "gap" ? "gap" : "grip"} ${fix(p.value, 3)}`);
    }));

  const zTable = h("div", { class: "stock-z-table" },
    h("ul", null, plan.z_parts.map((p) => {
      const [key, fallback] = Z_TIPS[p.key] || [p.key, p.label];
      return h("li", null,
        h("span", null, h("span", { class: `swatch sw-${p.key}`, "aria-hidden": "true" }), tip(key, p.label || fallback)),
        h("span", { class: "v" }, `${fix(p.value, 3)} in / ${mm(p.value)} mm`));
    })),
    h("p", { class: "muted", style: "margin:0" }, `Z = ${fix(min[2], 3)} in`));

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
    verdict,
    currentLine,
    h("div", { class: "stock-z nested-block" }, stack, zTable),
    h("div", { class: "stock-breakdown nested-block" }, xy, notes),
    warning,
    diagram ? h("figure", { class: "advisor-figure" }, diagram) : null,
    h("div", { class: "stock-actions" }, copyButton, copied));
}

// ---------------- isometric diagram ----------------

const COS30 = 0.8660254;

/** Same isometric feel as the 3D view: X to the lower right, Y to the upper right, Z up. */
function isoRaw(x, y, z) {
  return [(x + y) * COS30, (x - y) * 0.5 - z];
}

const clampN = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

/**
 * Isometric diagram of stock, part, grip stock and fixture (vise or board).
 * G54 X0 Y0 Z0 is the front-left corner of the stock top (left-most in this view).
 * opts: { stock:[x,y,z], part:[x,y,z], workholding, grip, top, upAxis, fixtureHeight }
 */
export function stockDiagram(opts) {
  const stock = opts.stock;
  const part = opts.part;
  const vise = opts.workholding === "vise";
  const sx = Math.max(0.001, stock[0] || 0);
  const sy = Math.max(0.001, stock[1] || 0);
  const sz = Math.max(0.001, stock[2] || 0);
  const grip = vise ? Math.max(0, opts.grip ?? 0.2) : 0;
  const top = Math.max(0, opts.top ?? 0.02);

  // Drawn geometry: proportions clamped so flat or long parts stay readable.
  const maxRaw = Math.max(sx, sy, sz, 0.001);
  const span = 4.6;
  const X = clampN(sx / maxRaw, 0.28, 1) * span;
  const Y = clampN(sy / maxRaw, 0.28, 1) * span;
  const zBase = clampN(sz / maxRaw, 0.24, 0.68) * span;
  const rawTop = Math.min(top, sz);
  const rawPart = clampN(part[2] || 0.001, 0.001, Math.max(0.001, sz - rawTop));
  const rawGrip = vise ? clampN(grip, 0, Math.max(0, sz - rawTop - rawPart)) : 0;
  const rawGap = vise ? Math.max(0, sz - rawTop - rawPart - rawGrip) : 0;
  const rawBottom = vise ? 0 : Math.max(0, sz - rawTop - rawPart);
  const band = (raw, min) => Math.max(min, (raw / sz) * zBase);
  const hTop = band(rawTop, 0.16);
  const hPart = band(rawPart, 0.95);
  const hGrip = vise ? band(rawGrip, 0.48) : 0;
  const hGap = vise ? band(rawGap, 0.16) : 0;
  const hBottom = vise ? 0 : band(rawBottom, 0.34);
  const H = vise ? hTop + hPart + hGap + hGrip : hTop + hPart + hBottom;
  const partTop = H - hTop;
  const partBottom = vise ? hGrip + hGap : hBottom;
  const jawTop = hGrip;

  const jawThk = 0.7;
  const jawOver = 1.0;
  const bedZ = -0.42;
  const arrowLen = 0.85;
  const arrowZL = 0.78;

  const minX = vise ? -jawOver : -0.6;
  const maxX = X + (vise ? jawOver : 0.6);
  const minY = vise ? -jawThk : -0.6;
  const maxY = Y + (vise ? jawThk : 0.6);

  const padL = 26, padR = 26, padT = 27, padB = 31;
  const vbW = 260, vbH = 200;
  const boxW = vbW - padL - padR;
  const boxH = vbH - padT - padB;
  const fitPoints = [];
  for (const x of [minX, maxX]) for (const y of [minY, maxY]) for (const z of [bedZ, H]) fitPoints.push([x, y, z]);
  fitPoints.push([0, 0, H], [arrowLen, 0, H], [0, arrowLen, H], [0, 0, H + arrowZL]);
  let loU = Infinity, hiU = -Infinity, loV = Infinity, hiV = -Infinity;
  for (const [x, y, z] of fitPoints) {
    const [u, v] = isoRaw(x, y, z);
    loU = Math.min(loU, u); hiU = Math.max(hiU, u);
    loV = Math.min(loV, v); hiV = Math.max(hiV, v);
  }
  const scale = Math.min(boxW / Math.max(hiU - loU, 1e-6), boxH / Math.max(hiV - loV, 1e-6));
  const offU = padL + (boxW - (hiU - loU) * scale) / 2 - loU * scale;
  const offV = padT + (boxH - (hiV - loV) * scale) / 2 - loV * scale;
  const P = (x, y, z) => {
    const [u, v] = isoRaw(x, y, z);
    return [u * scale + offU, v * scale + offV];
  };
  const pts = (list) => list.map(([x, y, z]) => P(x, y, z).map((n) => n.toFixed(2)).join(",")).join(" ");
  const f2 = (n) => n.toFixed(2);

  const flat = [];

  // Visible faces from this view: top (z1), plane x=x0 (left), plane y=y0 (right).
  const pushBox = (x0, x1, y0, y1, z0, z1, cls, edgeCls) => {
    const face = (name, poly) => flat.push(s("polygon", {
      points: pts(poly),
      class: (typeof cls === "string" ? cls : cls[name]) || cls.all,
    }));
    face("top", [[x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1]]);
    face("left", [[x0, y0, z0], [x0, y1, z0], [x0, y1, z1], [x0, y0, z1]]);
    face("right", [[x0, y0, z0], [x1, y0, z0], [x1, y0, z1], [x0, y0, z1]]);
    if (edgeCls) {
      const edges = [
        [[x0, y1, z0], [x0, y1, z1]],
        [[x0, y0, z1], [x0, y1, z1]],
        [[x0, y0, z0], [x0, y0, z1]],
        [[x0, y0, z1], [x1, y0, z1]],
        [[x1, y0, z0], [x1, y0, z1]],
      ];
      for (const [a, b] of edges) {
        const [ax, ay] = P(...a);
        const [bx, by] = P(...b);
        flat.push(s("line", { x1: f2(ax), y1: f2(ay), x2: f2(bx), y2: f2(by), class: edgeCls }));
      }
    }
  };

  const pX = X * clampN((part[0] || 0.001) / sx, 0.05, 1);
  const pY = Y * clampN((part[1] || 0.001) / sy, 0.05, 1);
  const px0 = (X - pX) / 2;
  const py0 = (Y - pY) / 2;

  // 1. vise bed (or the flat sacrificial board on board workholding), no jaws on a board
  if (vise) {
    pushBox(-jawOver - 0.12, X + jawOver + 0.12, -jawThk - 0.16, Y + jawThk + 0.16, bedZ, 0, "adv-bed", "adv-fixture-edge");
    // 2. back jaw at max Y
    pushBox(-jawOver, X + jawOver, Y, Y + jawThk, 0, jawTop, "adv-fixture", "adv-fixture-edge");
  } else {
    pushBox(-0.6, X + 0.6, -0.6, Y + 0.6, bedZ, 0, "adv-board", "adv-fixture-edge");
  }

  // 3. translucent stock with dashed outline, grip block inside the jaws
  pushBox(0, X, 0, Y, 0, H, "adv-stock-face");
  const stockCorners = [];
  for (const x of [0, X]) for (const y of [0, Y]) for (const z of [0, H]) stockCorners.push(P(x, y, z));
  const stockEdges = [
    [0, 1], [2, 3], [4, 5], [6, 7],
    [0, 2], [1, 3], [4, 6], [5, 7],
    [0, 4], [1, 5], [2, 6], [3, 7],
  ];
  for (const [a, b] of stockEdges) {
    flat.push(s("line", {
      x1: f2(stockCorners[a][0]), y1: f2(stockCorners[a][1]),
      x2: f2(stockCorners[b][0]), y2: f2(stockCorners[b][1]),
      class: "adv-stock-edge",
    }));
  }
  if (vise && grip > 0 && hGrip > 0) {
    pushBox(0, X, 0, Y, 0, jawTop, "adv-grip");
  }

  // 4. part block, solid faces in three tones
  pushBox(px0, px0 + pX, py0, py0 + pY, partBottom, partTop,
    { top: "adv-part-top", left: "adv-part-left", right: "adv-part-right" }, "adv-part-edge");

  // 5. front jaw at min Y, translucent so the grip shows through it
  if (vise) {
    pushBox(-jawOver, X + jawOver, -jawThk, 0, 0, jawTop, "adv-jaw-front", "adv-fixture-edge");
  }

  // axis arrows from the G54 front-left corner of the stock top (left-most top corner)
  const origin = P(0, 0, H);
  flat.push(s("circle", { cx: f2(origin[0]), cy: f2(origin[1]), r: "2.4", class: "adv-origin" }));
  const axes = [["X", [arrowLen, 0, H]], ["Y", [0, arrowLen, H]], ["Z", [0, 0, H + arrowZL]]];
  for (const [name, tip3] of axes) {
    const tip2 = P(...tip3);
    const dx = tip2[0] - origin[0];
    const dy = tip2[1] - origin[1];
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len, uy = dy / len;
    flat.push(s("line", {
      x1: f2(origin[0]), y1: f2(origin[1]), x2: f2(tip2[0]), y2: f2(tip2[1]), class: "adv-axis",
    }));
    const bx = tip2[0] - ux * 7, by = tip2[1] - uy * 7;
    const nx = -uy, ny = ux;
    flat.push(s("polygon", {
      points: [
        `${f2(tip2[0])},${f2(tip2[1])}`,
        `${f2(bx + nx * 3)},${f2(by + ny * 3)}`,
        `${f2(bx - nx * 3)},${f2(by - ny * 3)}`,
      ].join(" "),
      class: "adv-axis-head",
    }));
    const lx = clampN(tip2[0] + ux * 14, 10, vbW - 10);
    const ly = clampN(tip2[1] + uy * 14 + 4, 14, vbH - 8);
    flat.push(s("text", { x: f2(lx), y: f2(ly), "text-anchor": "middle", class: "adv-label" }, name));
  }

  // G54 near the origin, above-left in free space
  flat.push(s("text", {
    x: f2(clampN(origin[0] - 8, 4, vbW - 30)),
    y: f2(clampN(origin[1] - 10, 14, vbH - 8)),
    "text-anchor": "end",
    class: "adv-label-g54",
  }, "G54"));

  if (opts.upAxis) {
    flat.push(s("text", { x: vbW - 5, y: 14, "text-anchor": "end", class: "adv-label-note" }, `Up: model ${opts.upAxis}`));
  }
  if (vise && grip > 0) {
    const labelX = vbW - 5;
    const labelY = vbH - 7;
    const [tx, ty] = P(X * 0.55, 0, Math.max(0.08, jawTop * 0.5));
    flat.push(s("line", {
      x1: f2(Math.max(labelX - 96, tx + 8)), y1: f2(labelY - 4),
      x2: f2(tx), y2: f2(ty),
      class: "adv-leader",
    }));
    flat.push(s("text", { x: labelX, y: labelY, "text-anchor": "end", class: "adv-label-note" },
      `Grip ${fix(grip, 3)} in`));
  }

  const aria = `Isometric diagram of a ${fix(sx, 3)} x ${fix(sy, 3)} x ${fix(sz, 3)} inch stock block held in ${vise ? "a vise" : "on a flat sacrificial board"}, `
    + `with the ${fix(part[0], 3)} x ${fix(part[1], 3)} x ${fix(part[2], 3)} inch part inside`
    + (vise ? ` and ${fix(grip, 3)} inch of grip stock held between the jaws below it` : "")
    + (opts.upAxis ? `, model ${opts.upAxis} face up` : "")
    + ". G54 X0 Y0 Z0 is at the front-left corner of the stock top; X runs to the lower right, Y to the upper right (back), Z up.";

  return s("svg", {
    viewBox: `0 0 ${vbW} ${vbH}`,
    role: "img",
    "aria-label": aria,
    class: "stock-diagram",
  }, ...flat);
}

/** Clear and re-fill a container with the stock card. */
export function renderStockCard(container, plan, opts) {
  clear(container).append(stockCard(plan, opts));
  return container;
}

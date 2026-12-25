// DOM builder, icons, badges and number formatting.
// All text goes through text nodes; server strings are never parsed as HTML.

const PROPS = new Set(["value", "checked", "disabled", "selected", "open", "hidden", "indeterminate"]);

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  const later = [];
  for (const [key, val] of Object.entries(props || {})) {
    if (val === null || val === undefined) continue;
    if (key.startsWith("on") && typeof val === "function") el.addEventListener(key.slice(2), val);
    else if (key === "class") el.className = val;
    else if (key === "dataset") Object.assign(el.dataset, val);
    else if (PROPS.has(key)) later.push([key, val]);
    else if (val === false) continue;
    else el.setAttribute(key, val === true ? "" : String(val));
  }
  append(el, children);
  // after children, so a <select> value finds its option
  for (const [key, val] of later) el[key] = val;
  return el;
}

export function append(el, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(el, child);
    else el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el) {
  el.replaceChildren();
  return el;
}

const SVG = "http://www.w3.org/2000/svg";
const ICONS = {
  error: "M5 1h6l4 4v6l-4 4H5l-4-4V5z M5.5 5.5l5 5 M10.5 5.5l-5 5",
  warning: "M8 1.5l7 13H1z M8 6v4 M8 12v.6",
  ok: "M1.8 8.6l4 4 8.4-9",
  info: "M8 1.5a6.5 6.5 0 1 0 .01 0z M8 7v4.5 M8 4.5v.6",
  running: "M8 1.5a6.5 6.5 0 1 0 .01 0z M8 4.5V8l2.5 1.5",
  up: "M3 10l5-5 5 5",
  down: "M3 6l5 5 5-5",
  play: "M4.5 2.5l8 5.5-8 5.5z",
  pause: "M5 3v10 M11 3v10",
};

export function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("class", `icon icon-${name}`);
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICONS[name] || ICONS.info);
  svg.append(path);
  return svg;
}

const SEVERITY_WORD = { error: "Error", warning: "Warning", info: "Note" };

/** Safety state is always colour + icon + word. */
export function state(kind, word) {
  const name = ["error", "warning", "ok", "running"].includes(kind) ? kind : "info";
  return h("span", { class: `state state-${kind}` }, icon(name), h("span", null, word ?? SEVERITY_WORD[kind] ?? kind));
}

const TIER_WORD = { sonnet: "Sonnet", haiku: "Haiku", rules: "Rules" };

export function tierBadge(tier) {
  const known = TIER_WORD[tier] ? tier : "rules";
  return h("span", {
    class: `tier tier-${known}`,
    title: known === "rules" ? "Deterministic rules, no AI call" : `Claude ${TIER_WORD[known]}`,
  }, TIER_WORD[known]);
}

export const MATERIALS = [
  ["wax", "Machinable wax"],
  ["acetal", "Acetal (Delrin)"],
  ["hdpe", "HDPE"],
  ["acrylic", "Acrylic"],
  ["abs", "ABS"],
];

export const TOOL_KINDS = [
  ["spot", "Spot drill", "Spot drills"],
  ["drill", "Drill", "Drills"],
  ["flat", "Flat end mill", "Flat end mills"],
  ["ball", "Ball end mill", "Ball end mills"],
  ["chamfer", "Chamfer mill", "Chamfer mills"],
];

export const isNum = (v) => typeof v === "number" && Number.isFinite(v);
export const fix = (v, places = 4) => (isNum(v) ? v.toFixed(places) : "-");
export const mm = (inches) => (isNum(inches) ? (inches * 25.4).toFixed(2) : "-");
export const money = (usd) => (isNum(usd) ? `$${usd.toFixed(4)}` : "-");
export const count = (n, word, plural) => `${n} ${n === 1 ? word : plural || `${word}s`}`;

export function minutes(min) {
  if (!isNum(min)) return "-";
  const total = Math.round(min * 60);
  return `${Math.floor(total / 60)} min ${String(total % 60).padStart(2, "0")} s`;
}

export function shortHash(text) {
  let x = 2166136261;
  for (let i = 0; i < text.length; i++) x = Math.imul(x ^ text.charCodeAt(i), 16777619);
  return (x >>> 0).toString(36);
}

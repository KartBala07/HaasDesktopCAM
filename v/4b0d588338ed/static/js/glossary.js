// Glossary: inline terms with an accessible popover definition.
// Hover, focus, click or tap shows one popover at a time; Escape and blur close it.
// The popover is a single element outside the panel so it can sit above everything.

import { h, clear } from "./dom.js";

const TIP_ID = "glossary-tip";
const VIEW_PAD = 8;
const GAP = 6;

// key -> { label, def }. One or two plain sentences each.
export const GLOSSARY = {
  g54: {
    label: "G54 (work offset)",
    def: "G54 is the work offset: where X0 Y0 Z0 sits in the machine for this job. This app puts X0 Y0 at the front-left corner of the stock and expects the G54 Z value to be 0.",
  },
  tlo: {
    label: "tool length offset (H)",
    def: "The control adds the H offset to a tool's position so each tool's tip reaches the same Z0. Each tool has its own H number, equal to its T number.",
  },
  stickout: {
    label: "stickout",
    def: "How far the tool projects from the collet nut to its tip. More stickout reaches deeper, but flexes more and uses up Z travel.",
  },
  parallels: {
    label: "parallels",
    def: "Flat bars the stock sits on in the vise. They lift the stock above the vise bed so the cutter does not hit the vise.",
  },
  vise_grip: {
    label: "vise grip (grip depth)",
    def: "How much of the stock is clamped below the top of the vise jaws. Enough grip holds the part against cutting forces.",
  },
  facing_allowance: {
    label: "facing allowance",
    def: "A little extra stock on top of the part that the facing pass removes, so the finished top is flat and clean. This app adds 0.02 in by default.",
  },
  stock_margin: {
    label: "stock margin",
    def: "Extra stock left around the sides of the part outline so the cutter can cut the outside without rubbing. It also leaves room for clamps or tabs.",
  },
  clearance_plane: {
    label: "clearance plane",
    def: "The safe height above Z0 where rapid moves travel between cuts. It must clear the stock, clamps and vise.",
  },
  retract_plane: {
    label: "retract (R) plane",
    def: "The Z height in a drilling cycle (G83) where the drill starts feeding. It sits a little above the stock top.",
  },
  rpm: {
    label: "spindle speed (RPM)",
    def: "Revolutions per minute: how fast the spindle turns, set with S in the program. The Desktop Mill runs from 1500 to 15000 RPM.",
  },
  feed: {
    label: "feed (ipm)",
    def: "How fast the cutter moves through the material, in inches per minute, set with F in the program.",
  },
  plunge: {
    label: "plunge",
    def: "Moving the cutter straight down into the material. It is slower than the sideways feed because the cutter centre cannot clear chips well.",
  },
  stepdown: {
    label: "stepdown",
    def: "How deep the cutter goes in one pass. A smaller stepdown takes less force and leaves a better finish, but the program takes longer.",
  },
  stepover: {
    label: "stepover",
    def: "How far the cutter steps sideways between passes when clearing an area. A smaller stepover leaves a smoother floor and takes longer.",
  },
  peck: {
    label: "peck drilling",
    def: "Drilling in short steps and retracting to clear chips instead of going to full depth in one go. The step size is Q in G83.",
  },
  rest_pass: {
    label: "rest pass",
    def: "A pass with a smaller tool that cuts only what a larger tool could not reach, such as the corners of a pocket.",
  },
  contour: {
    label: "contour",
    def: "A cut that follows the outside shape of the part, usually in several depth passes.",
  },
  pocket: {
    label: "pocket",
    def: "A recessed area cut into the top of the part, cleared by an end mill stepping over and down.",
  },
  chatter: {
    label: "chatter",
    def: "Vibration of the tool or the part while cutting. It leaves marks and can break tools: reduce stickout, stepover or stepdown, or hold the stock better.",
  },
  touch_off: {
    label: "touch off",
    def: "Touching the tool tip to a known surface, usually the stock top, to set its length offset. Paper or a gauge block is often used to feel the contact.",
  },
  dry_run: {
    label: "dry run",
    def: "Running the program above the part so nothing can cut, to watch every move first. Raise the work offset or remove the stock, then restore the offset.",
  },
  single_block: {
    label: "single block",
    def: "A control mode that runs one line at a time and waits for CYCLE START each time. Use it when proving out a program.",
  },
  collet: {
    label: "collet (ER11)",
    def: "The split sleeve that grips the tool shank, size ER11 here. It takes shanks up to 7 mm (0.276 in) and must be clean and seated in the nut.",
  },
  m00: {
    label: "M00",
    def: "Program stop: the machine stops and waits until CYCLE START is pressed again. This app uses M00 to pause for each tool change.",
  },
  tabs: {
    label: "tabs",
    def: "Small bridges of uncut stock that hold the part in a board while the outside is cut through. Cut them by hand after the program.",
  },
  spoilboard: {
    label: "spoilboard",
    def: "The sacrificial board under the stock that the cutter may cut into. It is fixed to the table and the stock is fixed to it.",
  },
  setup: {
    label: "setup",
    def: "One holding of the stock in the machine, with its own work offset and tools. This app programs one setup; a vise part needs a second setup to face off the grip stock.",
  },
  chamfer: {
    label: "chamfer",
    def: "A sloped cut on an edge or a hole, usually at 45 degrees, to break the sharp corner.",
  },
};

let tip = null;
let open = null; // { button, pinned }

function tipEl() {
  if (tip) return tip;
  tip = document.createElement("div");
  tip.id = TIP_ID;
  tip.className = "term-tip";
  tip.setAttribute("role", "tooltip");
  tip.hidden = true;
  document.body.append(tip);
  return tip;
}

function place() {
  if (!open || !tip) return;
  const r = open.button.getBoundingClientRect();
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = document.documentElement.clientHeight || window.innerHeight;
  const tw = tip.offsetWidth;
  const th = tip.offsetHeight;
  let left = r.left + r.width / 2 - tw / 2;
  left = Math.max(VIEW_PAD, Math.min(left, vw - tw - VIEW_PAD));
  let top = r.bottom + GAP;
  if (top + th > vh - VIEW_PAD) top = r.top - th - GAP;
  top = Math.max(VIEW_PAD, Math.min(top, vh - th - VIEW_PAD));
  tip.style.left = `${Math.round(left)}px`;
  tip.style.top = `${Math.round(top)}px`;
}

function show(button, pinned) {
  const key = button.dataset.term;
  const entry = GLOSSARY[key];
  if (!entry) return;
  if (open && open.button === button) {
    open.pinned = open.pinned || !!pinned;
    return;
  }
  if (open) close(open.button);
  if (!button.isConnected) return;
  const el = tipEl();
  clear(el).append(h("strong", null, entry.label), h("span", null, entry.def));
  el.hidden = false;
  button.setAttribute("aria-describedby", TIP_ID);
  open = { button, pinned: !!pinned };
  place();
}

function close(button) {
  if (!open) return;
  if (button && open.button !== button) return;
  const previous = open.button;
  open = null;
  if (tip) tip.hidden = true;
  if (previous.getAttribute("aria-describedby") === TIP_ID) previous.removeAttribute("aria-describedby");
}

/** An inline glossary term: `term("g54", "G54")`. Text defaults to the glossary label. */
export function term(key, text) {
  wire();
  const entry = GLOSSARY[key];
  const label = text ?? entry?.label ?? key;
  const button = h("button", { type: "button", class: "term", dataset: { term: key } }, label);
  button.addEventListener("mouseenter", () => {
    if (!open || open.button !== button) show(button, false);
  });
  button.addEventListener("mouseleave", () => {
    if (open && open.button === button && !open.pinned) close(button);
  });
  button.addEventListener("focus", () => {
    if (!open || open.button !== button) show(button, false);
  });
  button.addEventListener("blur", () => close(button));
  button.addEventListener("click", () => {
    if (open && open.button === button && open.pinned) close(button);
    else show(button, true);
  });
  return button;
}

// One document-level set of listeners for every term, installed on first use.
let wired = false;
function wire() {
  if (wired) return;
  wired = true;
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && open) {
      e.preventDefault();
      close();
    }
  });
  document.addEventListener("pointerdown", (e) => {
    if (!open) return;
    const target = e.target;
    if (target instanceof Node && (open.button.contains(target) || tip?.contains(target))) return;
    close();
  }, true);
  window.addEventListener("resize", () => { if (open) place(); });
  document.addEventListener("scroll", () => {
    if (open) {
      if (!open.button.isConnected) close();
      else place();
    }
  }, true);
}

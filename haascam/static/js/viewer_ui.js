// Controls drawn over the 3D view: view buttons, legend, scrub and play.

import { Viewer } from "./viewer.js";
import { h, clear, icon, fix } from "./dom.js";

const LEGEND = [
  ["rapid", "Rapids"],
  ["feed", "Cutting moves"],
  ["plunge", "Plunge and drill"],
  ["part", "Part"],
  ["edges", "CAD edges"],
  ["stock", "Stock"],
  ["envelope", "Travel envelope"],
  ["table", "Table and vise or board"],
];
const DURATIONS = [["120", "Slow"], ["45", "Medium"], ["12", "Fast"]];
const STEPS = 10000;

export function createViewerUI(host, { toolByNumber, onLine }) {
  const canvas = h("div", { class: "viewer-canvas" });
  host.append(canvas);
  const viewer = new Viewer(canvas);
  const message = h("p", { class: "viewer-message", hidden: true });
  host.append(message);

  const viewButtons = h("div", { class: "viewer-views", role: "group", "aria-label": "View" },
    ["top", "front", "right", "iso"].map((name) =>
      h("button", { type: "button", onclick: () => viewer.view(name) }, name[0].toUpperCase() + name.slice(1))),
    h("button", { type: "button", onclick: () => viewer.fit() }, "Fit"));

  const legend = h("details", { class: "viewer-legend", open: false },
    h("summary", null, "Show"),
    LEGEND.map(([key, text]) =>
      h("label", { title: key === "envelope" ? "Machine travel, drawn centred on the stock" : null },
        h("input", { type: "checkbox", checked: true, onchange: (e) => viewer.setVisible(key, e.target.checked) }),
        h("span", { class: `swatch swatch-${key}`, "aria-hidden": "true" }),
        h("span", null, text))));

  const playButton = h("button", { type: "button", class: "play", "aria-label": "Play", onclick: () => toggle() }, icon("play"), h("span", { class: "sr-only" }, "Play"));
  const slider = h("input", {
    type: "range", min: 0, max: STEPS, step: 1, value: STEPS, "aria-label": "Tool position along the toolpath",
    oninput: () => {
      stop();
      const fraction = Number(slider.value) / STEPS;
      seek(fraction);
      if (lastInfo) onLine(lastInfo.line);
    },
  });
  const toolSelect = h("select", { "aria-label": "Show toolpath for tool", onchange: () => viewer.setToolFilter(toolSelect.value === "" ? null : Number(toolSelect.value)) });
  const speed = h("select", { "aria-label": "Playback speed" }, DURATIONS.map(([v, t]) => h("option", { value: v }, t)));
  speed.value = "45";
  const readout = h("output", { class: "viewer-readout" });
  const scrub = h("div", { class: "viewer-scrub", hidden: true },
    h("div", { class: "row scrub-track" }, playButton, slider),
    h("div", { class: "row scrub-selects" }, speed, toolSelect),
    readout);
  host.append(viewButtons, legend, scrub);

  // The Show legend is open on wide desktops, but it covers the view once the viewer
  // gets narrow (for example while the guide is docked beside it). Close it on the way
  // down; never reopen it automatically, so a user who closed it keeps their choice.
  const LEGEND_MIN_WIDTH = 560;
  let lastHostWidth = host.clientWidth;
  legend.open = window.innerWidth >= 1200 && lastHostWidth >= LEGEND_MIN_WIDTH;
  function syncLegend() {
    const width = host.clientWidth;
    if (width < LEGEND_MIN_WIDTH && lastHostWidth >= LEGEND_MIN_WIDTH) legend.open = false;
    lastHostWidth = width;
  }
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(syncLegend).observe(host);
  } else {
    window.addEventListener("resize", syncLegend);
  }

  if (!viewer.ok) {
    message.textContent = "The 3D view needs WebGL, which this browser is not providing. Features, operations, G-code and export still work.";
    message.hidden = false;
    viewButtons.hidden = true;
    legend.hidden = true;
  }

  let lastInfo = null;
  let frame = 0;
  let playing = false;

  viewer.onProgress = (info) => {
    lastInfo = info;
    slider.value = String(Math.round((info.distance / (info.total || 1)) * STEPS));
    const [x, y, z] = info.at;
    readout.classList.add("mono");
    readout.textContent = `T${info.tool}  X ${fix(x)}  Y ${fix(y)}  Z ${fix(z)}  ${info.kind}  line ${info.line}`;
  };

  function seek(fraction) {
    if (viewer.path) viewer.setDistance(fraction * viewer.path.total);
  }

  function setPlaying(on) {
    playing = on;
    playButton.setAttribute("aria-label", on ? "Pause" : "Play");
    clear(playButton).append(icon(on ? "pause" : "play"), h("span", { class: "sr-only" }, on ? "Pause" : "Play"));
  }

  function stop() {
    cancelAnimationFrame(frame);
    if (playing) setPlaying(false);
  }

  function toggle() {
    if (playing) return stop();
    if (!viewer.path) return;
    let distance = viewer.path.position >= viewer.path.total ? 0 : viewer.path.position;
    let previous = null;
    setPlaying(true);
    const step = (now) => {
      if (!viewer.path) return stop();
      const dt = previous === null ? 0 : Math.min(0.1, (now - previous) / 1000);
      previous = now;
      distance += (viewer.path.total * dt) / Number(speed.value);
      viewer.setDistance(distance);
      onLine(lastInfo.line);
      if (distance >= viewer.path.total) return stop();
      frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
  }

  return {
    viewer,
    setToolpath(segments) {
      stop();
      viewer.toolFilter = null;
      viewer.setToolpath(segments, toolByNumber);
      const numbers = [...new Set(segments.map((s) => s.tool))];
      clear(toolSelect).append(h("option", { value: "" }, "All tools"),
        ...numbers.map((n) => {
          const tool = toolByNumber(n);
          return h("option", { value: n }, tool ? `T${n} ${tool.name}` : `T${n}`);
        }));
      scrub.hidden = !viewer.path;
      slider.value = String(STEPS);
      readout.classList.remove("mono");
      readout.textContent = viewer.path ? "Drag the slider or click a G-code line to move the tool." : "";
    },
    clearToolpath() {
      stop();
      viewer.clearToolpath();
      scrub.hidden = true;
    },
    showLine(line) {
      stop();
      viewer.showLine(line);
    },
    seek,
    clear() {
      stop();
      viewer.clear();
      scrub.hidden = true;
    },
  };
}

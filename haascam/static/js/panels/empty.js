// Start screen: drop a STEP file or open a sample.

import { h, clear, MATERIALS } from "../dom.js";
import { state } from "../store.js";

export function createEmpty(ctx, root) {
  let samples = null;
  let samplesError = null;
  const material = h("select", { id: "new-material" }, MATERIALS.map(([v, t]) => h("option", { value: v }, t)));
  material.value = "acetal";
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
  const cards = h("div", { class: "samples" });

  root.append(h("div", { class: "empty-inner" },
    h("p", { class: "empty-lead" }, "Turn a STEP file into G-code for a Haas Desktop Mill."),
    h("p", { class: "empty-intro muted" }, "Checks the part against the machine, plans the tools and cuts, and lists what to verify before cutting."),
    h("h2", null, "Open a part"),
    h("div", { class: "material-row" }, h("label", { for: "new-material" }, "Material"), material),
    drop, message,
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

  function take(files) {
    if (!files?.length || state.busy) return;
    if (files.length > 1) return ctx.actions.fail("Open one STEP file at a time.");
    const file = files[0];
    if (!/\.(step|stp)$/i.test(file.name)) return ctx.actions.fail(`${file.name} is not a .step or .stp file.`);
    if (file.size > 50 * 1024 * 1024) return ctx.actions.fail(`${file.name} is larger than 50 MB.`);
    ctx.actions.createJob({ file, settings: { material: material.value } });
  }

  function renderSamples() {
    clear(cards);
    if (samplesError) return cards.append(h("p", { class: "field-error" }, samplesError));
    if (!samples) return cards.append(h("p", { class: "muted" }, "Loading samples..."));
    if (!samples.length) return cards.append(h("p", { class: "muted" }, "No sample parts are installed."));
    cards.append(...samples.map((s) => h("button", {
      type: "button", class: "sample",
      onclick: () => ctx.actions.createJob({ sample: s.name, settings: { material: material.value } }),
    },
      h("strong", null, s.title),
      h("span", null, s.description),
      h("span", { class: "mono muted" }, `${s.name}.step`))));
  }
  renderSamples();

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
      fileInput.disabled = state.busy;
    },
  };
}

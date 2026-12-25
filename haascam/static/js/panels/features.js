// Tab 2: recognised features. Hover or click a row to highlight its CAD faces.

import { h, clear, fix, mm, state as stateTag } from "../dom.js";
import { state } from "../store.js";

export function createFeaturesPanel(ctx) {
  const el = h("div", { class: "features stack" });
  let signature = "";
  let shownSelection = null;
  const rows = new Map();

  const featureById = (id) => state.job?.part?.features.find((f) => f.id === id);

  function highlight(id) {
    const feature = featureById(id || state.featureId);
    ctx.viewerUI.viewer.highlight(feature?.face_ids || []);
  }

  function pin(id) {
    state.featureId = state.featureId === id ? null : id;
    highlight();
    ctx.actions.render();
  }

  function reasons(job) {
    const out = new Map();
    for (const u of job.plan?.unmachined || []) out.set(u.feature_id, u.reason);
    if (!job.plan) {
      for (const f of job.part.features) if (f.kind === "unreachable") out.set(f.id, f.ambiguity || "The tool cannot reach it from above.");
    }
    return out;
  }

  function flags(f, unmachined) {
    const out = [];
    if (f.kind === "unreachable") out.push(stateTag("warning", "Unreachable"));
    if (unmachined.has(f.id)) out.push(stateTag("warning", "Not machined"));
    if (f.ambiguous) out.push(stateTag("warning", "Ambiguous"));
    if (f.through) out.push(h("span", { class: "flag" }, "Through"));
    if (f.open_sides) out.push(h("span", { class: "flag" }, "Open side"));
    if (f.counterbore_of) out.push(h("span", { class: "flag" }, `Counterbore of ${f.counterbore_of}`));
    if (f.cone_angle) out.push(h("span", { class: "flag" }, `${fix(f.cone_angle, 0)} deg cone`));
    return out;
  }

  function detail(f, unmachined) {
    const items = [
      ["Z top to bottom", `${fix(f.z_top)} to ${fix(f.z_bottom)} in`],
      ["Depth", `${fix(f.depth)} in / ${mm(f.depth)} mm`],
      f.diameter !== null ? ["Diameter", `${fix(f.diameter)} in / ${mm(f.diameter)} mm`] : null,
      f.center ? ["Centre X, Y", `${fix(f.center[0])}, ${fix(f.center[1])}`] : null,
      f.min_width !== null ? ["Narrowest width", `${fix(f.min_width)} in`] : null,
      f.chamfer_width !== null ? ["Chamfer width", `${fix(f.chamfer_width)} in`] : null,
      ["CAD faces", f.face_ids.length ? String(f.face_ids.length) : "none to highlight"],
    ].filter(Boolean);
    return h("div", null,
      h("dl", { class: "meta" }, items.map(([k, v]) => [h("dt", null, k), h("dd", { class: "mono" }, v)])),
      f.ambiguity ? h("p", null, f.ambiguity) : null,
      unmachined.has(f.id) ? h("p", null, `Not machined: ${unmachined.get(f.id)}`) : null);
  }

  function render(job) {
    clear(el);
    rows.clear();
    shownSelection = null;
    if (!job.part) return el.append(h("p", { class: "muted pad" }, "Features appear once the part has been analyzed."));
    const unmachined = reasons(job);
    const features = job.part.features;

    const body = h("tbody");
    for (const f of features) {
      const width = f.diameter !== null ? `dia ${fix(f.diameter)}` : f.min_width !== null ? `w ${fix(f.min_width)}` : "-";
      const button = h("button", { type: "button", class: "row-button", "aria-expanded": "false" },
        h("span", { class: "mono feature-id" }, f.id), " ", f.label);
      const row = h("tr", {
        class: "selectable",
        dataset: { feature: f.id },
        onmouseenter: () => highlight(f.id),
        onmouseleave: () => highlight(),
        onfocusin: () => highlight(f.id),
        onfocusout: () => highlight(),
        onclick: () => pin(f.id),
      },
        h("td", null, button, h("div", { class: "flags" }, flags(f, unmachined))),
        h("td", { class: "num mono" }, width),
        h("td", { class: "num mono" }, fix(f.depth)),
        h("td", { class: "num mono" }, fix(f.corner_radius)));
      const extra = h("tr", { class: "detail", hidden: true }, h("td", { colspan: 4 }, detail(f, unmachined)));
      rows.set(f.id, { row, extra, button });
      body.append(row, extra);
    }

    const notMachined = unmachined.size;
    el.append(
      h("div", { class: "pill-row" },
        h("span", { class: "pill" }, `${features.length} ${features.length === 1 ? "feature" : "features"}`),
        state.featureId ? h("span", { class: "pill is-warn" }, `Selected ${state.featureId}`) : null,
        notMachined ? h("span", { class: "pill is-warn" }, `${notMachined} not machined`) : null),
      h("div", { class: "card feature-card" },
        h("p", { class: "hint" }, "Inches. Point at a row to see it on the model; click to keep it highlighted."),
        h("table", { class: "feature-table" },
          h("thead", null, h("tr", null,
            h("th", null, "Feature"), h("th", { class: "num" }, "Dia / width"), h("th", { class: "num" }, "Depth"), h("th", { class: "num" }, "Corner R"))),
          body)),
      h("div", { class: "card" },
        h("h2", { class: "card-title" }, "Not machined"),
        unmachined.size
          ? h("ul", { class: "unmachined" }, [...unmachined].map(([id, why]) => h("li", null,
            stateTag("warning", "Not machined"), " ",
            h("button", { type: "button", class: "link", onclick: () => ctx.actions.showFeature(id) }, `${id} ${featureById(id)?.label || ""}`),
            h("p", null, why))))
          : h("p", { class: "muted" }, job.plan ? "Every feature has an operation." : "Nothing is ruled out yet. This is confirmed when G-code is generated.")),
    );
  }

  return {
    el,
    update() {
      const job = state.job;
      if (!job) return;
      const next = JSON.stringify([state.jobId, job.part?.features, job.plan?.unmachined, !!job.plan]);
      if (next !== signature) {
        signature = next;
        render(job);
      }
      if (shownSelection !== state.featureId) {
        shownSelection = state.featureId;
        for (const [id, { row, extra, button }] of rows) {
          const on = id === state.featureId;
          row.classList.toggle("selected", on);
          extra.hidden = !on;
          button.setAttribute("aria-expanded", String(on));
        }
        rows.get(state.featureId)?.row.scrollIntoView({ block: "nearest" });
      }
    },
  };
}

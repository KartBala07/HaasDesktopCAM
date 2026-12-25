// Orientation advisor: checks orientations after a part is analyzed and shows
// the recommended setup with a drawing and a comparison table (DESIGN.md section 10).

import { h, clear, fix, state as stateTag, count, icon } from "../dom.js";
import { state, isRunning } from "../store.js";
import { api } from "../api.js";
import { stockDiagram } from "../stock.js";

function skeletonLines() {
  const line = (width) => h("span", { class: `sp-skel sp-skel-${width}` });
  return h("div", { class: "sp-skeleton advisor-skeleton", "aria-hidden": "true" },
    h("div", { class: "sp-skeleton-row" }, line("mid")),
    h("div", { class: "sp-skeleton-row" }, line("wide"), line("short")),
    h("div", { class: "sp-skeleton-row" }, line("mid"), line("narrow")));
}

export function createAdvisor(ctx, { use }) {
  const el = h("div", { class: "advisor" });
  let renderedKey = null;
  let pendingKey = null;
  let token = 0;
  let compareOpen = false;
  const cache = new Map(); // orientation key -> { list } | { error }

  const keyFor = (job) => {
    const s = job.settings;
    return JSON.stringify([state.jobId, job.part.size, s.workholding, s.margin_xy, s.grip_depth]);
  };

  function fetchFor(key) {
    if (pendingKey === key) return;
    pendingKey = key;
    const myToken = ++token;
    const id = state.jobId;
    api.orientations(id).then((data) => {
      if (myToken !== token) return;
      if (pendingKey === key) pendingKey = null;
      cache.set(key, { list: Array.isArray(data) ? data : [] });
      if (state.jobId === id && state.job?.part && keyFor(state.job) === key) {
        renderedKey = null;
        update(state.job);
      }
    }, (err) => {
      if (myToken !== token) return;
      if (pendingKey === key) pendingKey = null;
      cache.set(key, { error: err.message });
      if (state.jobId === id && state.job?.part && keyFor(state.job) === key) {
        renderedKey = null;
        update(state.job);
      }
    });
  }

  function update(job) {
    if (!job?.part) {
      renderedKey = null;
      pendingKey = null;
      token++;
      delete el.dataset.fit;
      clear(el);
      return;
    }
    const key = keyFor(job);
    const running = isRunning(job);
    // never ask while a job is running; ask once per job and settings signature
    if (!running && !cache.has(key)) fetchFor(key);

    const draftSig = JSON.stringify([state.settingsDraft.up_axis, state.settingsDraft.rotate_z]);
    const viewSig = JSON.stringify([
      state.jobId, key, draftSig, job.settings.up_axis, job.settings.rotate_z,
      job.settings.fixture_height, job.settings.top_allowance,
      job.status, cache.has(key) ? 1 : 0, pendingKey === key ? 1 : 0,
    ]);
    if (viewSig === renderedKey) return;
    renderedKey = viewSig;
    render(job, key, running);
  }

  function restoreFocus(children, key) {
    if (!key) return;
    const next = [...children.querySelectorAll("[data-focus]")].find((n) => n.dataset.focus === key);
    if (next && !next.disabled) next.focus({ preventScroll: true });
  }

  function render(job, key, running) {
    const active = document.activeElement;
    const focusKey = active && el.contains(active) && active.dataset ? active.dataset.focus || "" : "";
    const entry = cache.get(key);
    if (!entry) {
      const box = h("div", { class: "advisor-state" },
        h("p", { class: "muted advisor-status", role: "status" }, "Checking orientations..."),
        skeletonLines());
      clear(el).append(box);
      restoreFocus(box, focusKey);
      return;
    }
    if (entry.error) {
      delete el.dataset.fit;
      const box = h("div", { class: "advisor-state" }, h("p", { class: "field-error" }, stateTag("error", entry.error)));
      clear(el).append(box);
      restoreFocus(box, focusKey);
      return;
    }
    const list = entry.list || [];
    if (!list.length) {
      delete el.dataset.fit;
      clear(el).append(h("p", { class: "muted advisor-status" }, "No orientation suggestions."));
      return;
    }
    const rec = list.find((o) => o.recommended) || list[0];
    const s = job.settings;
    const draft = state.settingsDraft;
    const matches = (o, up, rot) => o.up_axis === up && Number(o.rotate_z) === Number(rot);
    const usingApplied = matches(rec, s.up_axis, s.rotate_z);
    const usingDraft = matches(rec, draft.up_axis ?? s.up_axis, draft.rotate_z ?? s.rotate_z);
    const draftDirty = "up_axis" in draft || "rotate_z" in draft;

    const anyFits = list.some((o) => o.fits);
    const verdict = !anyFits
      ? stateTag("warning", "No orientation fits this machine with this workholding")
      : usingApplied
        ? stateTag("ok", "You are using the best orientation")
        : rec.recommended
          ? stateTag("info", "Recommended orientation")
          : stateTag("warning", "No orientation fits the machine travel");

    const controls = [];
    if (!usingApplied) {
      if (usingDraft && draftDirty) {
        controls.push(h("p", { class: "hint" }, "Orientation set in the settings below. Press Re-analyze to apply it."));
      } else if (rec.recommended || rec.fits) {
        controls.push(
          h("button", { type: "button", class: "advisor-use", dataset: { focus: "advisor-use" }, onclick: () => use(rec) }, "Use this orientation"),
          h("p", { class: "hint" }, "Puts the face up and rotation into the settings below; then press Re-analyze."),
        );
      }
    }

    const reasons = rec.reasons?.length
      ? h("ul", { class: "advisor-reasons" }, rec.reasons.map((r) => h("li", null,
        rec.fits ? icon("ok") : h("span", { class: "reason-mark", "aria-hidden": "true" }),
        h("span", null, r))))
      : null;

    const cautions = rec.cautions?.length
      ? h("ul", { class: "advisor-list advisor-cautions" },
        rec.cautions.map((c) => h("li", null, stateTag("warning", c))))
      : null;

    const ratio = Number(rec.thin_wall_ratio) || 0;
    const facts = h("p", { class: "advisor-thin" },
      `${count(rec.setups ?? 1, "setup")} to reach every face`,
      s.workholding === "vise" ? " (including the vise flip)" : "",
      ". ",
      ratio > 0
        ? `Thin wall: tallest unsupported wall is ${fix(ratio, 2)} x its thickness.`
        : "No thin walls found.");

    const diagram = stockDiagram({
      stock: rec.stock,
      part: rec.size,
      workholding: s.workholding,
      grip: s.grip_depth ?? 0.2,
      top: s.top_allowance ?? 0.02,
      upAxis: rec.up_axis,
      fixtureHeight: s.fixture_height,
    });

    const table = h("div", { class: "advisor-table-wrap" },
      h("table", { class: "advisor-table" },
        h("thead", null,
          h("tr", null,
            h("th", null, "Up"),
            h("th", { class: "num" }, "Rot."),
            h("th", null, "Size (in)"),
            h("th", { class: "num" }, "Setups"),
            h("th", { class: "num" }, "Thin wall"),
            h("th", { class: "num" }, "Unreach."),
            h("th", null, "Fits"),
            h("th", null, h("span", { class: "sr-only" }, "Use")))),
        h("tbody", null, list.map((o) => {
          const isRec = o === rec;
          return h("tr", { class: isRec ? "rec" : null },
            h("td", { class: "mono" }, o.up_axis),
            h("td", { class: "num mono" }, `${o.rotate_z}`),
            h("td", { class: "mono" }, o.size.map((n) => fix(n, 3)).join(" x ")),
            h("td", { class: "num mono" }, o.setups ?? "-"),
            h("td", { class: "num mono" }, `${fix(o.thin_wall_ratio ?? 0, 2)}x`),
            h("td", { class: "num mono" }, o.unreachable_count),
            h("td", null, o.fits ? stateTag("ok", "Fits") : stateTag("error", "Too big")),
            h("td", null, h("button", { type: "button", dataset: { focus: `use-${o.up_axis}-${o.rotate_z}` }, onclick: () => use(o) }, "Use")));
        }))));

    const body = h("div", { class: "advisor-body" });

    el.dataset.fit = list.some((o) => o.fits) ? "yes" : "none";
    clear(el).append(
      h("div", { class: "advisor-state" },
        body,
        h("details", { class: "advisor-compare", open: compareOpen, ontoggle: (e) => { compareOpen = e.currentTarget.open; } },
          h("summary", { dataset: { focus: "compare" } }, "Compare all orientations"),
          table)));
    body.append(
      h("div", { class: "advisor-text" },
        h("p", { class: "advisor-verdict" }, verdict),
        h("p", { class: "advisor-orientation" }, `Model ${rec.up_axis} face up, rotated ${rec.rotate_z} deg`),
        ...controls,
        reasons,
        cautions,
        facts),
      h("figure", { class: "advisor-figure" }, diagram));
    restoreFocus(el, focusKey);
  }

  return { el, update };
}

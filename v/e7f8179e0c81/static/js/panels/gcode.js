// Tab 5: G-code viewer (only the visible rows are in the DOM), linked findings and downloads.

import { h, clear, fix, minutes, count, state as stateTag } from "../dom.js";
import { state, shownProgram, programKey, exportBlock, isRunning, toolLabel } from "../store.js";
import { bySeverity } from "./findings.js";

const ROW = 18;
const OVERSCAN = 12;
const TOKEN = /(\([^)]*\)?)|([A-Z])(\s*[-+]?(?:\d+\.?\d*|\.\d+))|(%)|(\s+)|([^()%\sA-Z]+|[A-Z])/g;
const WORD_CLASS = { G: "g", M: "m", T: "tool", H: "tool", D: "tool", S: "sf", F: "sf", O: "o", N: "o" };

function colour(line) {
  const out = [];
  for (const m of line.matchAll(TOKEN)) {
    if (m[1]) out.push(h("span", { class: "tok-comment" }, m[1]));
    else if (m[2]) out.push(h("span", { class: `tok-${WORD_CLASS[m[2]] || "axis"}` }, m[2] + m[3]));
    else out.push(m[0]);
  }
  return out;
}

const cache = new Map();
function splitLines(text) {
  let lines = cache.get(text);
  if (!lines) {
    lines = text.split(/\r?\n/);
    if (lines.length && lines[lines.length - 1] === "") lines.pop();
    if (cache.size > 6) cache.clear();
    cache.set(text, lines);
  }
  return lines;
}

const alignments = new Map(); // per-tool text -> {whole, toWhole, toPart}
const RUN = 4;

/**
 * Line up a per-tool program with the combined one. The per-tool file is the header and footer
 * around this tool's blocks, in order, so walk both forward and resynchronise on a run of equal
 * lines where they differ. Order matters: contour passes repeat the same lines at every depth.
 */
export function align(partText, wholeText) {
  let found = alignments.get(partText);
  if (found?.whole === wholeText) return found;
  const part = splitLines(partText);
  const whole = splitLines(wholeText);
  const toWhole = new Int32Array(part.length + 1); // 1-based line numbers, 0 = no match
  const toPart = new Int32Array(whole.length + 1);
  let j = 0;
  for (let i = 0; i < part.length; i++) {
    if (part[i] !== whole[j]) {
      const run = Math.min(RUN, part.length - i);
      let k = j;
      search: for (; k <= whole.length - run; k++) {
        for (let n = 0; n < run; n++) if (whole[k + n] !== part[i + n]) continue search;
        break;
      }
      if (k > whole.length - run) continue;
      j = k;
    }
    toWhole[i + 1] = j + 1;
    toPart[j + 1] = i + 1;
    j++;
  }
  found = { whole: wholeText, toWhole, toPart };
  if (alignments.size > 24) alignments.clear();
  alignments.set(partText, found);
  return found;
}

const SKELETON = ["wide", "mid", "narrow", "wide"];

function skeleton(status) {
  const line = (width) => h("span", { class: `skeleton-line skeleton-${width}` });
  return h("div", { class: "loading" },
    h("p", { class: "loading-status", role: "status" }, status),
    h("div", { class: "skeleton", "aria-hidden": "true" },
      SKELETON.map((width, i) => h("div", { class: "skeleton-row" },
        line(width), line(i % 2 ? "narrow" : "short")))));
}

export function createGcodePanel(ctx) {
  const programSelect = h("select", { "aria-label": "Program", onchange: () => ctx.actions.showProgram(programSelect.value) });
  const gotoInput = h("input", {
    type: "number", min: 1, class: "mono goto", "aria-label": "Go to line", placeholder: "Line",
    onkeydown: (e) => {
      if (e.key !== "Enter") return;
      e.preventDefault();
      const n = Number(gotoInput.value);
      if (Number.isInteger(n) && n >= 1) select(n, true);
    },
  });
  const downloadCombined = h("button", { type: "button", onclick: () => ctx.actions.exportJob("combined") }, "Download combined .nc");
  const downloadPerTool = h("button", { type: "button", onclick: () => ctx.actions.exportJob("per_tool") }, "Download per-tool .zip");
  const report = h("button", { type: "button", onclick: () => ctx.actions.report() }, "Download report");
  const combinedName = h("span", { class: "download-name mono" });
  const combinedMeta = h("span", { class: "download-meta" });
  const perToolName = h("span", { class: "download-name mono" });
  const perToolMeta = h("span", { class: "download-meta" });
  const reportName = h("span", { class: "download-name mono" }, "report.html");
  const copyButton = h("button", { type: "button", onclick: () => copyShown() }, "Copy G-code");
  const copied = h("span", { class: "action-live", role: "status", "aria-live": "polite" });
  const why = h("p", { class: "action-reason" });
  const guideCallout = h("div", { class: "guide-callout", role: "note" },
    stateTag("warning"),
    h("span", { class: "guide-callout-text" }, "Before CYCLE START: check clearance over the part and vise, check Z zero with each tool, and dry run above the part."),
    h("button", { type: "button", class: "link", onclick: () => ctx.actions.openGuide?.("machine") }, "Open the machine checklist"));
  const stats = h("div");
  const linked = h("div", { class: "linked" });

  const spacer = h("div", { class: "code-spacer" });
  const rows = h("div", { class: "code-rows" });
  spacer.append(rows);
  const scroller = h("div", {
    class: "code", tabindex: "0", role: "region", "aria-label": "G-code. Arrow keys move the selected line.",
    onscroll: () => {
      if (scroller.clientHeight) savedTop = scroller.scrollTop;
      schedule();
    },
    onkeydown: (e) => {
      const page = Math.max(1, Math.floor(scroller.clientHeight / ROW) - 1);
      const step = { ArrowDown: 1, ArrowUp: -1, PageDown: page, PageUp: -page, Home: -Infinity, End: Infinity }[e.key];
      if (step === undefined) return;
      e.preventDefault();
      select(Math.min(lines.length, Math.max(1, (state.codeLine || 0) + step)), false);
    },
    onclick: (e) => {
      const row = e.target.closest("[data-line]");
      if (row) select(Number(row.dataset.line), false);
    },
  }, spacer);
  new ResizeObserver(() => schedule()).observe(scroller);

  const toolbar = h("div", { class: "toolbar" }, programSelect, copyButton, copied, gotoInput);
  const downloads = h("div", { class: "downloads" },
    h("div", { class: "download-list" },
      h("div", { class: "download-row" }, combinedName, combinedMeta, downloadCombined),
      h("div", { class: "download-row" }, perToolName, perToolMeta, downloadPerTool),
      h("div", { class: "download-row" }, reportName, h("span", { class: "download-meta" }), report)),
    why);
  const viewerBox = h("div", { class: "gcode-body" }, h("div", { class: "toolbar-card" }, toolbar), linked, scroller);
  const none = h("div", { class: "gcode-state" });
  const el = h("div", { class: "gcode stack" }, none, viewerBox, guideCallout, downloads, stats);

  let lines = [];
  let marks = new Map(); // line -> severity
  let signature = "";
  let shownText = null;
  let pendingScroll = null;
  let frame = 0;
  let savedTop = 0; // a detached scroll box forgets where it was
  let copyTimer = 0;

  function announceCopy(message) {
    copied.textContent = message;
    clearTimeout(copyTimer);
    copyTimer = setTimeout(() => { copied.textContent = ""; }, 3000);
  }

  /** Copy without the Clipboard API: select a hidden textarea and use the old command. */
  function legacyCopy(text) {
    const previous = document.activeElement;
    const area = h("textarea", { class: "sr-only", readonly: true, "aria-hidden": "true", tabindex: "-1" });
    area.value = text;
    document.body.append(area);
    area.focus({ preventScroll: true });
    area.select();
    area.setSelectionRange(0, text.length);
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch {
      ok = false;
    }
    area.remove();
    if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true });
    return ok;
  }

  /** Copy the whole shown program, not just the selected line. */
  async function copyShown() {
    if (exportBlock() || state.busy) return;
    const program = shownProgram();
    if (!program) return;
    const lineCount = splitLines(program.text).length.toLocaleString("en-US");
    let ok = false;
    try {
      await navigator.clipboard.writeText(program.text);
      ok = true;
    } catch {
      ok = legacyCopy(program.text);
    }
    announceCopy(ok ? `Copied ${program.name}, ${lineCount} lines` : "Copy failed. Select the G-code and copy it.");
  }

  function schedule() {
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; renderRows(); });
  }

  function renderRows() {
    const first = Math.max(0, Math.floor(scroller.scrollTop / ROW) - OVERSCAN);
    const last = Math.min(lines.length, Math.ceil((scroller.scrollTop + (scroller.clientHeight || 600)) / ROW) + OVERSCAN);
    const out = [];
    for (let i = first; i < last; i++) {
      const n = i + 1;
      const mark = marks.get(n);
      out.push(h("div", { class: `code-row${mark ? ` mark-${mark}` : ""}${n === state.codeLine ? " selected" : ""}`, dataset: { line: n } },
        h("span", { class: "gutter-mark", title: mark ? `${mark} on this line` : null }, mark === "error" ? "E" : mark === "warning" ? "W" : mark ? "i" : ""),
        h("span", { class: "gutter" }, n),
        h("span", { class: "src" }, colour(lines[i]))));
    }
    rows.style.transform = `translateY(${first * ROW}px)`;
    rows.replaceChildren(...out);
  }

  function reveal(line) {
    if (!scroller.clientHeight) {
      pendingScroll = line;
      return;
    }
    const top = (line - 1) * ROW;
    if (top < scroller.scrollTop || top > scroller.scrollTop + scroller.clientHeight - 2 * ROW) {
      scroller.scrollTop = Math.max(0, top - scroller.clientHeight / 2);
    }
    renderRows();
  }

  /** Select a line of the shown program and move the tool marker to it. */
  function select(line, scroll) {
    state.codeLine = Math.min(line, lines.length);
    reveal(state.codeLine);
    if (!scroll) renderRows();
    moveTool();
  }

  function moveTool() {
    const program = shownProgram();
    if (!program || !state.codeLine) return;
    const combined = state.job.programs.combined;
    const line = program === combined ? state.codeLine : align(program.text, combined.text).toWhole[state.codeLine];
    if (line) ctx.viewerUI.showLine(line);
  }

  /** Called while the viewer is scrubbed or playing. */
  function follow(combinedLine) {
    const program = shownProgram();
    if (!program) return;
    const combined = state.job.programs.combined;
    const line = program === combined ? combinedLine : align(program.text, combined.text).toPart[combinedLine];
    if (!line || line === state.codeLine) return;
    state.codeLine = line;
    reveal(line); // remembers the line if this tab is not on screen
    if (el.isConnected) renderRows();
  }

  function renderStats(job) {
    clear(stats);
    const s = job.validation?.stats;
    const program = shownProgram();
    const failed = job.validation?.checks.filter((c) => !c.passed).length;
    const items = [["Estimated time", minutes(program.est_minutes)]];
    if (s) {
      const tableZ = -(job.part.stock[2] + job.settings.fixture_height);
      items.push(
        ["Lowest Z", `${fix(s.min_z)} in`],
        ["Lowest Z above table", `${fix(s.min_z - tableZ)} in`],
        ["Spindle", `${s.min_rpm} to ${s.max_rpm} RPM`],
        ["Highest feed", `${s.max_feed} ipm`],
        ["Cutting / rapid", `${fix(s.cut_length, 1)} / ${fix(s.rapid_length, 1)} in`]);
    }
    stats.append(h("section", { class: "sheet-section gcode-summary" },
      h("h2", { class: "card-title" }, "Program summary"),
      s && program !== job.programs.combined
        ? h("p", { class: "hint" }, "Only the estimated time is for this file. The other figures are for the combined program.") : null,
      h("dl", { class: "meta" }, items.map(([k, v]) => [h("dt", null, k), h("dd", { class: "mono" }, v)])),
      job.validation
        ? h("p", null,
          failed ? stateTag("error", `${count(failed, "safety check")} did not pass`) : stateTag("ok", `All ${job.validation.checks.length} safety checks passed`),
          " ", h("button", { type: "button", class: "link", onclick: () => ctx.actions.toggleFindings(true) }, "Show checks"))
        : null));
  }

  function renderLinked(job) {
    const items = job.findings.filter((f) => f.line).sort((a, b) => bySeverity(a, b) || a.line - b.line);
    clear(linked);
    linked.hidden = !items.length;
    linked.append(h("ul", { "aria-label": "Findings linked to G-code lines" }, items.map((f) =>
      h("li", null, h("button", { type: "button", onclick: () => ctx.actions.gotoLine(f.line, f.program) },
        stateTag(f.severity),
        h("span", { class: "mono" }, programKey(f.program) === state.program ? `line ${f.line}` : `${f.program || job.programs?.combined.name} line ${f.line}`),
        h("span", null, f.message))))));
  }

  function render(job) {
    const active = document.activeElement;
    const focusEl = active && el.contains(active) ? active : null;
    const panel = el.closest(".panel");
    const panelScroll = panel ? panel.scrollTop : null;
    const restore = () => {
      if (focusEl && focusEl.isConnected) focusEl.focus({ preventScroll: true });
      if (panel && panelScroll !== null) panel.scrollTop = panelScroll;
    };
    const program = shownProgram();
    none.hidden = !!program;
    viewerBox.hidden = !program;
    stats.hidden = !program;
    if (!program) {
      clear(none);
      if (job.status === "failed") {
        none.append(h("p", null, stateTag("error", "This job failed"), " ",
          h("span", { class: "muted" }, job.error || "No reason was given.")));
      } else if (job.status === "generating" || job.status === "analyzing") {
        none.append(skeleton(job.status === "generating" ? "Generating G-code..." : "Loading G-code..."));
      } else {
        none.append(h("p", { class: "muted" }, "No G-code yet. Generate it from the Part tab."));
      }
      lines = [];
      shownText = null;
      rows.replaceChildren();
      restore();
      return;
    }
    const { combined, per_tool: perTool } = job.programs;
    combinedName.textContent = combined.name;
    combinedMeta.textContent = count(splitLines(combined.text).length, "line");
    perToolName.textContent = perTool.map((p) => p.name).join(", ");
    const option = (value, title, p) => h("option", { value }, `${title}: ${p.name}, ${splitLines(p.text).length} lines`);
    clear(programSelect).append(option("combined", "Combined", combined),
      ...perTool.map((p, i) => option(String(i), `File ${i + 1} of ${perTool.length} (${p.tool_ids.map(toolLabel).join(", ")})`, p)));
    programSelect.value = state.program;

    lines = splitLines(program.text);
    marks = new Map();
    const rank = { error: 3, warning: 2, info: 1 };
    for (const f of job.findings) {
      if (!f.line || programKey(f.program) !== state.program) continue;
      if ((rank[f.severity] || 0) > (rank[marks.get(f.line)] || 0)) marks.set(f.line, f.severity);
    }
    spacer.style.height = `${lines.length * ROW}px`;
    if (shownText !== program.text) {
      shownText = program.text;
      scroller.scrollTop = 0;
      savedTop = 0;
      if (state.codeLine) pendingScroll = state.codeLine;
    }
    renderStats(job);
    renderLinked(job);
    schedule();
    restore();
  }

  return {
    el,
    follow,
    /** The tab has just been put back on screen. */
    shown() {
      scroller.scrollTop = savedTop;
      if (pendingScroll && scroller.clientHeight) {
        const line = pendingScroll;
        pendingScroll = null;
        reveal(line);
      }
      renderRows();
    },
    /** Scroll to and mark a line chosen elsewhere. */
    show(line) {
      pendingScroll = line;
      this.update();
      moveTool();
    },
    update() {
      const job = state.job;
      if (!job) return;
      const program = shownProgram();
      const next = JSON.stringify([state.jobId, state.program, job.status, program?.name, program?.text.length,
        job.programs?.combined.text.length, job.findings.filter((f) => f.line), job.validation?.stats, job.validation?.checks.map((c) => c.passed), job.tools?.map((t) => [t.id, t.name])]);
      if (next !== signature || (program && program.text !== shownText)) {
        signature = next;
        render(job);
      }
      const block = exportBlock();
      downloadCombined.disabled = !!block || state.busy;
      downloadPerTool.disabled = !!block || state.busy;
      copyButton.disabled = !!block || state.busy;
      copyButton.title = block ? `Copy G-code blocked. ${block}` : "";
      report.disabled = !job.programs || isRunning() || state.busy;
      why.textContent = block ? `Download blocked. ${block}` : "";
      downloads.hidden = !job.programs;
      guideCallout.hidden = !job.programs;
      if (pendingScroll && program) {
        // wait until the panel has a size
        requestAnimationFrame(() => {
          if (pendingScroll && scroller.clientHeight) {
            const line = pendingScroll;
            pendingScroll = null;
            reveal(line);
            renderRows();
          }
        });
      }
    },
  };
}

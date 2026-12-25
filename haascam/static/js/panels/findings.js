// Finding lists (shared) and the findings drawer with the validator's checks.

import { h, clear, state as stateTag, count } from "../dom.js";
import { state, findingCounts, ackedCodes, isRunning, toolByNumber } from "../store.js";

const ORDER = { error: 0, warning: 1, info: 2 };
export const bySeverity = (a, b) => ORDER[a.severity] - ORDER[b.severity];

/** Links to whatever a finding points at. */
function links(f, ctx) {
  const out = [];
  if (f.feature_id) out.push(h("button", { type: "button", class: "link", onclick: () => ctx.actions.showFeature(f.feature_id) }, `Feature ${f.feature_id}`));
  if (f.op_id) out.push(h("button", { type: "button", class: "link", onclick: () => ctx.actions.showOperation(f.op_id) }, f.op_id));
  if (f.line && state.job?.programs) {
    out.push(h("button", { type: "button", class: "link", onclick: () => ctx.actions.gotoLine(f.line, f.program) },
      f.program ? `${f.program} line ${f.line}` : `Line ${f.line}`));
  }
  return out;
}

/** T number an uncalibrated-tool warning is about (the message starts "T14 ..."), else null. */
export function uncalibratedTool(f) {
  const match = f.code === "tool-uncalibrated" && /^T(\d+)\b/.exec(f.message);
  return match ? Number(match[1]) : null;
}

/** Button that opens the tool library at that tool's calibration form. */
export function calibrateButton(t, ctx) {
  const tool = t === null ? null : toolByNumber(t);
  return tool
    ? h("button", { type: "button", class: "calibrate", onclick: () => ctx.actions.calibrateTool(tool.id) }, `Calibrate T${t}`)
    : null;
}

export function findingItem(f, ctx) {
  return h("li", { class: `finding finding-${f.severity}` },
    stateTag(f.severity),
    h("div", null,
      h("p", null, f.message),
      h("p", { class: "finding-meta" }, h("code", null, f.code), h("span", null, f.source), links(f, ctx)),
      calibrateButton(uncalibratedTool(f), ctx)));
}

export function createDrawer(ctx, root) {
  let signature = "";
  const body = h("div", { class: "drawer-body" });
  const close = h("button", { type: "button", onclick: () => ctx.actions.toggleFindings(false) }, "Close");
  root.append(h("div", { class: "drawer-head" }, h("h2", null, "Findings and safety checks"), close), body);
  root.setAttribute("role", "region");
  root.setAttribute("aria-label", "Findings and safety checks");
  root.addEventListener("keydown", (e) => e.key === "Escape" && ctx.actions.toggleFindings(false));

  function render() {
    const job = state.job;
    const findings = job?.findings || [];
    const acked = ackedCodes(job);
    const groups = new Map();
    for (const f of [...findings].sort(bySeverity)) {
      const key = `${f.severity}|${f.code}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(f);
    }
    const c = findingCounts(job);
    clear(body);

    body.append(h("p", { class: "summary-line" },
      stateTag(c.errors ? "error" : "ok", count(c.errors, "error")),
      stateTag(c.warnings ? "warning" : "ok", count(c.warnings, "warning")),
      c.warnings ? h("span", null, c.unacked ? `${c.unacked} not acknowledged` : "all acknowledged") : null,
      c.notes ? h("span", { class: "muted" }, count(c.notes, "note")) : null));

    if (!groups.size) body.append(h("p", { class: "muted" }, "No findings."));

    for (const [key, list] of groups) {
      const { severity, code } = list[0];
      const done = severity === "warning" && acked.has(code);
      body.append(h("section", { class: `finding-group${done ? " acked" : ""}`, dataset: { group: key } },
        h("ul", { class: "findings" }, list.map((f) => findingItem(f, ctx))),
        severity === "warning"
          ? done
            ? h("p", { class: "ack-state" }, stateTag("ok", "Acknowledged"))
            : h("button", { type: "button", class: "ack", disabled: state.busy || isRunning(), onclick: () => ctx.actions.acknowledge(code) },
              `Acknowledge ${list.length > 1 ? `all ${list.length} ` : ""}${code}`)
          : null,
        severity === "error" ? h("p", { class: "ack-state muted" }, "Errors block export and cannot be acknowledged.") : null));
    }

    body.append(h("h3", null, "Safety checks on the G-code"));
    const checks = job?.validation?.checks;
    if (!checks) {
      body.append(h("p", { class: "muted" }, "Checks run after G-code is generated."));
      return;
    }
    const failed = checks.filter((x) => !x.passed).length;
    body.append(
      h("p", { class: "muted" }, `${checks.length - failed} passed, ${failed} did not pass. The validator reads the final G-code text.`),
      h("table", { class: "checks" },
        h("thead", null, h("tr", null, h("th", null, "Result"), h("th", null, "Check"), h("th", null, "Detail"))),
        h("tbody", null, [...checks].sort((a, b) => a.passed - b.passed).map((check) => {
          // findings carry the check's name as their code: warnings only means a failed check is not blocking
          const own = findings.filter((f) => f.code === check.name);
          const soft = !check.passed && own.some((f) => f.severity === "warning") && !own.some((f) => f.severity === "error");
          return h("tr", { class: check.passed ? "" : soft ? "row-warning" : "row-error" },
            h("td", null, check.passed ? stateTag("ok", "Pass") : stateTag(soft ? "warning" : "error", "Fail")),
            h("td", null, h("code", null, check.name)),
            h("td", null, check.detail));
        }))));
  }

  return {
    update() {
      const open = state.findingsOpen && !!state.job;
      const wasHidden = root.hidden;
      root.hidden = !open;
      if (!open) return;
      const job = state.job;
      const next = JSON.stringify([state.jobId, job.findings, job.acknowledged, job.exportable, job.validation?.checks, job.tools, state.tools.map((t) => t.id), state.busy, isRunning(), !!job.programs]);
      if (next !== signature) {
        signature = next;
        const scroll = body.scrollTop;
        render();
        body.scrollTop = scroll;
      }
      if (wasHidden) close.focus({ preventScroll: true });
    },
  };
}

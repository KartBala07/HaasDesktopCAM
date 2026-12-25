// One state object, plus the values derived from it that several views share.

export const state = {
  health: null,
  healthError: null,
  jobs: [],
  jobId: null,
  job: null,
  tools: [],
  tab: "part",
  error: null,
  busy: false,          // a mutating request is in flight
  settingsDraft: {},    // only the fields the user changed and has not applied
  opsDraft: null,       // {baseSig, ops}
  notice: null,         // something the user should know that is not an error
  featureId: null,      // pinned feature
  findingsOpen: false,
  program: "combined",  // "combined", or the index of a per-tool program as a string
  codeLine: null,       // selected line in the shown program
  exportMode: "combined",
};

const listeners = [];

export function subscribe(fn) {
  listeners.push(fn);
}

export function set(patch = {}) {
  Object.assign(state, patch);
  for (const fn of listeners) fn(state);
}

export function resetJobState() {
  Object.assign(state, {
    job: null, settingsDraft: {}, opsDraft: null, notice: null, featureId: null,
    findingsOpen: false, program: "combined", codeLine: null, error: null,
  });
}

export const isRunning = (job = state.job) => job?.status === "analyzing" || job?.status === "generating";

export const settingsDirty = () => Object.keys(state.settingsDraft).length > 0;

export const opsDirty = () => !!state.opsDraft && JSON.stringify(state.opsDraft.ops) !== state.opsDraft.baseSig;

/** Warning codes that currently count as acknowledged. */
export function ackedCodes(job = state.job) {
  const acked = new Set(job?.acknowledged || []);
  // the server drops this one again if the library changes after it was acknowledged
  if (job && !job.exportable) acked.delete("tools-changed");
  return acked;
}

export function findingCounts(job = state.job) {
  const all = job?.findings || [];
  const acked = ackedCodes(job);
  return {
    errors: all.filter((f) => f.severity === "error").length,
    warnings: all.filter((f) => f.severity === "warning").length,
    unacked: all.filter((f) => f.severity === "warning" && !acked.has(f.code)).length,
    notes: all.filter((f) => f.severity === "info").length,
  };
}

/** Why export is not possible right now, in words; null when it is. */
export function exportBlock() {
  const job = state.job;
  if (!job) return "No job is open.";
  if (job.status === "analyzing") return "The part is still being analyzed.";
  if (job.status === "generating") return "G-code is still being generated.";
  if (job.status === "failed") return "This job failed.";
  if (!job.programs) return "Generate G-code first.";
  if (opsDirty()) return "Apply or discard your operation edits first.";
  if (settingsDirty()) return "Re-analyze or discard your settings changes first.";
  const c = findingCounts(job);
  if (c.errors) return `${c.errors} ${c.errors === 1 ? "error" : "errors"} must be fixed. Errors cannot be acknowledged.`;
  if (c.unacked) return `Acknowledge ${c.unacked} ${c.unacked === 1 ? "warning" : "warnings"} first.`;
  if (!job.exportable) return "The server has not cleared this job for export.";
  return null;
}

/** The tools the job was planned with (its snapshot), else the library. */
const jobTools = () => state.job?.tools || state.tools;

export const toolById = (id) => jobTools().find((t) => t.id === id) || state.tools.find((t) => t.id === id) || null;

/** T number -> tool, preferring the setup sheet (the job's own snapshot) over the library. */
export function toolByNumber(t) {
  const step = state.job?.setup?.find((s) => s.t === t);
  return (step && toolById(step.tool_id)) || jobTools().find((x) => x.t === t) || null;
}

export function toolLabel(toolId) {
  const t = toolById(toolId);
  if (t) return `T${t.t} ${t.name}`;
  const step = state.job?.setup?.find((s) => s.tool_id === toolId);
  return step ? `T${step.t} ${toolId}` : toolId;
}

// The selector value is "combined" or the per-tool index. Every file has its own O number, so a
// finding's program name picks exactly one.
export function shownProgram() {
  const p = state.job?.programs;
  if (!p) return null;
  return (state.program !== "combined" && p.per_tool[Number(state.program)]) || p.combined;
}

/** Selector key for a program name (as carried by a finding); unknown names show the combined program. */
export function programKey(name) {
  const p = state.job?.programs;
  if (!p || !name || p.combined.name === name) return "combined";
  const index = p.per_tool.findIndex((x) => x.name === name);
  return index < 0 ? "combined" : String(index);
}

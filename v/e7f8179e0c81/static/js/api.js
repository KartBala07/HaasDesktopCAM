// HTTP API, DESIGN.md section 8. Every failure throws ApiError carrying the server's `detail`.

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

function detailText(body, fallback) {
  if (!body || typeof body !== "object") return fallback;
  const lines = [];
  const add = (item) => {
    if (typeof item === "string") lines.push(item);
    else if (Array.isArray(item)) item.forEach(add);
    else if (item && typeof item === "object") {
      if (item.msg) lines.push(item.loc?.length > 1 ? `${item.loc.slice(1).join(".")}: ${item.msg}` : item.msg);
      else if (item.message) lines.push(item.message);
      else {
        add(item.detail);
        add(item.reasons);
      }
    }
  };
  add(body.detail);
  add(body.reasons);
  return lines.join(" ") || fallback;
}

async function send(url, options) {
  let res;
  try {
    const fetcher = globalThis.haascamFetch || fetch;
    res = await fetcher(url, options);
  } catch {
    throw new ApiError("Cannot reach the server. Check that it is still running.", 0);
  }
  if (!res.ok) {
    let body = null;
    try {
      body = await res.json();
    } catch {
      // not JSON
    }
    throw new ApiError(detailText(body, `The server answered ${res.status} ${res.statusText}.`), res.status);
  }
  return res;
}

async function json(method, url, data) {
  const options = { method, cache: "no-store" };
  if (data instanceof FormData) options.body = data;
  else if (data !== undefined) {
    options.body = JSON.stringify(data);
    options.headers = { "Content-Type": "application/json" };
  }
  const res = await send(url, options);
  if (res.status === 204) return null;
  const text = await res.text();
  try {
    return text ? JSON.parse(text) : null;
  } catch {
    throw new ApiError("The server sent a reply that could not be read.", res.status);
  }
}

const job = (id) => `/api/jobs/${encodeURIComponent(id)}`;
const tool = (id) => `/api/tools/${encodeURIComponent(id)}`;

export const api = {
  health: () => json("GET", "/api/health"),
  samples: () => json("GET", "/api/samples"),
  jobs: () => json("GET", "/api/jobs"),
  job: (id) => json("GET", job(id)),
  createJob({ file, sample, settings }) {
    const form = new FormData();
    if (file) form.append("file", file, file.name);
    else form.append("sample", sample);
    form.append("settings", JSON.stringify(settings));
    return json("POST", "/api/jobs", form);
  },
  patchSettings: (id, settings) => json("PATCH", `${job(id)}/settings`, settings),
  orientations: (id) => json("GET", `${job(id)}/orientations`),
  stockPlan: (id) => json("GET", `${job(id)}/stock-plan`),
  stockPlanFor: (size, settings) => json("POST", "/api/stock-plan", { size, settings }),
  mesh: (id) => json("GET", `${job(id)}/mesh`),
  generate: (id) => json("POST", `${job(id)}/generate`),
  putOperations: (id, operations) => json("PUT", `${job(id)}/operations`, operations),
  toolpath: (id) => json("GET", `${job(id)}/toolpath`),
  acknowledge: (id, codes) => json("POST", `${job(id)}/acknowledge`, { codes }),
  ask: (id, question) => json("POST", `${job(id)}/ask`, { question }),

  async tools() {
    const data = await json("GET", "/api/tools");
    return Array.isArray(data) ? data : data?.tools || [];
  },
  saveTool: (t) => json("PUT", tool(t.id), t),
  createTool: (t) => json("POST", "/api/tools", t),
  deleteTool: (id) => json("DELETE", tool(id)),
  calibrate: (id, calibration) => json("POST", `${tool(id)}/calibrate`, calibration),

  exportJob: (id, mode) => download(`${job(id)}/export?mode=${mode}`, mode === "combined" ? "program.nc" : "programs.zip"),
  report: (id) => download(`${job(id)}/report`, "report.html"),
};

async function download(url, fallbackName) {
  const res = await send(url, { method: "GET", cache: "no-store" });
  const blob = await res.blob();
  const header = res.headers.get("Content-Disposition") || "";
  const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(header);
  let name = fallbackName;
  try {
    if (match) name = decodeURIComponent(match[1]);
  } catch {
    // keep the fallback name
  }
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  return name;
}

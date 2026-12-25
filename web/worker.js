// Browser worker: loads Pyodide from the site's own pyodide/ folder, runs the FastAPI app
// in-process and keeps /data in IndexedDB. No network access except same-origin files.

const base = new URL("./", self.location.href);
const manifestUrl = new URL("web-manifest.json", base).href;
const pyodideUrl = new URL("../../pyodide/", self.location.href);
const nativeFetch = globalThis.fetch.bind(globalThis);

let pyodide = null;
let manifest = null;
let workerBytes = 0;
let downloaded = 0;
let currentStage = "runtime";
let lastProgress = 0;
let pyChain = Promise.resolve();
let saveChain = Promise.resolve();
let persistFailed = false;
const activeJobs = new Set();
const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const FATAL_PATTERN =
  /memory access out of bounds|unreachable|out of memory|Pyodide already (?:fatally failed|exited)|can no longer be used|WebAssembly\.(?:Runtime|Compile)Error/i;
let crashed = false;

function post(message, transfer) {
  self.postMessage(message, transfer || []);
}

function errorText(err) {
  if (!err) return "Unknown error.";
  const text = err.message || String(err);
  return String(text).slice(0, 600);
}

function isFatalError(err) {
  const text = errorText(err);
  if (FATAL_PATTERN.test(text)) return true;
  if (err && (err.name === "WebAssembly.RuntimeError" || err.name === "WebAssembly.CompileError")) return true;
  const pythonError = pyodide && pyodide.ffi && pyodide.ffi.PythonError;
  if (pythonError && err instanceof pythonError) return false;
  if (err && (err.name === "PythonError" || (err.constructor && err.constructor.name === "PythonError"))) {
    return false;
  }
  return true;
}

function reportCrash(err) {
  if (crashed) return;
  crashed = true;
  post({ type: "crashed", detail: errorText(err) });
}

self.addEventListener("error", (event) => {
  const err = event && (event.error || event.message);
  if (isFatalError(err)) reportCrash(err);
  if (event && typeof event.preventDefault === "function") event.preventDefault();
});

self.addEventListener("unhandledrejection", (event) => {
  const err = event && event.reason;
  if (isFatalError(err)) reportCrash(err);
  if (event && typeof event.preventDefault === "function") event.preventDefault();
});

function reportProgress(force) {
  const now = performance.now();
  if (!force && now - lastProgress < 80) return;
  lastProgress = now;
  post({ type: "progress", stage: currentStage, loaded: downloaded, total: workerBytes });
}

function setStage(stage) {
  currentStage = stage;
  reportProgress(true);
}

function installFetchCounter() {
  globalThis.fetch = async (input, init) => {
    const response = await nativeFetch(input, init);
    if (!response || !response.ok || !response.body) return response;
    const reader = response.body.getReader();
    const stream = new ReadableStream({
      async pull(controller) {
        try {
          const { done, value } = await reader.read();
          if (done) {
            controller.close();
            return;
          }
          if (value && value.byteLength) {
            downloaded += value.byteLength;
            reportProgress(false);
          }
          controller.enqueue(value);
        } catch (err) {
          controller.error(err);
        }
      },
      cancel(reason) {
        return reader.cancel(reason);
      },
    });
    return new Response(stream, {
      status: response.status,
      statusText: response.statusText,
      headers: new Headers(response.headers),
    });
  };
}

function friendlyStartError(err) {
  const text = errorText(err);
  if (/Failed to fetch|NetworkError|Load failed|fetch/i.test(text)) {
    return {
      detail: "A file needed to start the app could not be downloaded. Check your connection and try again.",
      technical: text,
    };
  }
  if (/quota|storage|indexeddb/i.test(text)) {
    return {
      detail: "This browser has no room to store the app's saved data. Clear some site data and try again.",
      technical: text,
    };
  }
  return { detail: "The app could not start.", technical: text };
}

function bytesOfSyncfs(write) {
  return new Promise((resolve, reject) => {
    pyodide.FS.syncfs(write, (err) => (err ? reject(err) : resolve()));
  });
}

function queueSave() {
  const run = saveChain.then(async () => {
    try {
      await bytesOfSyncfs(false);
      if (persistFailed) {
        persistFailed = false;
        post({ type: "persist-ok" });
      }
    } catch (err) {
      if (!persistFailed) {
        persistFailed = true;
        post({ type: "persist-error", detail: errorText(err) });
      }
    }
  });
  saveChain = run;
  return run;
}

async function callPython(method, path, headers, bodyBytes) {
  let result;
  let release;
  const previous = pyChain;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  pyChain = previous.then(() => gate);
  await previous;
  try {
    pyodide.globals.set("_req_method", method);
    pyodide.globals.set("_req_path", path);
    pyodide.globals.set("_req_headers", JSON.stringify(headers));
    pyodide.globals.set("_req_body", bodyBytes);
    await pyodide.runPythonAsync(
      "_resp = await handle(_req_method, _req_path, _req_headers, _req_body)\n" +
        "_resp_status, _resp_headers, _resp_body = _resp\n" +
        "_resp = None"
    );
    let status = pyodide.globals.get("_resp_status");
    const headersProxy = pyodide.globals.get("_resp_headers");
    const bodyProxy = pyodide.globals.get("_resp_body");
    status = Number(status);
    let outHeaders = [];
    if (headersProxy && typeof headersProxy.toJs === "function") {
      outHeaders = headersProxy.toJs();
      if (typeof headersProxy.destroy === "function") headersProxy.destroy();
    } else if (Array.isArray(headersProxy)) {
      outHeaders = headersProxy;
    }
    let bodyValue = bodyProxy;
    if (bodyProxy && typeof bodyProxy.toJs === "function") {
      bodyValue = bodyProxy.toJs();
    }
    if (bodyProxy && typeof bodyProxy.destroy === "function") {
      bodyProxy.destroy();
    }
    let bytes;
    if (bodyValue instanceof Uint8Array) {
      bytes = bodyValue;
    } else if (ArrayBuffer.isView(bodyValue)) {
      bytes = new Uint8Array(bodyValue.buffer, bodyValue.byteOffset, bodyValue.byteLength);
    } else if (bodyValue instanceof ArrayBuffer) {
      bytes = new Uint8Array(bodyValue);
    } else if (Array.isArray(bodyValue)) {
      bytes = Uint8Array.from(bodyValue);
    } else if (typeof bodyValue === "string") {
      bytes = new TextEncoder().encode(bodyValue);
    } else {
      bytes = new TextEncoder().encode(bodyValue == null ? "" : String(bodyValue));
    }
    const copy = bytes.slice();
    result = { status: isNaN(status) ? 500 : status, headers: outHeaders || [], body: copy };
    const finished = trackJob(method, path, result.status, result.body);
    if (WRITE_METHODS.has(method) || finished) {
      await queueSave();
    }
  } finally {
    pyodide.globals.set("_req_body", null);
    pyodide.globals.set("_resp_body", null);
    release();
  }
  return result;
}

function parseJsonBody(bytes) {
  try {
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    return null;
  }
}

function jobIdFromPath(path, pattern) {
  const clean = path.split("?")[0];
  const match = pattern.exec(clean);
  return match ? match[1] : null;
}

function trackJob(method, path, status, bodyBytes) {
  const clean = path.split("?")[0];
  const ok = status >= 200 && status < 300;
  if (ok && method === "POST" && clean === "/api/jobs") {
    const json = parseJsonBody(bodyBytes);
    if (json && typeof json.id === "string") activeJobs.add(json.id);
    return false;
  }
  const started = jobIdFromPath(clean, /^\/api\/jobs\/([0-9a-f]{12})\/(generate|settings|operations)$/);
  if (started && ["POST", "PATCH", "PUT"].includes(method) && ok) {
    activeJobs.add(started);
    return false;
  }
  if (method === "GET" && /^\/api\/jobs\/[0-9a-f]{12}$/.test(clean)) {
    const id = clean.split("/").pop();
    if (!activeJobs.has(id)) return false;
    const json = parseJsonBody(bodyBytes);
    const jobStatus = json && json.status;
    if (jobStatus && jobStatus !== "analyzing" && jobStatus !== "generating") {
      activeJobs.delete(id);
      return true;
    }
  }
  return false;
}

async function boot() {
  try {
    manifest = await (await nativeFetch(manifestUrl)).json();
    workerBytes = Number(manifest.workerBytes) || 0;
    post({ type: "progress", stage: "runtime", loaded: 0, total: workerBytes });
    installFetchCounter();

    setStage("runtime");
    const { loadPyodide } = await import(new URL("pyodide.mjs", pyodideUrl).href);
    pyodide = await loadPyodide({
      indexURL: pyodideUrl.href,
      stdout: () => {},
      stderr: () => {},
    });
    if (pyodide._api) pyodide._api.on_fatal = (err) => reportCrash(err);

    setStage("packages");
    const packages = manifest.pyodidePackages || ["numpy", "shapely", "pydantic", "fastapi", "httpx"];
    await pyodide.loadPackage(packages, { messageCallback: () => {} });
    const extraUrls = (manifest.extraWheels || []).map((name) => new URL(name, pyodideUrl).href);
    if (extraUrls.length) {
      await pyodide.loadPackage(extraUrls, { messageCallback: () => {} });
    }

    setStage("app");
    const appZip = new Uint8Array(
      await (await fetch(new URL("app.zip", base).href)).arrayBuffer()
    );
    pyodide.FS.mkdirTree("/app");
    pyodide.unpackArchive(appZip, "zip", { extractDir: "/app" });
    const bootSource = await (await fetch(new URL("boot.py", base).href)).text();
    await pyodide.runPythonAsync(bootSource);

    setStage("data");
    pyodide.FS.mkdirTree("/data");
    pyodide.FS.mount(pyodide.FS.filesystems.IDBFS, {}, "/data");
    await bytesOfSyncfs(true);

    setStage("starting");
    pyodide.globals.set("save_now", queueSave);
    await pyodide.runPythonAsync("await start()");
    downloaded = workerBytes;
    reportProgress(true);
    post({ type: "ready" });
  } catch (err) {
    post({ type: "failed", ...friendlyStartError(err) });
  }
}

self.onmessage = (event) => {
  const message = event.data;
  if (!message || message.type !== "request" || !pyodide) return;
  handleRequest(message).catch((err) => {
    if (isFatalError(err)) {
      reportCrash(err);
      return;
    }
    const detail = "The request could not be completed. Reload the page and try again.";
    const body = new TextEncoder().encode(JSON.stringify({ detail }));
    post(
      {
        type: "response",
        id: message.id,
        status: 500,
        headers: [["content-type", "application/json"]],
        body: body.buffer,
      },
      [body.buffer]
    );
  });
};

async function handleRequest(message) {
  const method = String(message.method || "GET").toUpperCase();
  const path = String(message.path || "/");
  const headers = Array.isArray(message.headers) ? message.headers : [];
  const bodyBytes = message.body ? new Uint8Array(message.body) : new Uint8Array(0);
  const result = await callPython(method, path, headers, bodyBytes);
  post(
    {
      type: "response",
      id: message.id,
      status: result.status,
      headers: result.headers,
      body: result.body.buffer,
    },
    [result.body.buffer]
  );
}

boot();

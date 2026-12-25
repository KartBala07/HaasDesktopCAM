// Page-side bridge for the web version: sends the app's API calls to the browser worker,
// shows the start-up screen and refuses to open the same saved data in two tabs at once.

(() => {
  "use strict";

  const SCRIPT_SRC = document.currentScript && document.currentScript.src ? document.currentScript.src : "";
  const BRIDGE_URL = new URL("./", SCRIPT_SRC || document.baseURI);
  const WORKER_URL = new URL("worker.js", BRIDGE_URL);
  const MANIFEST_URL = new URL("web-manifest.json", BRIDGE_URL);
  const SITE_URL = new URL("../../", BRIDGE_URL);
  const VERSION_URL = new URL("version.json", SITE_URL);
  const PAGE_VERSION = (() => {
    const attr = document.documentElement && document.documentElement.getAttribute("data-web-version");
    return attr ? String(attr) : "";
  })();
  const VERSION_RELOAD_KEY = "haascam.version-reload";
  const LOCK_NAME = "haascam-web-open";
  const REQUEST_TIMEOUT_MS = 5 * 60 * 1000;
  const STOP_MESSAGE =
    "The calculation stopped before it finished, so the app restarted itself. " +
    "Run the job again. If it happens again, the file may be damaged or too complex: " +
    "export it again or simplify the part.";
  const TIMEOUT_MESSAGE =
    "The calculation took too long and was stopped, so the app restarted itself. " +
    "Run the job again. If it happens again, the file may be damaged or too complex: " +
    "export it again or simplify the part.";
  const STAGE_TEXT = {
    "": "Starting the app",
    runtime: "Downloading the app engine",
    packages: "Downloading the part libraries",
    app: "Unpacking the app",
    data: "Loading your saved jobs",
    starting: "Starting the app",
  };

  let worker = null;
  let workerReady = false;
  let readyState = "starting"; // starting | ready | failed | busy-tab
  let nextRequestId = 1;
  let waiters = [];
  let startingLock = false;
  let reloadWhenReady = false;
  let persistErrorShown = false;
  let visitorStarted = false;
  const pending = new Map();
  const CRASH_WINDOW_MS = 2 * 60 * 1000;
  let crashTimes = [];

  const state = {
    stage: "",
    loaded: 0,
    total: 0,
    firstVisitBytes: 0,
    manifestLoaded: false,
    error: "",
    technical: "",
  };

  let gate = null;
  let gateStage = null;
  let gateProgress = null;
  let gateBar = null;
  let gateBytes = null;
  let gateSize = null;
  let gateLocal = null;
  let gateError = null;
  let gateTechnical = null;
  let gateRetry = null;
  let persistBar = null;

  function notifyWaiters() {
    const list = waiters;
    waiters = [];
    for (const resolve of list) resolve();
  }

  function waitForChange() {
    if (readyState !== "starting") return Promise.resolve();
    return new Promise((resolve) => waiters.push(resolve));
  }

  function formatSize(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 MB";
    if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  }

  function jsonError(status, detail) {
    return new Response(JSON.stringify({ detail }), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function buildGate() {
    if (gate) return;
    const root = document.getElementById("app") || document.body;
    gate = el("div", "web-gate");
    gate.id = "web-gate";
    gate.setAttribute("role", "dialog");
    gate.setAttribute("aria-modal", "true");
    gate.setAttribute("aria-labelledby", "web-gate-title");
    const card = el("div", "web-gate-card");
    const title = el("h2", "web-gate-title", "Haas Desktop Mill CAM");
    title.id = "web-gate-title";
    gateStage = el("p", "web-gate-stage");
    gateStage.setAttribute("role", "status");
    gateProgress = el("div", "web-progress");
    gateProgress.setAttribute("role", "progressbar");
    gateProgress.setAttribute("aria-valuemin", "0");
    gateProgress.setAttribute("aria-valuemax", "100");
    gateBar = el("div", "web-progress-bar");
    gateProgress.append(gateBar);
    gateBytes = el("p", "web-gate-bytes");
    gateSize = el("p", "web-gate-size");
    gateLocal = el("p", "web-gate-local", "Files you open and jobs you create stay in this browser. Nothing is uploaded.");
    gateError = el("p", "web-gate-error-text");
    gateTechnical = el("p", "web-gate-error-detail");
    gateRetry = el("button", "web-gate-retry primary", "Try again");
    gateRetry.type = "button";
    gateRetry.addEventListener("click", onRetry);
    card.append(title, gateStage, gateProgress, gateBytes, gateSize, gateLocal, gateError, gateTechnical, gateRetry);
    gate.append(card);
    (root === document.body ? document.body : root).append(gate);
    render();
  }

  function render() {
    if (!gate) return;
    if (readyState === "ready") {
      gate.hidden = true;
      return;
    }
    gate.hidden = false;
    gateRetry.hidden = true;
    gateError.hidden = true;
    gateTechnical.hidden = true;
    gateProgress.hidden = true;
    gateBytes.hidden = true;
    gateSize.hidden = true;
    if (readyState === "starting") {
      gateStage.textContent = STAGE_TEXT[state.stage] || "Starting the app";
      gateProgress.hidden = false;
      const pct = state.total > 0 ? Math.min(100, Math.round((state.loaded / state.total) * 100)) : 0;
      gateBar.style.width = `${pct}%`;
      gateProgress.setAttribute("aria-valuenow", String(pct));
      if (state.total > 0) {
        gateBytes.hidden = false;
        gateBytes.textContent = `${formatSize(state.loaded)} of ${formatSize(state.total)}`;
      }
      gateSize.hidden = false;
      if (state.manifestLoaded && state.firstVisitBytes > 0) {
        const mb = Math.max(1, Math.round(state.firstVisitBytes / (1024 * 1024)));
        gateSize.textContent = `First visit: about ${mb} MB downloaded. Later visits are faster because this browser keeps a copy.`;
      } else {
        gateSize.textContent = "The first visit downloads the app files; later visits are faster.";
      }
    } else if (readyState === "failed") {
      gateStage.textContent = state.error || "The app could not start.";
      if (state.technical && state.technical !== state.error) {
        gateTechnical.hidden = false;
        gateTechnical.textContent = state.technical;
      }
      gateRetry.hidden = false;
      gateRetry.disabled = false;
    } else if (readyState === "busy-tab") {
      gateStage.textContent = "This app is already open in another tab. Close the other tab, then choose Try again.";
      gateRetry.hidden = false;
      gateRetry.disabled = false;
    }
  }

  function ensureBody(run) {
    if (document.body) run();
    else document.addEventListener("DOMContentLoaded", run, { once: true });
  }

  function showPersistError() {
    persistErrorShown = true;
    ensureBody(() => {
      if (!persistBar) {
        persistBar = el("div", "web-persist-error");
        persistBar.id = "web-persist-error";
        persistBar.setAttribute("role", "alert");
        persistBar.textContent =
          "Your recent changes could not be saved in this browser. They may be lost when this tab closes. " +
          "Clear some site storage or free some disk space, then try again.";
        document.body.append(persistBar);
      }
      persistBar.hidden = false;
    });
  }

  function clearPersistError() {
    if (!persistErrorShown) return;
    persistErrorShown = false;
    if (persistBar) persistBar.hidden = true;
  }

  function stopWorker() {
    const old = worker;
    worker = null;
    workerReady = false;
    if (!old) return;
    old.onmessage = null;
    old.onerror = null;
    old.onmessageerror = null;
    try {
      old.terminate();
    } catch {
      // already gone
    }
  }

  function failStartup(detail, technical) {
    stopWorker();
    readyState = "failed";
    state.error = detail || "The app could not start.";
    state.technical = technical && technical !== detail ? technical : "";
    notifyWaiters();
    render();
  }

  function answerPending(detail) {
    const list = [...pending.entries()];
    pending.clear();
    for (const [, entry] of list) {
      clearTimeout(entry.timer);
      entry.resolve(jsonError(500, detail));
    }
  }

  function restartWorker(detail) {
    stopWorker();
    answerPending(detail);
    readyState = "starting";
    state.stage = "";
    state.loaded = 0;
    state.total = 0;
    state.error = "";
    state.technical = "";
    render();
    launchWorker();
  }

  function handleCrash() {
    const now = Date.now();
    crashTimes = crashTimes.filter((time) => now - time < CRASH_WINDOW_MS);
    crashTimes.push(now);
    if (crashTimes.length >= 3) {
      failStartup("The app stopped unexpectedly several times in a row and was not restarted. Try again, or reload the page.");
      return;
    }
    restartWorker(STOP_MESSAGE);
  }

  function handleWorkerMessage(source, msg) {
    if (source !== worker || !msg || typeof msg !== "object") return;
    if (msg.type === "progress") {
      state.stage = msg.stage || "";
      state.loaded = Number(msg.loaded) || 0;
      state.total = Number(msg.total) || 0;
      render();
    } else if (msg.type === "ready") {
      workerReady = true;
      if (reloadWhenReady) {
        reloadWhenReady = false;
        location.reload();
        return;
      }
      readyState = "ready";
      state.error = "";
      state.technical = "";
      notifyWaiters();
      render();
    } else if (msg.type === "failed") {
      failStartup(msg.detail, msg.technical);
    } else if (msg.type === "crashed") {
      handleCrash();
    } else if (msg.type === "response") {
      const entry = pending.get(msg.id);
      if (!entry) return;
      pending.delete(msg.id);
      clearTimeout(entry.timer);
      entry.resolve(makeResponse(msg));
    } else if (msg.type === "persist-error") {
      showPersistError(msg.detail);
    } else if (msg.type === "persist-ok") {
      clearPersistError();
    }
  }

  function launchWorker() {
    stopWorker();
    readyState = "starting";
    state.stage = "";
    state.loaded = 0;
    state.total = 0;
    state.error = "";
    state.technical = "";
    render();
    let created;
    try {
      created = new Worker(WORKER_URL, { type: "module" });
    } catch (err) {
      failStartup("The app could not start in this browser.", err && err.message ? String(err.message) : "");
      return;
    }
    worker = created;
    workerReady = false;
    created.onmessage = (event) => handleWorkerMessage(created, event.data);
    created.onerror = (event) => {
      if (created !== worker) return;
      if (event && typeof event.preventDefault === "function") event.preventDefault();
      const reason = (event && event.message) || "The app stopped while starting.";
      if (!workerReady) failStartup("The app could not start.", reason);
      else handleCrash();
    };
    created.onmessageerror = () => {
      if (created !== worker) return;
      if (!workerReady) failStartup("The app could not start.", "A message from the app could not be read.");
      else handleCrash();
    };
  }

  async function tryStart() {
    if (startingLock) return;
    startingLock = true;
    readyState = "starting";
    state.stage = "";
    state.loaded = 0;
    state.total = 0;
    state.error = "";
    state.technical = "";
    render();
    if (navigator.locks && typeof navigator.locks.request === "function") {
      const granted = await new Promise((resolve) => {
        navigator.locks
          .request(LOCK_NAME, { ifAvailable: true }, (lock) => {
            if (!lock) {
              resolve(false);
              return undefined;
            }
            resolve(true);
            return new Promise(() => {});
          })
          .catch(() => resolve("error"));
      });
      if (granted === false) {
        startingLock = false;
        readyState = "busy-tab";
        notifyWaiters();
        render();
        return;
      }
    }
    startingLock = false;
    launchWorker();
  }

  function onRetry() {
    if (readyState === "busy-tab") {
      reloadWhenReady = true;
      tryStart();
    } else if (readyState === "failed") {
      reloadWhenReady = true;
      launchWorker();
    }
  }

  async function checkForUpdate() {
    if (!PAGE_VERSION) return;
    try {
      const response = await fetch(VERSION_URL, { cache: "no-store" });
      if (!response || !response.ok) return;
      const data = await response.json();
      const latest = data && typeof data.version === "string" ? data.version : "";
      if (!/^[0-9a-f]{12}$/.test(latest) || latest === PAGE_VERSION) return;
      if (visitorStarted) return;
      if (sessionStorage.getItem(VERSION_RELOAD_KEY) === latest) return;
      sessionStorage.setItem(VERSION_RELOAD_KEY, latest);
      await fetch(location.href, { cache: "reload" });
      if (visitorStarted) return;
      location.reload();
    } catch (err) {
      // Offline, storage unavailable or an unexpected reply: carry on with this page.
    }
  }

  function loadManifest() {
    fetch(MANIFEST_URL)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data && Number(data.firstVisitBytes) > 0) {
          state.firstVisitBytes = Number(data.firstVisitBytes);
        }
      })
      .catch(() => {})
      .finally(() => {
        state.manifestLoaded = true;
        render();
      });
  }

  function headerPairs(headers) {
    if (!headers) return [];
    if (typeof Headers !== "undefined" && headers instanceof Headers) {
      return [...headers.entries()].map(([k, v]) => [String(k), String(v)]);
    }
    if (Array.isArray(headers)) {
      return headers.map((item) => [String(item[0]), String(item[1])]);
    }
    if (typeof headers === "object") {
      return Object.entries(headers).map(([k, v]) => [String(k), String(v)]);
    }
    return [];
  }

  function makeResponse(msg) {
    const headers = new Headers();
    for (const pair of msg.headers || []) {
      if (!Array.isArray(pair) || pair.length !== 2) continue;
      const name = String(pair[0]);
      const lower = name.toLowerCase();
      if (lower === "content-length" || lower === "content-encoding" || lower === "transfer-encoding") {
        continue;
      }
      try {
        headers.append(name, String(pair[1]));
      } catch {
        // ignore a header the browser will not accept
      }
    }
    const status = Number(msg.status) || 500;
    if (status === 204 || status === 304 || status < 200) {
      return new Response(null, { status, headers });
    }
    const body = msg.body ? new Uint8Array(msg.body) : new Uint8Array(0);
    return new Response(body, { status, headers });
  }

  async function sendToWorker(input, options) {
    const init = options || {};
    const rawUrl = input instanceof Request ? input.url : String(input);
    const url = new URL(rawUrl, document.baseURI);
    const method = String(init.method || (input instanceof Request ? input.method : "GET")).toUpperCase();
    if (method !== "GET" && method !== "HEAD") visitorStarted = true;
    const path = url.pathname + url.search;
    const pairs = headerPairs(init.headers || (input instanceof Request ? input.headers : null));
    let bodyBytes = new Uint8Array(0);
    let contentType = "";
    const body = init.body;
    if (body instanceof FormData) {
      const encoded = new Response(body);
      const type = encoded.headers.get("content-type");
      if (type) contentType = type;
      bodyBytes = new Uint8Array(await encoded.arrayBuffer());
    } else if (body instanceof Blob) {
      if (body.type) contentType = body.type;
      bodyBytes = new Uint8Array(await body.arrayBuffer());
    } else if (body instanceof ArrayBuffer) {
      bodyBytes = new Uint8Array(body).slice();
    } else if (ArrayBuffer.isView(body)) {
      bodyBytes = new Uint8Array(body.buffer, body.byteOffset, body.byteLength).slice();
    } else if (typeof body === "string") {
      bodyBytes = new TextEncoder().encode(body);
    } else if (body instanceof URLSearchParams) {
      if (!contentType) contentType = "application/x-www-form-urlencoded;charset=UTF-8";
      bodyBytes = new TextEncoder().encode(body.toString());
    } else if (body !== undefined && body !== null) {
      bodyBytes = new TextEncoder().encode(String(body));
    }
    if (contentType && !pairs.some(([name]) => name.toLowerCase() === "content-type")) {
      pairs.push(["content-type", contentType]);
    }
    const id = nextRequestId++;
    return new Promise((resolve) => {
      const active = worker;
      if (!active) {
        resolve(jsonError(500, "The app is not running. Reload the page and try again."));
        return;
      }
      const timer = setTimeout(() => {
        if (!pending.has(id)) return;
        restartWorker(TIMEOUT_MESSAGE);
      }, REQUEST_TIMEOUT_MS);
      pending.set(id, { resolve, timer });
      try {
        const buffer = bodyBytes.buffer;
        active.postMessage(
          { type: "request", id, method, path, headers: pairs, body: buffer },
          buffer.byteLength ? [buffer] : []
        );
      } catch (err) {
        pending.delete(id);
        clearTimeout(timer);
        resolve(jsonError(500, "The request could not be sent. Reload the page and try again."));
      }
    });
  }

  globalThis.haascamFetch = async function haascamFetch(input, options) {
    while (readyState === "starting") {
      await waitForChange();
    }
    if (readyState === "failed") {
      return jsonError(500, "The app did not start. See the message on the page.");
    }
    if (readyState === "busy-tab") {
      return jsonError(500, "This app is already open in another tab.");
    }
    return sendToWorker(input, options);
  };

  ensureBody(buildGate);
  checkForUpdate();
  loadManifest();
  tryStart();
})();

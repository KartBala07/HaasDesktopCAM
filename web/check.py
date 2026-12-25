"""Check the built static site in headless Chrome over the DevTools protocol.

    uv run python web/check.py [--site site]

Serves the site under /HaasDesktopCAM/ (to catch absolute URLs), drives the page like a
visitor would and checks the main flows. Uses a free port and a temporary Chrome profile.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from websockets.asyncio.client import connect

WEB_DIR = Path(__file__).resolve().parent
ROOT = WEB_DIR.parent
PREFIX = "/HaasDesktopCAM/"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".zip": "application/zip",
    ".whl": "application/octet-stream",
    ".py": "text/plain; charset=utf-8",
    ".step": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


class CheckError(Exception):
    pass


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class SiteHandler(http.server.BaseHTTPRequestHandler):
    server_version = "haascam-check"
    site_dir: Path = Path(".")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        self._serve(True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(False)

    def _serve(self, body: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if not parsed.path.startswith(PREFIX):
            self.send_error(404, "Not under the test sub-path")
            return
        rel = urllib.parse.unquote(parsed.path[len(PREFIX):])
        if not rel or rel.endswith("/"):
            rel += "index.html"
        if any(part in ("..", "") for part in rel.split("/") if part != ""):
            self.send_error(404)
            return
        root = self.site_dir.resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            self.send_error(404)
            return
        data = target.read_bytes()
        ctype = MIME.get(target.suffix.lower()) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        if body:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass


class Server:
    def __init__(self, site_dir: Path):
        handler = functools.partial(SiteHandler)
        SiteHandler.site_dir = site_dir
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = None

    def start(self) -> None:
        import threading

        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class CDP:
    def __init__(self) -> None:
        self.ws = None
        self.reader = None
        self.next_id = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.requests: list[tuple[str, str]] = []
        self.console_errors: list[str] = []
        self.worker_sessions: list[str] = []
        self.closed = False

    async def connect(self, url: str) -> "CDP":
        self.ws = await connect(url, max_size=None)
        self.reader = asyncio.create_task(self._read())
        return self

    async def close(self) -> None:
        self.closed = True
        if self.reader:
            self.reader.cancel()
        if self.ws:
            await self.ws.close()

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                message = json.loads(raw)
                if "id" in message:
                    future = self.pending.pop(message["id"], None)
                    if future and not future.done():
                        future.set_result(message)
                else:
                    asyncio.create_task(self._handle_event(message))
        except BaseException:
            pass

    async def send(self, method: str, params: dict | None = None, session_id: str | None = None, timeout: float = 60):
        self.next_id += 1
        message_id = self.next_id
        payload: dict = {"id": message_id, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.pending[message_id] = future
        await self.ws.send(json.dumps(payload))
        response = await asyncio.wait_for(future, timeout=timeout)
        if "error" in response:
            raise CheckError(f"DevTools {method} failed: {response['error'].get('message', response['error'])}")
        return response.get("result", {})

    async def _handle_event(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        session_id = message.get("sessionId")
        if method == "Target.attachedToTarget":
            new_session = params.get("sessionId")
            target_type = (params.get("targetInfo") or {}).get("type")
            if new_session:
                if target_type == "worker":
                    self.worker_sessions.append(new_session)
                asyncio.create_task(self._attach(new_session, target_type or ""))
        elif method == "Network.requestWillBeSent":
            request = params.get("request") or {}
            self.requests.append((session_id or "page", request.get("url", "")))
        elif method == "Runtime.consoleAPICalled":
            if params.get("type") in ("error", "assert"):
                args = params.get("args") or []
                parts = []
                for arg in args:
                    if "value" in arg:
                        parts.append(str(arg["value"]))
                    elif arg.get("description"):
                        parts.append(str(arg["description"]))
                    else:
                        parts.append(str(arg.get("type", "")))
                self.console_errors.append("console.error: " + " ".join(parts))
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc = details.get("exception") or {}
            text = exc.get("description") or details.get("text") or "Page exception"
            self.console_errors.append("exception: " + str(text).splitlines()[0])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                text = entry.get("text", "")
                url = entry.get("url", "")
                self.console_errors.append("log error: " + (f"{text} ({url})" if url else str(text)))
        elif method == "Target.targetCrashed":
            self.console_errors.append("target crashed")

    async def _attach(self, session_id: str, target_type: str) -> None:
        try:
            await self.send("Network.enable", {}, session_id=session_id)
            await self.send("Runtime.enable", {}, session_id=session_id)
            await self.send("Log.enable", {}, session_id=session_id)
            await self.send("Runtime.runIfWaitingForDebugger", {}, session_id=session_id)
        except BaseException:
            pass

    async def js(self, expression: str, timeout: float = 60):
        result = await self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            exc = details.get("exception") or {}
            raise CheckError("Page script error: " + str(exc.get("description") or details.get("text")))
        remote = result.get("result") or {}
        return remote.get("value")


def ok(text: str) -> None:
    print(f"PASS {text}", flush=True)


async def wait_js(page: CDP, desc: str, expression: str, timeout: float = 30, predicate=None):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = await page.js(expression, timeout=max(5.0, min(20.0, deadline - time.monotonic())))
        except CheckError as exc:
            if "Page script error" in str(exc):
                raise
            last = None
        except asyncio.TimeoutError:
            last = None
        except Exception as exc:  # navigation can replace the execution context
            last = f"<{exc}>"
        if predicate is not None:
            if predicate(last):
                return last
        elif last:
            return last
        await asyncio.sleep(0.15)
    raise CheckError(f"{desc} did not happen within {timeout:g} s (last value: {last!r})")


async def click_text(page: CDP, selector: str, text: str, timeout: float = 20):
    expression = (
        "(() => { const nodes = [...document.querySelectorAll("
        + json.dumps(selector)
        + ")]; const found = nodes.find(n => (n.textContent || '').includes("
        + json.dumps(text)
        + ")); if (!found) return false; found.click(); return true; })()"
    )
    return await wait_js(page, f"{selector} with text {text!r}", expression, timeout)


async def wait_download(directory: Path, suffix: str, timeout: float = 30) -> Path:
    deadline = time.monotonic() + timeout
    last_size = -1
    stable_since = 0.0
    while time.monotonic() < deadline:
        candidates = [
            p
            for p in directory.iterdir()
            if p.is_file() and p.name.endswith(suffix) and not p.name.endswith(".crdownload")
        ]
        partial = [p for p in directory.iterdir() if p.name.endswith(".crdownload")]
        if len(candidates) == 1 and not partial and candidates[0].stat().st_size > 0:
            size = candidates[0].stat().st_size
            if size == last_size:
                if time.monotonic() - stable_since >= 0.25:
                    return candidates[0]
            else:
                last_size = size
                stable_since = time.monotonic()
        await asyncio.sleep(0.1)
    listing = [p.name for p in sorted(directory.iterdir())] if directory.exists() else []
    raise CheckError(f"download ending {suffix} did not appear within {timeout:g} s (files: {listing})")


def read_chrome_log(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-40:])


async def run_checks(site: Path, temp: Path) -> None:
    if not (site / "index.html").is_file():
        raise CheckError(f"{site / 'index.html'} is missing. Run: uv run python web/build.py")

    profile = temp / "profile"
    downloads = temp / "downloads"
    upload_dir = temp / "upload"
    for directory in (profile, downloads, upload_dir):
        directory.mkdir(parents=True, exist_ok=True)

    sample_source = ROOT / "samples" / "mounting_plate.step"
    if not sample_source.is_file():
        raise CheckError(f"Missing sample for upload test: {sample_source}")
    upload_path = upload_dir / "uploaded_plate.step"
    shutil.copyfile(sample_source, upload_path)

    server = Server(site)
    server.start()
    base_url = f"http://127.0.0.1:{server.port}/HaasDesktopCAM/"
    origin = f"http://127.0.0.1:{server.port}"

    cdp_port = free_port()
    chrome_log_path = temp / "chrome.log"
    chrome_log = chrome_log_path.open("wb")
    flags = [
        CHROME,
        "--headless=new",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-default-apps",
        "--disable-extensions",
        "--disable-features=Translate,MediaRouter,OptimizationHints,NetworkTimeServiceQuerying",
        "--metrics-recording-only",
        "--mute-audio",
        "--window-size=1440,900",
        "--enable-unsafe-swiftshader",
        "--use-gl=angle",
        "--use-angle=swiftshader",
        "about:blank",
    ]
    process = subprocess.Popen(
        flags,
        stdout=chrome_log,
        stderr=chrome_log,
        start_new_session=True,
    )
    page: CDP | None = None
    browser: CDP | None = None
    page2: CDP | None = None
    try:
        target_info = None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise CheckError(f"Chrome exited early with code {process.returncode}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as response:
                    targets = json.loads(response.read().decode())
                pages = [t for t in targets if t.get("type") == "page"]
                if pages:
                    target_info = pages[0]
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)
        if target_info is None:
            raise CheckError("Chrome DevTools endpoint did not start.")

        version_info = None
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=2) as response:
                version_info = json.loads(response.read().decode())
        except Exception:
            version_info = None

        page = await CDP().connect(target_info["webSocketDebuggerUrl"])
        await page.send("Page.enable")
        await page.send("Runtime.enable")
        await page.send("Network.enable")
        await page.send("Log.enable")
        await page.send("DOM.enable")
        await page.send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
        )

        browser = None
        if version_info and version_info.get("webSocketDebuggerUrl"):
            browser = await CDP().connect(version_info["webSocketDebuggerUrl"])
            await browser.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allow",
                    "downloadPath": str(downloads),
                    "eventsEnabled": True,
                },
            )

        started = time.monotonic()
        await page.send("Page.navigate", {"url": base_url})
        await wait_js(
            page,
            "start-up screen finishes",
            "(() => { const g = document.getElementById('web-gate'); "
            "if (!g) return 'no-gate'; if (g.hidden) return 'ready'; "
            "const b = g.querySelector('.web-gate-retry'); "
            "if (b && !b.hidden) return 'failed: ' + g.textContent; return 'loading'; })()",
            timeout=150,
            predicate=lambda value: isinstance(value, str) and value != "loading" and value != "no-gate",
        )
        gate_state = await page.js(
            "(() => { const g = document.getElementById('web-gate'); return g ? g.hidden : false; })()"
        )
        if not gate_state:
            text = await page.js("document.getElementById('web-gate')?.textContent || ''")
            raise CheckError(f"Start-up failed: {text}")
        startup_seconds = time.monotonic() - started
        ok(f"start-up finished in {startup_seconds:.1f} s")

        await wait_js(
            page,
            "sample parts",
            "document.querySelectorAll('.sample').length >= 6",
            timeout=30,
        )
        app_seconds = time.monotonic() - started
        ok(f"app ready with samples in {app_seconds:.1f} s")

        notice_text = await page.js("document.querySelector('.web-notice')?.textContent || ''")
        if "Web version: runs in this browser, files are not uploaded. Rules only, no AI. Dry run every program before cutting." not in notice_text:
            raise CheckError(f"Web notice text is missing or changed: {notice_text!r}")
        if "notices.html" not in await page.js("document.querySelector('.web-notice a')?.getAttribute('href') || ''"):
            raise CheckError("Notice link to notices.html is missing")
        ok("permanent web notice and notices.html link are on the page")

        # Sample mounting_plate through the real UI.
        await click_text(page, ".sample", "mounting_plate.step")
        await wait_js(
            page,
            "sample job analyzed",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Generate G-code'); "
            "return f.textContent === 'mounting_plate.step' && !!b && !b.disabled; })()",
            timeout=60,
        )
        await click_text(page, "#panel button", "Generate G-code")
        await wait_js(
            page,
            "sample job ready",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Regenerate G-code'); "
            "return f.textContent === 'mounting_plate.step' && !!b; })()",
            timeout=90,
        )
        ok("sample mounting_plate analyzed and generated (ready) through the UI")

        # Acknowledge warnings.
        await page.js("document.querySelector('.findings-button').click()")
        await wait_js(page, "findings drawer open", "!document.getElementById('findings').hidden", timeout=10)
        for _ in range(100):  # busy polls count too, so leave plenty of room
            counts = await page.js(
                "(() => { const b = [...document.querySelectorAll('#findings .ack')]; "
                "return { count: b.length, enabled: b.filter(x => !x.disabled).length }; })()"
            )
            if counts["count"] == 0:
                break
            if counts["enabled"] == 0:
                await asyncio.sleep(0.2)
                continue
            before = counts["count"]
            await page.js("document.querySelector('#findings .ack:not([disabled])').click()")
            await wait_js(
                page,
                "warning acknowledged",
                f"(() => {{ const b = [...document.querySelectorAll('#findings .ack')]; "
                f"return b.length < {before} || b.every(x => x.disabled); }})()",
                timeout=30,
            )
        remaining = await page.js("document.querySelectorAll('#findings .ack').length")
        if remaining:
            raise CheckError(f"{remaining} warning(s) could not be acknowledged")
        await page.js(
            "(() => { const b = [...document.querySelectorAll('#findings .drawer-head button')]"
            ".find(x => x.textContent === 'Close'); b?.click(); })()"
        )
        await wait_js(
            page,
            "export button enabled",
            "(() => { const b = document.querySelector('.export button'); "
            "const r = document.querySelector('.export-reason'); "
            "return !!b && !b.disabled && r && r.textContent === 'Ready to export.'; })()",
            timeout=30,
        )
        ok("warnings acknowledged; export is enabled")

        # Export combined .nc.
        await page.js("document.querySelector('.export button').click()")
        nc_path = await wait_download(downloads, ".nc", timeout=30)
        nc_bytes = nc_path.read_bytes()
        if len(nc_bytes) < 50 or not nc_bytes.startswith(b"%"):
            raise CheckError(f"{nc_path.name} does not look like a Haas program ({len(nc_bytes)} bytes)")
        ok(f"combined export downloaded {nc_path.name} ({len(nc_bytes)} bytes)")

        # Per-tool zip from the G-code tab.
        await page.js("document.getElementById('tab-gcode').click()")
        await wait_js(
            page,
            "per-tool download button",
            "(() => { const b = [...document.querySelectorAll('#panel button')]"
            ".find(x => x.textContent === 'Download per-tool .zip'); return !!b && !b.disabled; })()",
            timeout=20,
        )
        await click_text(page, "#panel button", "Download per-tool .zip")
        zip_path = await wait_download(downloads, ".zip", timeout=30)
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
        if not any(name.endswith(".nc") for name in names) or "SETUP_SHEET.txt" not in names:
            raise CheckError(f"{zip_path.name} has unexpected contents: {names}")
        ok(f"per-tool zip downloaded {zip_path.name} ({len(names)} files)")

        # Upload a STEP file through the page's real file input.
        await page.js("document.getElementById('new-part').click()")
        await wait_js(page, "empty screen visible", "!document.getElementById('empty').hidden", timeout=10)
        input_obj = await page.send(
            "Runtime.evaluate",
            {"expression": "document.getElementById('step-file')", "returnByValue": False},
        )
        object_id = (input_obj.get("result") or {}).get("objectId")
        if not object_id:
            raise CheckError("Could not find the page's file input.")
        await page.send("DOM.setFileInputFiles", {"files": [str(upload_path)], "objectId": object_id})
        await wait_js(
            page,
            "uploaded STEP analyzed",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Generate G-code'); "
            "return f.textContent === 'uploaded_plate.step' && !!b && !b.disabled; })()",
            timeout=60,
        )
        ok("STEP file upload through the file input works")

        # Calibrate a tool in the library UI.
        await page.js("document.getElementById('open-tools').click()")
        await wait_js(page, "tool library open", "document.getElementById('tools-dialog').open", timeout=10)
        await click_text(page, ".tool-list button", "T14")
        await wait_js(
            page,
            "tool calibration form",
            "!!document.querySelector('#tools-dialog form.calibration select[data-key=\"method\"]')",
            timeout=10,
        )
        await page.js(
            "(() => { const s = document.querySelector('#tools-dialog select[data-key=\"method\"]'); "
            "s.value = 'paper'; s.dispatchEvent(new Event('change', { bubbles: true })); "
            "const i = document.querySelector('#tools-dialog input[data-key=\"measured_length\"]'); "
            "i.value = '2.5'; i.dispatchEvent(new Event('input', { bubbles: true })); })()"
        )
        await page.js("document.querySelector('#tools-dialog form.calibration button[type=\"submit\"]').click()")
        await wait_js(
            page,
            "calibration saved",
            "(() => { const s = document.querySelector('#tools-dialog .tool-status'); "
            "return !!s && s.textContent.includes('Calibration saved.'); })()",
            timeout=30,
        )
        await click_text(page, "#tools-dialog .dialog-head button", "Close")
        await wait_js(page, "tool library closed", "!document.getElementById('tools-dialog').open", timeout=10)
        ok("tool calibration saved through the UI")

        job_id = await page.js("new URLSearchParams(location.hash.slice(1)).get('job')")
        if not job_id:
            raise CheckError("Job id is missing from the page address before reload")

        # Layout with the notice at desktop and phone sizes.
        for width, height, mobile in ((1440, 900, False), (390, 844, True)):
            await page.send(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile},
            )
            await asyncio.sleep(0.25)
            metrics = await page.js(
                "(() => { const n = document.querySelector('.web-notice'); const nr = n.getBoundingClientRect(); "
                "const w = document.getElementById('workspace'); const wr = w.getBoundingClientRect(); "
                "return { sw: document.documentElement.scrollWidth, iw: window.innerWidth, "
                "noticeHeight: nr.height, noticeLeft: nr.left, noticeRight: nr.right, noticeBottom: nr.bottom, "
                "workspaceTop: wr.top, workspaceHeight: wr.height }; })()"
            )
            if metrics["noticeHeight"] <= 0:
                raise CheckError(f"notice is not visible at {width}x{height}")
            if metrics["sw"] > metrics["iw"] + 1:
                raise CheckError(f"page is wider than the window at {width}x{height}: {metrics}")
            if metrics["noticeLeft"] < -1 or metrics["noticeRight"] > metrics["iw"] + 1:
                raise CheckError(f"notice runs off the side at {width}x{height}: {metrics}")
            if metrics["workspaceTop"] < metrics["noticeBottom"] - 1 or metrics["workspaceHeight"] <= 0:
                raise CheckError(f"notice overlaps the workspace at {width}x{height}: {metrics}")
            ok(f"layout fits with the notice at {width}x{height}")
        await page.send("Emulation.clearDeviceMetricsOverride")

        # Reload: job and tool calibration must come back from the browser's saved data.
        old_origin_time = await page.js("performance.timeOrigin")
        reload_started = time.monotonic()
        await page.send("Page.reload", {"ignoreCache": False})
        await wait_js(
            page,
            "reloaded document",
            f"performance.timeOrigin !== {json.dumps(old_origin_time)} && document.readyState === 'complete'",
            timeout=30,
        )
        await wait_js(
            page,
            "reloaded start-up screen finishes",
            "(() => { const g = document.getElementById('web-gate'); return g && g.hidden; })()",
            timeout=120,
        )
        reload_seconds = time.monotonic() - reload_started
        await wait_js(
            page,
            "job restored after reload",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Generate G-code'); "
            "return f.textContent === 'uploaded_plate.step' && !!b && !b.disabled; })()",
            timeout=30,
        )
        restored_id = await page.js("new URLSearchParams(location.hash.slice(1)).get('job')")
        if restored_id != job_id:
            raise CheckError(f"job id changed after reload: {restored_id} != {job_id}")
        options = await page.js("[...document.querySelectorAll('#job-select option')].map(o => o.textContent)")
        if not any("mounting_plate.step" in str(text) for text in options or []):
            raise CheckError(f"earlier job is missing after reload: {options}")
        await page.js("document.getElementById('open-tools').click()")
        await wait_js(page, "tool library open after reload", "document.getElementById('tools-dialog').open", timeout=10)
        await click_text(page, ".tool-list button", "T14")
        await wait_js(
            page,
            "calibration restored",
            "(() => { const e = document.getElementById('tools-dialog'); "
            "const s = e.querySelector('select[data-key=\"method\"]'); "
            "const i = e.querySelector('input[data-key=\"measured_length\"]'); "
            "const ok = e.querySelector('.tool-status, .tool-editor'); "
            "return !!s && s.value === 'paper' && !!i && i.value === '2.5' && e.textContent.includes('Calibrated'); })()",
            timeout=15,
        )
        await click_text(page, "#tools-dialog .dialog-head button", "Close")
        ok(f"reload restored the job and tool calibration in {reload_seconds:.1f} s (saved data)")

        # A second tab must show the already-open message instead of starting.
        request = urllib.request.Request(
            f"http://127.0.0.1:{cdp_port}/json/new?about:blank", method="PUT"
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            second = json.loads(response.read().decode())
        page2 = await CDP().connect(second["webSocketDebuggerUrl"])
        await page2.send("Page.enable")
        await page2.send("Runtime.enable")
        await page2.send("Network.enable")
        await page2.send("Log.enable")
        await page2.send("Page.navigate", {"url": base_url})
        message = await wait_js(
            page2,
            "second tab already-open message",
            "(() => { const g = document.getElementById('web-gate'); "
            "return g && !g.hidden ? g.textContent : ''; })()",
            timeout=30,
            predicate=lambda value: isinstance(value, str) and "already open in another tab" in value,
        )
        if "Try again" not in message:
            raise CheckError("second tab message has no Try again button")
        ok("a second tab shows the already-open message")
        second_requests = list(page2.requests)
        second_errors = list(page2.console_errors)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/close/{second['id']}", timeout=3).read()
        except Exception:
            pass
        await page2.close()
        page2 = None
        page.requests.extend(second_requests)
        page.console_errors.extend(second_errors)

        # No request may leave the test origin, and the console must be clean.
        all_requests = list(page.requests)
        allowed_prefixes = (origin, "data:", "blob:", "about:")
        external = sorted({url for _, url in all_requests if url and not url.startswith(allowed_prefixes)})
        if external:
            raise CheckError(f"Requests left the test origin: {external[:10]}")
        ok(f"no request left the test origin ({len(all_requests)} requests seen)")

        errors = list(page.console_errors)
        if errors:
            raise CheckError("Console errors: " + " | ".join(errors[:10]))
        ok("no console errors")

        # Crash recovery: simulate a fatal CAD engine error inside the worker.
        if not page.worker_sessions:
            deadline = time.monotonic() + 5
            while not page.worker_sessions and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
        if not page.worker_sessions:
            try:
                targets = (await page.send("Target.getTargets")).get("targetInfos", [])
            except CheckError:
                targets = []
            for info in targets:
                if info.get("type") == "worker" and "worker.js" in info.get("url", ""):
                    attached = await page.send(
                        "Target.attachToTarget",
                        {"targetId": info["targetId"], "flatten": True},
                    )
                    session_id = attached.get("sessionId")
                    if session_id:
                        page.worker_sessions.append(session_id)
                        await page.send("Runtime.enable", {}, session_id=session_id)
                        break
        if not page.worker_sessions:
            raise CheckError("Could not attach to the app's worker through DevTools")
        before_workers = len(page.worker_sessions)
        worker_session = page.worker_sessions[-1]
        crash_expression = (
            "(() => {"
            " let reachable = false;"
            " try { reachable = typeof pyodide !== 'undefined' && !!pyodide; } catch (e) {}"
            " const fatal = () => { throw new WebAssembly.RuntimeError('memory access out of bounds'); };"
            " if (reachable && pyodide._api && typeof pyodide._api.fatal_error === 'function') {"
            "   setTimeout(() => pyodide._api.fatal_error(new WebAssembly.RuntimeError('memory access out of bounds')), 0);"
            "   return 'pyodide-fatal';"
            " }"
            " setTimeout(fatal, 0);"
            " return reachable ? 'pyodide-throw' : 'dispatched';"
            "})()"
        )
        crash_eval = await page.send(
            "Runtime.evaluate",
            {"expression": crash_expression, "returnByValue": True, "awaitPromise": True},
            session_id=worker_session,
        )
        if crash_eval.get("exceptionDetails"):
            details = crash_eval["exceptionDetails"]
            exc = details.get("exception") or {}
            raise CheckError("Crash simulation failed: " + str(exc.get("description") or details.get("text")))
        crash_how = (crash_eval.get("result") or {}).get("value")

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(page.worker_sessions) <= before_workers:
            await asyncio.sleep(0.1)
        if len(page.worker_sessions) <= before_workers:
            raise CheckError("The app did not restart its worker after the crash")
        await wait_js(
            page,
            "app restarted after the worker crash",
            "(() => { const g = document.getElementById('web-gate'); return !!g && g.hidden; })()",
            timeout=60,
        )
        await wait_js(
            page,
            "earlier job still listed after restart",
            "globalThis.haascamFetch('/api/jobs').then(r => r.json()).then(list => JSON.stringify(list))",
            timeout=30,
            predicate=lambda value: isinstance(value, str) and job_id in value,
        )
        await page.js("document.getElementById('new-part').click()")
        await wait_js(page, "empty screen after restart", "!document.getElementById('empty').hidden", timeout=10)
        await click_text(page, ".sample", "mounting_plate.step")
        await wait_js(
            page,
            "sample analyzed after restart",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Generate G-code'); "
            "return f.textContent === 'mounting_plate.step' && !!b && !b.disabled; })()",
            timeout=60,
        )
        await click_text(page, "#panel button", "Generate G-code")
        await wait_js(
            page,
            "sample generated after restart",
            "(() => { const f = document.getElementById('current-file'); "
            "const b = [...document.querySelectorAll('#panel button')].find(x => x.textContent === 'Regenerate G-code'); "
            "return f.textContent === 'mounting_plate.step' && !!b; })()",
            timeout=90,
        )
        ok(f"worker crash simulated ({crash_how}); app restarted itself, kept the saved job, generated a sample")

        print("All checks passed.", flush=True)
    finally:
        for client in (page2, browser, page):
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        try:
            chrome_log.close()
        except Exception:
            pass
        server.stop()
        if sys.exc_info()[0] is not None:
            tail = read_chrome_log(chrome_log_path)
            if tail:
                print("--- Chrome log (last lines) ---", file=sys.stderr)
                print(tail, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the built static site in headless Chrome.")
    parser.add_argument("--site", default="site", help="built site folder (default: site)")
    args = parser.parse_args(argv)
    site = Path(args.site)
    if not site.is_absolute():
        site = (Path.cwd() / site).resolve()
    if not site.is_dir():
        print(f"FAIL site folder not found: {site}. Run: uv run python web/build.py", file=sys.stderr)
        return 1
    if not Path(CHROME).exists():
        print(f"FAIL Chrome not found at {CHROME}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="haascam-check-") as tmp:
        temp = Path(tmp)
        try:
            asyncio.run(run_checks(site, temp))
        except CheckError as exc:
            print(f"FAIL {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("FAIL interrupted", file=sys.stderr)
            return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

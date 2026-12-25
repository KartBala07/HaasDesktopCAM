"""HTTP API (DESIGN.md section 8). A local single-user app: loopback only, no accounts."""

from __future__ import annotations

import asyncio
import io
import os
import re
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from . import machine, samples, stock
from .agents.client import AIClient
from .agents.orchestrator import Kernel
from .jobs import JobError, JobStore
from .models import Calibration, JobSettings, Operation, Tool
from .report import build_report, order_text, setup_sheet_text
from .tools import ToolStore

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"
DEFAULT_DATA_DIR = PACKAGE_DIR.parent / "data"
MAX_UPLOAD = 50 * 1024 * 1024
ALLOWED_HOSTS = {"localhost", "127.0.0.1"}
_TOOL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class Acknowledge(BaseModel):
    codes: list[str] = Field(max_length=200)


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


class StockPlanRequest(BaseModel):
    size: list[float] = Field(min_length=3, max_length=3)
    settings: JobSettings | None = None


def _error(status: int, detail: str, **extra: object) -> JSONResponse:
    return JSONResponse({"detail": detail, **extra}, status_code=status)


def _validation_sentence(errors: list) -> str:
    parts = []
    for item in errors[:5]:
        where = ".".join(str(p) for p in item.get("loc", ()) if p not in ("body", "query", "path"))
        parts.append(f"{where}: {item.get('msg')}" if where else str(item.get("msg")))
    return "Invalid request. " + "; ".join(parts) + "."


def _display_name(name: str | None) -> str:
    """The upload's base name for display only. It is never used as a path."""
    base = re.split(r"[/\\]", name or "")[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip().lstrip(".")
    return base[-120:] or "part.step"


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".") or "file"


def _attachment(content: bytes, filename: str, media_type: str, **headers: str) -> Response:
    headers["Content-Disposition"] = f'attachment; filename="{_safe_filename(filename)}"'
    return Response(content, media_type=media_type, headers=headers)


def _settings(raw: str) -> JobSettings:
    try:
        return JobSettings.model_validate_json(raw or "{}")
    except ValidationError as exc:
        raise JobError(_validation_sentence(exc.errors()), 422) from exc


async def _read_upload(upload: UploadFile) -> tuple[str, bytes]:
    name = _display_name(upload.filename)
    if not name.lower().endswith((".step", ".stp")):
        raise JobError("Upload a .step or .stp file.", 415)
    data = bytearray()
    while chunk := await upload.read(1 << 20):
        data += chunk
        if len(data) > MAX_UPLOAD:
            raise JobError("The file is larger than 50 MB.", 413)
    if not bytes(data[:256]).lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"ISO-10303-21"):
        raise JobError("This is not a STEP file: it does not start with ISO-10303-21.", 415)
    return name, bytes(data)


def create_app(data_dir: Path | str | None = None, ai: AIClient | None = None, kernel: Kernel | None = None) -> FastAPI:
    data = Path(data_dir or os.environ.get("HAASCAM_DATA") or DEFAULT_DATA_DIR)
    ai = ai or AIClient()
    kernel = kernel or Kernel()
    tools = ToolStore(data / "tools.json")
    store = JobStore(data, ai, kernel, tools)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.load()
        yield
        await store.shutdown()

    app = FastAPI(title="Haas Desktop Mill CAM", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store = store

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Only this machine's names: a website that rebinds its DNS to 127.0.0.1 is refused.
        host = request.headers.get("host", "")
        try:
            hostname = urlsplit(f"//{host}").hostname
        except ValueError:
            hostname = None
        if hostname not in ALLOWED_HOSTS:
            return _error(400, "This app only answers on localhost or 127.0.0.1.")
        if request.method in _WRITE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                if origin != f"{request.url.scheme}://{host}":
                    return _error(403, "Changes are only accepted from the app's own page.")
            elif request.headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
                return _error(403, "Changes are only accepted from the app's own page.")
            length = request.headers.get("content-length", "")
            if length.isdigit() and int(length) > MAX_UPLOAD + (1 << 20):
                return _error(413, "The file is larger than 50 MB.")
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Cache-Control", "no-store" if request.url.path.startswith("/api/") else "no-cache")
        return response

    @app.exception_handler(JobError)
    async def job_error(request: Request, exc: JobError):
        return _error(exc.status, str(exc))

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        return _error(500, f"Unexpected server error ({type(exc).__name__}). See the server log.")

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, exc: RequestValidationError):
        return _error(422, _validation_sentence(exc.errors()))

    # General -----------------------------------------------------------------------------

    @app.get("/api/health")
    async def health():
        available, detail = await ai.availability()
        return {
            "ai_available": available,
            "ai_detail": detail,
            "models": ai.models,
            "limits": {
                "x": machine.TRAVEL_X, "y": machine.TRAVEL_Y, "z": machine.TRAVEL_Z,
                "rpm_min": machine.RPM_MIN, "rpm_max": machine.RPM_MAX, "feed_max": machine.FEED_MAX,
                "nose_to_table": machine.SPINDLE_NOSE_MAX,
            },
            "workholding_defaults": machine.WORKHOLDING_DEFAULTS,
        }

    @app.post("/api/stock-plan")
    async def make_stock_plan(body: StockPlanRequest):
        settings = body.settings if body.settings is not None else JobSettings.model_validate({})
        try:
            return stock.stock_plan(tuple(body.size), settings)
        except ValueError as exc:
            raise JobError(str(exc), 422) from exc

    @app.get("/api/samples")
    async def list_samples():
        return samples.SAMPLES

    # Jobs --------------------------------------------------------------------------------

    @app.post("/api/jobs")
    async def create_job(
        file: UploadFile | None = File(None), sample: str | None = Form(None), settings: str = Form("{}")
    ):
        chosen = _settings(settings)
        if (file is None) == (not sample):
            raise JobError("Send either a STEP file or a sample name.", 422)
        if file is not None:
            name, content = await _read_upload(file)
        else:
            try:
                path = samples.sample_path(sample)
            except KeyError:
                raise JobError("There is no sample with that name.", 404) from None
            if not path.exists():
                raise JobError("The sample file is missing. Run: uv run python -m haascam.samples", 500)
            name, content = path.name, path.read_bytes()
        job = await store.create(name, content, chosen)
        return {"id": job.state.id}

    @app.get("/api/jobs")
    async def list_jobs():
        return store.recent()

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str):
        return store.view(store.get(job_id))

    @app.patch("/api/jobs/{job_id}/settings")
    async def patch_settings(job_id: str, settings: JobSettings):
        job = store.get(job_id)
        await store.start_analysis(job, settings)
        return store.view(job)

    @app.get("/api/jobs/{job_id}/orientations")
    async def orientations(job_id: str):
        job = store.get(job_id)
        try:
            return await asyncio.to_thread(kernel.suggest_orientation, str(job.step_path), job.state.settings)
        except Exception as exc:
            if type(exc).__name__ != "StepError":
                raise
            raise JobError(str(exc), 422) from exc

    @app.get("/api/jobs/{job_id}/stock-plan")
    async def job_stock_plan(job_id: str):
        job = store.get(job_id)
        part = job.part
        if part is None:
            raise JobError("The part has not been analyzed yet.")
        return stock.stock_plan(part.size, job.state.settings)

    @app.get("/api/jobs/{job_id}/mesh")
    async def mesh(job_id: str):
        part = store.get(job_id).part
        if part is None:
            raise JobError("The part has not been analyzed yet.")
        return part.mesh

    @app.post("/api/jobs/{job_id}/generate")
    async def generate(job_id: str):
        job = store.get(job_id)
        await store.start_generation(job)
        return store.view(job)

    @app.put("/api/jobs/{job_id}/operations")
    async def put_operations(job_id: str, operations: list[Operation]):
        job = store.get(job_id)
        await store.apply_operations(job, operations)
        return store.view(job)

    @app.get("/api/jobs/{job_id}/toolpath")
    async def toolpath(job_id: str):
        job = store.get(job_id)
        if job.state.programs is None:
            raise JobError("Generate toolpaths first.")
        return {"segments": job.segments}

    @app.post("/api/jobs/{job_id}/acknowledge")
    async def acknowledge(job_id: str, body: Acknowledge):
        job = store.get(job_id)
        store.acknowledge(job, body.codes)
        return store.view(job)

    @app.get("/api/jobs/{job_id}/export")
    async def export(job_id: str, mode: Literal["combined", "per_tool"] = "combined"):
        job = store.get(job_id)
        findings = store.findings(job)
        blockers = store.export_blockers(job, findings)
        if blockers:
            return _error(409, "Export is blocked.", reasons=blockers[:30])
        state = job.state
        if mode == "combined":
            program = state.programs.combined
            return _attachment(program.text.encode(), program.name, "application/octet-stream")

        names: list[str] = []
        for i, program in enumerate(state.programs.per_tool, 1):
            name = _safe_filename(program.name)
            names.append(f"{i:02d}_{name}" if name in names else name)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, program in zip(names, state.programs.per_tool):
                archive.writestr(name, program.text)
            archive.writestr("SETUP_SHEET.txt", setup_sheet_text(state.filename, state.setup, findings))
            archive.writestr("report.html", build_report(state, job.part, findings, blockers))
            archive.writestr("ORDER.txt", order_text(state.filename, state.programs.per_tool, names, state.tools))
        stem = Path(state.filename).stem
        return _attachment(buffer.getvalue(), f"{stem}_per_tool.zip", "application/zip")

    @app.get("/api/jobs/{job_id}/report")
    async def report(job_id: str):
        job = store.get(job_id)
        findings = store.findings(job)
        page = build_report(job.state, job.part, findings, store.export_blockers(job, findings))
        return _attachment(
            page.encode(), f"{Path(job.state.filename).stem}_report.html", "text/html; charset=utf-8",
            **{"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"},
        )

    @app.post("/api/jobs/{job_id}/ask")
    async def ask(job_id: str, body: Question):
        answer, tier, model = await store.ask(store.get(job_id), body.question)
        return {"answer": answer, "tier": tier, "model": model}

    # Tool library ------------------------------------------------------------------------

    def save_tool(tool: Tool) -> Tool:
        if not _TOOL_ID.match(tool.id):
            raise JobError("A tool id may use letters, digits, dot, dash and underscore only.", 422)
        try:
            return tools.upsert(tool)
        except ValueError as exc:
            raise JobError(str(exc), 422) from exc

    def existing(tool_id: str) -> Tool:
        try:
            return tools.get(tool_id)
        except KeyError:
            raise JobError("There is no tool with that id.", 404) from None

    @app.get("/api/tools")
    async def list_tools():
        return tools.list()

    @app.post("/api/tools", status_code=201)
    async def create_tool(tool: Tool):
        if any(t.id == tool.id for t in tools.list()):
            raise JobError("A tool with that id already exists.", 409)
        return save_tool(tool)

    @app.put("/api/tools/{tool_id}")
    async def update_tool(tool_id: str, tool: Tool):
        existing(tool_id)
        if tool.id != tool_id:
            raise JobError("The tool id in the body does not match the address.", 422)
        return save_tool(tool)

    @app.delete("/api/tools/{tool_id}", status_code=204)
    async def delete_tool(tool_id: str):
        existing(tool_id)
        tools.delete(tool_id)

    @app.post("/api/tools/{tool_id}/calibrate")
    async def calibrate(tool_id: str, calibration: Calibration):
        existing(tool_id)
        try:
            return tools.calibrate(tool_id, calibration)
        except ValueError as exc:
            raise JobError(str(exc), 422) from exc

    # Frontend ----------------------------------------------------------------------------

    app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")

    @app.get("/")
    async def index():
        page = STATIC_DIR / "index.html"
        if not page.exists():
            raise JobError("The web page is not installed (haascam/static/index.html is missing).", 404)
        return FileResponse(page, media_type="text/html")

    return app

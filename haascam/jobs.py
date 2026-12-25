"""Jobs: state in memory, persisted as JSON under data/jobs/<id>/.

All state changes happen on the event loop. A new run cancels the previous one and bumps
`run_id`; only the run whose id is still current may commit its results.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .agents import fallbacks, orchestrator
from .agents.client import AIClient, Session, TaskLog, now_iso
from .agents.orchestrator import Kernel, Programs
from .models import (
    AgentTask,
    Finding,
    JobSettings,
    Operation,
    PartModel,
    Plan,
    Segment,
    SetupStep,
    Tool,
    Validation,
)
from .tools import ToolStore, effective_diameter, tool_warnings

logger = logging.getLogger(__name__)

RUNNING = ("analyzing", "generating")
INTERRUPTED = "The server stopped while this job was running. Run it again."
_JOB_ID = re.compile(r"^[0-9a-f]{12}$")


class JobError(Exception):
    """A request that cannot be carried out; `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


class JobState(BaseModel):
    id: str
    filename: str
    status: str = "analyzing"  # analyzing | analyzed | generating | ready | failed
    error: str | None = None
    created_at: str
    settings: JobSettings
    run_id: int = 0
    review: dict[str, Any] | None = None
    review_findings: list[Finding] = []
    plan: Plan | None = None
    programs: Programs | None = None
    validation: Validation | None = None  # segments are kept in segments.json
    audit_findings: list[Finding] = []
    unchecked_audit: list[str] = []  # AI audit points not re-checked after a user edit
    setup: list[SetupStep] = []
    tools: list[Tool] = []  # snapshot the plan was made with
    validated_sha: str | None = None
    acknowledged: list[str] = []
    acknowledged_tools: str | None = None
    log: list[AgentTask] = []


def _write_atomic(path: Path, text: str) -> None:
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _programs_sha(programs: Programs) -> str:
    digest = hashlib.sha256()
    for program in programs.all():
        digest.update(f"{program.name}\0{program.text}\0".encode())
    return digest.hexdigest()


def _toolpath_data(tool: Tool) -> str:
    """Everything about a tool that the G-code depends on. Calibration matters only through
    the diameter used for offsets."""
    data = tool.model_dump(mode="json", exclude={"calibration"})
    return json.dumps([data, effective_diameter(tool)], sort_keys=True)


class Job:
    def __init__(self, state: JobState, directory: Path):
        self.state = state
        self.dir = directory
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self._part: PartModel | None = None
        self._segments: list[Segment] | None = None

    @property
    def step_path(self) -> Path:
        return self.dir / "part.step"

    def save(self) -> None:
        _write_atomic(self.dir / "job.json", self.state.model_dump_json())

    @property
    def part(self) -> PartModel | None:
        path = self.dir / "part.json"
        if self._part is None and path.exists():
            self._part = PartModel.model_validate_json(path.read_text(encoding="utf-8"))
        return self._part

    def set_part(self, part: PartModel | None) -> None:
        self._part = part
        path = self.dir / "part.json"
        if part is None:
            path.unlink(missing_ok=True)
        else:
            _write_atomic(path, part.model_dump_json())

    @property
    def segments(self) -> list[Segment]:
        path = self.dir / "segments.json"
        if self._segments is None and path.exists():
            self._segments = [Segment.model_validate(s) for s in json.loads(path.read_text(encoding="utf-8"))]
        return self._segments or []

    def set_segments(self, segments: list[Segment] | None) -> None:
        self._segments = segments
        path = self.dir / "segments.json"
        if segments is None:
            path.unlink(missing_ok=True)
        else:
            _write_atomic(path, json.dumps([s.model_dump() for s in segments]))

    def clear_results(self) -> None:
        """Drop everything derived from a plan, so stale G-code can never be exported."""
        s = self.state
        s.plan = s.programs = s.validation = None
        s.audit_findings, s.unchecked_audit, s.setup, s.tools = [], [], [], []
        s.validated_sha, s.acknowledged, s.acknowledged_tools = None, [], None
        self.set_segments(None)


class JobStore:
    def __init__(self, data_dir: Path, ai: AIClient, kernel: Kernel, tools: ToolStore):
        self.root = Path(data_dir) / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.ai = ai
        self.kernel = kernel
        self.tools = tools
        self.jobs: dict[str, Job] = {}

    def load(self) -> None:
        for path in self.root.glob("*/job.json"):
            try:
                state = JobState.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.exception("Skipping unreadable job file %s", path)
                continue
            if not _JOB_ID.match(state.id) or state.id != path.parent.name:
                continue
            job = Job(state, path.parent)
            interrupted = state.status in RUNNING
            if interrupted:
                state.status, state.error = "failed", INTERRUPTED
                job.clear_results()
            for row in state.log:
                if row.status == "running":
                    row.status, row.error = "failed", INTERRUPTED
                    interrupted = True
            if interrupted:
                job.save()
            self.jobs[state.id] = job

    async def shutdown(self) -> None:
        tasks = [j.task for j in self.jobs.values() if j.task and not j.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise JobError("There is no job with that id.", 404)
        return job

    def recent(self, limit: int = 50) -> list[dict[str, str]]:
        jobs = sorted(self.jobs.values(), key=lambda j: j.state.created_at, reverse=True)[:limit]
        return [
            {"id": j.state.id, "filename": j.state.filename, "status": j.state.status,
             "created_at": j.state.created_at}
            for j in jobs
        ]

    async def create(self, filename: str, data: bytes, settings: JobSettings) -> Job:
        job_id = uuid.uuid4().hex[:12]
        directory = self.root / job_id
        directory.mkdir(parents=True)
        job = Job(JobState(id=job_id, filename=filename, created_at=now_iso(), settings=settings), directory)
        job.step_path.write_bytes(data)
        job.save()
        self.jobs[job_id] = job
        await self.start_analysis(job, settings)
        return job

    # Runs ----------------------------------------------------------------------------------

    async def _begin(self, job: Job, status: str) -> int:
        """Supersede any current run. Call with job.lock held."""
        job.state.run_id += 1
        if job.task and not job.task.done():
            job.task.cancel()
            await asyncio.wait([job.task])
        job.state.status, job.state.error = status, None
        return job.state.run_id

    def _session(self, job: Job) -> Session:
        return Session(self.ai, TaskLog(job.state.log, job.save))

    def _launch(
        self, job: Job, run_id: int, work: Callable[[], Awaitable[Any]], commit: Callable[[Any], None]
    ) -> None:
        async def run() -> None:
            try:
                result = await work()
                if job.state.run_id != run_id:
                    return  # superseded: throw the results away
                commit(result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if job.state.run_id != run_id:
                    return
                if isinstance(exc, self.kernel.cam_error):
                    message = f"Toolpaths could not be generated: {exc}"[:500]
                elif type(exc).__name__ == "StepError" or isinstance(exc, (RuntimeError, ValueError)):
                    message = str(exc)[:500]
                else:
                    message = f"Unexpected {type(exc).__name__}. See the server log."
                logger.exception("Job %s failed", job.state.id)
                job.state.status, job.state.error = "failed", message or "The run failed."
            job.save()

        job.task = asyncio.create_task(run())

    async def start_analysis(self, job: Job, settings: JobSettings) -> None:
        async with job.lock:
            run_id = await self._begin(job, "analyzing")
            job.state.settings = settings
            job.state.review, job.state.review_findings = None, []
            job.set_part(None)
            job.clear_results()
            job.save()
            session = self._session(job)

            async def work():
                return await orchestrator.run_job(
                    session, self.kernel, "analyze", path=str(job.step_path),
                    filename=job.state.filename, settings=settings,
                )

            def commit(result: orchestrator.Analysis) -> None:
                job.set_part(result.part)
                job.state.review, job.state.review_findings = result.review, result.findings
                job.state.status = "analyzed"

            self._launch(job, run_id, work, commit)

    async def start_generation(self, job: Job) -> None:
        async with job.lock:
            if job.state.status == "analyzing":
                raise JobError("The part is still being analyzed. Try again in a moment.")
            part = job.part
            if part is None:
                raise JobError("The part was not analyzed successfully. Upload it again or change the settings.")
            tools = self.tools.list()
            run_id = await self._begin(job, "generating")
            job.clear_results()
            job.save()
            session = self._session(job)
            settings = job.state.settings

            async def work():
                return await orchestrator.run_job(
                    session, self.kernel, "generate", part=part, settings=settings, tools=tools
                )

            def commit(result: orchestrator.Generation) -> None:
                self._commit_plan(job, result.plan, result.programs, result.validation,
                                  result.audit_findings, result.setup, tools)

            self._launch(job, run_id, work, commit)

    def _commit_plan(self, job: Job, plan, programs, validation, audit_findings, setup, tools) -> None:
        state = job.state
        state.plan, state.programs = plan, programs
        job.set_segments(validation.segments)
        state.validation = validation.model_copy(update={"segments": []})
        state.audit_findings, state.setup, state.tools = audit_findings, setup, tools
        state.validated_sha = _programs_sha(programs)
        state.acknowledged, state.acknowledged_tools = [], None
        state.status = "ready"

    async def apply_operations(self, job: Job, operations: list[Operation]) -> None:
        """User-edited operations: sanitize, regenerate and validate, with no AI.

        The previous plan and programs stay until the new ones are complete, so an edit that
        cannot be built changes nothing.
        """
        async with job.lock:
            state = job.state
            part = job.part
            if state.status != "ready" or part is None or state.plan is None or state.programs is None:
                raise JobError("Generate toolpaths before editing operations.")
            tools = self.tools.list()
            tool_ids = {t.id for t in tools}
            feature_ids = {f.id for f in part.features}
            if not operations:
                raise JobError("Send at least one operation.", 422)
            if len({op.id for op in operations}) != len(operations):
                raise JobError("Operation ids must be unique.", 422)
            for op in operations:
                if op.tool_id not in tool_ids:
                    raise JobError(f"Operation {op.id[:20]} uses a tool that is not in the library.", 422)
                if not set(op.feature_ids) <= feature_ids:
                    raise JobError(f"Operation {op.id[:20]} names a feature that does not exist.", 422)

            previous = {op.id: op for op in state.plan.operations}
            edited = []
            for op in operations:
                old = previous.get(op.id)
                if old and (old.kind, old.feature_ids, old.tool_id, old.params) == (
                    op.kind, op.feature_ids, op.tool_id, op.params
                ):
                    edited.append(old)
                else:
                    edited.append(op.model_copy(update={"decided_by": "rules", "rationale": "Edited by user."}))

            old_programs, old_audit, unchecked = state.programs, state.audit_findings, state.unchecked_audit
            settings = state.settings
            run_id = await self._begin(job, "generating")
            job.save()
            failures: list[Exception] = []

            def build():
                baseline = self.kernel.baseline_plan(part, tools, settings)
                plan = orchestrator.sanitize(
                    self.kernel, Plan(operations=edited), baseline, part, tools, settings
                )
                programs = orchestrator.post(self.kernel, part, plan, tools, settings)
                validation = orchestrator.check(self.kernel, programs, part, tools, settings)
                setup = self.kernel.setup_sheet(orchestrator.plan_for_post(plan), tools, settings)
                return plan, programs, validation, setup

            async def run() -> None:
                try:
                    plan, programs, validation, setup = await asyncio.to_thread(build)
                    if job.state.run_id != run_id:
                        return
                    audit, pending = _carry_audit(old_programs, programs, old_audit, unchecked)
                    self._commit_plan(job, plan, programs, validation, audit, setup, tools)
                    job.state.unchecked_audit = pending
                except Exception as exc:
                    if job.state.run_id != run_id:
                        return
                    failures.append(exc)
                    job.state.status = "ready"  # the previous results are still in place
                job.save()

            job.task = task = asyncio.create_task(run())
        # Wait outside the lock so a newer run can supersede this one.
        await asyncio.wait([task])
        if failures:
            if isinstance(failures[0], self.kernel.cam_error):
                raise JobError(f"These operations cannot be built: {failures[0]} Nothing was changed."[:600], 422)
            raise failures[0]

    async def ask(self, job: Job, question: str) -> tuple[str, str, str | None]:
        state = job.state
        programs = [state.programs.combined] if state.programs else []
        context = fallbacks.QAContext(
            status=state.status, settings=state.settings, part=job.part, plan=state.plan,
            setup=state.setup, programs=programs, tools=state.tools or self.tools.list(),
            findings=self.findings(job),
        )
        try:
            return await orchestrator.answer_question(self._session(job), question, context)
        finally:
            job.save()

    # Findings and export gate ---------------------------------------------------------------

    def _library(self) -> dict[str, Tool] | None:
        try:
            return {t.id: t for t in self.tools.list()}
        except ValueError:
            return None

    def _used_tools(self, job: Job) -> tuple[list[str], str]:
        """(names of used tools whose toolpath data changed since planning, hash of that data now)."""
        state = job.state
        if not state.plan:
            return [], ""
        current = self._library()
        if current is None:
            return ["the whole library (unreadable)"], "unreadable"
        planned = {t.id: t for t in state.tools}
        used = sorted({op.tool_id for op in state.plan.operations})
        data = {i: _toolpath_data(current[i]) if i in current else "missing" for i in used}
        changed = [planned[i].name for i in used if i in planned and data[i] != _toolpath_data(planned[i])]
        digest = hashlib.sha256("".join(f"{i}={data[i]};" for i in used).encode()).hexdigest()
        return changed, digest

    def _sync_tools(self, job: Job) -> None:
        """Bring a finished plan up to date with library changes that leave the G-code valid.

        A new calibration that keeps the diameter refreshes the snapshot and that tool's setup
        sheet (its touch-off steps and warnings depend on it). A `tools-changed`
        acknowledgement that no longer matches the library is dropped.
        """
        state = job.state
        current = self._library()
        if not state.plan or state.status != "ready" or current is None:
            return
        used = {op.tool_id for op in state.plan.operations}
        refreshed = {
            t.id for t in state.tools
            if t.id in used and t.id in current and current[t.id].calibration != t.calibration
            and _toolpath_data(current[t.id]) == _toolpath_data(t)
        }
        dirty = False
        if refreshed:
            state.tools = [current[t.id] if t.id in refreshed else t for t in state.tools]
            sheets = self.kernel.setup_sheet(orchestrator.plan_for_post(state.plan), state.tools, state.settings)
            if len(sheets) == len(state.setup):  # keep the wording of the other tools' sheets
                sheets = [new if new.tool_id in refreshed else old for old, new in zip(state.setup, sheets)]
            state.setup = sheets
            dirty = True
        if "tools-changed" in state.acknowledged:
            changed, digest = self._used_tools(job)
            if not changed or state.acknowledged_tools != digest:
                state.acknowledged = [c for c in state.acknowledged if c != "tools-changed"]
                state.acknowledged_tools = None
                dirty = True
        if dirty:
            job.save()

    def _tool_findings(self, job: Job) -> list[Finding]:
        """Calibration and offset-slot warnings for the tools the plan uses, as they are now."""
        state = job.state
        if not state.plan:
            return []
        tools = {t.id: t for t in state.tools} | (self._library() or {})
        first_use: dict[str, str] = {}
        for op in state.plan.operations:
            first_use.setdefault(op.tool_id, op.id)
        return [
            warning.model_copy(update={"op_id": op_id})
            for tool_id, op_id in first_use.items() if tool_id in tools
            for warning in tool_warnings(tools[tool_id])
        ]

    def findings(self, job: Job) -> list[Finding]:
        self._sync_tools(job)
        state = job.state
        part = job.part
        found = list(part.findings) if part else []
        found += state.review_findings
        if state.plan:
            found += state.plan.findings
        if state.validation:
            found += state.validation.findings
        found += state.audit_findings
        found += self._tool_findings(job)
        changed, _ = self._used_tools(job)
        if changed:
            found.append(Finding(
                severity="warning", code="tools-changed", source="planner",
                message=f"The tool library changed after this plan was made ({', '.join(changed)}). "
                        "Generate again to use the new data.",
            ))
        unique: dict[str, Finding] = {}
        for finding in found:
            unique.setdefault(finding.model_dump_json(), finding)
        return list(unique.values())

    def export_blockers(self, job: Job, findings: list[Finding] | None = None) -> list[str]:
        """Why this job may not be exported; empty means it may. Errors have no override."""
        state = job.state
        if state.status != "ready" or not state.programs or not state.validation:
            return ["There are no checked programs. Generate toolpaths first."]
        findings = self.findings(job) if findings is None else findings
        reasons = []
        if state.validated_sha != _programs_sha(state.programs):
            reasons.append("The programs changed after they were checked. Generate again.")
        errors = [f for f in findings if f.severity == "error"]
        if not state.validation.ok and not errors:
            reasons.append("The safety check did not pass.")
        reasons += [f"Error: {f.message}" for f in errors]
        acknowledged = set(state.acknowledged)
        reasons += [
            f"Warning not acknowledged ({f.code}): {f.message}"
            for f in findings
            if f.severity == "warning" and f.code not in acknowledged
        ]
        return reasons

    def acknowledge(self, job: Job, codes: list[str]) -> None:
        state = job.state
        if state.status not in ("analyzed", "ready"):
            raise JobError("Wait for the current run to finish before acknowledging warnings.")
        warnings = {f.code for f in self.findings(job) if f.severity == "warning"}
        accepted = [c for c in codes if c in warnings]
        state.acknowledged = sorted(set(state.acknowledged) | set(accepted))
        if "tools-changed" in accepted:
            state.acknowledged_tools = self._used_tools(job)[1]
        job.save()

    def view(self, job: Job) -> dict[str, Any]:
        state = job.state
        part = job.part
        findings = self.findings(job)
        return {
            "id": state.id,
            "filename": state.filename,
            "status": state.status,
            "error": state.error,
            "settings": state.settings.model_dump(mode="json"),
            "part": part.model_dump(mode="json", exclude={"mesh"}) if part else None,
            "review": {"ran_on": [], **state.review} if state.review else None,
            "tools": [t.model_dump(mode="json") for t in state.tools] if state.plan else None,
            "plan": state.plan.model_dump(mode="json") if state.plan else None,
            "programs": state.programs.model_dump(mode="json") if state.programs else None,
            "validation": (
                state.validation.model_dump(mode="json", exclude={"segments"}) if state.validation else None
            ),
            "setup": [s.model_dump(mode="json") for s in state.setup],
            "log": [row.model_dump(mode="json") for row in state.log],
            "findings": [f.model_dump(mode="json") for f in findings],
            "acknowledged": state.acknowledged,
            "exportable": not self.export_blockers(job, findings),
        }


def _carry_audit(
    old: Programs, new: Programs, audit: list[Finding], unchecked: list[str]
) -> tuple[list[Finding], list[str]]:
    """After a user edit (no AI): keep the audit if the G-code is identical, else say it is stale."""
    if [p.text for p in old.all()] == [p.text for p in new.all()]:
        return audit, unchecked
    pending = list(dict.fromkeys(unchecked + [
        f.message for f in audit if f.severity in ("error", "warning") and f.code != "audit-not-current"
    ]))
    findings = [orchestrator.not_audited(new.combined.name)]
    if pending:
        findings.append(Finding(
            severity="warning", code="audit-not-current", source="G-Code & Safety Auditor",
            message="The AI audit was not re-run after your edit. Earlier points not re-checked: "
                    + " | ".join(pending)[:1500],
        ))
    return findings, pending

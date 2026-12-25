"""Printable job report, text setup sheet and running-order file. All values are HTML-escaped."""

from __future__ import annotations

from collections.abc import Iterable
from html import escape
from typing import Any

from .agents.client import now_iso
from .models import AgentTask, Finding, PartModel, Plan, Program, SetupStep, Tool

_CSS = """
body{font:13px/1.4 system-ui,sans-serif;margin:24px;color:#111}
h1{font-size:20px}h2{font-size:15px;border-bottom:2px solid #333;margin-top:28px}h3{font-size:13px}
table{border-collapse:collapse;width:100%;margin:6px 0}
th,td{border:1px solid #bbb;padding:3px 6px;text-align:left;vertical-align:top}
th{background:#eee}.error{background:#fdd}.warning{background:#fff3c4}
.status{padding:8px;border:2px solid #333;font-weight:600}
@media print{body{margin:0}tr,li{page-break-inside:avoid}}
"""


_TOOL_WARNINGS = {"tool-uncalibrated", "tool-h-mismatch", "tool-d-mismatch"}


def _tool_warnings(findings: list[Finding]) -> list[str]:
    return [f.message for f in findings if f.code in _TOOL_WARNINGS]


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        value = f"{value:.4f}".rstrip("0").rstrip(".") or "0"
    return escape(str(value), quote=True)


def _table(headers: Iterable[str], rows: Iterable[tuple[str, list[Any]]]) -> str:
    """rows: (css class, cells)."""
    head = "".join(f"<th>{_text(h)}</th>" for h in headers)
    body = "".join(
        f'<tr class="{escape(css)}">' + "".join(f"<td>{_text(c)}</td>" for c in cells) + "</tr>"
        for css, cells in rows
    )
    if not body:
        return "<p>None.</p>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _size(values: tuple[float, float, float]) -> str:
    return " x ".join(f"{v:.3f}" for v in values) + " in"


def _tool_label(tools: dict[str, Tool], tool_id: str) -> str:
    tool = tools.get(tool_id)
    return f"T{tool.t} H{tool.h} D{tool.d} {tool.name}" if tool else tool_id


def _feature_rows(part: PartModel, plan: Plan | None) -> list[tuple[str, list[Any]]]:
    rows = []
    for f in part.features:
        status = "Not planned yet"
        css = ""
        if plan:
            ops = [op.id for op in plan.operations if f.id in op.feature_ids]
            reasons = [u.reason for u in plan.unmachined if u.feature_id == f.id]
            if ops:
                status = "Machined by " + ", ".join(ops)
            else:
                status = "NOT MACHINED: " + (" ".join(reasons) or "no reason recorded")
                css = "warning"
        rows.append((css, [f.id, f.label, f.kind, f.depth, f.diameter, status]))
    return rows


def _log_section(log: list[AgentTask]) -> str:
    rows = [
        ("error" if r.status == "failed" else "",
         [r.id, r.agent, r.task, r.tier, r.requested_tier, r.model or "-", r.status, f"{r.seconds:.1f}",
          r.input_tokens, r.output_tokens, f"${r.cost_usd:.4f}", r.route_reason, r.error or r.summary])
        for r in log
    ]
    totals = []
    for tier in ("sonnet", "haiku", "rules"):
        mine = [r for r in log if r.tier == tier]
        totals.append(("", [tier, len(mine), sum(r.input_tokens for r in mine),
                            sum(r.output_tokens for r in mine), f"${sum(r.cost_usd for r in mine):.4f}"]))
    totals.append(("", ["total", len(log), sum(r.input_tokens for r in log),
                        sum(r.output_tokens for r in log), f"${sum(r.cost_usd for r in log):.4f}"]))
    return (
        _table(["#", "Agent", "Task", "Ran on", "Requested", "Model", "Status", "Seconds", "Tokens in",
                "Tokens out", "Cost (est.)", "Why this tier", "Result"], rows)
        + "<h3>Totals by what ran</h3>"
        + _table(["Ran on", "Tasks", "Tokens in", "Tokens out", "Cost (est.)"], totals)
    )


def build_report(
    state: Any, part: PartModel | None, findings: list[Finding], blockers: list[str]
) -> str:
    """Self-contained HTML for a job (a JobState)."""
    tools = {t.id: t for t in state.tools}
    plan: Plan | None = state.plan
    out = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        f"<title>Job report: {_text(state.filename)}</title><style>{_CSS}</style></head><body>",
        f"<h1>Job report: {_text(state.filename)}</h1>",
        f"<p>Job {_text(state.id)}, created {_text(state.created_at)}, report made {_text(now_iso())}.</p>",
    ]
    if blockers:
        out.append("<div class='status error'>Export is blocked.<ul>"
                   + "".join(f"<li>{_text(b)}</li>" for b in blockers) + "</ul></div>")
    else:
        out.append("<div class='status'>Checks passed and warnings acknowledged. Simulate on the control "
                   "and dry run above the part before cutting.</div>")

    out.append("<h2>Part and stock</h2>")
    if part:
        settings = state.settings
        support = (
            f"Vise, {settings.grip_depth:.3f} in of grip stock under the part"
            if settings.workholding == "vise"
            else f"Board, {settings.spoilboard_thickness:.3f} in spoilboard"
        )
        out.append(_table(["Item", "Value"], [("", [k, v]) for k, v in [
            ("Part size", _size(part.size)), ("Stock to cut", _size(part.stock)),
            ("Workholding", support),
            ("STEP units", part.source_units), ("Solids", part.solids),
            ("Volume (in^3)", part.volume), *part.metadata.items(),
        ]]))
    else:
        out.append("<p>The part was not analyzed.</p>")
    if state.review:
        ran_on = ", ".join(r["model"] or r["tier"] for r in state.review.get("ran_on", []))
        out.append(f"<p>{_text(state.review.get('summary'))}</p><p>{_text(state.review.get('unit_note'))}</p>")
        if ran_on:
            out.append(f"<p>Review ran on: {_text(ran_on)}.</p>")

    out.append("<h2>Settings</h2>")
    out.append(_table(["Setting", "Value"], [("", [k, v]) for k, v in state.settings.model_dump().items()]))

    if part:
        out.append("<h2>Features</h2>")
        out.append(_table(["Id", "Feature", "Kind", "Depth", "Diameter", "Status"], _feature_rows(part, plan)))

    out.append("<h2>Operations</h2>")
    out.append(_table(
        ["Op", "Kind", "Features", "Tool", "RPM", "Feed", "Plunge", "Step-down", "Step-over", "Peck",
         "Decided by", "Rationale"],
        [("", [op.id, op.kind, ", ".join(op.feature_ids), _tool_label(tools, op.tool_id), op.params.rpm,
               op.params.feed, op.params.plunge, op.params.stepdown, op.params.stepover, op.params.peck,
               op.decided_by, op.rationale]) for op in (plan.operations if plan else [])],
    ))

    if state.programs:
        out.append("<h2>Programs</h2>")
        out.append(_table(["Program", "Kind", "Tools", "Est. minutes"], [
            ("", [p.name, kind, ", ".join(_tool_label(tools, i) for i in p.tool_ids), f"{p.est_minutes:.1f}"])
            for kind, p in [("combined", state.programs.combined)]
            + [("per tool", p) for p in state.programs.per_tool]
        ]))

    out.append("<h2>Tool setup and touch-off</h2>")
    if warnings := _tool_warnings(findings):
        out.append("<div class='status warning'>Check before starting.<ul>"
                   + "".join(f"<li>{_text(w)}</li>" for w in warnings) + "</ul></div>")
    for sheet in state.setup:
        out.append(f"<h3>{_text(sheet.title)} (T{sheet.t} H{sheet.h} D{sheet.d})</h3><ol>"
                   + "".join(f"<li>{_text(s)}</li>" for s in sheet.steps) + "</ol>")
        if sheet.warnings:
            out.append("<ul>" + "".join(f"<li><b>{_text(w)}</b></li>" for w in sheet.warnings) + "</ul>")
    if not state.setup:
        out.append("<p>None.</p>")

    out.append("<h2>Safety checks</h2>")
    checks = state.validation.checks if state.validation else []
    out.append(_table(["Check", "Result", "Detail"], [
        ("" if c.passed else "warning", [c.name, "passed" if c.passed else "NOT PASSED", c.detail])
        for c in checks
    ]))

    out.append("<h2>Findings</h2>")
    acknowledged = set(state.acknowledged)
    out.append(_table(["Severity", "Code", "From", "Where", "Message", "Acknowledged"], [
        (f.severity, [f.severity, f.code, f.source,
                      " ".join(str(x) for x in (f.program, f.line and f"line {f.line}", f.op_id, f.feature_id) if x),
                      f.message, "yes" if f.severity == "warning" and f.code in acknowledged else ""])
        for f in findings
    ]))

    if state.validation and state.validation.stats:
        out.append("<h2>Statistics</h2>")
        out.append(_table(["Statistic", "Value"], [("", [k, v]) for k, v in state.validation.stats.items()]))

    out.append("<h2>Agent execution log</h2>")
    out.append("<p>'rules' means no model was called for that result. Costs are estimates.</p>")
    out.append(_log_section(state.log))
    out.append("</body></html>")
    return "".join(out)


def setup_sheet_text(filename: str, setup: list[SetupStep], findings: list[Finding]) -> str:
    lines = [f"TOOL SETUP AND TOUCH-OFF SHEET: {filename}", ""]
    if warnings := _tool_warnings(findings):
        lines += ["CHECK BEFORE STARTING:", *(f"  - {w}" for w in warnings), ""]
    for sheet in setup:
        lines.append(f"{sheet.title}  (T{sheet.t} H{sheet.h} D{sheet.d})")
        lines += [f"  {i}. {step}" for i, step in enumerate(sheet.steps, 1)]
        lines += [f"  WARNING: {w}" for w in sheet.warnings]
        lines.append("")
    return "\n".join(lines) + "\n"


def order_text(filename: str, programs: list[Program], names: list[str], tools: list[Tool]) -> str:
    """The running sequence of the per-tool programs. `names` are the file names in the zip."""
    by_id = {t.id: t for t in tools}
    lines = [
        f"RUNNING ORDER: {filename}",
        "Run these files in this order, one tool each. Do not skip or reorder them.",
        "Install and touch off the tool named before starting each file.",
        "",
    ]
    for i, (program, name) in enumerate(zip(programs, names), 1):
        used = ", ".join(_tool_label(by_id, t) for t in program.tool_ids)
        lines.append(f"{i}. {name}: {used} (about {program.est_minutes:.1f} min)")
    return "\n".join(lines) + "\n"

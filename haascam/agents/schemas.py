"""Structured-output schemas for the agents.

Every field is required (nullable where optional) and there are no numeric constraints:
feature and tool ids, limits and ranges are all checked in code, never trusted from the model.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Confidence = Literal["high", "medium", "low"]
SeverityOut = Literal["error", "warning", "info"]
Advisory = Literal["warning", "info"]
OpKind = Literal[
    "face", "spot", "drill", "bore", "pocket", "pocket_rest", "contour", "chamfer", "surface"
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MetadataSummary(_Strict):
    summary: str
    unit_note: str
    confidence: Confidence


class Reclassification(_Strict):
    feature_id: str
    new_kind: Literal["pocket", "step", "chamfer", "surface", "unreachable"]
    reason: str


class ReviewNote(_Strict):
    severity: Advisory
    message: str
    feature_id: str | None


class GeometryReview(_Strict):
    summary: str
    reclassifications: list[Reclassification]
    notes: list[ReviewNote]
    confidence: Confidence


class StrategyOperation(_Strict):
    kind: OpKind
    feature_ids: list[str]
    tool_id: str
    rpm: int
    feed: float
    plunge: float
    stepdown: float
    stepover: float
    peck: float | None
    rationale: str


class CannotMachine(_Strict):
    feature_id: str
    reason: str


class StrategyPlan(_Strict):
    operations: list[StrategyOperation]
    cannot_machine: list[CannotMachine]
    notes: str


class AuditFinding(_Strict):
    severity: SeverityOut
    line: int | None
    message: str


class Patch(_Strict):
    op_id: str
    tool_id: str | None
    rpm: int | None
    feed: float | None
    plunge: float | None
    stepdown: float | None
    stepover: float | None
    peck: float | None
    reason: str


class AuditReport(_Strict):
    verdict: Literal["pass", "pass_with_warnings", "fail"]
    summary: str
    findings: list[AuditFinding]
    patches: list[Patch]


class Resolution(_Strict):
    summary: str
    patches: list[Patch]
    operation_order: list[str]  # op ids; empty means keep the current order
    cannot_fix: list[str]


class SyntaxIssue(_Strict):
    severity: Advisory
    line: int | None
    message: str


class SyntaxReview(_Strict):
    summary: str
    issues: list[SyntaxIssue]
    confidence: Confidence


class SheetRewrite(_Strict):
    tool_id: str
    title: str
    steps: list[str]


class SetupWording(_Strict):
    sheets: list[SheetRewrite]
    confidence: Confidence


class OperatorAnswer(_Strict):
    answer: str
    confidence: Confidence

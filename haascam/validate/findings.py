"""Finding collection: one finding per (code, program, line), capped per code."""

from __future__ import annotations

from ..models import CheckResult, Finding, Severity

MAX_PER_CODE = 10

# Every check is reported, passed or not. The last four are extra checks of this gate,
# the others are the contract (DESIGN.md section 5 and later additions).
CHECK_NAMES = (
    "safe-start",
    "units",
    "work-offset",
    "tool-length",
    "spindle-range",
    "spindle-on",
    "feed-range",
    "travel",
    "outside-stock",
    "z-floor",
    "rapid-in-stock",
    "gouge",
    "leftover",
    "stepdown",
    "plunge",
    "loose-slug",
    "holder",
    "z-stack",
    "z-reach",
    "manual-change",
    "peck",
    "tabs",
    "outline-not-cut",
    "end-block",
    "comments",
    "no-coolant",
    "syntax",
    "arc",
    "drill-sidecut",
    "program-content",
)


class Findings:
    def __init__(self) -> None:
        self._items: list[Finding] = []
        self._seen: set[tuple] = set()
        self._count: dict[tuple[str, str], int] = {}

    def add(
        self,
        code: str,
        message: str,
        line: int | None = None,
        program: str | None = None,
        severity: Severity = "error",
        key: object = None,
    ) -> None:
        identity = (code, severity, program, line, key if key is not None else (message if line is None else None))
        if identity in self._seen:
            return
        self._seen.add(identity)
        group = (code, severity)
        self._count[group] = self._count.get(group, 0) + 1
        if self._count[group] <= MAX_PER_CODE:
            self._items.append(
                Finding(severity=severity, code=code, message=message, source="validator",
                        line=line, program=program)
            )

    def result(self) -> list[Finding]:
        items = list(self._items)
        for (code, severity), count in self._count.items():
            if count > MAX_PER_CODE:
                items.append(
                    Finding(
                        severity=severity,
                        code=code,
                        message=(
                            f"{count - MAX_PER_CODE} more '{code}' {severity}s like these are not listed. "
                            "Fix the ones shown and check again."
                        ),
                        source="validator",
                    )
                )
        return items

    def checks(self, details: dict[str, str], extra: tuple[str, ...] = ()) -> list[CheckResult]:
        results = []
        for name in (*CHECK_NAMES, *extra):
            errors = self._count.get((name, "error"), 0)
            warnings = self._count.get((name, "warning"), 0)
            if errors or warnings:
                first = next(f for f in self._items if f.code == name and f.severity != "info")
                where = f" (line {first.line})" if first.line else ""
                detail = f"{errors} error(s), {warnings} warning(s). First{where}: {first.message}"
            else:
                detail = details.get(name, "No problems found.")
            results.append(CheckResult(name=name, passed=not (errors or warnings), detail=detail))
        return results

"""Attach operation ids to findings from comments such as (OP30 POCKET P1).

A label for the UI only. It runs after all checks, so it can never pass or relax one, and a
missing or unusual comment is simply ignored.
"""

from __future__ import annotations

import re
from bisect import bisect_left

from ..models import Finding, Program

_COMMENT = re.compile(r"\(([^()]*)\)")
_OPERATION = re.compile(r"\s*(OP[0-9]+)(?![A-Z0-9])(.*)")
_FEATURE = re.compile(r"(?<![A-Z0-9])(?!OP[0-9])[A-Z]{1,2}[0-9]+(?![A-Z0-9])")
_INSTALL = re.compile(r"\bINSTALL T[0-9]")
_TOOL_CHANGE = re.compile(r"(?<![A-Z])M0?6(?![0-9])")
_CUTTING = re.compile(r"(?<![A-Z])G(?:0?[123]|81|83)(?![0-9])")


def _spans(text: str) -> tuple[list[int], list[tuple[str | None, str | None]]]:
    """Line numbers where the label changes, and the (op_id, feature_id) from there on.

    A tool change ends a label once that label has cut something. A comment that heads the
    tool change block of its own operation therefore keeps applying through it.
    """
    starts: list[int] = []
    labels: list[tuple[str | None, str | None]] = []
    used = False
    for number, line in enumerate(text.split("\n"), start=1):
        comments = _COMMENT.findall(line)
        code = _COMMENT.sub(" ", line)
        label = None
        if used and (_TOOL_CHANGE.search(code) or any(map(_INSTALL.search, comments))):
            label = (None, None)
            used = False
        for match in filter(None, map(_OPERATION.match, comments)):
            features = _FEATURE.findall(match[2])
            label = (match[1], features[0] if len(features) == 1 else None)
            used = False
        if label is not None:
            starts.append(number)
            labels.append(label)
        if _CUTTING.search(code):
            used = True
    return starts, labels


def label_findings(findings: list[Finding], programs: list[Program]) -> None:
    spans = {program.name: _spans(program.text) for program in programs}
    for finding in findings:
        if finding.line is None or finding.program not in spans:
            continue
        starts, labels = spans[finding.program]
        index = bisect_left(starts, finding.line) - 1  # a label applies to the lines after it
        if index >= 0:
            finding.op_id, finding.feature_id = labels[index]

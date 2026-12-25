"""Strict tokenizer for the Haas subset the validator accepts.

Anything that is not understood becomes an error finding.
"""

from __future__ import annotations

import re

from .findings import Findings

G_CODES = frozenset({0, 1, 2, 3, 17, 20, 21, 40, 43, 49, 53, 54, 80, 81, 83, 90, 94, 98})
M_CODES = frozenset({0, 3, 5, 6, 30})
COOLANT_M_CODES = frozenset({7, 8, 13, 14, 88})
MOTION_CODES = frozenset({0, 1, 2, 3, 81, 83})

DECIMAL_LETTERS = frozenset("XYZIJRQF")  # a decimal point is mandatory
INTEGER_LETTERS = frozenset("ONTSH")  # plain unsigned integers
COMMENT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .-/+=:,#")
MAX_COMMENT = 60
MAX_NUMBER = 100000.0

_WORD = re.compile(r"([A-Z])([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))")
_SPACE = re.compile(r"[ \t]*")


class Block:
    __slots__ = ("line", "words", "gcodes", "mcodes", "comments", "percent")

    def __init__(self, line: int) -> None:
        self.line = line
        self.words: dict[str, float] = {}
        self.gcodes: list[int] = []
        self.mcodes: list[int] = []
        self.comments: list[str] = []
        self.percent = False

    @property
    def empty(self) -> bool:
        return not (self.words or self.gcodes or self.mcodes or self.percent)


def _strip_comments(text: str, block: Block, findings: Findings, program: str) -> str:
    code: list[str] = []
    comment: list[str] | None = None

    def bad(message: str) -> None:
        findings.add("comments", message, block.line, program)

    for ch in text:
        if ch == "(":
            if comment is not None:
                bad("Nested parentheses in a comment. Haas comments cannot be nested; remove the inner pair.")
            else:
                comment = []
        elif ch == ")":
            if comment is None:
                bad("')' without a matching '('. Fix the comment.")
            else:
                body = "".join(comment)
                wrong = sorted({c for c in body if c not in COMMENT_CHARS})
                if wrong:
                    bad(f"Comment contains characters that are not allowed: {''.join(wrong)!r}. "
                        "Use upper-case ASCII letters, digits, space and .-/+=:,# only.")
                if len(body) > MAX_COMMENT:
                    bad(f"Comment is {len(body)} characters long, the limit is {MAX_COMMENT}. Shorten it.")
                block.comments.append(body)
                comment = None
                code.append(" ")
        elif comment is None:
            code.append(ch)
        else:
            comment.append(ch)
    if comment is not None:
        bad("Comment is never closed with ')'. Close it or remove it.")
    return "".join(code)


def parse_line(text: str, line: int, findings: Findings, program: str) -> Block:
    block = Block(line)

    def bad(message: str, code: str = "syntax") -> None:
        findings.add(code, message, line, program, key=message)

    if "(" in text or ")" in text:
        text = _strip_comments(text, block, findings, program)
    text = text.strip(" \t")
    if not text:
        return block
    if text == "%":
        block.percent = True
        return block

    pos, end = 0, len(text)
    while pos < end:
        match = _WORD.match(text, pos)
        if match is None:
            rest = text[pos:].split(None, 1)
            bad(f"Cannot read '{rest[0][:20]}'. Only upper-case words from the supported Haas subset are allowed.")
            pos = end if len(rest) == 1 else len(text) - len(rest[1])
            continue
        pos = _SPACE.match(text, match.end()).end()
        letter, number = match.group(1), match.group(2)
        value = float(number)
        if not abs(value) <= MAX_NUMBER:
            bad(f"{letter} value is absurdly large. Fix the number.")
            continue
        if letter == "G" or letter == "M" or letter in INTEGER_LETTERS:
            if not number.isdigit():
                bad(f"{letter}{number} must be a whole number without sign or decimal point.")
                continue
            code = int(number)
            if letter == "G":
                if code not in G_CODES:
                    bad(f"G{number} is not in the supported Haas subset. Remove it.")
                    continue
                block.gcodes.append(code)
                continue
            if letter == "M":
                if code in COOLANT_M_CODES:
                    bad(f"M{number} turns on coolant. The Desktop Mill has none; remove it.", "no-coolant")
                    continue
                if code not in M_CODES:
                    bad(f"M{number} is not in the supported Haas subset. Remove it.")
                    continue
                block.mcodes.append(code)
                continue
        elif letter in DECIMAL_LETTERS:
            if "." not in number:
                bad(f"{letter}{number} has no decimal point, so the control may read it differently. "
                    f"Write {letter}{number}.")
        else:
            bad(f"Word '{letter}{number}' is not in the supported Haas subset. Remove it.")
            continue
        if letter in block.words:
            bad(f"{letter} appears twice on one line. Keep one.")
        block.words[letter] = value

    if len(block.mcodes) > 1:
        bad("More than one M code on a line. Haas allows one; split the line.")
    motion = [g for g in block.gcodes if g in MOTION_CODES]
    if len(motion) > 1:
        bad("Two motion codes on one line. Split the line.")
    if 80 in block.gcodes and (81 in motion or 83 in motion):
        bad("G80 and a canned cycle on the same line. Split the line.")
    for first, second in ((20, 21), (43, 49), (53, 54)):
        if first in block.gcodes and second in block.gcodes:
            bad(f"G{first} and G{second} contradict each other on one line.")
    return block

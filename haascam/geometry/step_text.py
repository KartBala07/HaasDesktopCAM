"""Header metadata and declared length unit, read from the STEP text itself.

OCC converts everything to millimetres, so the unit the file declares has to be read here.
The text is untrusted: every string that leaves this module is sanitised and capped.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_TEXT = 200

# One statement up to its ";". Strings and comments may contain ";". Possessive quantifiers
# keep an unterminated string or comment from causing backtracking.
_STATEMENT = re.compile(r"(?:[^;'/]++|'[^']*+'|/\*.*?\*/|/(?!\*))*+;", re.S)
_COMMENT = re.compile(r"('[^']*+')|/\*.*?\*/", re.S)
_TOKEN = re.compile(r"'((?:[^']|'')*+)'|([(),])|([^\s'(),]++)", re.S)
_LENGTH_UNIT = re.compile(r"\bLENGTH_UNIT\s*\(")
_CONVERSION = re.compile(r"\bCONVERSION_BASED_UNIT\s*\(\s*'([^']*+)'")
_SI_METRE = re.compile(r"\bSI_UNIT\s*\(\s*(\$|\.\w+\.)\s*,\s*\.METRE\.\s*\)")
_ENTITY = re.compile(r"\s*#(\d+)\s*=\s*(.*?)\s*;\s*$", re.S)

_SI_PREFIX = {"$": "m", ".MILLI.": "mm", ".CENTI.": "cm", ".DECI.": "dm", ".MICRO.": "um"}
_CONVERSION_NAMES = {
    "INCH": "inch", "IN": "inch", "FOOT": "ft", "FT": "ft", "MIL": "mil", "THOU": "mil",
    "MILLIMETRE": "mm", "MILLIMETER": "mm", "MM": "mm",
}


def sanitize(text: str) -> str:
    """Drop control and other non-printable characters and cap the length."""
    cleaned = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(cleaned.split())[:MAX_TEXT]


def _decode(text: str) -> str:
    """ISO 10303-21 string escapes."""

    def hex_run(match: re.Match, width: int) -> str:
        digits = match.group(1)
        chars = []
        for i in range(0, len(digits) - width + 1, width):
            code = int(digits[i : i + width], 16)
            chars.append(chr(code) if code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "?")
        return "".join(chars)

    text = text.replace("''", "'")
    text = re.sub(r"\\X2\\([0-9A-Fa-f]*+)\\X0\\", lambda m: hex_run(m, 4), text)
    text = re.sub(r"\\X4\\([0-9A-Fa-f]*+)\\X0\\", lambda m: hex_run(m, 8), text)
    text = re.sub(r"\\X\\([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r"\\S\\(.)", lambda m: chr((ord(m.group(1)) + 128) % 256), text)
    return text.replace("\\\\", "\\")


def _statements(text: str) -> Iterator[str]:
    position = 0
    while match := _STATEMENT.match(text, position):
        position = match.end()
        yield match.group(0)


def _arguments(statement: str) -> list:
    """The parenthesised argument list of a simple record as nested lists of strings."""
    stack: list[list] = [[]]
    for match in _TOKEN.finditer(statement):
        string, punct, word = match.groups()
        if punct == "(":
            child: list = []
            stack[-1].append(child)
            stack.append(child)
        elif punct == ")":
            if len(stack) > 1:
                stack.pop()
        elif punct is None:
            stack[-1].append(_decode(string) if string is not None else word)
    return next((item for item in stack[0] if isinstance(item, list)), [])


def _flatten(value) -> str:
    if isinstance(value, list):
        return ", ".join(filter(None, (_flatten(v) for v in value)))
    return "" if value in ("$", "*") else value.strip()


def _strip_comments(statement: str) -> str:
    return _COMMENT.sub(lambda m: m.group(1) or " ", statement)


def parse_step_text(text: str) -> tuple[str, dict[str, str]]:
    """(declared length unit, metadata). Unit is "unknown" when the file does not say."""
    metadata: dict[str, str] = {}
    conversions: dict[str, str] = {}  # entity id -> unit, CONVERSION_BASED_UNIT
    si_units: dict[str, str] = {}  # entity id -> unit, SI_UNIT
    context_refs: list[str] = []

    def put(key: str, value) -> None:
        cleaned = sanitize(_flatten(value))
        if cleaned and key not in metadata:
            metadata[key] = cleaned

    for raw in _statements(text):
        if not any(k in raw for k in ("FILE_", "LENGTH_UNIT", "GLOBAL_UNIT", "PRODUCT")):
            continue
        statement = _strip_comments(raw)
        head = statement.lstrip()
        if head.startswith("FILE_DESCRIPTION"):
            args = _arguments(statement)
            if args:
                put("description", args[0])
        elif head.startswith("FILE_NAME"):
            keys = ("file_name", "time_stamp", "author", "organization", "preprocessor",
                    "originating_system")
            for key, value in zip(keys, _arguments(statement)):
                put(key, value)
        elif head.startswith("FILE_SCHEMA"):
            put("schema", _arguments(statement))
        elif entity := _ENTITY.match(statement):
            number, body = entity.groups()
            if re.match(r"PRODUCT\s*\(", body):
                for value in reversed(_arguments(body)[:2]):  # (id, name): prefer the name
                    put("product", value)
            elif "GLOBAL_UNIT_ASSIGNED_CONTEXT" in body:
                match = re.search(r"GLOBAL_UNIT_ASSIGNED_CONTEXT\s*\(\s*\(([^)]*+)\)", body)
                if match:
                    context_refs += re.findall(r"#(\d+)", match.group(1))
            elif _LENGTH_UNIT.search(body):
                if match := _CONVERSION.search(body):
                    name = match.group(1).strip().upper()
                    conversions[number] = _CONVERSION_NAMES.get(name, sanitize(name.lower()) or "unknown")
                elif match := _SI_METRE.search(body):
                    si_units[number] = _SI_PREFIX.get(match.group(1), "unknown")

    units = {**si_units, **conversions}
    used = sorted({units[r] for r in context_refs if r in units})
    if not used:  # no usable context: a conversion unit is defined on top of an SI one
        used = sorted(set(conversions.values()) or set(si_units.values()))
    if not used:
        unit = "unknown"
    elif len(used) == 1:
        unit = used[0]
    else:
        unit = sanitize(f"mixed ({', '.join(used)})")
    return unit, metadata

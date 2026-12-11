"""Semantic versions and version ranges, without extra packages.

A range is one or more comparisons joined by spaces (all must hold), for example
">=2.0 <3", "2.x", "^2.1", "~2.1.3", "*" or a plain version (that version or newer in
the same major, so "2" means ">=2.0 <3").
"""

from __future__ import annotations

import re

_V = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_OP = re.compile(r"^(>=|<=|>|<|==|=|\^|~)?\s*(.+)$")


def parse(v: str) -> tuple[int, int, int]:
    m = _V.match(str(v).strip())
    if not m:
        raise ValueError(f"not a version: {v!r}")
    return tuple(int(x or 0) for x in m.groups())  # type: ignore[return-value]


def is_version(v: str) -> bool:
    try:
        parse(v)
        return True
    except ValueError:
        return False


def _cmp(a: tuple, op: str, b: tuple) -> bool:
    return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": a == b, "=": a == b}[op]


def satisfies(version: str, spec: str) -> bool:
    """True when version is inside the range spec."""
    v = parse(version)
    spec = str(spec or "*").strip()
    if spec in ("*", "", "any"):
        return True
    for part in spec.split():
        part = part.strip(",")
        if not part:
            continue
        if part.lower().endswith((".x", ".*")):
            base = part[:-2]
            nums = [int(x) for x in base.split(".")]
            if tuple(v[:len(nums)]) != tuple(nums):
                return False
            continue
        m = _OP.match(part)
        if not m:
            raise ValueError(f"bad version range: {spec!r}")
        op, rest = m.group(1) or "", m.group(2)
        b = parse(rest)
        if op == "^":
            if not (v >= b and v[0] == b[0]):
                return False
        elif op == "~":
            if not (v >= b and v[:2] == b[:2]):
                return False
        elif op == "":
            # a bare version: that version or newer within the same major
            if not (v >= b and v[0] == b[0]):
                return False
        elif not _cmp(v, op, b):
            return False
    return True


def newest(versions: list[str]) -> str | None:
    ok = [v for v in versions if is_version(v)]
    return max(ok, key=parse) if ok else None

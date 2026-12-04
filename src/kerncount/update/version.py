"""Strict release versions: ``X.Y.Z`` (three non-negative integers, no leading zeros, optional ``v``).

Anything else (``0.5.0rc1``, ``0.5.0+dev.abc``, ``0.5``) is not a release and never compares as newer.
Integer tuples, not ``packaging`` (keeps the GUI import path stdlib-only).
"""
from __future__ import annotations

import re
from pathlib import Path

_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


def parse(text) -> tuple[int, int, int] | None:
    """(X, Y, Z) for a strict release version or tag (``v0.5.0``); None otherwise."""
    if not isinstance(text, str):
        return None
    s = text[1:] if text.startswith("v") else text
    m = _RE.fullmatch(s)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def is_release(text) -> bool:
    return parse(text) is not None


def is_valid(text) -> bool:
    """A strict ``X.Y.Z`` without ``v``: the form used for folder names and JSON fields."""
    return isinstance(text, str) and not text.startswith("v") and parse(text) is not None


def compare(a, b) -> int | None:
    """-1 / 0 / 1 when both are releases; None when either is not (not comparable)."""
    pa, pb = parse(a), parse(b)
    if pa is None or pb is None:
        return None
    return (pa > pb) - (pa < pb)


def is_newer(candidate, installed) -> bool:
    """True only when both are releases and candidate > installed."""
    return compare(candidate, installed) == 1


def sort_key(text):
    """For sorting a mix: releases by number, everything else first."""
    p = parse(text)
    return (1, p) if p else (0, (0, 0, 0))


def running_version() -> str:
    import kerncount

    return str(getattr(kerncount, "__version__", "0+unknown"))


def is_dev_build(version: str | None = None) -> bool:
    """A development build: the version isn't a strict release, or the code runs from a git checkout / an editable
    install (a ``.git`` next to ``src/``). Dev builds count as 'may change results' and get no auto-update."""
    v = running_version() if version is None else version
    if not is_release(v) or v.startswith("v"):
        return True
    if version is not None:
        return False
    import kerncount

    pkg = Path(getattr(kerncount, "__file__", "") or ".").resolve().parent
    return any((p / ".git").exists() for p in pkg.parents[:3])

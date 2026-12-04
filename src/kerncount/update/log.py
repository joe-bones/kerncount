"""``<home>/update.log``: append-only, one line per event (Contracts):

    ISO-time<TAB>actor(launcher|gui)<TAB>event<TAB>detail

Time is UTC, RFC 3339 with ``Z`` (what Go's ``time.RFC3339`` prints). Tabs and line breaks inside fields are
replaced by spaces so every event stays one parseable line. Logging never raises.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import paths

LOG_NAME = "update.log"
ACTORS = ("launcher", "gui")
_WS = re.compile("[\t\r\n\x00-\x08\x0b\x0c\x0e-\x1f\x85\u2028\u2029]+")  # = Go launcher
MAX_DETAIL = 2000


def _clean(s) -> str:
    return _WS.sub(" ", str(s)).strip()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_line(event: str, detail: str = "", actor: str = "gui", when: str | None = None) -> str:
    if actor not in ACTORS:
        raise ValueError(f"actor must be one of {ACTORS}")
    detail = _clean(detail)
    if len(detail) > MAX_DETAIL:
        detail = detail[:MAX_DETAIL] + "..."
    return f"{when or now_iso()}\t{actor}\t{_clean(event) or '-'}\t{detail}\n"


def log_path(home: Path | None = None) -> Path:
    return Path(home or paths.home_dir()) / LOG_NAME


def log_event(event: str, detail: str = "", home: Path | None = None, actor: str = "gui") -> None:
    """Append one line. One ``write`` on an O_APPEND file, so lines from the launcher and the GUI don't interleave."""
    try:
        line = format_line(event, detail, actor).encode("utf-8", "replace")
        p = log_path(home)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass


def parse_line(line: str) -> dict | None:
    parts = line.rstrip("\r\n").split("\t", 3)
    if len(parts) != 4:
        return None
    return {"time": parts[0], "actor": parts[1], "event": parts[2], "detail": parts[3]}


def tail(n: int = 200, home: Path | None = None) -> list[dict]:
    """The last n well-formed entries (malformed lines, e.g. a torn write, are skipped)."""
    try:
        with open(log_path(home), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 256 * 1024))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = [e for e in (parse_line(x) for x in text.splitlines()) if e]
    return out[-n:]



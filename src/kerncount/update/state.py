"""``state.json``, ``prepare.json`` and ``READY.json`` (Contracts).

state.json  ``{"schema": "kerncount.state/1", "current", "pending", "old", "legacy"}`` in <home>. The launcher owns
            current/old/legacy; this module (the GUI) only ever changes ``pending`` and writes the other fields back
            as read. Unknown fields are preserved.
prepare.json ``{"schema": "kerncount.prepare/1", "attempts": {v: n}, "refresh": {v: bool}, "declined": [v]}``
            (GUI only): retry budget (D12), ``--refresh`` for the next attempt, releases the user said "Not now" to.

Every write: under the OS lock ``<home>/state.lock``, the existing file (if it is valid) is copied to ``.bak``, the new
content goes to ``.tmp``, is fsynced and ``os.replace``d (5 x 200 ms retries on Windows). Readers fall back to ``.bak``,
then (state.json only) rebuild from ``<envs>/*/READY.json``: highest READY version = current (D3).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import log, paths
from ._fs import FileLock, read_json, write_bytes_atomic, write_json_atomic
from .version import is_valid, parse, sort_key

STATE_SCHEMA = "kerncount.state/1"
PREPARE_SCHEMA = "kerncount.prepare/1"
READY_SCHEMA = "kerncount.ready/1"
STATE_NAME, PREPARE_NAME, LOCK_NAME, READY_NAME = "state.json", "prepare.json", "state.lock", "READY.json"
MAX_ATTEMPTS = 3  # D12


class StateError(RuntimeError):
    pass


def lock(home: Path | None = None, timeout: float = 30.0) -> FileLock:
    """The lock shared with the launcher (``<home>/state.lock``)."""
    return FileLock(Path(home or paths.home_dir()) / LOCK_NAME, timeout=timeout)


# ---------------------------------------------------------------- READY.json

def read_ready(folder: Path) -> dict | None:
    """The folder's READY.json when it is valid and names the folder's own version, and the venv's interpreter exists;
    else None (= not ready). Same rule as the Go launcher (tests/fixtures/update-contract/ready.json)."""
    folder = Path(folder)
    r = read_json(folder / READY_NAME)
    if not r or r.get("schema") != READY_SCHEMA or r.get("version") != folder.name or not is_valid(folder.name):
        return None
    st = r.get("selftest")
    if not isinstance(st, dict) or not _is_int(st.get("classical_count")):
        return None
    if "stardist" in st and not (st["stardist"] is None or isinstance(st["stardist"], bool)):
        return None
    if not _is_int(r.get("files_checked")):
        return None
    if not paths.venv_python(folder).is_file():
        return None
    return r


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def version_folders(envs: Path | None = None) -> list[tuple[str, Path, dict | None]]:
    """(version, folder, READY dict or None) for every X.Y.Z-named folder in <envs>, oldest first."""
    envs = Path(envs or paths.envs_dir())
    try:
        entries = [p for p in envs.iterdir() if is_valid(p.name) and p.is_dir() and not p.is_symlink()]
    except OSError:
        return []
    entries.sort(key=lambda p: sort_key(p.name))
    return [(p.name, p, read_ready(p)) for p in entries]


def ready_versions(envs: Path | None = None) -> list[str]:
    return [v for v, _, r in version_folders(envs) if r is not None]


# ---------------------------------------------------------------- state.json

@dataclass
class State:
    current: str | None = None
    pending: str | None = None
    old: str | None = None
    legacy: str | None = None
    extra: dict = field(default_factory=dict)  # unknown fields, written back unchanged
    source: str = "state"  # "state" | "bak" | "reconstructed" | "empty"

    def to_json(self) -> dict:
        return {**self.extra, "schema": STATE_SCHEMA, "current": self.current, "pending": self.pending,
                "old": self.old, "legacy": self.legacy}


def _parse_state(d: dict | None) -> State | None:
    if not d or d.get("schema") != STATE_SCHEMA:
        return None
    for k in ("current", "pending", "old"):
        if d.get(k) is not None and not is_valid(d.get(k)):
            return None
    if d.get("legacy") is not None and not isinstance(d.get("legacy"), str):
        return None
    extra = {k: v for k, v in d.items() if k not in ("schema", "current", "pending", "old", "legacy")}
    return State(d.get("current"), d.get("pending"), d.get("old"), d.get("legacy"), extra)


def reconstruct(envs: Path | None = None) -> State:
    """State rebuilt from version folders (D3): the highest folder with a valid READY.json is current."""
    ready = ready_versions(envs)
    return State(current=ready[-1] if ready else None, source="reconstructed" if ready else "empty")


def read_state(home: Path | None = None, envs: Path | None = None) -> State:
    """state.json, else state.json.bak, else reconstruction. Never raises; `.source` says which was used."""
    home = Path(home or paths.home_dir())
    envs = Path(envs or paths.envs_dir(home))
    for name, src in ((STATE_NAME, "state"), (STATE_NAME + ".bak", "bak")):
        st = _parse_state(read_json(home / name))
        if st is not None:
            st.source = src
            if src == "bak" and (not st.current or read_ready(envs / st.current) is None):
                # .bak is one write behind (after a first install it still says current: null): without a usable
                # current, take it from the version folders as reconstruction does (= the Go launcher's readState)
                st.current = reconstruct(envs).current or st.current
            return st
    return reconstruct(envs)


def _backup_and_write(path: Path, obj: dict, parse_fn) -> None:
    """Contracts write: keep the existing file as .bak (only if it is valid: a garbage file must not replace the last
    good backup), then .tmp + fsync + replace."""
    try:
        old = path.read_bytes()
    except OSError:
        old = None
    if old is not None:
        import json

        try:
            ok = parse_fn(json.loads(old.decode("utf-8"))) is not None
        except (ValueError, UnicodeDecodeError, RecursionError):
            ok = False
        if ok:
            write_bytes_atomic(path.with_name(path.name + ".bak"), old, path.with_name(path.name + ".bak.tmp"))
    write_json_atomic(path, obj, path.with_name(path.name + ".tmp"))


def write_state(st: State, home: Path | None = None) -> None:
    """Low-level write (caller holds lock()). The GUI must only change `pending` - use set_pending()."""
    home = Path(home or paths.home_dir())
    home.mkdir(parents=True, exist_ok=True)
    _backup_and_write(home / STATE_NAME, st.to_json(), lambda d: _parse_state(d if isinstance(d, dict) else None))


def set_pending(version: str | None, home: Path | None = None, envs: Path | None = None) -> State:
    """Mark a READY version as pending (or clear it with None). Re-reads state under the lock and changes nothing
    but `pending`. Raises StateError if the version folder isn't READY or is already current."""
    home = Path(home or paths.home_dir())
    envs = Path(envs or paths.envs_dir(home))
    with lock(home):
        st = read_state(home, envs)
        if version is not None:
            if not is_valid(version):
                raise StateError(f"{version!r} is not a version")
            if read_ready(envs / version) is None:
                raise StateError(f"version folder {version} is not ready")
            if version == st.current:
                raise StateError(f"{version} is already the current version")
        if st.pending == version and st.source == "state":
            return st
        before = st.pending
        st.pending = version
        write_state(st, home)
        st.source = "state"
    log.log_event("pending", f"{before} -> {version}" + ("" if st.current else " (no current)"), home)
    return st


def protected_versions(st: State) -> set[str]:
    return {v for v in (st.current, st.pending, st.old) if v}


# ---------------------------------------------------------------- prepare.json

@dataclass
class PrepareState:
    attempts: dict = field(default_factory=dict)
    refresh: dict = field(default_factory=dict)
    declined: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {**self.extra, "schema": PREPARE_SCHEMA, "attempts": self.attempts, "refresh": self.refresh,
                "declined": self.declined}

    def attempts_left(self, version: str) -> int:
        return max(0, MAX_ATTEMPTS - self.attempts.get(version, 0))


def _parse_prepare(d) -> PrepareState | None:
    if not isinstance(d, dict) or d.get("schema") != PREPARE_SCHEMA:
        return None
    a, r, dec = d.get("attempts", {}), d.get("refresh", {}), d.get("declined", [])
    if not isinstance(a, dict) or not isinstance(r, dict) or not isinstance(dec, list):
        return None
    # individual bad entries are dropped; the file as a whole stays usable
    attempts = {k: v for k, v in a.items() if is_valid(k) and isinstance(v, int) and not isinstance(v, bool)
                and 0 <= v < 1000}
    refresh = {k: v for k, v in r.items() if is_valid(k) and isinstance(v, bool)}
    declined = sorted({v for v in dec if is_valid(v)}, key=parse)
    extra = {k: v for k, v in d.items() if k not in ("schema", "attempts", "refresh", "declined")}
    return PrepareState(attempts, refresh, declined, extra)


def read_prepare(home: Path | None = None) -> PrepareState:
    home = Path(home or paths.home_dir())
    for name in (PREPARE_NAME, PREPARE_NAME + ".bak"):
        p = _parse_prepare(read_json(home / name))
        if p is not None:
            return p
    return PrepareState()


def update_prepare(fn, home: Path | None = None) -> PrepareState:
    """Read-modify-write prepare.json under the lock: fn(PrepareState) mutates it."""
    home = Path(home or paths.home_dir())
    with lock(home):
        p = read_prepare(home)
        fn(p)
        home.mkdir(parents=True, exist_ok=True)
        _backup_and_write(home / PREPARE_NAME, p.to_json(), _parse_prepare)
    return p


def record_attempt(version: str, home: Path | None = None) -> int:
    """Count one attempt (before it starts, so a crash counts too). Returns attempts used."""
    return update_prepare(lambda p: p.attempts.__setitem__(version, p.attempts.get(version, 0) + 1),
                          home).attempts[version]


def undo_attempt(version: str, home: Path | None = None) -> None:
    """A user cancel doesn't use up the budget."""
    def fn(p):
        n = p.attempts.get(version, 0) - 1
        if n > 0:
            p.attempts[version] = n
        else:
            p.attempts.pop(version, None)
    update_prepare(fn, home)


def reset_budget(version: str, home: Path | None = None) -> None:
    """"Try again" (D12): a fresh budget of MAX_ATTEMPTS. The refresh flag stays (a damaged cache is still damaged)."""
    update_prepare(lambda p: p.attempts.pop(version, None), home)


def set_refresh(version: str, on: bool, home: Path | None = None) -> None:
    def fn(p):
        if on:
            p.refresh[version] = True
        else:
            p.refresh.pop(version, None)
    update_prepare(fn, home)


def set_declined(version: str, declined: bool = True, home: Path | None = None) -> None:
    def fn(p):
        s = set(p.declined)
        s.add(version) if declined else s.discard(version)
        p.declined = sorted(s, key=parse)
    update_prepare(fn, home)


def forget_versions(keep: set[str], home: Path | None = None) -> None:
    """Drop attempts/refresh entries of versions other than `keep` (declined stays: it's the user's choice)."""
    def fn(p):
        p.attempts = {k: v for k, v in p.attempts.items() if k in keep}
        p.refresh = {k: v for k, v in p.refresh.items() if k in keep}
    update_prepare(fn, home)

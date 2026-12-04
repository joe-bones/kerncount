"""Where the updater keeps things (Contracts "Paths"). The launcher passes KERNCOUNT_HOME / KERNCOUNT_ENVS /
KERNCOUNT_UV; the defaults below are the same folders, for source installs and tests."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def home_dir() -> Path:
    """<home>: Windows %LOCALAPPDATA%\\kerncount, Mac ~/Library/Application Support/kerncount."""
    env = os.environ.get("KERNCOUNT_HOME")
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "kerncount"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "kerncount"
    return Path.home() / ".local" / "share" / "kerncount"  # development only; = Go launcher


def envs_dir(home: Path | None = None) -> Path:
    """<envs>: Windows %LOCALAPPDATA%\\kcv (short paths for TensorFlow), elsewhere <home>/versions. With
    KERNCOUNT_HOME set (and no KERNCOUNT_ENVS) it is <home>/versions on every OS, like the Go launcher."""
    env = os.environ.get("KERNCOUNT_ENVS")
    if env:
        return Path(env)
    if sys.platform == "win32" and home is None and not os.environ.get("KERNCOUNT_HOME"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "kcv"
    return Path(home or home_dir()) / "versions"


def uv_path(home: Path | None = None) -> Path:
    env = os.environ.get("KERNCOUNT_UV")
    if env:
        return Path(env)
    return Path(home or home_dir()) / ("uv.exe" if sys.platform == "win32" else "uv")


def venv_python(folder: Path) -> Path:
    """The interpreter of a version folder (a venv)."""
    folder = Path(folder)
    return folder / "Scripts" / "python.exe" if sys.platform == "win32" else folder / "bin" / "python"


def launcher_protocol() -> int:
    """KERNCOUNT_LAUNCHER (2 for the versioned-environment launcher); 0 = not started by a launcher."""
    try:
        return int(os.environ.get("KERNCOUNT_LAUNCHER", "0"))
    except ValueError:
        return 0

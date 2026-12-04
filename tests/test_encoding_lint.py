"""Every text file kerncount reads or writes names its encoding.

Without `encoding=`, Python uses the locale's encoding: UTF-8 on macOS/Linux but cp1252 on a typical Windows PC, so a
report with "µm" or "–" written on Windows is unreadable elsewhere (and vice versa), and UTF-8 files we ship (the web
app's JavaScript) fail to decode. Static check over src/kerncount (the source tree, or the installed package when the
tests run against a wheel): text-mode open()/Path.open(), read_text(), write_text(), os.fdopen() and subprocess
calls with text=True must pass an encoding."""
from __future__ import annotations

import ast
from pathlib import Path

import kerncount

PKG = Path(kerncount.__file__).parent

# receivers whose .open() is not a text-file open
NOT_FILE_OPEN = {"Image", "os", "webbrowser", "zipfile", "tarfile", "gzip", "bz2", "lzma"}
SUBPROCESS = {"run", "Popen", "check_output", "check_call", "call"}


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _binary(mode: ast.expr | None) -> bool:
    # a non-constant mode can't be checked statically: count it as text so it must carry an encoding
    return isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "b" in mode.value


def _text_mode_without_encoding(call: ast.Call, mode_pos: int, enc_pos: int) -> bool:
    if _kw(call, "encoding") is not None or len(call.args) > enc_pos or any(k.arg is None for k in call.keywords):
        return False
    mode = _kw(call, "mode") or (call.args[mode_pos] if len(call.args) > mode_pos else None)
    return not _binary(mode)


def violations(source: str) -> list[tuple[int, str]]:
    out = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name) and f.id == "open":
            if _text_mode_without_encoding(node, 1, 3):
                out.append((node.lineno, "open()"))
        elif isinstance(f, ast.Attribute):
            recv = f.value.id if isinstance(f.value, ast.Name) else None
            if f.attr == "open" and recv not in NOT_FILE_OPEN:
                first = node.args[0] if node.args else None  # Path.open(mode, buffering, encoding); opener.open(req)
                if (first is None or isinstance(first, ast.Constant)) and _text_mode_without_encoding(node, 0, 2):  # Path.open(mode, buffering, encoding)
                    out.append((node.lineno, ".open()"))
            elif f.attr == "fdopen" and recv == "os":
                if _text_mode_without_encoding(node, 1, 3):
                    out.append((node.lineno, "os.fdopen()"))
            elif f.attr == "read_text":
                if not node.args and _kw(node, "encoding") is None:
                    out.append((node.lineno, ".read_text()"))
            elif f.attr == "write_text":
                if len(node.args) < 2 and _kw(node, "encoding") is None:
                    out.append((node.lineno, ".write_text()"))
            elif f.attr in SUBPROCESS and recv == "subprocess":
                text = _kw(node, "text") or _kw(node, "universal_newlines")
                if isinstance(text, ast.Constant) and text.value and _kw(node, "encoding") is None:
                    out.append((node.lineno, f"subprocess.{f.attr}(text=True)"))
    return out


def test_the_lint_catches_what_it_should_and_nothing_else():
    bad = ("p.read_text()\np.write_text(s)\nopen(p)\nopen(p, 'w')\np.open()\np.open('a')\nos.fdopen(fd, 'w')\n"
           "subprocess.run(c, text=True)\nopen(p, mode)\n")
    assert [ln for ln, _ in violations(bad)] == list(range(1, 10))
    ok = ("p.read_text('utf-8')\np.read_text(encoding='utf-8')\np.write_text(s, 'utf-8')\n"
          "p.write_text(s, encoding='utf-8')\nopen(p, 'rb')\nopen(p, mode='wb')\nopen(p, 'w', encoding='utf-8')\n"
          "p.open('rb')\np.open('w', encoding='utf-8')\nImage.open(p)\nos.open(p, os.O_RDONLY)\n"
          "os.fdopen(fd, 'wb')\nos.fdopen(fd, 'w', encoding=e)\nsubprocess.run(c, capture_output=True)\n"
          "subprocess.run(c, text=True, encoding='utf-8')\nwebbrowser.open(u)\np.read_bytes()\n")
    assert violations(ok) == []


def test_every_text_file_access_in_the_package_names_its_encoding():
    found = []
    for f in sorted(PKG.rglob("*.py")):
        for line, what in violations(f.read_text(encoding="utf-8")):
            found.append(f"{f.relative_to(PKG).as_posix()}:{line}: {what} without encoding=")
    assert not found, "\n".join(found)


def test_the_tests_name_their_encodings_too():
    """So the suite runs the same on a cp1252 Windows runner (it reads the UTF-8 web files and reports)."""
    found = []
    for f in sorted(Path(__file__).parent.rglob("*.py")):
        for line, what in violations(f.read_text(encoding="utf-8")):
            found.append(f"tests/{f.relative_to(Path(__file__).parent).as_posix()}:{line}: {what} without encoding=")
    assert not found, "\n".join(found)

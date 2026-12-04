"""HTTPS for the updater (stdlib ``urllib``; ``truststore`` for the OS trust store when it is installed).

- HTTPS only, and every redirect must stay HTTPS on GitHub (``github.com``, ``api.github.com``,
  ``*.githubusercontent.com``).
- ``KERNCOUNT_UPDATE_URL`` (test builds; the GUI shows a "TEST UPDATE SOURCE" banner when it is set) replaces
  ``https://github.com/joe-bones/kerncount/releases`` (same layout: ``<base>/latest/download/latest.json``,
  ``<base>/download/<tag>/<name>``; identical in the Go launcher). Its own origin is also allowed, and plain ``http`` is accepted for loopback hosts only (the
  pytest fixture), never for anything on the network.
- Timeouts: 5 s to connect, then 15 s per read for the check (downloads: 60 s per read).
- Requests carry only ``User-Agent: kerncount/<version>`` (latest.json requests also ``Cache-Control: no-cache``).
- Size limits: latest.json at most ``MAX_LATEST_BYTES``; a release file at most its ``size`` from latest.json
  (exactly that many bytes), or ``MAX_ASSET_BYTES`` when latest.json has no size.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "joe-bones/kerncount"
RELEASES = f"https://github.com/{REPO}/releases"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
ALLOWED_HOSTS = ("github.com", "api.github.com")
ALLOWED_SUFFIXES = (".githubusercontent.com",)
LOOPBACK = ("127.0.0.1", "localhost", "::1")
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 15.0
DOWNLOAD_READ_TIMEOUT = 60.0
MAX_REDIRECTS = 5
# size limits (prior-art gap 5, "endless data"); identical in the Go launcher (launcher/bundle.go)
MAX_LATEST_BYTES = 1 << 20  # latest.json itself
MAX_ASSET_BYTES = 1 << 30  # a release file whose latest.json has no `size`
OVERRIDE_ENV = "KERNCOUNT_UPDATE_URL"


class NetError(Exception):
    """A network failure. ``str(e)`` is one sentence for the user; ``detail`` goes to update.log."""

    def __init__(self, message: str, detail: str = "", status: int | None = None):
        super().__init__(message)
        self.detail = detail or message
        self.status = status


class Cancelled(Exception):
    pass


OFFLINE_MESSAGE = ("Could not reach GitHub. Check you can open github.com in a browser; behind a proxy, ask IT for "
                   "the proxy settings.")


def override_url() -> str | None:
    v = (os.environ.get(OVERRIDE_ENV) or "").strip()
    return v.rstrip("/") or None


def user_agent() -> str:
    from .version import running_version

    return f"kerncount/{running_version()}"


def _origin(url: str) -> tuple[str, str, int | None]:
    u = urllib.parse.urlsplit(url)
    return u.scheme.lower(), (u.hostname or "").lower(), u.port


def url_allowed(url: str, extra: str | None = None) -> bool:
    """The redirect/request policy. `extra` = the test override base (its origin is allowed too)."""
    try:
        scheme, host, port = _origin(url)
    except ValueError:
        return False
    if not host:
        return False
    if extra:
        try:
            escheme, ehost, eport = _origin(extra)
        except ValueError:
            escheme = ehost = ""
            eport = None
        if (scheme, host, port) == (escheme, ehost, eport) and (scheme == "https" or (
                scheme == "http" and host in LOOPBACK)):
            return True
    if scheme != "https":
        return False
    return host in ALLOWED_HOSTS or any(host.endswith(s) for s in ALLOWED_SUFFIXES)


def _ssl_context() -> ssl.SSLContext:
    try:  # the OS trust store: TLS-inspecting university proxies work like they do in the browser
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # not installed, or unusable on this OS
        return ssl.create_default_context()


class _TimeoutsMixin:
    read_timeout = READ_TIMEOUT

    def connect(self):  # connect with the short timeout, then switch to the read timeout
        self.timeout = CONNECT_TIMEOUT
        super().connect()
        self.sock.settimeout(self.read_timeout)


def _handlers(read_timeout: float, allow: str | None):
    class HTTPSConn(_TimeoutsMixin, http.client.HTTPSConnection):
        pass

    class HTTPConn(_TimeoutsMixin, http.client.HTTPConnection):
        pass

    HTTPSConn.read_timeout = HTTPConn.read_timeout = read_timeout
    ctx = _ssl_context()

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(HTTPSConn, req, context=ctx)

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            if not url_allowed(req.full_url, allow):
                raise urllib.error.URLError("plain http refused")
            return self.do_open(HTTPConn, req)

    class Redirect(urllib.request.HTTPRedirectHandler):
        max_redirections = MAX_REDIRECTS

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            newurl = urllib.parse.urljoin(req.full_url, newurl)
            if not url_allowed(newurl, allow):
                raise NetError("The update server redirected to an address kerncount does not trust.",
                               f"redirect refused: {req.full_url} -> {newurl}")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    return [HTTPS(), HTTP(), Redirect()]


def _opener(read_timeout: float, allow: str | None):
    # build_opener adds default handlers for anything not given; ours replace http/https/redirect
    return urllib.request.build_opener(*_handlers(read_timeout, allow))


def open_url(url: str, *, headers: dict | None = None, read_timeout: float = READ_TIMEOUT):
    """An open response (caller closes). Raises NetError (with .status for HTTP errors, 304 included)."""
    allow = override_url()
    if not url_allowed(url, allow):
        raise NetError("Refusing a non-HTTPS or non-GitHub update address.", f"refused url: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": user_agent(), **(headers or {})})
    try:
        return _opener(read_timeout, allow).open(req)
    except NetError:
        raise
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        if e.code == 304:
            raise NetError("not modified", "304", status=304) from None
        raise NetError(f"The update server answered HTTP {e.code}.", f"HTTP {e.code} for {url}",
                       status=e.code) from None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, NetError):
            raise reason from None
        if isinstance(reason, ssl.SSLError) or isinstance(e, ssl.SSLError):
            raise NetError("A secure connection to GitHub could not be made (certificate problem). Behind a proxy, "
                           "ask IT whether it inspects HTTPS.", f"TLS: {reason} ({url})") from None
        raise NetError(OFFLINE_MESSAGE, f"{type(e).__name__}: {reason} ({url})") from None


def fetch(url: str, *, max_bytes: int = 2 << 20, headers: dict | None = None,
          read_timeout: float = READ_TIMEOUT) -> tuple[bytes, dict]:
    """Small GET into memory (latest.json, API). Returns (body, response headers lower-cased)."""
    resp = open_url(url, headers=headers, read_timeout=read_timeout)
    try:
        body = resp.read(max_bytes + 1)
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
    except (OSError, http.client.HTTPException) as e:
        raise NetError(OFFLINE_MESSAGE, f"read failed: {e} ({url})") from None
    finally:
        resp.close()
    if len(body) > max_bytes:
        raise NetError("The update information is unexpectedly large.", f"> {max_bytes} bytes from {url}")
    return body, hdrs


def download(url: str, dest: Path, sha256: str, *, size: int | None = None, max_bytes: int = MAX_ASSET_BYTES,
             on_progress=None, cancel: threading.Event | None = None, chunk: int = 1 << 16) -> None:
    """Stream `url` into ``<dest>.part`` while hashing; on a matching SHA-256 rename it to `dest`.

    `size` (from latest.json) is the exact length: never more than that is read, and any other length fails.
    Without it, at most `max_bytes` are read. A short read, a wrong length or a hash mismatch deletes the .part
    file and raises NetError ("Download damaged ..."). Never resumes (D12): every attempt starts from an empty
    .part. on_progress(done_bytes, total_bytes_or_None) is called per chunk.
    """
    limit = max_bytes if size is None else size
    from ._fs import retry, unlink

    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    unlink(part)
    h = hashlib.sha256()
    done = 0
    resp = open_url(url, read_timeout=DOWNLOAD_READ_TIMEOUT)
    try:
        try:
            total = int(resp.headers.get("Content-Length") or 0) or None
        except ValueError:
            total = None
        if total and total > limit:
            raise NetError("The download is unexpectedly large.", f"{total} bytes announced, at most {limit} "
                                                                  f"expected ({url})")
        if size is not None and total is None:
            total = size
        with open(part, "wb") as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                try:
                    buf = resp.read(min(chunk, limit - done + 1))  # never more than one byte past the limit
                except (OSError, http.client.HTTPException) as e:
                    raise NetError(OFFLINE_MESSAGE, f"download interrupted after {done} bytes: {e} ({url})") from None
                if not buf:
                    break
                fh.write(buf)
                h.update(buf)
                done += len(buf)
                if done > limit:
                    raise NetError("The download is unexpectedly large.", f"> {limit} bytes from {url}")
                if on_progress:
                    on_progress(done, total)
            fh.flush()
            os.fsync(fh.fileno())
        if total is not None and done != total:
            raise NetError("Download damaged (incomplete); try again.", f"got {done} of {total} bytes ({url})")
        if size is not None and done != size:
            raise NetError("Download damaged (wrong size); try again.", f"got {done} bytes, latest.json says {size} "
                                                                       f"({url})")
        got = h.hexdigest()
        if got != sha256.lower():
            raise NetError("Download damaged (checksum mismatch); try again.",
                           f"sha256 {got} != expected {sha256} ({url})")
        retry(os.replace, part, dest)
    except BaseException:
        unlink(part)
        raise
    finally:
        resp.close()


def sha256_file(path: Path, cancel: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            buf = fh.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()



"""The server's HTTP side, on the standard library: the page, its static files, a health check,
and POST /api/readings for the watcher."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Callable

from .. import __version__
from ..reading import Reading
from ..store import Store
from . import page
from .config import Config

log = logging.getLogger(__name__)
MAX_BODY = 64 * 1024
STATIC = {"style.css": "text/css; charset=utf-8", "mode.js": "text/javascript; charset=utf-8"}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
DIGITS = re.compile(r"[0-9]+")
HEX = re.compile(rb"[0-9A-Fa-f]+")
MAX_TRAILERS = 32


class Refused(Exception):
    """A request the server answers with an error status."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def _static() -> dict[str, bytes]:
    files = resources.files(__package__).joinpath("static")
    return {name: files.joinpath(name).read_bytes() for name in STATIC}


def make_handler(config: Config, store: Store, now: Callable[[], dt.datetime] | None = None):
    """The request handler class for one server, bound to its settings and store."""
    static = _static()
    clock = now or (lambda: dt.datetime.now(dt.timezone.utc))

    class Handler(BaseHTTPRequestHandler):
        server_version = "quotalens"
        sys_version = ""
        # A request line without a version is answered as HTTP/1.0, so the error carries headers.
        default_request_version = "HTTP/1.0"
        timeout = 10  # seconds a client may take to send its request
        responded = False

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if len(self.requestline.split()) != 3:
                self.send_error(HTTPStatus.BAD_REQUEST, "HTTP/0.9 requests are not served")
                return False
            return True

        def end_headers(self) -> None:
            # Every response, the standard library's own errors (501, 400) among them.
            for name, value in HEADERS.items():
                self.send_header(name, value)
            super().end_headers()

        def _send(self, status: HTTPStatus, body: bytes = b"", content_type: str = "text/plain; charset=utf-8",
                  extra: dict[str, str] | None = None) -> None:
            self.responded = True
            self.send_response(status)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            if body or status != HTTPStatus.NO_CONTENT:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _path(self) -> str:
            # The target as sent: self.path has "//" folded to "/" by the standard library, and
            # urlsplit raises on targets such as "http://[".
            return self.requestline.split()[1].split("?", 1)[0]

        def _guard(self, handle: Callable[[], None]) -> None:
            self.responded = False
            try:
                handle()
            except Refused as e:
                self._send(e.status, f"{e}\n".encode())
            except TimeoutError:
                self.close_connection = True
                if not self.responded:
                    self._send(HTTPStatus.REQUEST_TIMEOUT, b"request timed out\n")
            except Exception:
                log.exception("%s %s failed", self.command, self._path())
                if not self.responded:
                    self._send(HTTPStatus.INTERNAL_SERVER_ERROR, b"internal error\n")

        def do_GET(self) -> None:
            self._guard(self._get)

        do_HEAD = do_GET

        def do_POST(self) -> None:
            self._guard(self._post)

        def _get(self) -> None:
            path = self._path()
            if path == "/":
                html = page.render(store.all(), clock(), config.timezone, __version__)
                self._send(HTTPStatus.OK, html.encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})
            elif path == "/healthz":
                self._send(HTTPStatus.OK, b"ok\n")
            elif path.startswith("/static/") and path[len("/static/"):] in STATIC:
                name = path[len("/static/"):]
                self._send(HTTPStatus.OK, static[name], STATIC[name], {"Cache-Control": "no-cache"})
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found\n")

        def _authorized(self) -> bool:
            # The scheme is case-insensitive (RFC 9110 section 11.1); the token is not.
            scheme, _, token = self.headers.get("Authorization", "").strip().partition(" ")
            return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), config.token.encode())

        def _body(self) -> bytes:
            """The request body, at most MAX_BODY bytes, sent with one Content-Length or chunked."""
            codings = [c.strip().lower() for v in self.headers.get_all("Transfer-Encoding") or [] for c in v.split(",")]
            lengths = self.headers.get_all("Content-Length") or []
            if codings:
                if lengths or codings != ["chunked"]:
                    raise Refused(HTTPStatus.BAD_REQUEST, "send Content-Length or Transfer-Encoding: chunked, not both")
                body = self._chunked()
            else:
                if not lengths:
                    raise Refused(HTTPStatus.LENGTH_REQUIRED, "Content-Length needed")
                if len(lengths) > 1:
                    raise Refused(HTTPStatus.BAD_REQUEST, "more than one Content-Length")
                raw = lengths[0].strip()
                if not DIGITS.fullmatch(raw):
                    raise Refused(HTTPStatus.BAD_REQUEST, "Content-Length is not a number")
                if len(raw.lstrip("0")) > 6 or int(raw) > MAX_BODY:
                    raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body must be 1 byte to 64 KiB")
                body = self.rfile.read(int(raw))
                if len(body) != int(raw):
                    raise Refused(HTTPStatus.BAD_REQUEST, "body is shorter than its Content-Length")
            if not body:
                raise Refused(HTTPStatus.BAD_REQUEST, "body must be 1 byte to 64 KiB")
            return body

        def _chunked(self) -> bytes:
            body = bytearray()
            while True:
                line = self.rfile.readline(1024)
                size = line.split(b";", 1)[0].strip()
                if not line.endswith(b"\n") or not HEX.fullmatch(size):
                    raise Refused(HTTPStatus.BAD_REQUEST, "bad chunk size")
                if len(size.lstrip(b"0")) > 6 or len(body) + int(size, 16) > MAX_BODY:
                    raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body must be 1 byte to 64 KiB")
                if int(size, 16) == 0:
                    break
                chunk = self.rfile.read(int(size, 16))
                if len(chunk) != int(size, 16) or self.rfile.readline(3) not in (b"\r\n", b"\n"):
                    raise Refused(HTTPStatus.BAD_REQUEST, "chunk is shorter than its size")
                body += chunk
            for _ in range(MAX_TRAILERS):
                line = self.rfile.readline(1024)
                if line in (b"\r\n", b"\n"):
                    return bytes(body)
                if not line.endswith(b"\n"):
                    break
            raise Refused(HTTPStatus.BAD_REQUEST, "chunked body does not end")

        def _post(self) -> None:
            if self._path() != "/api/readings":
                self._send(HTTPStatus.NOT_FOUND, b"not found\n")
                return
            if not config.token:
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"readings are off: QUOTALENS_TOKEN is not set\n")
                return
            if not self._authorized():
                self._send(HTTPStatus.UNAUTHORIZED, b"bad token\n", extra={"WWW-Authenticate": "Bearer"})
                return
            try:
                reading = Reading.from_json(json.loads(self._body()))
            except ValueError as e:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
                raise Refused(HTTPStatus.BAD_REQUEST, f"bad reading: {e}") from None
            try:
                kept = store.put(reading)
            except OSError as e:
                log.error("could not save the reading of %s/%s: %s", reading.service, reading.account, e)
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, b"could not save the reading\n")
                return
            log.info("reading for %s/%s, %d windows%s", reading.service, reading.account, len(reading.windows),
                     "" if kept else ", older than the one kept, dropped")
            self._send(HTTPStatus.NO_CONTENT)

        def log_message(self, format: str, *args) -> None:
            log.debug("%s %s", self.address_string(), format % args)

    return Handler


def make_server(config: Config, store: Store) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((config.host, config.port), make_handler(config, store))

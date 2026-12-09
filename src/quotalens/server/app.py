"""The server's HTTP side, on the standard library: the page, its static files, a health check,
POST /api/readings and /api/jobs for the watcher, and, when OpenID Connect is on, the sign-in
routes and the windows for adding accounts, tagging them and signing them out."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import re
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Callable

from .. import __version__
from ..jobs import DONE, FAILED, SIGN_IN, SIGN_OUT, Update
from ..reading import SERVICES, Reading
from ..store import Store
from . import graph, i18n, lines, page, window
from .board import Board
from .config import Config
from .oidc import LOGIN_TTL, Session, SignIn, SignInError, SignInExpired

log = logging.getLogger(__name__)
MAX_BODY = 64 * 1024
STATIC = {"style.css": "text/css; charset=utf-8", "mode.js": "text/javascript; charset=utf-8",
          "window.js": "text/javascript; charset=utf-8", "graph.js": "text/javascript; charset=utf-8",
          "scroll.js": "text/javascript; charset=utf-8", "refresh.js": "text/javascript; charset=utf-8",
          "logo.svg": "image/svg+xml"}
MAX_FIELDS = 1000  # of a form or a query; the tag window has one for every account checked
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
DIGITS = re.compile(r"[0-9]+")
HEX = re.compile(rb"[0-9A-Fa-f]+")
# A trailer line: a field name, a colon and a value (RFC 9110 section 5.1 and 5.5).
TRAILER = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+:[^\r\n]*\r\n")
MAX_TRAILERS = 32
SESSION_COOKIE = "quotalens_session"
LOGIN_COOKIE = "quotalens_login"
SIGN_IN_PATHS = ("/login", "/oidc/callback", "/logout")
# Adding accounts, tagging them and signing them out, for people in an admin group; missing when
# sign-in is off.
ACCOUNT_WINDOWS = ("/accounts/new", "/accounts/tag", "/accounts/sign-out", "/accounts/job", "/accounts/job/mark")
ACCOUNT_FORMS = ("/accounts/new", "/accounts/tag", "/accounts/sign-out", "/accounts/code", "/accounts/close")


class Refused(Exception):
    """A request the server answers with an error status."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def _values(query: str) -> dict[str, list[str]]:
    """The fields of a form or a query with all their values."""
    try:
        return urllib.parse.parse_qs(query, keep_blank_values=True, max_num_fields=MAX_FIELDS)
    except ValueError:  # more fields than max_num_fields
        raise Refused(HTTPStatus.BAD_REQUEST, "bad form") from None


def _fields(query: str) -> dict[str, str]:
    """The fields of a form or a query, the first value of each."""
    return {name: values[0] for name, values in _values(query).items()}


def _static() -> dict[str, bytes]:
    files = resources.files(__package__).joinpath("static")
    static = {name: files.joinpath(name).read_bytes() for name in STATIC}
    static["style.css"] += lines.css().encode()
    return static


def make_handler(config: Config, store: Store, now: Callable[[], dt.datetime] | None = None,
                 signin: SignIn | None = None, board: Board | None = None):
    """The request handler class for one server, bound to its settings and store."""
    static = _static()
    clock = now or (lambda: dt.datetime.now(dt.timezone.utc))
    if signin is None and config.sign_in:
        signin = SignIn(config)
    board = board or Board()

    class Handler(BaseHTTPRequestHandler):
        server_version = "quotalens"
        sys_version = ""
        # A request line without a version is answered as HTTP/1.0, so the error carries headers.
        default_request_version = "HTTP/1.0"
        timeout = 10  # seconds the server waits on any one read from the client's socket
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
                  extra: dict[str, str] | list[tuple[str, str]] | None = None) -> None:
            self.responded = True
            self.send_response(status)
            for name, value in (extra.items() if isinstance(extra, dict) else extra or []):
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
            if path in SIGN_IN_PATHS and signin is not None:
                self._sign_in_route(path)
            elif path in ACCOUNT_WINDOWS and signin is not None:
                self._account_window(path)
            elif path == "/":
                session = None
                if signin is not None:
                    session = signin.session(self._cookie(SESSION_COOKIE))
                    if session is None:
                        self._redirect("/login")
                        return
                self._page(session)
            elif path == "/healthz":
                self._send(HTTPStatus.OK, b"ok\n")
            elif path.startswith("/static/") and path[len("/static/"):] in STATIC:
                name = path[len("/static/"):]
                self._send(HTTPStatus.OK, static[name], STATIC[name], {"Cache-Control": "no-cache"})
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found\n")

        def _cookie(self, name: str) -> str:
            """One cookie's value, read by hand. A browser sends the cookies of every app on the
            same host, whatever the port, and http.cookies drops them all when one of them has a
            value it cannot read (a space, JSON, an unfinished quote)."""
            for part in "; ".join(self.headers.get_all("Cookie") or []).split(";"):
                key, sep, value = part.strip().partition("=")
                if sep and key == name:
                    return value.strip()
            return ""

        def _set_cookie(self, name: str, value: str, max_age: int) -> tuple[str, str]:
            secure = "; Secure" if signin is not None and signin.secure else ""
            return "Set-Cookie", f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

        def _redirect(self, location: str, cookies: list[tuple[str, str]] | None = None,
                      status: HTTPStatus = HTTPStatus.FOUND) -> None:
            self._send(status, b"", extra=[("Location", location), ("Cache-Control", "no-store"), *(cookies or [])])

        def _sign_in_route(self, path: str) -> None:
            assert signin is not None
            if self.command != "GET":
                self._send(HTTPStatus.METHOD_NOT_ALLOWED, b"use GET\n", extra={"Allow": "GET"})
                return
            try:
                if path == "/login":
                    state, location = signin.start()
                    self._redirect(location, [self._set_cookie(LOGIN_COOKIE, state, LOGIN_TTL)])
                elif path == "/oidc/callback":
                    target = self.requestline.split()[1]
                    try:
                        query = urllib.parse.parse_qs(target.split("?", 1)[1] if "?" in target else "",
                                                      keep_blank_values=True, max_num_fields=20)
                    except ValueError:  # more fields than max_num_fields
                        self._send(HTTPStatus.BAD_REQUEST, b"bad query\n")
                        return
                    first = {name: values[0] for name, values in query.items()}
                    clear = self._set_cookie(LOGIN_COOKIE, "", 0)
                    try:
                        if first.get("error_description") == "authentication_expired":
                            # Keycloak's own word for it, when another tab has signed in meanwhile.
                            raise SignInExpired("this sign-in has expired; sign in again")
                        if "error" in first:
                            log.warning("the provider ended the sign-in: %s", first["error"][:100])
                            raise SignInError("the sign-in provider ended the sign-in")
                        sid = signin.finish(first.get("state", ""), self._cookie(LOGIN_COOKIE), first.get("code", ""))
                    except SignInExpired as e:
                        state, location = signin.restart(e, first.get("state", ""))
                        self._redirect(location, [self._set_cookie(LOGIN_COOKIE, state, LOGIN_TTL)])
                        return
                    self._redirect("/", [clear, self._set_cookie(SESSION_COOKIE, sid, config.session_hours * 3600)])
                else:
                    board.close(self._cookie(SESSION_COOKIE))
                    location = signin.sign_out(self._cookie(SESSION_COOKIE))
                    self._redirect(location, [self._set_cookie(SESSION_COOKIE, "", 0)])
            except SignInError as e:
                self._send(HTTPStatus.FORBIDDEN, f"{e}\n".encode(),
                           extra=[self._set_cookie(LOGIN_COOKIE, "", 0), ("Cache-Control", "no-store")])

        def _page(self, session: Session | None, window: str = "") -> None:
            readings, at, lang = store.all(), clock(), self._lang()
            fields = self._query()
            full = fields.get("graph") == graph.FULL
            drawn = graph.render(store.history, readings, at, config.timezone, lang, fields.get("range", ""), fields.get("show", ""),
                                 fields.get("sort", ""), full, store.colors())
            html = page.render(readings, at, config.timezone, __version__, session.user if session else None,
                               lang, session is not None and session.admin, window, drawn, store.tags(), config.powered_by, self._view(),
                               config.interval, full)
            self._send(HTTPStatus.OK, html.encode(), "text/html; charset=utf-8", {"Cache-Control": "no-store"})

        def _query(self) -> dict[str, str]:
            return _fields(self.requestline.split()[1].partition("?")[2])

        def _view(self) -> str:
            fields = self._query()
            return graph.view(fields.get("range", ""), fields.get("show", ""), fields.get("sort", ""), fields.get("graph") == graph.FULL)

        def _lang(self) -> str:
            return i18n.pick(self._cookie(i18n.COOKIE))

        def _admin(self) -> tuple[str, Session] | None:
            """The session's id and the session, when it may change accounts. Without a session
            the browser is sent to sign in and this is None."""
            sid = self._cookie(SESSION_COOKIE)
            session = signin.session(sid) if signin is not None else None
            if session is None:
                self._redirect("/login", status=HTTPStatus.SEE_OTHER)
                return None
            if not session.admin:
                raise Refused(HTTPStatus.FORBIDDEN, "your account is not in a group allowed to change accounts")
            return sid, session

        def _account(self, values: dict[str, str]) -> Reading | None:
            key = values.get("service", ""), values.get("account", "")
            return next((r for r in store.all() if r.key == key), None)

        def _account_window(self, path: str) -> None:
            """The windows for adding an account, tagging accounts and signing one out (window.py)."""
            found = self._admin()
            if found is None:
                return
            sid, session = found
            if path == "/accounts/new":
                self._page(session, window.add(session.form_token, self._lang(), self._view()))
            elif path in ("/accounts/tag", "/accounts/sign-out"):
                reading = self._account(self._query())
                if reading is None:
                    self._redirect(window.address("/", self._view()))
                    return
                names = {reading.key: reading.account, **page.shown_names(store.all())}
                if path == "/accounts/tag":
                    asked = window.tag(reading.key, names, store.tags(), session.form_token, self._lang(), self._view())
                else:
                    asked = window.sign_out(*reading.key, names[reading.key], session.form_token, self._lang(), self._view())
                self._page(session, asked)
            else:
                job = board.of(sid)
                if path == "/accounts/job/mark":
                    self._send(HTTPStatus.OK, f"{'none' if job is None else job.mark}\n".encode(),
                               extra={"Cache-Control": "no-store"})
                elif job is None or job.state == DONE:
                    self._redirect(window.address("/", self._view()))
                else:
                    self._page(session, window.progress(job, session.form_token, self._lang(), self._view()))

        def _account_form(self, path: str) -> None:
            """The windows' forms. Each carries the session's form token: the cookie alone would
            also come with a form that another app on the same host sends."""
            values = self._form()
            form = {name: value[0] for name, value in values.items()}
            found = self._admin()
            if found is None:
                return
            sid, session = found
            if not hmac.compare_digest(form.get("token", "").encode(), session.form_token.encode()):
                raise Refused(HTTPStatus.FORBIDDEN, "this form is from another session; load the page again")
            # The view rides along in the address, so the page the job ends on shows the graph as it was.
            following = window.address("/accounts/job", self._view())
            if path == "/accounts/close":
                board.close(sid, form.get("job", ""))
                following = window.address("/", self._view())
            elif path == "/accounts/code":
                board.paste(sid, form.get("job", ""), form.get("code", "").strip())
            elif path == "/accounts/tag":
                keys = {(service, account) for service, _, account in (name.partition(":") for name in values.get("account", []))}
                try:
                    store.tag(keys, form.get("tag", ""))
                except OSError as e:
                    log.error("could not save a tag: %s", e)
                    raise Refused(HTTPStatus.INTERNAL_SERVER_ERROR, "could not save the tag") from None
                following = window.address("/", self._view())
            else:
                if path == "/accounts/new":
                    kind, service, account = SIGN_IN, form.get("service", ""), ""
                    if service not in SERVICES:
                        raise Refused(HTTPStatus.BAD_REQUEST, "unknown service")
                else:
                    reading = self._account(form)
                    if reading is None:  # signed out in another window meanwhile
                        self._redirect(window.address("/", self._view()), status=HTTPStatus.SEE_OTHER)
                        return
                    kind, (service, account) = SIGN_OUT, reading.key
                if board.start(sid, session.user, kind, service, account) is None:
                    raise Refused(HTTPStatus.SERVICE_UNAVAILABLE, "too many sign-ins are open; try again later")
                log.info("%s started a %s of %s", session.user, kind, f"{service}/{account}" if account else service)
            self._redirect(following, status=HTTPStatus.SEE_OTHER)

        def _jobs(self) -> None:
            """The watcher's request: takes what it says about its jobs, answers with the open ones."""
            try:
                data = json.loads(self._body())
                updates = data.get("updates") if isinstance(data, dict) else None
                if not isinstance(updates, list):
                    raise ValueError("updates is not a list")
                updates = [Update.from_json(u) for u in updates]
            except (ValueError, RecursionError) as e:
                raise Refused(HTTPStatus.BAD_REQUEST, f"bad updates: {e}") from None
            for update in updates:
                if update.signed_out_at is not None:
                    try:
                        store.remove((update.service, update.account), update.signed_out_at)
                    except OSError as e:
                        log.error("could not take %s/%s off the page: %s", update.service, update.account, e)
                        update = Update(update.id, FAILED, reason="files")
                job = board.update(update)
                if job is None:
                    continue
                name = f"{job.service}/{job.account}" if job.account else job.service
                if job.state == DONE:
                    log.info("the %s of %s that %s started is done", job.kind, name, job.user)
                else:
                    log.warning("the %s of %s that %s started failed: %s", job.kind, name, job.user, job.reason)
            orders = board.orders(lambda service: {r.account: r.email for r in store.all() if r.service == service and r.email})
            self._send(HTTPStatus.OK, json.dumps({"jobs": [o.to_json() for o in orders]}).encode(), "application/json",
                       {"Cache-Control": "no-store"})

        def _form(self) -> dict[str, list[str]]:
            try:
                return _values(self._body().decode("ascii"))
            except UnicodeDecodeError:
                raise Refused(HTTPStatus.BAD_REQUEST, "bad form") from None

        def _set_lang(self) -> None:
            """The globe menu's form: keep the language in a cookie and show the page again.
            It works signed out too; the cookie holds nothing but a language."""
            code = self._form().get("lang", [""])[0]
            if i18n.pick(code) != code:
                raise Refused(HTTPStatus.BAD_REQUEST, "unknown language")
            self._send(HTTPStatus.SEE_OTHER, b"", extra=[
                ("Location", window.address("/", self._view())), ("Cache-Control", "no-store"),
                ("Set-Cookie", f"{i18n.COOKIE}={code}; Path=/; Max-Age={i18n.COOKIE_AGE}; HttpOnly; SameSite=Lax")])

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
                # Leading zeros dropped first: int() refuses strings over 4300 digits.
                size = int(raw.lstrip("0") or "0") if len(raw.lstrip("0")) <= 6 else MAX_BODY + 1
                if size > MAX_BODY:
                    raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body must be 1 byte to 64 KiB")
                body = self.rfile.read(size)
                if len(body) != size:
                    raise Refused(HTTPStatus.BAD_REQUEST, "body is shorter than its Content-Length")
            if not body:
                raise Refused(HTTPStatus.BAD_REQUEST, "body must be 1 byte to 64 KiB")
            return body

        def _chunked(self) -> bytes:
            # Lines end in CRLF here (RFC 9112 section 7.1). A bare LF is refused rather than read
            # one way here and another way by a proxy in front.
            body = bytearray()
            while True:
                line = self.rfile.readline(1024)
                # The size starts the line; space may only come before an extension's ";".
                size = line[:-2].split(b";", 1)[0].rstrip(b" \t")
                if not line.endswith(b"\r\n") or not HEX.fullmatch(size):
                    raise Refused(HTTPStatus.BAD_REQUEST, "bad chunk size")
                if len(size.lstrip(b"0")) > 6 or len(body) + int(size, 16) > MAX_BODY:
                    raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body must be 1 byte to 64 KiB")
                if int(size, 16) == 0:
                    break
                chunk = self.rfile.read(int(size, 16))
                if len(chunk) != int(size, 16) or self.rfile.readline(3) != b"\r\n":
                    raise Refused(HTTPStatus.BAD_REQUEST, "chunk is shorter than its size")
                body += chunk
            for _ in range(MAX_TRAILERS + 1):  # the trailer fields, then the empty line
                line = self.rfile.readline(1024)
                if line == b"\r\n":
                    return bytes(body)
                if not TRAILER.fullmatch(line):
                    break
            raise Refused(HTTPStatus.BAD_REQUEST, "chunked body does not end")

        def _post(self) -> None:
            path = self._path()
            if path == "/lang":
                self._set_lang()
                return
            if path in ACCOUNT_FORMS and signin is not None:
                self._account_form(path)
                return
            if path != "/api/readings" and (path != "/api/jobs" or signin is None):
                self._send(HTTPStatus.NOT_FOUND, b"not found\n")
                return
            if not config.token:
                self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"readings are off: QUOTALENS_TOKEN is not set\n")
                return
            if not self._authorized():
                self._send(HTTPStatus.UNAUTHORIZED, b"bad token\n", extra={"WWW-Authenticate": "Bearer"})
                return
            if path == "/api/jobs":
                self._jobs()
                return
            try:
                reading = Reading.from_json(json.loads(self._body()))
            except (ValueError, RecursionError) as e:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
                raise Refused(HTTPStatus.BAD_REQUEST, f"bad reading: {e}") from None
            try:
                kept = store.put(reading)
            except OSError as e:
                log.error("could not save the reading of %s/%s: %s", reading.service, reading.account, e)
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, b"could not save the reading\n")
                return
            log.info("reading for %s/%s, %d windows%s", reading.service, reading.account, len(reading.windows),
                     "" if kept else ", older than what is kept, dropped")
            self._send(HTTPStatus.NO_CONTENT)

        def log_message(self, format: str, *args) -> None:
            log.debug("%s %s", self.address_string(), format % args)

    return Handler


def make_server(config: Config, store: Store) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((config.host, config.port), make_handler(config, store))

"""Reads one Codex account's limits through the official app server (PLAN P1, M1).

The watcher starts `codex app-server` with the account's own CODEX_HOME and talks to it over
stdio: JSON-RPC 2.0 messages without the "jsonrpc" field, one per line. It sends initialize and
initialized, checks the sign-in with account/read (which also says the address it is signed in
with), asks account/rateLimits/read, and turns the answer into a Reading. No token leaves the tool and no service endpoint is called directly.

One account gets TIMEOUT seconds in all, the cleanup included: every read and write waits no
longer than what is left, and the server runs in a process group of its own that is killed as
a whole at the end. A process that leaves that group on purpose (a new session of its own) can
keep the pipes open after the read returns; the reading threads then end when it does.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import queue
import re
import select
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ..reading import (EARLIEST, LATEST, MAX_RESET_PASSES, MAX_USED_PERCENT, MAX_WINDOWS, Reading,
                       Window, is_email, without_emails)

log = logging.getLogger(__name__)
TIMEOUT = 60  # seconds for one account: starting the server, the sign-in check, the limits, the cleanup
CLEANUP = 2  # seconds of TIMEOUT kept for stopping the server
MAX_LINE = 4 * 1024 * 1024  # bytes in one message from the server
STDERR_LINES = 5  # last lines of the server's stderr kept for a failure message
MAX_MINUTES = 366 * 24 * 60
MAX_NUMBER = 10**15  # bigger numbers are not a share, a time or a count this reads
MAX_REQUEST_ID = 1024  # characters in a server request's string id this answers; requests carry short ids
SLUG = re.compile(r"[^a-z0-9]+")


class CodexError(Exception):
    """A read that failed. The message goes on the page, so it names what to do, not tokens.
    `email` is the address account/read gave before the read failed, empty when it gave none."""

    email = ""


def text(value: object, limit: int = 200) -> str:
    """Server text fit for the page: valid UTF-8 (a JSON string can hold a lone surrogate), short,
    and with any address cut out."""
    return without_emails(str(value).encode("utf-8", "replace").decode("utf-8"))[:limit]


def login_hint(name: str) -> str:
    return f"not signed in to ChatGPT; sign in with the watcher's login command: login codex {name} (README)"


class AppServer:
    """One `codex app-server` process and the requests to it, each answered by id."""

    def __init__(self, command: list[str], env: dict[str, str], deadline: float) -> None:
        self.deadline = deadline
        self._next_id = 0
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._stderr: list[str] = []
        try:
            # A session of its own makes the server the leader of a new process group.
            self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=env, start_new_session=True)
        except OSError as e:
            raise CodexError(f"could not start {command[0]}: {text(e.strerror or e)}") from None
        self._threads: list[threading.Thread] = []
        try:
            assert self.proc.stdin is not None
            self._stdin = self.proc.stdin.fileno()
            os.set_blocking(self._stdin, False)
            self._threads = [threading.Thread(target=self._read_stdout, name="codex-stdout", daemon=True),
                             threading.Thread(target=self._read_stderr, name="codex-stderr", daemon=True)]
            for thread in self._threads:
                thread.start()
        except BaseException:
            # The server is already running; without this it would outlive a failed start.
            self._threads = [t for t in self._threads if t.ident is not None]
            self.close()
            raise

    def _left(self) -> float:
        return self.deadline - time.monotonic()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        while line := self.proc.stdout.readline(MAX_LINE + 1):
            self._lines.put(line)
        self._lines.put(None)
        # Closed here as well: a pipe close() left to this thread is closed once its holder ends.
        self.proc.stdout.close()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self._stderr.append(raw.decode("utf-8", "replace").strip())
            del self._stderr[:-STDERR_LINES]
        self.proc.stderr.close()

    def _write(self, message: dict[str, Any]) -> None:
        """One message, written in pieces as the pipe takes them, never past the deadline: a
        server that stops reading its stdin cannot hold the watcher."""
        data = memoryview(json.dumps(message).encode() + b"\n")
        while data:
            left = self._left()
            if left <= 0:
                raise CodexError("codex app-server stopped reading requests")
            try:
                _, ready, _ = select.select([], [self._stdin], [], left)
                if ready:
                    data = data[os.write(self._stdin, data):]
            except BlockingIOError:
                continue
            except OSError:
                raise CodexError(self._ended("stopped taking requests")) from None

    def _ended(self, what: str) -> str:
        tail = next((line for line in reversed(self._stderr) if line), "")
        return f"codex app-server {what}" + (f": {text(tail)}" if tail else "")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._write({"method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """The result of one request. Notifications on the way are skipped, and a request from
        the server (it can ask for tokens the caller owns) is answered as unsupported."""
        self._next_id += 1
        wanted = self._next_id
        self._write({"id": wanted, "method": method, **({"params": params} if params is not None else {})})
        while True:
            left = self._left()
            if left <= 0:  # an answer waiting in the queue after the deadline does not count
                raise CodexError(f"codex app-server did not answer {method} in time")
            try:
                line = self._lines.get(timeout=left)
            except queue.Empty:
                raise CodexError(f"codex app-server did not answer {method} in time") from None
            if line is None:
                raise CodexError(self._ended(f"exited before answering {method}"))
            if len(line) > MAX_LINE or not line.endswith(b"\n"):
                raise CodexError("codex app-server sent a message too long to read")
            try:
                message = json.loads(line)
            except ValueError:
                if log.isEnabledFor(logging.DEBUG):  # masking a long line costs, so only when it is shown
                    log.debug("codex app-server wrote a line that is not JSON: %r",
                              text(line.decode("utf-8", "replace")))
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message:
                rid = message.get("id")
                # Answer every id a request can have; a string past MAX_REQUEST_ID is not one.
                if (isinstance(rid, int) and not isinstance(rid, bool)) or (isinstance(rid, str) and len(rid) <= MAX_REQUEST_ID):
                    self._write({"id": rid, "error": {"code": -32601, "message": "not supported by quotalens"}})
                continue
            if message.get("id") != wanted:
                continue
            if "error" in message:
                error = message["error"]
                reason = error.get("message") if isinstance(error, dict) else None
                raise CodexError(f"codex app-server refused {method}: {text(reason or error)}")
            return message.get("result")

    def close(self) -> None:
        """Ends the server by the account's end (the deadline plus CLEANUP): a moment to exit on
        its own once stdin closes, then SIGKILL for its whole process group, so a child it
        started cannot keep the pipes and the reading threads alive."""
        end = self.deadline + CLEANUP

        def left() -> float:
            return max(end - time.monotonic(), 0.05)

        try:
            self.proc.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass
        try:
            self.proc.wait(timeout=min(left(), 1.0))
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.proc.wait(timeout=left())
        except subprocess.TimeoutExpired:
            log.warning("codex app-server (pid %d) did not end after SIGKILL", self.proc.pid)
        # Close a pipe only once its reader is done: closing a buffered pipe waits for the reader's
        # lock, and a reader still blocked means some process outside the group holds the pipe.
        # A pipe whose reader never started has nothing to wait for.
        readers = {thread.name: thread for thread in self._threads}
        for name, pipe in (("codex-stdout", self.proc.stdout), ("codex-stderr", self.proc.stderr)):
            thread = readers.get(name)
            if thread is not None:
                thread.join(timeout=left())
                if thread.is_alive():
                    log.warning("a process outside codex app-server's group still holds its %s", thread.name)
                    continue
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass

    def __enter__(self) -> AppServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _account(server: AppServer, version: str) -> dict[str, Any]:
    """Starts the conversation and asks who is signed in; an empty dict for nobody."""
    server.request("initialize", {"clientInfo": {"name": "quotalens", "title": "quotalens", "version": version}})
    server.notify("initialized")
    account = server.request("account/read", {"refreshToken": False})
    signed_in = account.get("account") if isinstance(account, dict) else None
    return signed_in if isinstance(signed_in, dict) else {}


def email(home: Path, command: list[str], version: str, timeout: float) -> str:
    """The address the account in this directory is signed in with, or "" when Codex does not say."""
    env = {**os.environ, "CODEX_HOME": str(home)}
    try:
        with AppServer(command, env, time.monotonic() + max(timeout - CLEANUP, 0.1)) as server:
            address = _account(server, version).get("email")
    except CodexError as e:
        log.warning("codex did not say who signed in: %s", e)
        return ""
    return address if is_email(address) else ""


def read(name: str, home: Path, command: list[str], version: str, now: dt.datetime,
         timeout: float = TIMEOUT) -> Reading:
    """The account's limits as one Reading. Raises CodexError when they cannot be read."""
    if not home.is_dir():
        raise CodexError(login_hint(name))
    env = {**os.environ, "CODEX_HOME": str(home)}
    with AppServer(command, env, time.monotonic() + max(timeout - CLEANUP, 0.1)) as server:
        signed_in = _account(server, version)
        if signed_in.get("type") != "chatgpt":
            raise CodexError(login_hint(name))
        # The page shows the address; a missing or odd one leaves only the account's name.
        email = signed_in.get("email") if is_email(signed_in.get("email")) else ""
        try:
            limits = server.request("account/rateLimits/read")
        except CodexError as e:
            e.email = email  # a failed read still says which address the account is on now
            raise
    try:
        return to_reading(name, limits, now, email)
    except (TypeError, ValueError, AttributeError) as e:
        log.warning("codex limits for %s in a shape quotalens does not read: %s", name, text(e))
        error = CodexError("codex app-server sent the limits in a shape quotalens does not read")
        error.email = email
        raise error from None


def _number(value: Any) -> bool:
    """An int or a finite float that a share, a time or a count can be. The int is bounded first:
    math.isfinite turns a huge int into a float and overflows."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return abs(value) < MAX_NUMBER if isinstance(value, int) else math.isfinite(value) and abs(value) < MAX_NUMBER


def _time(seconds: Any) -> dt.datetime | None:
    """A Unix time in seconds, or None when it is missing or out of range."""
    if not _number(seconds):
        return None
    try:
        when = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return when if EARLIEST <= when < LATEST else None


def _slug(limit_id: str, room: int) -> str:
    return SLUG.sub("_", limit_id.lower()).strip("_")[:room].rstrip("_") or "limit"


def _unique(prefix: str, taken: set[str]) -> str:
    """A prefix no other limit uses: a-b and a_b, or two ids cut to the same length, get _2, _3."""
    if not any(name.startswith(prefix + "_") for name in taken) and prefix not in taken:
        return prefix
    for n in range(2, 100):
        tail = f"_{n}"
        candidate = prefix[:29 - len(tail)].rstrip("_") + tail
        if not any(name.startswith(candidate + "_") for name in taken):
            return candidate
    raise ValueError("too many limits with one name")


def _windows(snapshot: Any, prefix: str) -> list[Window]:
    if not isinstance(snapshot, dict):
        return []
    found = []
    for key in ("primary", "secondary"):
        w = snapshot.get(key)
        if w is None:
            continue
        # A window that is there but malformed fails the read, so the last good numbers stay.
        if not isinstance(w, dict) or not _number(w.get("usedPercent")):
            raise ValueError(f"{key} window is malformed")
        minutes = w.get("windowDurationMins", w.get("windowMinutes"))
        length = minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and 0 < minutes <= MAX_MINUTES else None
        used = min(max(float(w["usedPercent"]), 0.0), MAX_USED_PERCENT)
        found.append(Window(prefix + key, used, _time(w.get("resetsAt")), length))
    return found


def _passes(summary: Any) -> tuple[int | None, dt.datetime | None]:
    if not isinstance(summary, dict):
        return None, None
    count = summary.get("availableCount")
    if not isinstance(count, int) or isinstance(count, bool):
        return None, None
    expiries = [_time(c.get("expiresAt")) for c in summary.get("credits") or []
                if isinstance(c, dict) and c.get("status") == "available"]
    known = [e for e in expiries if e is not None]
    return min(max(count, 0), MAX_RESET_PASSES), min(known) if known else None


def to_reading(name: str, result: Any, now: dt.datetime, email: str = "") -> Reading:
    """A Reading from account/rateLimits/read: the main limit's windows as primary and secondary,
    any other limit's with its id in front, and the reset passes. rateLimits is required; an
    answer without it is not a reading of no limits."""
    if not isinstance(result, dict) or not isinstance(result.get("rateLimits"), dict):
        raise ValueError("the answer has no rateLimits")
    main = result["rateLimits"]
    windows = _windows(main, "")
    taken = {w.name for w in windows}
    others = result.get("rateLimitsByLimitId")
    for limit_id, snapshot in sorted(others.items()) if isinstance(others, dict) else []:
        if len(windows) >= MAX_WINDOWS:
            break  # a reading holds no more; the rest would only be named to be dropped
        if not isinstance(limit_id, str) or limit_id == main.get("limitId"):
            continue
        found = _windows(snapshot, "")
        if not found:
            continue
        prefix = _unique(_slug(limit_id, 29), taken)
        for w in found:
            named = Window(f"{prefix}_{w.name}", w.used_percent, w.resets_at, w.length_minutes)
            windows.append(named)
            taken.add(named.name)
    passes, expire = _passes(result.get("rateLimitResetCredits"))
    return Reading("codex", name, now, tuple(windows[:MAX_WINDOWS]), reset_passes=passes,
                   reset_passes_expire_at=expire, email=email)

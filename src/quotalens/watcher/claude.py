"""Reads one Claude account's limits through Claude Code itself (PLAN P1, M2).

The watcher runs the Claude Code CLI in print mode with the account's own CLAUDE_CONFIG_DIR and
sends `/usage` as the one user message on stdin (stream-json). Claude Code answers with an
assistant message that carries `usage_report`, the structured copy of the report its usage
panel shows. The Agent SDK documents that field as SDKUsageReport (experimental); the Python SDK
drops it, so the CLI's own stream is read instead.

`/usage` is a local command and makes no model request. Every run is checked for that from what
it wrote (no turns, no API time, no tokens, no cost), even a run that timed out or failed; a run
that shows a model turn, or a result that does not say, stops the account being read again
until the watcher restarts (PLAN, Not doing). No token leaves the tool and no service endpoint is called directly.

After a good read, `claude auth status --json` in the same directory gives the address the account
is signed in with (PLAN P8); when it does not, the reading goes without it. So does a reading
during which the sign-in file changed, even when it was changed back before the end: a new login
in between could pair one login's limits with another's address.

One account gets TIMEOUT seconds in all, counted from the start of the read: the file checks and
the cleanup are included. The CLI runs in a process group of its own; on a timeout or too much
output, it and every process it started are killed, those that left the group included.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..reading import EARLIEST, LATEST, MAX_USED_PERCENT, MAX_WINDOWS, Reading, Window, is_email, without_emails

log = logging.getLogger(__name__)
TIMEOUT = 60  # seconds for one account, the cleanup included
CLEANUP = 2  # seconds of TIMEOUT kept for stopping the CLI and what it started
MAX_OUTPUT = 16 * 1024 * 1024  # bytes of stdout read from one run
MAX_STDERR = 64 * 1024  # bytes of stderr kept
CHUNK = 64 * 1024
MAX_NAME = 40  # characters in a window name (reading.WINDOW_NAME)
MAX_NUMBER = 10**15  # bigger numbers are not a share, a count or a time this reads
MAX_UNVERIFIED = 3  # runs in a row without a result before an account stops being read
ROW_FIELDS = ("kind", "group", "percent", "resets_at", "severity", "is_active")  # SDKUsageReport, required
FIVE_HOURS, WEEK = 300, 7 * 24 * 60
SLUG = re.compile(r"[^a-z0-9]+")
TOKENISH = re.compile(r"[A-Za-z0-9_\-.+/=]{24,}")  # long runs that could be a key or token, kept out of logs
# Print mode with the stream-json protocol on both ends. No session file, no settings, hooks or
# MCP servers from anywhere: the read needs none of them, and they could make it do more.
ARGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config")
MESSAGE = (json.dumps({"type": "user", "message": {"role": "user", "content": "/usage"}}) + "\n").encode()
# After a good read, the address the account is signed in with, from the CLI's own sign-in
# report. It is a local command; a failed one only leaves the address out of the reading.
AUTH_ARGS = ("auth", "status", "--json")
AUTH_TIMEOUT = 10  # seconds, taken from what is left of TIMEOUT
MIN_RUN = 0.2  # seconds left of TIMEOUT below which a CLI run is not started
MAX_AUTH = 64 * 1024  # bytes of the sign-in report read
POLL = 0.05  # seconds between looks at the sign-in file during a read
# Claude Code's own switches and other ways to authenticate (an API key, a token, a cloud
# provider) would read some other account, or no plan at all, instead of the login stored in
# the account's directory. CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC is among them: measured, with
# it /usage answers at once without fetching the plan's usage.
FOREIGN_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_CONFIG_DIR", "AWS_BEARER_TOKEN_BEDROCK")
SPENT = "a usage read made a model request, so quotalens stopped reading this account until the watcher restarts"
UNVERIFIED = (f"{MAX_UNVERIFIED} usage reads in a row ended without showing they made no model request, so "
              "quotalens stopped reading this account until the watcher restarts; see the watcher log")
LOGIN_WORDS = re.compile(r"log ?in|logged out|sign ?in|/login|auth", re.IGNORECASE)

# Accounts no longer read, with the reason shown for them: a run spent the limits, a result could
# not show it did not, or MAX_UNVERIFIED runs in a row ended without a result. Kept for the life of
# the process: a read that may cost the limits it watches is not run again on a timer.
_spending: dict[str, str] = {}
_unverified: dict[str, int] = {}  # runs in a row without a result, per account


class ClaudeError(Exception):
    """A read that failed. The message goes on the page: fixed wording that names what to do,
    never text from the CLI, which could carry anything."""


def text(value: object, limit: int = 200) -> str:
    """Text fit for a log line: valid UTF-8, short, and addresses and long token-like runs cut out."""
    return TOKENISH.sub("[…]", without_emails(str(value).encode("utf-8", "replace").decode("utf-8")))[:limit]


def login_hint(name: str) -> str:
    return f"not signed in to Claude; sign in with the watcher's login command: login claude {name} (README)"


def login_env(home: Path) -> dict[str, str]:
    """The environment for Claude Code with this account: its directory, and nothing else that
    could authenticate or change what the CLI does."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(FOREIGN_PREFIXES)}
    env.update(CLAUDE_CONFIG_DIR=str(home), DISABLE_AUTOUPDATER="1")
    return env


def _descendants(root: int) -> list[int]:
    """Every process below root by parent id, those in sessions of their own included. Linux
    /proc only; elsewhere none, and the process group kill is all there is."""
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as f:
                ppid = int(f.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry))
    found, todo = [], [root]
    while todo:
        for child in children.get(todo.pop(), []):
            found.append(child)
            todo.append(child)
    return found


def _pipe_holders(inodes: set[int]) -> list[int]:
    """Processes other than this one that hold one of the given pipes open, found through
    /proc/<pid>/fd. Linux only; elsewhere none."""
    targets = {f"pipe:[{inode}]" for inode in inodes}
    me = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    found = []
    for entry in entries:
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            fds = os.listdir(f"/proc/{entry}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{entry}/fd/{fd}") in targets:
                    found.append(int(entry))
                    break
            except OSError:
                continue
    return found


def _kill(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class _Capture(threading.Thread):
    """Reads one pipe to its end, keeping at most `limit` bytes; past that it sets `over` and
    stops keeping, and the run is ended."""

    def __init__(self, pipe, limit: int, over: threading.Event, name: str) -> None:
        super().__init__(name=name, daemon=True)
        self.pipe, self.limit, self.over = pipe, limit, over
        self.data = bytearray()
        self.overflowed = False

    def run(self) -> None:
        while chunk := self.pipe.read1(CHUNK):
            if self.overflowed:
                continue
            self.data += chunk
            if len(self.data) > self.limit:
                self.overflowed = True
                del self.data[self.limit:]
                self.over.set()
        # Closed here as well: a pipe the run left to this thread is closed once its holder ends.
        self.pipe.close()


@dataclass
class _Run:
    out: bytes
    err: bytes
    code: int | None
    timed_out: bool
    overflowed: bool


NO_THREAD = "the watcher could not start a thread for claude; the next read tries again"


def _start(argv: list[str], home: Path, deadline: float, end: float) -> subprocess.Popen:
    """The CLI, started in a thread of its own so that a start still going at `deadline` is
    given up rather than waited for. The CLI and every process it starts hold a marker pipe from
    the moment it forks, so one that already runs while Popen has not handed it over yet is found
    by that and killed before `end`. A CLI that forks later still is killed as soon as Popen
    returns it."""
    lock = threading.Lock()
    state: dict[str, Any] = {}
    marker_read, marker_write = os.pipe()
    marker = os.fstat(marker_read).st_ino

    def start() -> None:
        try:
            with lock:
                if "given_up" in state:
                    return
            # A session of its own makes the CLI the leader of a new process group.
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=login_env(home), cwd=home, start_new_session=True, pass_fds=(marker_write,))
        except OSError as e:
            with lock:
                state["error"] = e
            return
        finally:
            # This side needs no end of the marker; the processes that hold it keep it findable.
            os.close(marker_read)
            os.close(marker_write)
        with lock:
            if "given_up" not in state:
                state["proc"] = proc
                return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()

    starter = threading.Thread(target=start, name="claude-start", daemon=True)
    try:
        starter.start()
    except RuntimeError:
        os.close(marker_read)
        os.close(marker_write)
        raise ClaudeError(NO_THREAD) from None
    starter.join(timeout=max(deadline - time.monotonic(), 0))
    with lock:
        state["given_up"] = True
        proc, error = state.get("proc"), state.get("error")
    if proc is not None:
        return proc
    if error is not None:
        raise ClaudeError(f"could not start the Claude Code CLI ({argv[0]}): {error.strerror or 'see the watcher log'}")
    # Killed and looked for again until none is left: a process that has exited holds no pipe.
    while (holders := _pipe_holders({marker})) and time.monotonic() < end:
        _kill(holders)
        time.sleep(0.02)
    log.warning("claude (%s) did not start in time", argv[0])
    raise ClaudeError("the Claude Code CLI did not start in time; the next read tries again")


def _run(command: list[str], home: Path, timeout: float, args: tuple[str, ...] = ARGS,
         message: bytes = MESSAGE, cleanup: float = CLEANUP) -> _Run:
    """One run of the CLI that ends, its cleanup included, within `timeout` seconds; the last
    `cleanup` of them are kept for stopping it."""
    # The CLI starts in the account's directory, so a relative path to it is made whole first.
    if os.sep in command[0] and not os.path.isabs(command[0]):
        command = [os.path.abspath(command[0]), *command[1:]]
    # Counted from before the start: a slow start spends the same time.
    deadline = time.monotonic() + max(timeout - cleanup, 0.05)
    end = deadline + cleanup
    proc = _start(command + list(args), home, deadline, end)
    over = threading.Event()
    out = _Capture(proc.stdout, MAX_OUTPUT, over, "claude-stdout")
    err = _Capture(proc.stderr, MAX_STDERR, over, "claude-stderr")
    inodes = {os.fstat(pipe.fileno()).st_ino for pipe in (proc.stdout, proc.stderr) if pipe is not None}
    started: list[_Capture] = []
    timed_out = False
    try:
        try:
            for capture in (out, err):
                capture.start()
                started.append(capture)
        except RuntimeError:
            raise ClaudeError(NO_THREAD) from None  # the CLI is stopped below
        try:
            assert proc.stdin is not None
            proc.stdin.write(message)
            proc.stdin.close()
        except OSError:
            pass  # a CLI that exits before reading shows up in what it wrote
        while proc.poll() is None:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            if over.wait(min(left, 0.05)):
                break
    finally:
        # While the CLI still runs, its children are found by parent id, those that left its
        # group included; then the group goes too.
        if proc.poll() is None:
            _kill(_descendants(proc.pid))
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=max(end - time.monotonic(), 0.05))
        except subprocess.TimeoutExpired:
            log.warning("claude (pid %d) did not end after SIGKILL", proc.pid)
        for capture in started:
            capture.join(timeout=min(0.2, max(end - time.monotonic(), 0.05)))
        if any(capture.is_alive() for capture in started):
            # A process that left the CLI's group still holds its output, even after the CLI
            # ended: found by the pipe it holds, and killed too.
            _kill(_pipe_holders(inodes))
        for capture in started:
            capture.join(timeout=max(end - time.monotonic(), 0.05))
            if capture.is_alive():
                log.warning("a process outside claude's group still holds its %s", capture.name)
        # A pipe is closed once nothing reads it; one a stuck thread still reads is left to it.
        for capture, pipe in ((out, proc.stdout), (err, proc.stderr)):
            if pipe is not None and not capture.is_alive():
                pipe.close()
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass  # a CLI that ended before reading leaves the write unflushed; closed all the same
    return _Run(bytes(out.data), bytes(err.data), proc.returncode, timed_out, out.overflowed or err.overflowed)


def _number(value: Any) -> float | None:
    """An int or a finite float a count, a share or a cost can be; None otherwise. An int is
    bounded before anything turns it into a float, which overflows for a huge one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return value if abs(value) < MAX_NUMBER else None
    return value if math.isfinite(value) and abs(value) < MAX_NUMBER else None


def _uses(usage: Any) -> bool:
    """Whether a usage object counts anything: any token counter or server tool request, at any
    depth (output_tokens_details.thinking_tokens) and inside lists. A counter that is not a number,
    a list or an object under a counter's name included, counts, and so does a usage that is not an
    object: neither can show nothing was used. It walks with a stack, so deep nesting cannot overflow."""
    if not isinstance(usage, dict):
        return True
    stack: list[tuple[str, Any]] = list(usage.items())
    while stack:
        key, value = stack.pop()
        if key.endswith(("_tokens", "_requests")):
            n = _number(value)
            if n is None or n != 0:
                return True
        elif isinstance(value, dict):
            stack.extend(value.items())
        elif isinstance(value, list):
            stack.extend((key, item) for item in value)
    return False


def spent(result: dict) -> bool:
    """Whether a result shows more than a local command: a turn, API time, a token, a cost or a
    model's usage. One that does not say, all of these and the usage's input and output counters,
    counts as spent. A local command's result carries an empty modelUsage, or none."""
    if _number(result.get("num_turns")) != 0 or _number(result.get("duration_api_ms")) != 0:
        return True
    if _number(result.get("total_cost_usd")) != 0:
        return True
    if "modelUsage" in result and result["modelUsage"] != {}:
        return True
    usage = result.get("usage")
    if not isinstance(usage, dict) or not {"input_tokens", "output_tokens"} <= usage.keys():
        return True
    return _uses(usage)


@dataclass
class _Stream:
    reports: list[dict]  # the assistant messages that carry usage_report
    results: list[dict]
    model_turn: bool  # an assistant message that is not a local command's output, or that counted tokens


def _parse(out: bytes) -> _Stream:
    stream = _Stream([], [], False)
    for raw in out.splitlines():
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        except RecursionError:
            # Nested too deep to read: it cannot show the run made no model request.
            stream.model_turn = True
            continue
        if not isinstance(message, dict):
            continue
        if message.get("type") == "assistant":
            body = message.get("message")
            # /usage comes back marked as a local command's output; anything else is the model.
            if "local_command_run" not in message or (isinstance(body, dict) and "usage" in body and _uses(body["usage"])):
                stream.model_turn = True
            if "usage_report" in message:
                stream.reports.append(message)
        elif message.get("type") == "result":
            stream.results.append(message)
    return stream


def _time(value: Any) -> dt.datetime | None:
    """None, or an ISO 8601 time with its offset in range; anything else is malformed."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"resets_at is not a string: {value!r}")
    when = dt.datetime.fromisoformat(value)  # ValueError for a string that is not a time
    if when.tzinfo is None:
        raise ValueError(f"resets_at has no offset: {value!r}")
    when = when.astimezone(dt.timezone.utc)
    if not EARLIEST <= when < LATEST:
        raise ValueError(f"resets_at out of range: {value!r}")
    return when


def _slug(value: str) -> str:
    return SLUG.sub("_", value.lower()).strip("_")


def _scope(row: dict) -> str:
    """model and surface display names, as a name part: Fable → fable."""
    scope = row.get("scope")
    if scope is None:
        return ""
    if not isinstance(scope, dict):
        raise ValueError("scope is not an object")
    parts = []
    for key in ("model", "surface"):
        item = scope.get(key)
        if item is None:
            continue
        if not isinstance(item, dict) or not isinstance(item.get("display_name", ""), (str, type(None))):
            raise ValueError(f"scope {key} is malformed")
        parts.append(_slug(item.get("display_name") or ""))
    return "_".join(p for p in parts if p)


def _window_name(kind: str, group: str | None, qualifier: str) -> tuple[str, int | None]:
    """The name and length of one row. Known kinds take the names the page already labels:
    five_hour, weekly, and seven_day_<model> for a model's weekly (Weekly Fable). Others keep
    their own kind."""
    if kind == "session" or group == "session":
        base, length = "five_hour", FIVE_HOURS
    elif kind.startswith("weekly") or group == "weekly":
        base, length = ("weekly" if kind == "weekly_all" and not qualifier else "seven_day"), WEEK
    else:
        base, length = _slug(kind) or "limit", None
    if base == "seven_day" and not qualifier:
        qualifier = _slug(kind.removeprefix("weekly")) or "scoped"
    return (f"{base}_{qualifier}" if qualifier else base), length


def _unique(name: str, taken: set[str]) -> str:
    name = name[:MAX_NAME].rstrip("_")
    if name not in taken:
        return name
    # A second plain weekly takes the prefix the page labels Weekly, so it reads Weekly 2.
    stem = "seven_day" if name == "weekly" else name
    for n in range(2, 100):
        tail = f"_{n}"
        candidate = stem[:MAX_NAME - len(tail)].rstrip("_") + tail
        if candidate not in taken:
            return candidate
    raise ValueError("too many limits with one name")


def _row(row: Any) -> tuple[str, str, float, dt.datetime | None, str]:
    """One row checked in full against SDKUsageReport: every required field there and of its
    type. Returns kind, group, percent, resets_at and the scope as a name part."""
    if not isinstance(row, dict):
        raise ValueError("a limit that is not an object")
    missing = [k for k in ROW_FIELDS if k not in row]
    if missing:
        raise ValueError(f"a limit without {', '.join(missing)}")
    kind, group = row["kind"], row["group"]
    if not isinstance(kind, str) or not kind:
        raise ValueError("a limit without a kind")
    if not isinstance(group, str):
        raise ValueError(f"limit {kind!r} has a group that is not a string")
    if not isinstance(row["severity"], str) or not isinstance(row["is_active"], bool):
        raise ValueError(f"limit {kind!r} has a malformed severity or is_active")
    percent = _number(row["percent"])
    if percent is None:
        raise ValueError(f"limit {kind!r} has no percent")
    return kind, group, percent, _time(row["resets_at"]), _scope(row)


def to_windows(limits: Any) -> tuple[Window, ...]:
    """usage_report.rate_limits.limits as windows, in the server's order. Every row is checked
    before any is used, so one malformed row fails the whole read and the last good numbers stay
    on the page. More rows than a reading holds fail it the same way: none is dropped unseen."""
    if not isinstance(limits, list):
        raise ValueError("limits is not a list")
    rows = [_row(row) for row in limits]
    if len(rows) > MAX_WINDOWS:
        raise ValueError(f"{len(rows)} limits, more than the {MAX_WINDOWS} a reading holds")
    windows: list[Window] = []
    taken: set[str] = set()
    for kind, group, percent, resets_at, qualifier in rows:
        name, length = _window_name(kind, group, qualifier)
        name = _unique(name, taken)
        taken.add(name)
        windows.append(Window(name, min(max(float(percent), 0.0), MAX_USED_PERCENT), resets_at, length))
    return tuple(windows)


def _expiry(value: Any) -> dt.datetime | None:
    try:
        return _time(value)
    except ValueError:
        return None


def email(name: str, home: Path, command: list[str], timeout: float) -> str:
    """The address the account is signed in with, from `claude auth status --json`, or "" when
    the CLI does not say it in time or in a shape this reads. The address itself is not logged."""
    try:
        # A short budget keeps half of itself for the cleanup, so the run still ends inside it.
        run = _run(command, home, timeout, AUTH_ARGS, b"", cleanup=min(CLEANUP, timeout / 2))
    except ClaudeError:
        log.warning("claude/%s: could not start the sign-in report; the page shows the account's name only", name)
        return ""
    if run.timed_out or run.overflowed or run.code != 0 or len(run.out) > MAX_AUTH:
        log.warning("claude/%s: no sign-in report (exit %s%s); the page shows the account's name only", name,
                    run.code, ", timed out" if run.timed_out else "")
        return ""
    try:
        report = json.loads(run.out)
    except ValueError:
        report = None
    address = report.get("email") if isinstance(report, dict) and report.get("loggedIn") is True else None
    if not is_email(address):
        log.warning("claude/%s: the sign-in report has no address quotalens reads", name)
        return ""
    return address


def _sign_in(credentials: Path) -> bytes | None:
    """A digest of the sign-in file, to tell whether a login replaced it; only the digest is kept.
    A digest rather than the file's time: a write of the same sign-in does not count."""
    try:
        return hashlib.sha256(credentials.read_bytes()).digest()
    except OSError:
        return None


class _SignInWatch:
    """The sign-in file through the whole read, so that a login that replaced it and was replaced
    back before the end still counts as a change. Its status is looked at every POLL seconds and
    the file hashed again only when the status moved. A file caught in the middle of a write,
    missing or not whole JSON, is looked at again at the next poll rather than counted; the last
    look counts any difference. A watch that could not start sees nothing, so it counts as a change."""

    def __init__(self, credentials: Path) -> None:
        self.credentials = credentials
        self.first = _sign_in(credentials)
        self.status: tuple[int, ...] | None = None
        self.moved = False
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._poll, name="claude-sign-in", daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.moved = True

    def _look(self, last: bool = False) -> None:
        try:
            st = self.credentials.stat()
            status: tuple[int, ...] | None = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            status = None
        if not last and status is not None and status == self.status:
            return
        self.status = status
        try:
            data: bytes | None = self.credentials.read_bytes()
        except OSError:
            data = None
        if not last and not _whole(data):
            self.status = None  # mid-write: looked at again at the next poll
            return
        if (None if data is None else hashlib.sha256(data).digest()) != self.first:
            self.moved = True

    def _poll(self) -> None:
        while not self.done.wait(POLL):
            self._look()

    def stop(self) -> None:
        self.done.set()
        if self.thread.is_alive():
            self.thread.join(timeout=1)

    def changed(self) -> bool:
        """Whether the sign-in changed at any look, the last one taken now."""
        self.stop()
        if self.thread.is_alive():
            return True  # a look that hangs cannot say; the address waits for the next read
        self._look(last=True)
        return self.moved


def _whole(data: bytes | None) -> bool:
    """Whether a sign-in file's bytes are whole JSON, as a write leaves them once it ends."""
    if data is None:
        return False
    try:
        json.loads(data)
    except (ValueError, RecursionError):
        return False
    return True


def read(name: str, home: Path, command: list[str], now: dt.datetime, timeout: float = TIMEOUT) -> Reading:
    """The account's limits as one Reading. Raises ClaudeError when they cannot be read."""
    end = time.monotonic() + timeout  # the file checks below spend the same time
    if name in _spending:
        raise ClaudeError(_spending[name])
    # Absolute: the CLI starts in this directory and reads CLAUDE_CONFIG_DIR from there.
    home = Path(os.path.abspath(home))
    credentials = home / ".credentials.json"  # where Claude Code keeps a claude.ai login on Linux
    if home.is_symlink() or credentials.is_symlink():
        raise ClaudeError(f"the account's directory or sign-in is a link, which quotalens does not follow; {login_hint(name)}")
    if not credentials.is_file():
        raise ClaudeError(login_hint(name))
    watch = _SignInWatch(credentials)
    try:
        return _read(name, home, command, now, end, watch)
    finally:
        watch.stop()


def _read(name: str, home: Path, command: list[str], now: dt.datetime, end: float, watch: _SignInWatch) -> Reading:
    left = end - time.monotonic()
    if left < MIN_RUN:
        log.warning("claude/%s: the checks of the sign-in file took the read's time", name)
        raise ClaudeError("claude did not report the usage in time; the next read tries again")
    run = _run(command, home, left, cleanup=min(CLEANUP, left / 2))
    stream = _parse(run.out)
    # Checked before anything else, a timed-out or failed run included: what it wrote before it
    # stopped can show a model turn. A run without a result cannot show it made none; it is tried
    # again, but only MAX_UNVERIFIED times in a row.
    if stream.model_turn or any(spent(r) for r in stream.results):
        _spending[name] = SPENT
        log.error("claude/%s: the /usage run spent the account's limits or could not show it did not: %s", name,
                  text([{k: r.get(k) for k in ("num_turns", "duration_api_ms", "total_cost_usd")} for r in stream.results]))
        raise ClaudeError(SPENT)
    if stream.results:
        _unverified.pop(name, None)
    else:
        _unverified[name] = _unverified.get(name, 0) + 1
        if _unverified[name] >= MAX_UNVERIFIED:
            _spending[name] = UNVERIFIED
            log.error("claude/%s: %d runs in a row without a result; not read again until the watcher restarts",
                      name, _unverified[name])
            raise ClaudeError(UNVERIFIED)
    # The CLI's own words stay at DEBUG: they could carry anything, so the usual log holds only
    # what kind of failure it was.
    log.debug("claude/%s: exit %s, stderr ends: %s", name, run.code,
              text(run.err.decode("utf-8", "replace").strip().splitlines()[-1:] or ""))
    if run.timed_out:
        log.warning("claude/%s: no report in time", name)
        raise ClaudeError("claude did not report the usage in time; the next read tries again")
    if run.overflowed:
        raise ClaudeError("claude wrote more output than a usage report; see the watcher log")
    if len(stream.results) != 1 or run.code != 0:
        log.warning("claude/%s: exit %s with %d results; QUOTALENS_LOG=DEBUG shows the CLI's stderr",
                    name, run.code, len(stream.results))
        raise ClaudeError("claude ended without a usable result; see the watcher log")
    result = stream.results[0]
    if result.get("is_error"):
        said = str(result.get("result") or "")
        about_login = bool(LOGIN_WORDS.search(said))
        log.warning("claude/%s: the CLI reported an error%s", name, " about the sign-in" if about_login else "")
        log.debug("claude/%s: the CLI said: %s", name, text(said))
        if about_login:
            raise ClaudeError(login_hint(name))
        raise ClaudeError("claude reported an error; see the watcher log")
    if not stream.reports:
        # Claude Code attaches the report only to a claude.ai login it knows the plan of.
        raise ClaudeError(f"claude sent no usage report; {login_hint(name)}")
    if len(stream.reports) > 1:
        log.warning("claude/%s: %d usage reports in one run", name, len(stream.reports))
        raise ClaudeError("claude sent more than one usage report in one run; see the watcher log")
    usage = stream.reports[0]["usage_report"]
    rate = usage.get("rate_limits") if isinstance(usage, dict) else None
    if not isinstance(rate, dict) or rate.get("limits") is None:
        raise ClaudeError("Claude Code could not get the plan's usage this time; the next read tries again")
    try:
        windows = to_windows(rate["limits"])
    except (TypeError, ValueError) as e:
        log.warning("claude usage for %s in a shape quotalens does not read", name)
        log.debug("claude/%s: %s", name, text(e))
        raise ClaudeError("claude sent the usage in a shape quotalens does not read; check the watcher log and "
                          "that the watcher runs the Claude Code version its image pins") from None
    left = end - time.monotonic()
    address = email(name, home, command, min(AUTH_TIMEOUT, left)) if left > MIN_RUN else ""
    if address and watch.changed():
        log.warning("claude/%s: the sign-in changed during the read; the address waits for the next read", name)
        address = ""
    return Reading("claude", name, now, windows, login_expires_at=_expiry(result.get("credential_expires_at")),
                   email=address)

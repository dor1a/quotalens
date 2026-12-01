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

One account gets TIMEOUT seconds in all, the cleanup included. The CLI runs in a process group
of its own; on a timeout or too much output, it and every process it started are killed, those
that left the group included.
"""

from __future__ import annotations

import datetime as dt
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

from ..reading import EARLIEST, LATEST, MAX_USED_PERCENT, MAX_WINDOWS, Reading, Window

log = logging.getLogger(__name__)
TIMEOUT = 60  # seconds for one account, the cleanup included
CLEANUP = 2  # seconds of TIMEOUT kept for stopping the CLI and what it started
MAX_OUTPUT = 16 * 1024 * 1024  # bytes of stdout read from one run
MAX_STDERR = 64 * 1024  # bytes of stderr kept
CHUNK = 64 * 1024
MAX_NAME = 40  # characters in a window name (reading.WINDOW_NAME)
FIVE_HOURS, WEEK = 300, 7 * 24 * 60
SLUG = re.compile(r"[^a-z0-9]+")
TOKENISH = re.compile(r"[A-Za-z0-9_\-.+/=]{24,}")  # long runs that could be a key or token, kept out of logs
# Print mode with the stream-json protocol on both ends. No session file, no settings, hooks or
# MCP servers from anywhere: the read needs none of them, and they could make it do more.
ARGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config")
MESSAGE = (json.dumps({"type": "user", "message": {"role": "user", "content": "/usage"}}) + "\n").encode()
# Claude Code's own switches and other ways to authenticate (an API key, a token, a cloud
# provider) would read some other account, or no plan at all, instead of the login stored in
# the account's directory. CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC is among them: measured, with
# it /usage answers at once without fetching the plan's usage.
FOREIGN_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDE_CONFIG_DIR", "AWS_BEARER_TOKEN_BEDROCK")
SPENT = "a usage read made a model request, so quotalens stopped reading this account until the watcher restarts"
LOGIN_WORDS = re.compile(r"log ?in|logged out|sign ?in|/login|auth", re.IGNORECASE)

# Accounts whose run spent anything, or whose result could not show it did not. Kept for the life of the
# process: a read that costs the limits it watches is not run again on a timer.
_spending: set[str] = set()


class ClaudeError(Exception):
    """A read that failed. The message goes on the page: fixed wording that names what to do,
    never text from the CLI, which could carry anything."""


def text(value: object, limit: int = 200) -> str:
    """Text fit for a log line: valid UTF-8, short, and long token-like runs cut out."""
    return TOKENISH.sub("[…]", str(value).encode("utf-8", "replace").decode("utf-8"))[:limit]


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


@dataclass
class _Run:
    out: bytes
    err: bytes
    code: int | None
    timed_out: bool
    overflowed: bool


def _run(command: list[str], home: Path, timeout: float) -> _Run:
    try:
        # A session of its own makes the CLI the leader of a new process group.
        proc = subprocess.Popen(command + list(ARGS), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=login_env(home), cwd=home, start_new_session=True)
    except OSError as e:
        raise ClaudeError(f"could not start the Claude Code CLI ({command[0]}): {e.strerror or 'see the watcher log'}") from None
    deadline = time.monotonic() + max(timeout - CLEANUP, 0.1)
    over = threading.Event()
    out = _Capture(proc.stdout, MAX_OUTPUT, over, "claude-stdout")
    err = _Capture(proc.stderr, MAX_STDERR, over, "claude-stderr")
    out.start()
    err.start()
    timed_out = False
    try:
        try:
            assert proc.stdin is not None
            proc.stdin.write(MESSAGE)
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
        end = deadline + CLEANUP
        try:
            proc.wait(timeout=max(end - time.monotonic(), 0.05))
        except subprocess.TimeoutExpired:
            log.warning("claude (pid %d) did not end after SIGKILL", proc.pid)
        for capture in (out, err):
            capture.join(timeout=max(end - time.monotonic(), 0.05))
            if capture.is_alive():
                log.warning("a process outside claude's group still holds its %s", capture.name)
    return _Run(bytes(out.data), bytes(err.data), proc.returncode, timed_out, out.overflowed or err.overflowed)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _uses(usage: Any) -> bool:
    """Whether a usage object counts anything: a token counter, a server tool request. A usage
    that is not an object counts, since it cannot show nothing was used."""
    if not isinstance(usage, dict):
        return True
    for key, value in usage.items():
        if key.endswith("_tokens") or key.endswith("_requests"):
            n = _number(value)
            if n is None or n != 0:
                return True
        elif key == "server_tool_use" and _uses(value):
            return True
    return False


def spent(result: dict) -> bool:
    """Whether a result shows more than a local command: a turn, API time, a token or a cost.
    One that does not say counts as spent."""
    if _number(result.get("num_turns")) != 0 or _number(result.get("duration_api_ms")) != 0:
        return True
    if _number(result.get("total_cost_usd")) != 0:
        return True
    return _uses(result.get("usage"))


@dataclass
class _Stream:
    report: dict | None  # the assistant message that carries usage_report
    results: list[dict]
    model_turn: bool  # an assistant message that is not a local command's output, or that counted tokens


def _parse(out: bytes) -> _Stream:
    stream = _Stream(None, [], False)
    for raw in out.splitlines():
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("type") == "assistant":
            body = message.get("message")
            # /usage comes back marked as a local command's output; anything else is the model.
            if "local_command_run" not in message or (isinstance(body, dict) and "usage" in body and _uses(body["usage"])):
                stream.model_turn = True
            if "usage_report" in message:
                stream.report = message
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


def _row(row: Any) -> tuple[str, str | None, float, dt.datetime | None, str]:
    """One row checked in full: kind, group, percent, resets_at, the scope as a name part."""
    if not isinstance(row, dict) or not isinstance(row.get("kind"), str) or not row["kind"]:
        raise ValueError("a limit without a kind")
    group = row.get("group")
    if group is not None and not isinstance(group, str):
        raise ValueError(f"limit {row['kind']!r} has a group that is not a string")
    percent = _number(row.get("percent"))
    if percent is None:
        raise ValueError(f"limit {row['kind']!r} has no percent")
    return row["kind"], group, percent, _time(row.get("resets_at")), _scope(row)


def to_windows(limits: Any) -> tuple[Window, ...]:
    """usage_report.rate_limits.limits as windows, in the server's order. Every row is checked
    before any is used, so one malformed row fails the whole read and the last good numbers stay
    on the page. Rows past what a reading holds are dropped after the check."""
    if not isinstance(limits, list):
        raise ValueError("limits is not a list")
    rows = [_row(row) for row in limits]
    windows: list[Window] = []
    taken: set[str] = set()
    for kind, group, percent, resets_at, qualifier in rows[:MAX_WINDOWS]:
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


def read(name: str, home: Path, command: list[str], now: dt.datetime, timeout: float = TIMEOUT) -> Reading:
    """The account's limits as one Reading. Raises ClaudeError when they cannot be read."""
    if name in _spending:
        raise ClaudeError(SPENT)
    # Absolute: the CLI starts in this directory and reads CLAUDE_CONFIG_DIR from there.
    home = Path(os.path.abspath(home))
    credentials = home / ".credentials.json"  # where Claude Code keeps a claude.ai login on Linux
    if home.is_symlink() or credentials.is_symlink():
        raise ClaudeError(f"the account's directory or sign-in is a link, which quotalens does not follow; {login_hint(name)}")
    if not credentials.is_file():
        raise ClaudeError(login_hint(name))
    run = _run(command, home, timeout)
    stream = _parse(run.out)
    # Checked before anything else, a timed-out or failed run included: what it wrote before it
    # stopped can show a model turn. A run that wrote nothing of the kind is retried next time.
    if stream.model_turn or any(spent(r) for r in stream.results):
        _spending.add(name)
        log.error("claude/%s: the /usage run spent the account's limits or could not show it did not: %s", name,
                  text([{k: r.get(k) for k in ("num_turns", "duration_api_ms", "total_cost_usd")} for r in stream.results]))
        raise ClaudeError(SPENT)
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
    if stream.report is None:
        # Claude Code attaches the report only to a claude.ai login it knows the plan of.
        raise ClaudeError(f"claude sent no usage report; {login_hint(name)}")
    usage = stream.report["usage_report"]
    rate = usage.get("rate_limits") if isinstance(usage, dict) else None
    if not isinstance(rate, dict) or rate.get("limits") is None:
        raise ClaudeError("Claude Code could not get the plan's usage this time; the next read tries again")
    try:
        windows = to_windows(rate["limits"])
    except (TypeError, ValueError) as e:
        log.warning("claude usage for %s in a shape quotalens does not read", name)
        log.debug("claude/%s: %s", name, text(e))
        raise ClaudeError("claude sent the usage in a shape quotalens does not read") from None
    return Reading("claude", name, now, windows, login_expires_at=_expiry(result.get("credential_expires_at")))

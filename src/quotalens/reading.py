"""What the watcher reads for one account and the server keeps: the share of each limit
window used and when it resets (PLAN P3)."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

SERVICES = ("claude", "codex")
ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
WINDOW_NAME = re.compile(r"[a-z0-9][a-z0-9_]{0,39}")
MAX_WINDOWS = 16
MAX_ERROR = 300
MAX_RESET_PASSES = 1000
MAX_FAILURES = 1_000_000
MAX_USED_PERCENT = 1000  # Codex documents that a window's share can go past 100
# Seconds between two reads of one account (PLAN P2). The server goes by it too, to tell when
# readings stop coming in.
DEFAULT_INTERVAL = 1800
MIN_INTERVAL = 300
MAX_INTERVAL = 24 * 60 * 60
# Far enough from datetime's own limits that any time zone can show a time in range.
EARLIEST = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
LATEST = dt.datetime(9000, 1, 1, tzinfo=dt.timezone.utc)
# 2026-11-26T13:00:00Z, with up to six digits of a second and an offset of +HH:MM or -HH:MM.
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](\d{2}):(\d{2}))")
ACCOUNT_RULE = "1 to 40 lowercase letters, digits and hyphens, starting with a letter or digit"
MAX_EMAIL = 254  # RFC 5321's limit on a forward path, the angle brackets taken off
EMAIL = re.compile(r"[^\s@]{1,64}@[^\s@]+")
# Starts only where a run of such characters starts, so a long line without an @ is scanned once
# rather than once from each of its characters.
EMAILISH = re.compile(r"(?<![^\s@])[^\s@]+@[^\s@]+")


def without_emails(text: str) -> str:
    """Text from a CLI with anything shaped like an address cut out, for logs and the page."""
    return EMAILISH.sub("[email]", text)


def parse_interval(text: str | None) -> int:
    """QUOTALENS_INTERVAL in seconds. Raises ValueError for anything out of range."""
    raw = text or str(DEFAULT_INTERVAL)
    if not raw.isascii() or not raw.isdigit() or not MIN_INTERVAL <= int(raw) <= MAX_INTERVAL:
        raise ValueError(f"QUOTALENS_INTERVAL needs {MIN_INTERVAL} to {MAX_INTERVAL} seconds, got {raw!r}")
    return int(raw)


def is_email(value: object) -> bool:
    """One address the services show for a sign-in: printable, no spaces, one @ with text on
    both sides. Not a full RFC 5322 check; the page only shows it."""
    return (isinstance(value, str) and len(value) <= MAX_EMAIL and value.isprintable()
            and EMAIL.fullmatch(value) is not None)


def _utc(value: object, what: str, optional: bool = True) -> dt.datetime | None:
    """The same time in UTC, so that comparing two times never depends on their zones."""
    if value is None and optional:
        return None
    if not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} needs a time with its zone")
    try:
        inside = EARLIEST <= value < LATEST
    except OverflowError:
        inside = False
    if not inside:
        raise ValueError(f"{what} is out of range: {value.isoformat()}")
    return value.astimezone(dt.timezone.utc)


def parse_time(value: object) -> dt.datetime | None:
    """An ISO 8601 time with its zone, or None. A time without a zone is refused: the watcher
    and the server may sit in different zones."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"time is not a string: {value!r}")
    match = ISO_TIME.fullmatch(value)
    if not match or (match[1] and (int(match[1]) > 23 or int(match[2]) > 59)):
        raise ValueError(f"time is not ISO 8601 with its zone: {value!r}")
    when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    try:
        when = when.astimezone(dt.timezone.utc)
    except OverflowError:
        raise ValueError(f"time is out of range: {value!r}") from None
    return _utc(when, "time")


def time_text(when: dt.datetime | None) -> str | None:
    return None if when is None else when.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Window:
    """One limit window: five_hour, weekly, a model's weekly, Codex's primary or secondary."""

    name: str
    used_percent: float
    resets_at: dt.datetime | None = None
    length_minutes: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not WINDOW_NAME.fullmatch(self.name):
            raise ValueError(f"bad window name: {self.name!r}")
        if isinstance(self.used_percent, bool) or not isinstance(self.used_percent, (int, float)):
            raise ValueError(f"used_percent is not a number: {self.used_percent!r}")
        if not 0 <= self.used_percent <= MAX_USED_PERCENT:
            raise ValueError(f"used_percent out of 0..{MAX_USED_PERCENT}: {self.used_percent!r}")
        object.__setattr__(self, "resets_at", _utc(self.resets_at, "resets_at"))
        if self.length_minutes is not None and (
                isinstance(self.length_minutes, bool) or not isinstance(self.length_minutes, int)
                or not 0 < self.length_minutes <= 366 * 24 * 60):
            raise ValueError(f"bad length_minutes: {self.length_minutes!r}")

    def to_json(self) -> dict:
        return {"name": self.name, "used_percent": self.used_percent,
                "resets_at": time_text(self.resets_at), "length_minutes": self.length_minutes}

    @classmethod
    def from_json(cls, data: object) -> Window:
        if not isinstance(data, dict):
            raise ValueError("window is not an object")
        try:
            return cls(data["name"], data["used_percent"], parse_time(data.get("resets_at")), data.get("length_minutes"))
        except KeyError as e:
            raise ValueError(f"window is missing {e.args[0]}") from None


@dataclass(frozen=True)
class Reading:
    """The latest reading of one account. `error` is why the last read failed, with the
    windows of the last good one kept. `reset_passes` is how many limit resets the account
    can still use (Codex's rate limit reset credits), None when the service does not say;
    `reset_passes_expire_at` is when the first of them runs out. `tried_at` is when a read last
    failed after this one, so the server can tell the latest attempt from the last good data, and
    `failures` how many reads in a row have failed; the server counts them. `answered` is whether a
    read has ever worked, which the server remembers too: a good one can bring no numbers.
    `email` is the address the account is signed in with, empty when the service did not say."""

    service: str
    account: str
    read_at: dt.datetime
    windows: tuple[Window, ...] = field(default_factory=tuple)
    error: str = ""
    login_expires_at: dt.datetime | None = None
    reset_passes: int | None = None
    reset_passes_expire_at: dt.datetime | None = None
    tried_at: dt.datetime | None = None
    email: str = ""
    failures: int = 0
    answered: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.service, str) or self.service not in SERVICES:
            raise ValueError(f"unknown service: {self.service!r}")
        if not isinstance(self.account, str) or not ACCOUNT_NAME.fullmatch(self.account):
            raise ValueError(f"bad account name {self.account!r}: {ACCOUNT_RULE}")
        object.__setattr__(self, "read_at", _utc(self.read_at, "read_at", optional=False))
        object.__setattr__(self, "login_expires_at", _utc(self.login_expires_at, "login_expires_at"))
        object.__setattr__(self, "reset_passes_expire_at",
                           _utc(self.reset_passes_expire_at, "reset_passes_expire_at"))
        object.__setattr__(self, "tried_at", _utc(self.tried_at, "tried_at"))
        if self.reset_passes is not None and (
                isinstance(self.reset_passes, bool) or not isinstance(self.reset_passes, int)
                or not 0 <= self.reset_passes <= MAX_RESET_PASSES):
            raise ValueError(f"reset_passes needs 0 to {MAX_RESET_PASSES}: {self.reset_passes!r}")
        if not isinstance(self.windows, tuple) or not all(isinstance(w, Window) for w in self.windows):
            raise ValueError("windows is not a tuple of windows")
        if len(self.windows) > MAX_WINDOWS:
            raise ValueError(f"more than {MAX_WINDOWS} windows")
        if len({w.name for w in self.windows}) != len(self.windows):
            raise ValueError("two windows with one name")
        if not isinstance(self.error, str) or len(self.error) > MAX_ERROR:
            raise ValueError("error is not a short string")
        try:
            self.error.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("error is not valid text") from None
        if self.email != "" and not is_email(self.email):
            raise ValueError("email is not an address")
        if isinstance(self.failures, bool) or not isinstance(self.failures, int) or not 0 <= self.failures <= MAX_FAILURES:
            raise ValueError(f"failures needs 0 to {MAX_FAILURES}: {self.failures!r}")

    @property
    def key(self) -> tuple[str, str]:
        return self.service, self.account

    @property
    def last_at(self) -> dt.datetime:
        """When the account was last read or tried."""
        return max(self.read_at, self.tried_at or self.read_at)

    @property
    def never_read(self) -> bool:
        """Whether every read so far has failed; `read_at` is then the first try."""
        return bool(self.error) and not self.windows and self.reset_passes is None and not self.answered

    def to_json(self) -> dict:
        return {"service": self.service, "account": self.account, "read_at": time_text(self.read_at),
                "windows": [w.to_json() for w in self.windows], "error": self.error,
                "login_expires_at": time_text(self.login_expires_at), "reset_passes": self.reset_passes,
                "reset_passes_expire_at": time_text(self.reset_passes_expire_at), "tried_at": time_text(self.tried_at),
                "email": self.email, "failures": self.failures, "answered": self.answered}

    @classmethod
    def from_json(cls, data: object) -> Reading:
        """A reading from its JSON form. Raises ValueError for anything malformed."""
        if not isinstance(data, dict):
            raise ValueError("reading is not an object")
        try:
            windows = data.get("windows", [])
            if not isinstance(windows, list):
                raise ValueError("windows is not a list")
            read_at = parse_time(data["read_at"])
            if read_at is None:
                raise ValueError("read_at is missing")
            return cls(data["service"], data["account"], read_at,
                       tuple(Window.from_json(w) for w in windows), data.get("error", ""),
                       parse_time(data.get("login_expires_at")), data.get("reset_passes"),
                       parse_time(data.get("reset_passes_expire_at")), parse_time(data.get("tried_at")),
                       data.get("email", ""), data.get("failures", 0), data.get("answered") is True)
        except KeyError as e:
            raise ValueError(f"missing field: {e.args[0]}") from None

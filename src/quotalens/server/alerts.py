"""Alerts: what has changed since a channel was last told, and telling it (notify.py).

Told once each: a limit window that gets to 90% and to 100%, its reset after that, a Claude sign-in
that ends within 3 days and one that has ended, an account that cannot be read and one that can be
again, and readings that stop coming in and start again. What a channel was told is kept in a
file next to the readings and moves on only when the channel took the message, so one it did not
take is tried again and a restart repeats nothing. An account that is signed out keeps what was
told about it for an hour, so signing in again repeats nothing either."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from zoneinfo import ZoneInfo

from ..files import replace_file, set_aside
from ..reading import Reading, Window, parse_time, time_text, without_emails
from ..store import Key, Store
from . import notify
from .config import Config
from .i18n import tr
from .notify import BAD, GOOD, PLAIN, WARN, Group, Line
from .page import NEAR, SIGN_IN_WARNING, clock_text, percent_text, quiet_limit, reset_text, shown_names, span_text, window_label
from .page import WARN as CLEAR  # a window told about counts as reset once it is below this
from .window import SERVICE_NAMES

log = logging.getLogger(__name__)
FORMAT = 1
EVERY = 300  # seconds between two looks
FULL = 100
FAILURES = 2  # reads in a row that have to fail before that is told
SAME = dt.timedelta(hours=1)  # two times of one reset or one sign-in's end are never further apart
SLIGHT = dt.timedelta(minutes=5)  # a reset that moves by no more than this is the same one
DROP = 5  # a window this many points under what was told has not just been corrected
GONE = dt.timedelta(hours=1)  # an account signed out and in again within this goes on as it was
SLEEP = dt.timedelta(minutes=1)  # a clock that is ahead by more than this was not just set right
MAX_NAME = 80
MAX_REASON = 160
# In the order a message has them.
KINDS = {"quiet": ("No readings coming in", BAD), "back": ("Readings coming in again", GOOD),
         "full": ("Limit reached", BAD), "near": ("Near a limit", WARN), "reset": ("Limit reset", GOOD),
         "ended": ("Sign-in ended", BAD), "ending": ("Sign-in ending", WARN),
         "failing": ("Cannot be read", BAD), "readable": ("Read again", GOOD)}


@dataclass(frozen=True)
class Event:
    kind: str
    reading: Reading | None = None
    window: Window | None = None


@dataclass(frozen=True)
class Level:
    """How far a window had got when it was told, and what tells its next period apart."""

    percent: int  # NEAR or FULL
    resets_at: dt.datetime | None
    length_minutes: int | None


@dataclass(frozen=True)
class Told:
    """What a channel was told about one account and still holds."""

    email: str = ""  # another one under the same name is another account
    windows: dict[str, Level] = field(default_factory=dict)
    sign_in: str = ""  # ending or ended
    sign_in_ends_at: dt.datetime | None = None
    failing: bool = False
    gone_at: dt.datetime | None = None  # when the account was first missing

    def to_json(self) -> dict:
        return {"email": self.email, "sign_in": self.sign_in, "sign_in_ends_at": time_text(self.sign_in_ends_at), "failing": self.failing,
                "gone_at": time_text(self.gone_at),
                "windows": {name: {"percent": w.percent, "resets_at": time_text(w.resets_at), "length_minutes": w.length_minutes}
                            for name, w in self.windows.items()}}

    @classmethod
    def from_json(cls, data: dict) -> Told:
        windows = {}
        for name, w in data["windows"].items():
            checked = Window(name, 0, parse_time(w["resets_at"]), w["length_minutes"])
            if w["percent"] not in (NEAR, FULL):
                raise ValueError("bad percent")
            windows[name] = Level(w["percent"], checked.resets_at, checked.length_minutes)
        ends = parse_time(data["sign_in_ends_at"])
        if data["sign_in"] not in (("ending", "ended") if ends else ("",)) or not isinstance(data["email"], str):
            raise ValueError("bad account")
        return cls(data["email"], windows, data["sign_in"], ends, data["failing"] is True, parse_time(data.get("gone_at")))  # not in the first 0.1.0 images


@dataclass(frozen=True)
class State:
    """What one channel was told and still holds."""

    accounts: dict[Key, Told] = field(default_factory=dict)
    quiet: bool = False

    def to_json(self) -> dict:
        return {"accounts": {"/".join(key): told.to_json() for key, told in self.accounts.items()}, "quiet": self.quiet}

    @classmethod
    def from_json(cls, data: dict) -> State:
        """Raises ValueError, TypeError, KeyError or AttributeError for anything malformed."""
        accounts = {}
        for name, told in data["accounts"].items():
            service, account = name.split("/")
            accounts[service, account] = Told.from_json(told)
        return cls(accounts, data["quiet"] is True)


def _anew(before: Level, w: Window, read_at: dt.datetime) -> bool:
    """Whether a window has started again since it was told. A reset pass used early in a window moves
    its end by less than an hour; the share then falls, or the end it was told with has passed."""
    if w.used_percent < CLEAR:
        return True
    if w.resets_at is None or before.resets_at is None:
        return False
    moved = w.resets_at - before.resets_at
    return moved > SAME or (moved > SLIGHT and (before.resets_at <= read_at or w.used_percent < before.percent - DROP))


def _look_at_windows(r: Reading, told: dict[str, Level], now: dt.datetime) -> tuple[list[Event], dict[str, Level]]:
    if r.never_read:
        return [], told
    events, kept = [], {}
    for w in r.windows:
        before = told.get(w.name)
        # Numbers from before a reset that has passed say nothing new; the next reading does.
        if w.resets_at is None or w.resets_at > now:
            percent = FULL if w.used_percent >= FULL else NEAR if w.used_percent >= NEAR else 0
            if before and _anew(before, w, r.read_at):
                before = None
                if not percent:
                    events.append(Event("reset", r, w))
            if percent > (before.percent if before else 0):
                before = Level(percent, w.resets_at, w.length_minutes)
                events.append(Event("full" if percent == FULL else "near", r, w))
        if before:
            kept[w.name] = before
    # A five-hour window that is not in use is not in the report at all.
    for name in sorted(told.keys() - {w.name for w in r.windows}):
        before = told[name]
        if before.resets_at is None:
            continue
        if before.resets_at > r.read_at:
            kept[name] = before
        else:
            events.append(Event("reset", r, Window(name, 0, None, before.length_minutes)))
    return events, kept


def _look_at(r: Reading, told: Told, now: dt.datetime) -> tuple[list[Event], Told]:
    if told.email and r.email and told.email != r.email:
        told = Told()
    events, windows = _look_at_windows(r, told.windows, now)

    sign_in, ends = "", r.login_expires_at
    if ends is not None and ends - now <= SIGN_IN_WARNING:
        sign_in = "ended" if ends <= now else "ending"
        same = told.sign_in_ends_at is not None and abs(told.sign_in_ends_at - ends) <= SAME
        if not same or (told.sign_in, sign_in) == ("ending", "ended"):
            events.append(Event(sign_in, r))
        else:
            sign_in, ends = told.sign_in, told.sign_in_ends_at

    failing = told.failing and bool(r.error)
    if told.failing and not r.error:
        events.append(Event("readable", r))
    # A sign-in that has ended was told as that.
    elif not told.failing and r.failures >= FAILURES and sign_in != "ended":
        failing = True
        events.append(Event("failing", r))
    return events, Told(r.email or told.email, windows, sign_in, ends if sign_in else None, failing)


def look(readings: list[Reading], state: State, now: dt.datetime, since: dt.datetime, interval: int) -> tuple[list[Event], State]:
    """What to tell a channel that was told `state`, and its state afterwards. The server has been
    up since `since`; readings cannot have come in before that. Accounts that are no longer there
    are forgotten without a word, once they have been gone for a while."""
    events: list[Event] = []
    accounts = {}
    for r in readings:
        told = state.accounts.get(r.key, Told())
        found, told = _look_at(r, Told() if told.gone_at and r.last_at - told.gone_at >= GONE else told, now)
        events += found
        if told != Told(told.email):  # there is something to hold
            accounts[r.key] = told
    for key in state.accounts.keys() - {r.key for r in readings}:
        told = state.accounts[key]
        gone_at = told.gone_at or now
        if now - gone_at < GONE:
            accounts[key] = replace(told, gone_at=gone_at)
    quiet = False
    if readings:
        newest = max(readings, key=lambda r: r.last_at)
        quiet = now - (newest.last_at if state.quiet else max(newest.last_at, since)) >= quiet_limit(interval)
        if quiet != state.quiet:
            events.append(Event("quiet" if quiet else "back", newest))
    return events, State(accounts, quiet)


def _details(event: Event, now: dt.datetime, zone: ZoneInfo | None, lang: str) -> tuple[str, ...]:
    """What happened, a line for each part."""
    r, w = event.reading, event.window
    if event.kind == "quiet":
        return (tr(lang, "No reading has come in for {span}. Check that the watcher is running.", span=span_text(now - r.last_at, lang)),)
    if event.kind == "back":
        return (tr(lang, "The watcher sends readings again."),)
    if w is not None:
        label = window_label(w, lang)
        used = f"{label} {tr(lang, '{percent}% used', percent=percent_text(w.used_percent))}"
        if event.kind != "reset":
            return used, reset_text(w, now, zone, lang, clock_first=True)
        return (used if w in r.windows else label,)
    if event.kind in ("ending", "ended"):
        ends = r.login_expires_at
        text = tr(lang, "sign-in ended") if event.kind == "ended" else tr(lang, "sign-in ends in {span}", span=span_text(ends - now, lang))
        return text, clock_text(ends, now, zone, lang)
    ago = span_text(max(now - r.read_at, dt.timedelta()), lang)
    if event.kind == "readable":
        return (tr(lang, "read {span} ago", span=ago),)
    reason = " ".join(without_emails(r.error).split())
    reason = reason if len(reason) <= MAX_REASON else reason[:MAX_REASON - 1] + "…"
    return (tr(lang, "not read yet") if r.never_read else tr(lang, "not read for {span}", span=ago)), reason


def groups(events: list[Event], readings: list[Reading], tags: dict[Key, str], now: dt.datetime, zone: ZoneInfo | None,
           lang: str) -> list[Group]:
    """The events as a message's groups, the accounts named as on the page."""
    names = {}
    for service in SERVICE_NAMES:
        names |= shown_names([r for r in readings if r.service == service])

    def lines(kind: str) -> tuple[Line, ...]:
        """One line for each account, its events' details together under it."""
        out: dict[Key | int, Line] = {}
        for n, event in enumerate(e for e in events if e.kind == kind):
            details, r = _details(event, now, zone, lang), event.reading
            if kind in ("quiet", "back"):
                out[n] = Line("", details[0])
            elif r.key in out:
                out[r.key] = replace(out[r.key], details=out[r.key].details + details)
            else:
                name = names[r.key] if len(names[r.key]) <= MAX_NAME else names[r.key][:MAX_NAME - 1] + "…"
                out[r.key] = Line(name, f"({', '.join(filter(None, (SERVICE_NAMES[r.service], tags.get(r.key))))})", details)
        return tuple(out.values())

    found = {kind: lines(kind) for kind in KINDS}
    return [Group(tr(lang, title), tone, found[kind]) for kind, (title, tone) in KINDS.items() if found[kind]]


def channels(config: Config) -> dict[str, str]:
    """The webhooks that are set, by the name of their service."""
    return {name: url for name, url in (("discord", config.discord_webhook), ("teams", config.teams_webhook)) if url}


def send_test(config: Config) -> dict[str, str]:
    """Sends a test message to each channel. Returns why that failed for each, empty when it did not."""
    lang = config.alert_lang
    test = [Group(tr(lang, "Test message"), PLAIN, (Line("", tr(lang, "Alerts from quotalens come here.")),))]
    return {name: notify.post(url, notify.MESSAGES[name](test, config.public_url, lang)) for name, url in channels(config).items()}


class Alerts:
    def __init__(self, config: Config, store: Store, clock: Callable[[], dt.datetime] | None = None,
                 post: Callable[[str, dict], str] = notify.post, awake: Callable[[], float] = time.monotonic) -> None:
        """`awake` counts seconds and stands still while the machine is asleep."""
        self.config, self.store, self._post, self._awake = config, store, post, awake
        self._clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.path = store.path.with_suffix(".alerts.json")
        # By webhook, so that another one in its place starts anew. Its address itself is not written down.
        self._keys = {name: f"{name}-{hashlib.sha256(url.encode()).hexdigest()[:16]}" for name, url in channels(config).items()}
        self._states = self._load()
        self._unsaved = False
        self._since = self._clock()
        self._looked = self._since, self._awake()
        self._trouble: dict[str, str] = {}  # why a channel did not take the last message

    def _load(self) -> dict[str, State]:
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
            if data["format"] != FORMAT:
                raise ValueError(f"not format {FORMAT}")
            return {key: State.from_json(state) for key, state in data["channels"].items() if key in self._keys.values()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as e:
            # What holds now is told once more.
            log.warning("%s could not be read (%s); starting empty", self.path, type(e).__name__)
            with contextlib.suppress(OSError):  # the page works without alerts
                log.warning("moved it to %s", set_aside(self.path))
            return {}

    def _save(self) -> None:
        data = {"format": FORMAT, "channels": {key: state.to_json() for key, state in sorted(self._states.items())}}
        try:
            replace_file(self.path, [json.dumps(data, ensure_ascii=False, indent=1)])
            self._unsaved = False
        except OSError as e:
            if not self._unsaved:
                log.error("could not save what was told, a restart would repeat it; trying again every %d minutes: %s", EVERY // 60, e)
            self._unsaved = True

    def check(self) -> None:
        """Looks once and tells every channel what is new to it."""
        now, awake = self._clock(), self._awake()
        readings, tags, lang = self.store.all(), self.store.tags(), self.config.alert_lang
        up = dt.timedelta(seconds=awake - self._looked[1])
        asleep = now - self._looked[0] - up
        last = max([self._since, *(r.last_at for r in readings)])
        # The watcher was asleep too, so that time does not count as time without readings, unless one
        # has come in since.
        if asleep > SLEEP and last < now - up:
            self._since = min(now, last + asleep)
        self._looked = now, awake
        for name, webhook in channels(self.config).items():
            before = self._states.get(self._keys[name], State())
            events, after = look(readings, before, now, self._since, self.config.interval)
            if events:
                shown = groups(events, readings, tags, now, self.config.timezone, lang)
                trouble = self._post(webhook, notify.MESSAGES[name](shown, self.config.public_url, lang))
                if trouble:
                    if trouble != self._trouble.get(name):
                        log.warning("%s did not take an alert (%s); trying again every %d minutes", name, trouble, EVERY // 60)
                    self._trouble[name] = trouble
                    continue
                self._trouble.pop(name, None)
                log.info("told %s: %s", name, ", ".join(f"{count} {kind}" for kind, count in Counter(e.kind for e in events).items()))
            if after != before:
                self._states[self._keys[name]] = after
                self._save()
        if self._unsaved:
            self._save()

    def run(self, stop: threading.Event) -> None:
        """Looks now and then every few minutes until stopped."""
        while True:
            try:
                self.check()
            except Exception:
                log.exception("could not look for alerts")
            if stop.wait(EVERY):
                return

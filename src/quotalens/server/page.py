"""The dashboard: summary tiles, then one line per account with a bar for each limit window."""

from __future__ import annotations

import datetime as dt
import math
from html import escape
from importlib import resources
from string import Template
from zoneinfo import ZoneInfo

from ..reading import Reading, Window

NEAR = 90  # a window this full counts as near its limit
WARN = 70
SIGN_IN_WARNING = dt.timedelta(days=3)
CLOCK_SLACK = dt.timedelta(minutes=1)  # a reading this far ahead of the server's clock is shown as such
WINDOW_NAMES = {"five_hour": "5-hour", "seven_day": "Weekly", "weekly": "Weekly", "primary": "Primary",
                "secondary": "Secondary"}

_PAGE = Template(resources.files(__package__).joinpath("templates/page.html").read_text(encoding="utf-8"))


def _local(when: dt.datetime, zone: ZoneInfo | None) -> dt.datetime:
    return when.astimezone(zone or dt.timezone.utc)


def _clock(when: dt.datetime, now: dt.datetime, zone: ZoneInfo | None) -> str:
    """14:30 today, Nov 28 14:30 on another day, in the page's zone."""
    there, today = _local(when, zone), _local(now, zone)
    return there.strftime("%H:%M" if there.date() == today.date() else "%b %d %H:%M")


def _span(delta: dt.timedelta) -> str:
    """2d 3h, 2h 05m, 12m, under a minute."""
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "under a minute"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _level(percent: float) -> str:
    return "danger" if percent >= NEAR else "warn" if percent >= WARN else "ok"


def _window(w: Window, now: dt.datetime, zone: ZoneInfo | None) -> str:
    name = WINDOW_NAMES.get(w.name, w.name.replace("_", " ").capitalize())
    if w.resets_at is None:
        reset = "reset time unknown"
    elif w.resets_at <= now:
        reset = f"reset at {_clock(w.resets_at, now, zone)}, waiting for a new reading"
    else:
        reset = f"resets in {_span(w.resets_at - now)} · {_clock(w.resets_at, now, zone)}"
    # Rounded down, so a window shows 100% only when it is full.
    percent = math.floor(w.used_percent)
    width = percent // 5 * 5
    return (f'<div class="win level-{_level(w.used_percent)}">'
            f'<div class="win-head"><span class="win-name">{escape(name)}</span>'
            f'<span class="win-pct">{percent}%</span></div>'
            f'<div class="bar" role="img" aria-label="{percent}% used"><span class="w-{width}"></span></div>'
            f'<div class="win-reset mono">{escape(reset)}</div></div>')


def _row(r: Reading, now: dt.datetime, zone: ZoneInfo | None) -> str:
    pills = []
    if r.error:
        pills.append(f'<span class="pill pill-danger" title="{escape(r.error)}">last read failed</span>')
    if r.login_expires_at is not None and r.login_expires_at - now <= SIGN_IN_WARNING:
        ends = "sign-in ended" if r.login_expires_at <= now else f"sign-in ends in {_span(r.login_expires_at - now)}"
        pills.append(f'<span class="pill pill-warn">{escape(ends)}</span>')
    if any(w.used_percent >= NEAR for w in r.windows):
        pills.append('<span class="pill pill-danger">near limit</span>')
    windows = "".join(_window(w, now, zone) for w in r.windows) or '<div class="empty">No windows in this reading.</div>'
    if r.read_at - now > CLOCK_SLACK:
        read = f"read at {_clock(r.read_at, now, zone)}, ahead of this server's clock"
    else:
        read = f"read {_span(now - r.read_at)} ago"
    attention = " attention" if r.error or any(w.used_percent >= NEAR for w in r.windows) else ""
    return (f'<li class="row{attention}">'
            f'<div class="who"><span class="pill pill-service">{escape(r.service)}</span>'
            f'<span class="name">{escape(r.account)}</span></div>'
            f'<div class="wins">{windows}</div>'
            f'<div class="meta"><div class="pills">{"".join(pills)}</div>'
            f'<span class="read mono">{escape(read)}</span></div></li>')


def _summary(readings: list[Reading], now: dt.datetime) -> str:
    near = sum(1 for r in readings if any(w.used_percent >= NEAR for w in r.windows))
    failed = sum(1 for r in readings if r.error)
    signing = sum(1 for r in readings
                  if r.login_expires_at is not None and r.login_expires_at - now <= SIGN_IN_WARNING)
    tiles = [(len(readings), "Accounts", "with a reading", ""),
             (near, "Near a limit", f"a window at {NEAR}% or more", " tile-danger" if near else ""),
             (failed, "Last read failed", "showing the reading before", " tile-danger" if failed else ""),
             (signing, "Sign-in ending", "within 3 days", " tile-warn" if signing else "")]
    return '<div class="tiles">' + "".join(
        f'<div class="tile{cls}"><div class="tile-num">{n}</div><div class="tile-label">{escape(label)}</div>'
        f'<div class="tile-sub">{escape(sub)}</div></div>' for n, label, sub, cls in tiles) + "</div>"


def render(readings: list[Reading], now: dt.datetime, zone: ZoneInfo | None, version: str) -> str:
    """The whole page for these readings at `now`."""
    if readings:
        body = (_summary(readings, now) + '<section class="list"><div class="list-head" aria-hidden="true">'
                "<span>Account</span><span>Limit windows</span><span>Status</span></div>"
                '<ul class="rows">' + "".join(_row(r, now, zone) for r in readings) + "</ul></section>")
    else:
        body = (_summary(readings, now) + '<div class="empty-state"><h2>No readings yet</h2>'
                "<p>The watcher sends one reading per account every interval.</p></div>")
    return _PAGE.substitute(body=body, zone=escape(str(zone) if zone else "UTC"), version=escape(version))

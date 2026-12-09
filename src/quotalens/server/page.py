"""The dashboard: summary tiles, the graph of the weekly windows, then a section per service with
one line per account and a bar for each limit window. English by default, Korean on request
(i18n.py)."""

from __future__ import annotations

import datetime as dt
import math
import unicodedata
from collections import Counter
from html import escape
from importlib import resources
from string import Template
from zoneinfo import ZoneInfo

from ..reading import DEFAULT_INTERVAL, SERVICES, Reading, Window, without_emails
from ..store import Key
from .i18n import LANGS, tr
from .tags import colors
from .window import SERVICE_NAMES, address, link

NEAR = 90  # a window this full counts as near its limit
WARN = 70
SIGN_IN_WARNING = dt.timedelta(days=3)
Tag = tuple[str, str]  # its text and its class names (tags.py)
CLOCK_SLACK = dt.timedelta(minutes=1)  # a reading this far ahead of the server's clock is shown as such
# A window's length names it, as Codex's /status does: a length within 5% of one of these.
LENGTHS = ((300, "5-hour"), (1440, "Daily"), (10080, "Weekly"), (43200, "Monthly"))
# Names for windows whose length is not sent. A name with a model after a known prefix keeps
# the model: seven_day_opus is "Weekly Opus".
NAMES = {"five_hour": "5-hour", "seven_day": "Weekly", "weekly": "Weekly", "primary": "Primary",
         "secondary": "Secondary"}
PREFIXES = (("five_hour_", "5-hour"), ("seven_day_", "Weekly"))
GLOBE = ('<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/>'
         '<path d="M3 12h18M12 3c2.5 2.6 3.8 5.6 3.8 9s-1.3 6.4-3.8 9M12 3c-2.5 2.6-3.8 5.6-3.8 9s1.3 6.4 3.8 9"/>'
         "</svg>")
# Loads the page again every minute (refresh.js), without scripts too.
REFRESH = ('<noscript><meta http-equiv="refresh" content="60"></noscript>\n'
           '<script src="/static/refresh.js" defer></script>')


def _template(name: str) -> Template:
    return Template(resources.files(__package__).joinpath("templates", name).read_text(encoding="utf-8").rstrip("\n"))


_PAGE = _template("page.html")
_COLOPHON = _template("colophon.html")


def _local(when: dt.datetime, zone: ZoneInfo | None) -> dt.datetime:
    return when.astimezone(zone or dt.timezone.utc)


def clock_text(when: dt.datetime, now: dt.datetime, zone: ZoneInfo | None, lang: str) -> str:
    """14:30 today, Nov 28 14:30 (11월 28일 14:30) on another day, in the page's zone."""
    there, today = _local(when, zone), _local(now, zone)
    if there.date() == today.date():
        return there.strftime("%H:%M")
    if lang == "ko":
        return f"{there.month}월 {there.day}일 {there:%H:%M}"
    return there.strftime("%b %d %H:%M")


def span_text(delta: dt.timedelta, lang: str) -> str:
    """2d 3h, 2h 05m, 12m, under a minute; in Korean 2일 3시간, 2시간 5분, 12분, 1분 미만."""
    minutes = int(delta.total_seconds() // 60)
    ko = lang == "ko"
    if minutes < 1:
        return "1분 미만" if ko else "under a minute"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}일 {hours}시간" if ko else f"{days}d {hours}h"
    if hours:
        return f"{hours}시간 {minutes}분" if ko else f"{hours}h {minutes:02d}m"
    return f"{minutes}분" if ko else f"{minutes}m"


def _level(percent: float) -> str:
    return "danger" if percent >= NEAR else "warn" if percent >= WARN else "ok"


def _by_length(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    return next((label for length, label in LENGTHS if abs(minutes - length) <= length * 0.05), None)


def window_label(w: Window, lang: str = "en") -> str:
    known, qualifier = NAMES.get(w.name), ""
    if known is None:
        qualifier = w.name
        for prefix, label in PREFIXES:
            if w.name.startswith(prefix):
                known, qualifier = label, w.name[len(prefix):]
                break
    base = _by_length(w.length_minutes) or known
    pretty = qualifier.replace("_", " ").strip().title()
    if base is None:
        return pretty
    return f"{tr(lang, base)} {pretty}".strip()


def _to_minute(when: dt.datetime) -> dt.datetime:
    """The nearest minute: a reset sent as 10:59:59.68 shows as 11:00, not 10:59."""
    return (when + dt.timedelta(seconds=30)).replace(second=0, microsecond=0)


def percent_text(used: float) -> str:
    """Rounded down, so a window shows 100 only when it is full. Codex can report more than 100;
    past it the number is rounded up to a hundredth, so it never reads as just full."""
    return f"{math.ceil(used * 100) / 100:g}" if used > 100 else str(math.floor(used))


def reset_text(w: Window, now: dt.datetime, zone: ZoneInfo | None, lang: str, clock_first: bool = False) -> str:
    """When the window resets. Alerts put the clock first, as a line of its own."""
    if w.resets_at is None:
        return tr(lang, "reset time unknown")
    shown = _to_minute(w.resets_at)
    if w.resets_at <= now:
        return tr(lang, "reset at {time}, waiting for a new reading", time=clock_text(shown, now, zone, lang))
    words = "{time} (resets in {span})" if clock_first else "resets in {span} · {time}"
    return tr(lang, words, span=span_text(shown - now, lang), time=clock_text(shown, now, zone, lang))


def _window(w: Window, now: dt.datetime, zone: ZoneInfo | None, lang: str) -> str:
    percent = percent_text(w.used_percent)
    width = min(math.floor(w.used_percent), 100) // 5 * 5
    # Beside the window it is about, so an account with two windows shows which one.
    state = ("over limit" if w.used_percent > 100 else "limit reached" if w.used_percent >= 100
             else "near limit" if w.used_percent >= NEAR else "")
    pill = f'<span class="pill pill-danger">{escape(tr(lang, state))}</span>' if state else ""
    return (f'<div class="win level-{_level(w.used_percent)}">'
            f'<div class="win-head"><span class="win-title"><span class="win-name">{escape(window_label(w, lang))}</span>{pill}</span>'
            # "used" is spelled out: Codex's own /status shows the remaining share, so a bare
            # number reads the wrong way round next to it.
            f'<span class="win-val"><span class="win-pct">{percent}%</span>'
            f'<span class="win-used">{escape(tr(lang, "used"))}</span></span></div>'
            f'<div class="bar" role="img" aria-label="{escape(tr(lang, "{percent}% used", percent=percent))}">'
            f'<span class="w-{width}"></span></div>'
            f'<div class="win-reset mono">{escape(reset_text(w, now, zone, lang))}</div></div>')


def _passes(r: Reading, now: dt.datetime, lang: str) -> str:
    if r.reset_passes is None:
        return ""
    if r.reset_passes == 0:
        return f'<span class="pill pill-muted">{escape(tr(lang, "no reset passes"))}</span>'
    text = tr(lang, "1 reset pass") if r.reset_passes == 1 else tr(lang, "{count} reset passes", count=r.reset_passes)
    title = ""
    if r.reset_passes_expire_at is not None and r.reset_passes_expire_at > now:
        title = f' title="{escape(tr(lang, "the first runs out in {span}", span=span_text(r.reset_passes_expire_at - now, lang)))}"'
    return f'<span class="pill pill-pass"{title}>{escape(text)}</span>'


def shown_names(rows: list[Reading]) -> dict[tuple[str, str], str]:
    """The name each account shows: the part of its email before the @, the whole email when two
    accounts of one service share that part, and the account's own name when there is no email."""
    local = {r.key: r.email.partition("@")[0] for r in rows if r.email}
    count = Counter((key[0], part) for key, part in local.items())
    return {r.key: (r.email if count[(r.service, local[r.key])] > 1 else local[r.key]) if r.key in local else r.account
            for r in rows}


def _who(r: Reading, shown: str, tag: Tag | None, lang: str, admin: bool, view: str) -> str:
    """The account cell: the shown name with the whole email on hover, and the tag under it, which
    an admin clicks to change. The account's own name is not shown once the email is known; the
    login command on the page names it when it is needed."""
    title = f' title="{escape(r.email)}"' if r.email else ""
    text, style = tag or ("", "")
    under = f'<span class="{style}">{escape(text)}</span>' if tag else ""
    if admin:
        href = escape(link("tag", r.service, r.account, view))
        under = (f'<a class="{style}" href="{href}" title="{escape(tr(lang, "Change the tag"))}">{escape(text)}</a>' if tag
                 else f'<a class="tag-add" href="{href}">+ {escape(tr(lang, "Add tag"))}</a>')
    return f'<div class="who"><span class="name"{title}>{escape(shown)}</span>{under}</div>'


def _row(r: Reading, now: dt.datetime, zone: ZoneInfo | None, lang: str, shown: str, tag: Tag | None, admin: bool,
         view: str) -> str:
    pills = []
    if r.error:
        # an error stored by an older watcher may still hold an address the CLI wrote
        pills.append(f'<span class="pill pill-danger" title="{escape(without_emails(r.error))}">'
                     f'{escape(tr(lang, "last read failed"))}</span>')
    if r.login_expires_at is not None and r.login_expires_at - now <= SIGN_IN_WARNING:
        ends = (tr(lang, "sign-in ended") if r.login_expires_at <= now
                else tr(lang, "sign-in ends in {span}", span=span_text(r.login_expires_at - now, lang)))
        pills.append(f'<span class="pill pill-warn">{escape(ends)}</span>')
    pills.append(_passes(r, now, lang))
    windows = ("".join(_window(w, now, zone, lang) for w in r.windows)
               or f'<div class="empty">{escape(tr(lang, "No limits read yet." if r.never_read else "No windows in this reading."))}</div>')
    tried = tr(lang, "last tried {span} ago", span=span_text(max(now - r.last_at, dt.timedelta()), lang))
    if r.never_read:
        read = tried
    elif r.read_at - now > CLOCK_SLACK:
        read = tr(lang, "read at {time}, ahead of this server's clock", time=clock_text(r.read_at, now, zone, lang))
    else:
        read = tr(lang, "read {span} ago", span=span_text(now - r.read_at, lang))
    if r.error and r.last_at > r.read_at and not r.never_read:
        read += " · " + tried
    leave = (f'<a class="button button-small" href="{escape(link("sign-out", r.service, r.account, view))}">'
             f'{escape(tr(lang, "Sign out account"))}</a>') if admin else ""
    attention = " attention" if r.error or any(w.used_percent >= NEAR for w in r.windows) else ""
    return (f'<li class="row{attention}">'
            f'{_who(r, shown, tag, lang, admin, view)}'
            f'<div class="wins">{windows}</div>'
            f'<div class="meta"><div class="pills">{"".join(pills)}</div>'
            f'<span class="read mono">{escape(read)}</span>{leave}</div></li>')


def quiet_limit(interval: int) -> dt.timedelta:
    """How long no reading at all may come in before something is wrong: two rounds and a bit."""
    return dt.timedelta(seconds=2 * interval, minutes=5)


def _since_last(readings: list[Reading], now: dt.datetime) -> dt.timedelta:
    """How long ago the last account was read or tried."""
    return max(now - max((r.last_at for r in readings), default=now), dt.timedelta())


def _countdown(readings: list[Reading], now: dt.datetime, interval: int, lang: str) -> str:
    """The time to the next read: the watcher rests for the interval after each round. The script
    (refresh.js) counts on from here."""
    since = _since_last(readings, now)
    if not readings or since >= quiet_limit(interval):
        return ""
    left = max(0, interval - int(since.total_seconds()))
    label = "Next read in {time}"
    return (f'<span class="countdown" data-left="{left}" data-label="{escape(tr(lang, label))}">'
            f'{escape(tr(lang, label, time=f"{left // 60}:{left % 60:02d}"))}</span>')


def _quiet(readings: list[Reading], now: dt.datetime, interval: int, lang: str) -> str:
    """The line above the tiles when no account was read or tried for that long."""
    quiet = _since_last(readings, now)
    if quiet < quiet_limit(interval):
        return ""
    text = tr(lang, "No reading has come in for {span}. Check that the watcher is running.", span=span_text(quiet, lang))
    return f'<p class="notice">{escape(text)}</p>'


def _nothing(lang: str) -> str:
    """What the page says when no account has been read yet."""
    return (f'<div class="empty-state"><h2>{escape(tr(lang, "No readings yet"))}</h2>'
            f'<p>{escape(tr(lang, "The watcher sends one reading per account every interval."))}</p>'
            f'<p>{escape(tr(lang, "If none comes in, check that the watcher is running and an account is signed in."))}</p></div>')


def _summary(readings: list[Reading], now: dt.datetime, lang: str) -> str:
    near = sum(1 for r in readings if any(w.used_percent >= NEAR for w in r.windows))
    failed = sum(1 for r in readings if r.error)
    signing = sum(1 for r in readings
                  if r.login_expires_at is not None and r.login_expires_at - now <= SIGN_IN_WARNING)
    tiles = [(len(readings), "Accounts", tr(lang, "on this page"), ""),
             (near, "Near a limit", tr(lang, "a window at {near}% or more", near=NEAR), " tile-danger" if near else ""),
             (failed, "Last read failed", tr(lang, "the last good numbers stay"), " tile-danger" if failed else ""),
             (signing, "Sign-in ending", tr(lang, "within 3 days"), " tile-warn" if signing else "")]
    known = [r.reset_passes for r in readings if r.reset_passes is not None]
    if known:
        tiles.append((sum(known), "Reset passes", tr(lang, "left across accounts"), ""))
    return '<div class="tiles">' + "".join(
        f'<div class="tile{cls}"><div class="tile-num">{n}</div><div class="tile-label">{escape(tr(lang, label))}</div>'
        f'<div class="tile-sub">{escape(sub)}</div></div>' for n, label, sub, cls in tiles) + "</div>"


def _section(service: str, readings: list[Reading], tags: dict[Key, Tag], now: dt.datetime, zone: ZoneInfo | None, lang: str,
             admin: bool, view: str) -> str:
    name = SERVICE_NAMES[service]
    rows = [r for r in readings if r.service == service]
    head = (f'<h2 class="section-title" id="{service}">{escape(name)}'
            f'<span class="section-count">{len(rows)}</span></h2>')
    if not rows:
        return (f'<section class="service">{head}<div class="list"><div class="empty-row">'
                f'{escape(tr(lang, "No {service} accounts yet.", service=name))}</div></div></section>')
    shown = shown_names(rows)
    return (f'<section class="service">{head}<div class="list"><div class="list-head" aria-hidden="true">'
            f'<span>{escape(tr(lang, "Account"))}</span><span>{escape(tr(lang, "Limit windows"))}</span>'
            f'<span>{escape(tr(lang, "Status"))}</span></div>'
            '<ul class="rows">' + "".join(_row(r, now, zone, lang, shown[r.key], tags.get(r.key), admin, view) for r in rows) + "</ul></div></section>")


def _language_toggle(lang: str, view: str) -> str:
    """A round button above the light and dark toggle that shows the page in the other language."""
    other = "ko" if lang == "en" else "en"
    name = escape(dict(LANGS)[other])
    return (f'<form class="lang-form" method="post" action="{escape(address("/lang", view))}"><button type="submit" name="lang" value="{other}" '
            f'lang="{other}" class="lang-toggle" title="{name}" aria-label="{name}">{GLOBE}</button></form>')


def _initial(user: str) -> str:
    """The first letter or digit of a signed-in name, upper case, for the round badge beside it.
    Marks and emoji before it are passed over, accents written after it are kept, and a letter
    whose upper case is two (ß to SS) keeps the first of them."""
    for i, c in enumerate(user):
        if not c.isalnum():
            continue
        marks = ""
        for m in user[i + 1:]:
            if not unicodedata.combining(m):
                break
            marks += m
        upper = c.upper()
        letter = upper if len(upper) == 1 else next((u for u in upper if u.isalnum()), c)
        return unicodedata.normalize("NFC", letter + marks)
    return "?"


def render(readings: list[Reading], now: dt.datetime, zone: ZoneInfo | None, version: str,
           user: str | None = None, lang: str = "en", admin: bool = False, window: str = "", graph: str = "",
           tags: dict[Key, str] | None = None, powered_by: bool = True, view: str = "",
           interval: int = DEFAULT_INTERVAL, full: bool = False) -> str:
    """The whole page for these readings at `now`, in `lang`, with the graph (graph.py) under the
    tiles, the accounts' tags, the signed-in user when sign-in is on, the account buttons for an
    admin, and a window (window.py) over it. `powered_by` puts the name, the version and the
    source link at the foot, `view` is what is picked on the graph, and `interval` is how often
    the watcher reads. `full` leaves only the graph under the notice that reads have stopped. The page
    loads itself again every minute, but not under a window, which that would close."""
    styles = colors((tags or {}).values())
    colored = {key: (text, styles[text]) for key, text in (tags or {}).items()}
    if full:
        # The graph alone, with its way back, even with nothing to draw.
        body = (_quiet(readings, now, interval, lang) + graph) if readings else graph + _nothing(lang)
    elif readings:
        body = _quiet(readings, now, interval, lang) + _summary(readings, now, lang) + graph + "".join(_section(s, readings, colored, now, zone, lang, admin, view) for s in SERVICES)
    else:
        body = _summary(readings, now, lang) + _nothing(lang)
    add = f'<a class="button" href="{escape(address("/accounts/new", view))}">+ {escape(tr(lang, "Add account"))}</a>' if admin else ""
    account = (f'<div class="account"><span class="me"><span class="avatar" aria-hidden="true">{escape(_initial(user))}</span>'
               f'<span class="mono" title="{escape(user)}">{escape(user)}</span></span>'
               f'{add}<a class="button" href="/logout">{escape(tr(lang, "Sign out"))}</a></div>') if user else ""
    return _PAGE.substitute(
        countdown="" if window else _countdown(readings, now, interval, lang),
        refresh="" if window else REFRESH, inert=" inert" if window else "",
        window=window, body=body, lang=lang, account=account, language=_language_toggle(lang, view),
        colophon=_COLOPHON.substitute(version=escape(version)) if powered_by else "",
        zone=escape(tr(lang, "All times in {zone}", zone=str(zone) if zone else "UTC")),
        light=escape(tr(lang, "Switch to light")), dark=escape(tr(lang, "Switch to dark")))

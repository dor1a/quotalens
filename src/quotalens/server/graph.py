"""The graph at the top of the page: each account's weekly window over the last day, week, month
or three months, for all accounts, one service's or the ones picked in the list. The server draws
the lines as SVG; graph.js adds the values under the pointer. What is picked is in the page's
address, so it stays when the page loads itself again.

No style attributes, which the Content-Security-Policy refuses: places are SVG attributes and
colors are classes."""

from __future__ import annotations

import datetime as dt
import functools
import json
import math
import statistics
import unicodedata
import urllib.parse
from collections.abc import Collection
from html import escape
from itertools import pairwise, takewhile
from zoneinfo import ZoneInfo

from ..history import History, Point
from ..reading import Reading, Window
from ..store import Key
from .i18n import tr
from .lines import COLORS
from .page import percent_text, shown_names, window_label
from .window import SERVICE_NAMES

DAYS = {"24h": 1, "7d": 7, "30d": 30, "90d": 90}
DEFAULT = "7d"
FULL = "full"  # graph=full in the address
USAGE = "usage"  # the list with the highest first; else Claude before Codex and by name
DATE_STEP = {30: 5, 90: 15}  # days between two dates under the graph
WEEKDAYS = "월화수목금토일"
STYLES = {"claude": "line-dashed", "codex": ""}  # the service shows in how its lines are drawn
BUCKETS = 240  # the parts of the graph's width in which a line has only its lowest and highest point
VALUES = 1500  # an account's values for the script, a month of reads every half hour; more are thinned to that
GAP = 3 * 3600  # a line is broken where an account was not read for longer than this
SIZE = 1000  # both sides of the lines' own coordinates, stretched to the graph's size
TAIL = 4  # the fewest characters at the end of a name in the list that stay when it is cut in the middle
EARLY = 6  # narrow characters the list shows at the start of a name it cuts at the end; a wide one counts as two
HEAD = 4  # the fewest narrow characters left in a start that gives way, no narrower than the room for its ellipsis
JOINED = {"Mn", "Mc", "Me", "Sk"}  # accents and skin tones, which go with the character before them
FLAGS = range(0x1F1E6, 0x1F200)  # regional indicators, two of which make one flag
JAMO = (range(0x1160, 0x1200), range(0xD7B0, 0xD800))  # Hangul vowels and finals, part of the letter before them

Value = tuple[int, float]


@functools.lru_cache(maxsize=256)
def _weekly(name: str, length: int | None) -> bool:
    """The window for all of an account's weekly use, not one model's."""
    return window_label(Window(name, 0, None, length)) == "Weekly"


def _values(points: list[Point]) -> list[Value]:
    return [(at, share[1]) for at, windows in points if (share := next((w for w in windows if _weekly(w[0], w[2])), None))]


def _thin(run: list[Value], start: float, seconds: float, parts: int) -> list[Value]:
    """At most two values for each of this many parts of the width, the lowest and the highest, so
    the height a window reached before its reset stays. Both ends of the run always stay."""
    buckets: dict[int, list[Value]] = {}
    for value in run:
        buckets.setdefault(int((value[0] - start) / seconds * parts), []).append(value)
    kept = {run[0], run[-1]}
    for bucket in buckets.values():
        kept |= {min(bucket, key=lambda v: v[1]), max(bucket, key=lambda v: v[1])}
    return sorted(kept)


def _flat(values: list[Value]) -> list[int | float]:
    """The values in one list, each as the seconds since the one before (the first as its time) and its
    percent. This is most of the page, and much shorter than pairs."""
    times = [0] + [at for at, _ in values]
    return [n for (at, percent), before in zip(values, times) for n in (at - before, json.loads(percent_text(percent)))]


def _runs(values: list[Value], gap: float) -> list[list[Value]]:
    """The values in runs without a gap between two of them."""
    runs = [[values[0]]]
    for before, value in pairwise(values):
        if value[0] - before[0] > gap:
            runs.append([])
        runs[-1].append(value)
    return runs


def _ticks(days: int, now: dt.datetime, zone: ZoneInfo | None, lang: str) -> list[tuple[dt.datetime, str]]:
    """The times named under the graph: every 4 hours of a day, the days of a week by name, and
    dates further apart for more."""
    there = now.astimezone(zone or dt.timezone.utc)
    if days == 1:
        hour = there.replace(minute=0, second=0, microsecond=0, hour=there.hour // 4 * 4)
        # Wall clock steps, so the names stay on 4 hours when the clocks change.
        return [(t, f"{t:%H:%M}") for t in (hour - dt.timedelta(hours=4 * n) for n in range(7))]
    midnight = there.replace(hour=0, minute=0, second=0, microsecond=0)
    ticks = [midnight - dt.timedelta(days=n) for n in range(0, days + 1, DATE_STEP.get(days, 1))]
    if days == 7:
        return [(t, WEEKDAYS[t.weekday()] if lang == "ko" else f"{t:%a}") for t in ticks]
    return [(t, f"{t.month}/{t.day}" if lang == "ko" else f"{t:%b} {t.day}") for t in ticks]


def _color(service: str, slot: int) -> str:
    """The classes of the line of an account that was read first after `slot` others."""
    return " ".join(filter(None, (f"line-{slot + 1}" if slot < COLORS else "line-rest", STYLES[service])))


def _key(color: str) -> str:
    return f'<svg class="graph-key" viewBox="0 0 24 4" aria-hidden="true"><path class="{color}" d="M2 2h20"/></svg>'


def _shared(names: list[str]) -> list[int]:
    """How many characters each name has in common at its start with the name most like it, which
    in sorted order is next to it."""
    shared = [0] * len(names)
    for a, b in pairwise(sorted(range(len(names)), key=names.__getitem__)):
        n = next((i for i, (x, y) in enumerate(zip(names[a], names[b])) if x != y), min(len(names[a]), len(names[b])))
        shared[a], shared[b] = max(shared[a], n), max(shared[b], n)
    return shared


def _joins(name: str, at: int) -> bool:
    """Whether the character at `at` is drawn as one with the one before it, so no cut goes there."""
    code = ord(name[at])
    if code in FLAGS:
        return sum(1 for _ in takewhile(lambda c: ord(c) in FLAGS, reversed(name[:at]))) % 2 == 1
    return unicodedata.category(name[at]) in JOINED or any(code in part for part in JAMO)


def _width(text: str) -> int:
    """The width of some text in narrow characters: a wide one counts as two."""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _parts(names: list[str]) -> list[tuple[str, ...]]:
    """The names of one service in the list, each as its start, which gives way when the list has no
    room, and its end, which stays (style.css). The end is the shortest one, of at least TAIL
    characters, that no other name with the same first character ends with, so names alike keep
    what tells them apart: beside studio_ab11, a narrow list shows studio_ab02 as studi…ab02 and not
    studio_a…. A name that starts otherwise is told apart by its start. A name told apart from every
    other within its first EARLY narrow characters stays whole and is cut at its end, where they
    show, and so does one whose start would keep fewer than HEAD, which would give way to little
    more than its ellipsis, and one that is the whole end of another name, which leaves nowhere to
    cut. Names of the other service do not count: each line names its service."""
    parts: list[tuple[str, ...]] = [(name,) for name in names]
    alike: dict[str, list[int]] = {}
    for n, name in enumerate(names):
        alike.setdefault(name[:1], []).append(n)
    for group in alike.values():
        some = [names[n] for n in group]
        for n, name, start, end in zip(group, some, _shared(some), _shared([other[::-1] for other in some])):
            cut = len(name) - max(TAIL, end + 1)
            while cut > 0 and _joins(name, cut):
                cut -= 1
            if cut > 0 and _width(name[:start + 1]) > EARLY and _width(name[:cut]) >= HEAD:
                parts[n] = (name[:cut], name[cut:])
    return parts


def view(picked: str, show: str, sort: str, full: bool = False) -> str:
    """What is picked as the query of an address, for the links and forms that come back to the page.
    `full` is the graph alone on the page, as large as the window allows."""
    fields = {"range": picked if picked in DAYS else "", "show": show, "sort": sort if sort == USAGE else "", "graph": FULL if full else ""}
    return urllib.parse.urlencode({name: value for name, value in fields.items() if value}, safe=":,")


def _link(sort: str, full: bool, picked: str, service: str = "", accounts: Collection[Key] = ()) -> str:
    """The page with this much time and only these shown: show=codex or show=codex:home,codex:work."""
    show = ",".join(([service] if service else []) + [":".join(key) for key in sorted(accounts)])
    return escape("/?" + view(picked, show, sort, full))


def _zoom(href: str, full: bool, lang: str) -> str:
    """The button that puts the graph alone on the page or back; the V key presses it (graph.js)."""
    label = tr(lang, "Back to the whole page") if full else tr(lang, "Larger graph")
    corners = "M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5" if full else "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"
    return (f'<a class="graph-zoom" href="{href}" data-full="{str(full).lower()}" aria-label="{escape(label)}" title="{escape(label)} (V)">'
            f'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="{corners}"/></svg></a>')


def _tabs(label: str, tabs: list[tuple[str, str, bool]], name: str = "ranges") -> str:
    """Links of which one is current: each one's text, address and whether it is the current one."""
    return f'<nav class="{name}" aria-label="{escape(label)}">' + "".join(
        f'<a href="{href}"{" aria-current=\"true\"" if current else ""}>{escape(text)}</a>' for text, href, current in tabs) + "</nav>"


def render(history: History, readings: list[Reading], now: dt.datetime, zone: ZoneInfo | None, lang: str,
           picked: str = DEFAULT, show: str = "", sort: str = "", full: bool = False,
           colors: dict[Key, int] | None = None) -> str:
    """The graph for the accounts on the page over the picked time. `show` names a service, accounts
    (service:account) or both, with commas between them; names that are not on the page are left out.
    `sort` is the order of the list, `full` the graph alone on the page, and `colors` each account's
    color as the store keeps it; without them the colors go by the order alone."""
    link = functools.partial(_link, sort, full)
    picked = picked if picked in DAYS else DEFAULT
    seconds = DAYS[picked] * 24 * 3600
    end = now.timestamp()
    start = end - seconds
    names = {}
    for service in SERVICE_NAMES:
        names |= shown_names([r for r in readings if r.service == service])
    order = history.order()
    known = sorted((order[r.key], r.key) for r in readings if r.key in order)
    if colors is None:
        colors = {key: n for n, (_, key) in enumerate(known)}
    series = []
    for _, key in known:
        slot = colors.get(key, COLORS)
        values = [v for v in _values(history.since(key, start)) if v[0] <= end]
        if values:
            gap = max(GAP, 3 * statistics.median(b[0] - a[0] for a, b in pairwise(values))) if len(values) > 1 else GAP
            runs = _runs(values, gap)
            if len(values) > VALUES:
                values = [v for run in runs for v in _thin(run, start, seconds, VALUES // 2)]
            if len(values) > BUCKETS:
                runs = [_thin(run, start, seconds, BUCKETS) for run in runs]
            series.append((key, _color(key[0], slot), runs, values))
    series.sort(key=lambda s: (list(SERVICE_NAMES).index(s[0][0]), names[s[0]].casefold(), s[0]))
    if sort == USAGE:
        series.sort(key=lambda s: -s[2][-1][-1][1])  # as the lines end
    asked = {name.strip() for name in show.split(",")}
    services = [s for s in SERVICE_NAMES if any(r.service == s for r in readings)]
    service = next((s for s in services if s in asked), "")
    accounts = {r.key for r in readings if ":".join(r.key) in asked and service in ("", r.service)}
    ranges = _tabs(tr(lang, "Time shown"), [(tr(lang, name), link(name, service, accounts), name == picked) for name in DAYS])
    listed = [s for s in series if service in ("", s[0][0])]
    drawn = [s for s in listed if not accounts or s[0] in accounts]
    tabs = ""
    if len(services) > 1 or accounts:
        tabs = _tabs(tr(lang, "Accounts shown"), [(tr(lang, "All"), link(picked), not accounts and not service)] + [
            (SERVICE_NAMES[s], link(picked, s), not accounts and s == service) for s in services if len(services) > 1], "ranges graph-filter")
    zoom = _zoom(_link(sort, not full, picked, service, accounts), full, lang)
    head = f'<div class="graph-head"><h2 class="section-title">{escape(tr(lang, "Weekly usage"))}</h2>{tabs}{ranges}{zoom}</div>'
    section = "graph graph-full" if full else "graph"
    if not drawn:
        text = "These accounts have no reading in this time." if series else "Nothing to draw yet. Every read adds a point."
        return f'<section class="{section}">{head}<div class="graph-empty">{escape(tr(lang, text))}</div></section>'

    # A window can go past 100%; the graph then reaches to the next hundred.
    top = 100 * max(1, math.ceil(max(v[1] for _, _, runs, _ in drawn for run in runs for v in run) / 100))

    def x(at: float) -> float:
        return (at - start) / seconds

    def y(percent: float) -> float:
        return 1 - percent / top

    paths, dots, rows, data = [], [], [], []
    parts = {}
    for group in SERVICE_NAMES:
        keys = [key for key, *_ in listed if key[0] == group]
        parts |= zip(keys, _parts([names[key] for key in keys]))
    for key, color, runs, values in listed:
        last, name, service_name = runs[-1][-1], names[key], SERVICE_NAMES[key[0]]
        percent = percent_text(last[1])
        off = accounts and key not in accounts
        shown = "".join(f'<span class="graph-name-{part}">{escape(text)}</span>' for part, text in zip(("start", "end"), parts[key]))
        # The label reads the name whole: screen readers would read its two parts as two words.
        label = f"{name} {service_name} {percent}%"
        rows.append(f'<li><a href="{link(picked, service, accounts ^ {key})}"{" class=\"graph-off\"" if off else ""}'
                    f'{" aria-current=\"true\"" if key in accounts else ""} title="{escape(name)}" aria-label="{escape(label)}">{_key(color)}'
                    f'<span class="graph-name">{shown}</span><span class="graph-service">{service_name}</span>'
                    f'<span class="graph-value">{percent}%</span></a></li>')
        if off:
            continue
        d = "".join("M" + "L".join(f"{x(at) * SIZE:.1f} {y(p) * SIZE:.1f}" for at, p in run) + ("h0" if len(run) == 1 else "")
                    for run in runs)
        paths.append(f'<path class="{color}" d="{d}"/>')
        dots.append(f'<circle class="{color}" cx="{x(last[0]):.2%}" cy="{y(last[1]):.2%}" r="4"/>')
        # The runs go along because thinned values can lie further apart than a gap.
        data.append({"name": name, "service": service_name, "color": color, "runs": [[run[0][0], run[-1][0]] for run in runs],
                     "values": _flat(values)})
    order = _tabs(tr(lang, "Order of the list"), [(tr(lang, text), _link(by, full, picked, service, accounts), by == (sort if sort == USAGE else ""))
                                                  for text, by in (("By name", ""), ("By usage", USAGE))]) if len(listed) > 1 else ""
    lines = "".join(f'<line x1="0" x2="100%" y1="{n * 25}%" y2="{n * 25}%"/>' for n in range(5))
    scale = "".join(f'<text x="100%" y="{n * 25}%" dy="0.35em">{top - top * n // 4}%</text>' for n in range(5))
    times = "".join(f'<text x="{x(t.timestamp()):.2%}" y="50%" dy="0.35em">{escape(text)}</text>'
                    for t, text in _ticks(DAYS[picked], now, zone, lang) if 0.01 <= x(t.timestamp()) <= 0.99)
    label = tr(lang, "Weekly usage, last {range}", range=tr(lang, picked)) + ": " + ", ".join(
        f"{names[key]} ({SERVICE_NAMES[key[0]]}) {percent_text(runs[-1][-1][1])}%" for key, _, runs, _ in drawn)
    script = json.dumps({"start": start, "end": end, "near": max(GAP / 4, seconds / BUCKETS), "zone": str(zone) if zone else "UTC",
                         "top": top, "series": data}, ensure_ascii=False, separators=(",", ":"))
    return (f'<section class="{section}">{head}<div class="graph-body">'
            f'<svg class="graph-scale" aria-hidden="true">{scale}</svg>'
            f'<div class="graph-plot" tabindex="0" role="img" aria-label="{escape(label)}" data-graph="{escape(script)}">'
            f'<svg class="graph-lines"><g class="graph-grid">{lines}</g>'
            f'<svg viewBox="0 0 {SIZE} {SIZE}" preserveAspectRatio="none" width="100%" height="100%">{"".join(paths)}</svg>'
            f'<line class="graph-cross" y1="0" y2="100%" visibility="hidden"/><g class="graph-dots">{"".join(dots)}</g></svg></div>'
            f'<svg class="graph-times" aria-hidden="true">{times}</svg>'
            f'<div class="graph-side">{order}<ul class="graph-list">{"".join(rows)}</ul></div></div></section>')

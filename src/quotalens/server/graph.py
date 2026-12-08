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
import urllib.parse
from collections.abc import Collection
from html import escape
from itertools import pairwise
from zoneinfo import ZoneInfo

from ..history import History, Point
from ..reading import Reading, Window
from ..store import Key
from .i18n import tr
from .page import percent_text, shown_names, window_label
from .window import SERVICE_NAMES

DAYS = {"24h": 1, "7d": 7, "30d": 30, "90d": 90}
DEFAULT = "7d"
USAGE = "usage"  # the list with the highest first; else Claude before Codex and by name
DATE_STEP = {30: 5, 90: 15}  # days between two dates under the graph
WEEKDAYS = "월화수목금토일"
COLORS = 8  # then the same colors with a dashed line, then gray
BUCKETS = 240  # the parts of the graph's width in which a line has only its lowest and highest point
VALUES = 1500  # an account's values for the script, a month of reads every half hour; more are thinned to that
GAP = 3 * 3600  # a line is broken where an account was not read for longer than this
SIZE = 1000  # both sides of the lines' own coordinates, stretched to the graph's size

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


def _color(slot: int) -> str:
    if slot >= 2 * COLORS:
        return "line-rest"
    return f"line-{slot % COLORS + 1}" + (" line-dashed" if slot >= COLORS else "")


def _key(color: str) -> str:
    return f'<svg class="graph-key" viewBox="0 0 18 4" aria-hidden="true"><path class="{color}" d="M1 2h16"/></svg>'


def view(picked: str, show: str, sort: str) -> str:
    """What is picked as the query of an address, for the links and forms that come back to the page."""
    fields = {"range": picked if picked in DAYS else "", "show": show, "sort": sort if sort == USAGE else ""}
    return urllib.parse.urlencode({name: value for name, value in fields.items() if value}, safe=":,")


def _link(sort: str, picked: str, service: str = "", accounts: Collection[Key] = ()) -> str:
    """The page with this much time and only these shown: show=codex or show=codex:home,codex:work."""
    show = ",".join(([service] if service else []) + [":".join(key) for key in sorted(accounts)])
    return escape("/?" + view(picked, show, sort))


def _tabs(label: str, tabs: list[tuple[str, str, bool]], name: str = "ranges") -> str:
    """Links of which one is current: each one's text, address and whether it is the current one."""
    return f'<nav class="{name}" aria-label="{escape(label)}">' + "".join(
        f'<a href="{href}"{" aria-current=\"true\"" if current else ""}>{escape(text)}</a>' for text, href, current in tabs) + "</nav>"


def render(history: History, readings: list[Reading], now: dt.datetime, zone: ZoneInfo | None, lang: str,
           picked: str = DEFAULT, show: str = "", sort: str = "") -> str:
    """The graph for the accounts on the page over the picked time. `show` names a service, accounts
    (service:account) or both, with commas between them; names that are not on the page are left out.
    `sort` is the order of the list."""
    link = functools.partial(_link, sort)
    picked = picked if picked in DAYS else DEFAULT
    seconds = DAYS[picked] * 24 * 3600
    end = now.timestamp()
    start = end - seconds
    names = {}
    for service in SERVICE_NAMES:
        names |= shown_names([r for r in readings if r.service == service])
    # Colors go by when an account was first read, so a new one leaves the others' as they are.
    known = sorted((first, r.key) for r in readings if (first := history.first(r.key)) is not None)
    series = []
    for slot, (_, key) in enumerate(known):
        values = [v for v in _values(history.since(key, start)) if v[0] <= end]
        if values:
            gap = max(GAP, 3 * statistics.median(b[0] - a[0] for a, b in pairwise(values))) if len(values) > 1 else GAP
            runs = _runs(values, gap)
            if len(values) > VALUES:
                values = [v for run in runs for v in _thin(run, start, seconds, VALUES // 2)]
            if len(values) > BUCKETS:
                runs = [_thin(run, start, seconds, BUCKETS) for run in runs]
            series.append((key, _color(slot), runs, values))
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
    head = f'<div class="graph-head"><h2 class="section-title">{escape(tr(lang, "Weekly usage"))}</h2>{tabs}{ranges}</div>'
    if not drawn:
        text = "These accounts have no reading in this time." if series else "Nothing to draw yet. Every read adds a point."
        return f'<section class="graph">{head}<div class="graph-empty">{escape(tr(lang, text))}</div></section>'

    # A window can go past 100%; the graph then reaches to the next hundred.
    top = 100 * max(1, math.ceil(max(v[1] for _, _, runs, _ in drawn for run in runs for v in run) / 100))

    def x(at: float) -> float:
        return (at - start) / seconds

    def y(percent: float) -> float:
        return 1 - percent / top

    paths, dots, rows, data = [], [], [], []
    for key, color, runs, values in listed:
        last, name, service_name = runs[-1][-1], names[key], SERVICE_NAMES[key[0]]
        off = accounts and key not in accounts
        rows.append(f'<li><a href="{link(picked, service, accounts ^ {key})}"{" class=\"graph-off\"" if off else ""}'
                    f'{" aria-current=\"true\"" if key in accounts else ""} title="{escape(name)}">{_key(color)}'
                    f'<span class="graph-name">{escape(name)}</span><span class="graph-service">{service_name}</span>'
                    f'<span class="graph-value">{percent_text(last[1])}%</span></a></li>')
        if off:
            continue
        d = "".join("M" + "L".join(f"{x(at) * SIZE:.1f} {y(p) * SIZE:.1f}" for at, p in run) + ("h0" if len(run) == 1 else "")
                    for run in runs)
        paths.append(f'<path class="{color}" d="{d}"/>')
        dots.append(f'<circle class="{color}" cx="{x(last[0]):.2%}" cy="{y(last[1]):.2%}" r="4"/>')
        # The runs go along because thinned values can lie further apart than a gap.
        data.append({"name": name, "service": service_name, "color": color, "runs": [[run[0][0], run[-1][0]] for run in runs],
                     "values": _flat(values)})
    order = _tabs(tr(lang, "Order of the list"), [(tr(lang, text), _link(by, picked, service, accounts), by == (sort if sort == USAGE else ""))
                                                  for text, by in (("By name", ""), ("By usage", USAGE))]) if len(listed) > 1 else ""
    lines = "".join(f'<line x1="0" x2="100%" y1="{n * 25}%" y2="{n * 25}%"/>' for n in range(5))
    scale = "".join(f'<text x="100%" y="{n * 25}%" dy="0.35em">{top - top * n // 4}%</text>' for n in range(5))
    times = "".join(f'<text x="{x(t.timestamp()):.2%}" y="50%" dy="0.35em">{escape(text)}</text>'
                    for t, text in _ticks(DAYS[picked], now, zone, lang) if 0.01 <= x(t.timestamp()) <= 0.99)
    label = tr(lang, "Weekly usage, last {range}", range=tr(lang, picked)) + ": " + ", ".join(
        f"{names[key]} ({SERVICE_NAMES[key[0]]}) {percent_text(runs[-1][-1][1])}%" for key, _, runs, _ in drawn)
    script = json.dumps({"start": start, "end": end, "near": max(GAP / 4, seconds / BUCKETS), "zone": str(zone) if zone else "UTC",
                         "series": data}, ensure_ascii=False, separators=(",", ":"))
    return (f'<section class="graph">{head}<div class="graph-body">'
            f'<svg class="graph-scale" aria-hidden="true">{scale}</svg>'
            f'<div class="graph-plot" tabindex="0" role="img" aria-label="{escape(label)}" data-graph="{escape(script)}">'
            f'<svg class="graph-lines"><g class="graph-grid">{lines}</g>'
            f'<svg viewBox="0 0 {SIZE} {SIZE}" preserveAspectRatio="none" width="100%" height="100%">{"".join(paths)}</svg>'
            f'<line class="graph-cross" y1="0" y2="100%" visibility="hidden"/><g class="graph-dots">{"".join(dots)}</g></svg></div>'
            f'<svg class="graph-times" aria-hidden="true">{times}</svg>'
            f'<div class="graph-side">{order}<ul class="graph-list">{"".join(rows)}</ul></div></div></section>')

"""The readings of the last year: one line per good reading in a file that is only added to, and
written anew without the old lines once a day. The graph draws up to 90 days of it.

A line is [time, service, account, [[window, used percent, length in minutes], ...]], the time in
whole seconds since 1970. An account's lines are in order of time."""

from __future__ import annotations

import bisect
import functools
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator

from .files import replace_file, set_aside
from .reading import ACCOUNT_NAME, SERVICES, Reading, Window

log = logging.getLogger(__name__)
DAY = 24 * 3600
KEEP = 365 * DAY
CLOCK_SLACK = 60  # a reading this many seconds ahead of the server's clock is still kept

Share = tuple[str, float, int | None]  # a window's name, used percent and length in minutes
Point = tuple[int, tuple[Share, ...]]
Key = tuple[str, str]


def _windows(windows: Iterable[tuple[str, float, int | None]]) -> tuple[Share, ...]:
    """To a tenth of a percent, which leaves few enough different values for _share to hold."""
    return tuple(_share(name, round(percent, 1), length) for name, percent, length in windows)


@functools.lru_cache(maxsize=16384)
def _share(name: str, percent: float, length: int | None) -> Share:
    """Checked, and the same object for the same values: most points repeat the values of others,
    and copies would take several times the memory."""
    window = Window(name, percent, None, length)
    return sys.intern(window.name), window.used_percent, window.length_minutes


def _parse(line: str) -> tuple[int, Key, tuple[Share, ...]]:
    """One line of the file. Raises ValueError or TypeError for anything else."""
    at, service, account, windows = json.loads(line)
    if type(at) is not int or service not in SERVICES or not ACCOUNT_NAME.fullmatch(account):
        raise ValueError("not a line of the history")
    return at, (service, account), _windows(windows)


def _line(at: int, key: Key, windows: tuple[Share, ...]) -> str:
    return json.dumps([at, *key, windows], separators=(",", ":")) + "\n"


class History:
    """Each account's points by time. A failure to add one to the file is logged and never raised:
    the page and the latest readings do not depend on the history."""

    def __init__(self, path: str | os.PathLike, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._points: dict[Key, list[Point]] = {}
        # The time of the newest point when the file was last written anew. 0 after a failed
        # write, so that the next point writes all of it again.
        self._cleaned = 0
        self._load()

    def _load(self) -> None:
        bad = 0
        try:
            with open(self.path, "rb") as f:
                for line in f:
                    try:
                        at, key, windows = _parse(line.decode("utf-8", "replace"))
                    except (ValueError, TypeError, RecursionError):  # JSONDecodeError is a ValueError
                        bad += 1
                    else:
                        self._put(key, (at, windows))
        except FileNotFoundError:
            return
        except OSError as e:
            log.error("could not read %s: %s; the graph starts with what was read", self.path, e)
            try:
                log.error("moved it to %s", set_aside(self.path))
            except OSError as e:
                log.error("could not move it either: %s", e)
                return
        if bad:
            # A crash in the middle of a line leaves one of these.
            log.warning("%s: left out %d lines that could not be read", self.path, bad)
        self._clean()

    def _put(self, key: Key, point: Point) -> bool:
        points = self._points.get(key)
        if point[0] > self._clock() + CLOCK_SLACK or (points and point[0] <= points[-1][0]):
            return False
        if points is None:
            self._points[key] = [point]
        else:
            points.append(point)
        return True

    def _rewrite(self, points: dict[Key, list[Point]]) -> None:
        """Writes the file anew with these points, without those older than a year. Old is counted
        from the newest point, so a time without readings empties nothing. An account's first
        point stays: its color on the graph goes by it. Raises OSError; nothing changes then."""
        newest = max((p[-1][0] for p in points.values()), default=0)
        kept = {key: p[:1] + p[max(1, bisect.bisect_left(p, newest - KEEP, key=lambda point: point[0])):]
                for key, p in points.items()}

        def lines() -> Iterator[str]:
            for key, p in kept.items():
                for at, windows in p:
                    yield _line(at, key, windows)

        replace_file(self.path, lines())
        self._points, self._cleaned = kept, newest

    def _clean(self) -> None:
        try:
            self._rewrite(self._points)
        except OSError as e:
            log.error("could not write %s: %s", self.path, e)
            self._cleaned = 0

    def _append(self, line: str) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            log.error("could not write %s: %s", self.path, e)
            self._cleaned = 0

    def add(self, reading: Reading) -> None:
        """Keeps a reading's windows. One without windows, not later than the account's last, or
        ahead of the server's clock is left out."""
        at = int(reading.read_at.timestamp())
        windows = _windows((w.name, w.used_percent, w.length_minutes) for w in reading.windows)
        with self._lock:
            if not windows or not self._put(reading.key, (at, windows)):
                return
            if at - self._cleaned > DAY:
                self._clean()
            else:
                self._append(_line(at, reading.key, windows))

    def forget(self, key: Key) -> None:
        """Drops an account's points, in the file too: it was signed out, or another account takes
        its name. Raises OSError when the file cannot be written; nothing changes then."""
        with self._lock:
            if key in self._points:
                self._rewrite({k: points for k, points in self._points.items() if k != key})

    def order(self) -> dict[Key, int]:
        """Each account's place in the order its first point came in. The file keeps that order when it
        is written anew, so it holds across restarts."""
        with self._lock:
            return {key: n for n, key in enumerate(self._points)}

    def first(self, key: Key) -> int | None:
        """When the account's oldest point was read."""
        with self._lock:
            points = self._points.get(key)
            return points[0][0] if points else None

    def since(self, key: Key, start: float) -> list[Point]:
        """The account's points from this time on."""
        with self._lock:
            points = self._points.get(key, [])
            return points[bisect.bisect_left(points, start, key=lambda p: p[0]):]

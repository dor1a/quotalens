"""The server's readings: the latest one per account with the account's tag and graph color, kept
in one JSON file, and the history of the last year in another next to it (history.py)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import itertools
import json
import logging
import os
import threading
import unicodedata
from collections.abc import Collection
from pathlib import Path

from .files import replace_file, set_aside
from .history import History
from .reading import MAX_FAILURES, Reading

log = logging.getLogger(__name__)
FORMAT = 1
MAX_TAG = 40
JOINER = chr(0x200D)

Key = tuple[str, str]


def _free(colors: dict[Key, int]) -> int:
    """The first color no account has."""
    used = set(colors.values())
    return next(n for n in itertools.count() if n not in used)


def clean_tag(text: str) -> str:
    """A tag as it is kept: one line of at most MAX_TAG characters that can be seen, and the
    joiner that makes one emoji of several."""
    words = " ".join(unicodedata.normalize("NFC", text).split())
    return "".join(c for c in words if c.isprintable() or c == JOINER)[:MAX_TAG].strip(" " + JOINER)


class Store:
    """The latest reading of each account. Every change is written to a new temporary file next
    to the JSON file and moved over it, so a crash leaves the old file or the new one."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._readings, self._tags, colors = self._load()
        self._removed: dict[Key, dt.datetime] = {}  # when an account was signed out
        self.history = History(self.path.with_suffix(".history.jsonl"))
        self._colors = self._fill(colors)

    def _fill(self, colors: dict[Key, int]) -> dict[Key, int]:
        """The colors as kept, and the first free one for each account that has none: all of them
        when the file is from before 0.1.2, by the time of their first point in the history, which is
        the order their colors went by until then. Accounts with no history were not drawn and come
        last. The next write keeps them."""
        kept: dict[Key, int] = {}
        for key, n in sorted(colors.items(), key=lambda item: (item[1], item[0])):
            if n not in kept.values():
                kept[key] = n
        firsts = {k: self.history.first(k) for k in self._readings if k not in kept}
        for key in sorted(firsts, key=lambda k: (firsts[k] is None, firsts[k] or 0, k)):
            kept[key] = _free(kept)
        return kept

    def _load(self) -> tuple[dict[Key, Reading], dict[Key, str], dict[Key, int]]:
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
            if not isinstance(data, dict) or data.get("format") != FORMAT:
                raise ValueError(f"not format {FORMAT}")
            if not isinstance(data.get("readings"), list):
                raise ValueError("readings is not a list")
            readings: dict[Key, Reading] = {}
            for reading in (Reading.from_json(r) for r in data["readings"]):
                kept = readings.get(reading.key)
                if kept is None or reading.read_at > kept.read_at:
                    readings[reading.key] = reading
            saved = data.get("tags") if isinstance(data.get("tags"), dict) else {}  # none before 0.1.0-rc.7
            tags = {key: clean_tag(text) for key in readings if isinstance(text := saved.get("/".join(key)), str)}
            saved = data.get("colors") if isinstance(data.get("colors"), dict) else {}  # none before 0.1.2
            colors = {key: n for key in readings
                      if type(n := saved.get("/".join(key))) is int and 0 <= n < 1_000_000}
            return readings, {key: text for key, text in tags.items() if text}, colors
        except FileNotFoundError:
            return {}, {}, {}
        except (OSError, ValueError, RecursionError) as e:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
            # The readings come back with the next reads.
            log.warning("%s could not be read (%s); moved to %s, starting empty", self.path, e, set_aside(self.path))
            return {}, {}, {}

    def put(self, reading: Reading) -> bool:
        """Keep the reading unless the account was already read, tried or signed out later. Returns
        whether it was kept. A failed read that brings no numbers keeps the numbers and the time
        of the reading before, takes its error and remembers when it was tried, so the page shows
        the last good numbers and a late good reading cannot clear a newer failure. A reading
        that does not say the account's email keeps the one before, and one that says another
        keeps nothing. Raises OSError when the file cannot be written; nothing changes then."""
        with self._lock:
            current, sent = self._readings.get(reading.key), dataclasses.replace(reading, answered=False)  # only the store knows that
            if current is not None and reading.read_at < current.last_at:
                return False
            if reading.key in self._removed and reading.read_at <= self._removed[reading.key]:
                return False
            # Another account signed in under this name: nothing of the old one is its own.
            other = current is not None and bool(current.email and sent.email) and sent.email != current.email
            if other:
                current = None
            failures = 0
            if sent.never_read:  # it brings no numbers
                # A failure kept before 0.1.0 was not counted.
                before = 0 if current is None else max(current.failures, int(bool(current.error)))
                # The watcher sends a reading again when it got no answer: that is one try.
                again = before and sent.read_at == current.last_at
                failures = before if again else min(before + 1, MAX_FAILURES)
            if failures and current is not None:
                reading = dataclasses.replace(current, error=sent.error, tried_at=sent.read_at, email=sent.email or current.email,
                                              failures=failures, answered=current.answered or not current.error)
            else:
                reading = dataclasses.replace(sent, email=sent.email or (current.email if current is not None else ""),
                                              failures=failures, answered=not sent.error)
            tags = self._tags
            # The old account's history goes before the reading is saved: a crash in between must not
            # leave it under the new one.
            if other:
                self.history.forget(sent.key)
                tags = {k: t for k, t in tags.items() if k != sent.key}
            colors = self._colors if reading.key in self._colors else {**self._colors, reading.key: _free(self._colors)}
            self._save({**self._readings, reading.key: reading}, tags, colors)
            self.history.add(sent)
            return True

    def remove(self, key: Key, at: dt.datetime) -> None:
        """Forgets an account signed out at this time, its tag and its history, unless it was read
        later: then it has been signed in again since. A reading from before that still comes in is not
        kept either. Raises OSError when the file cannot be written; nothing changes then."""
        with self._lock:
            current = self._readings.get(key)
            if current is None or current.last_at <= at:
                self.history.forget(key)
            if current is not None and current.last_at <= at:
                # Its color is free for the next new account; the others keep theirs.
                self._save({k: r for k, r in self._readings.items() if k != key},
                           {k: t for k, t in self._tags.items() if k != key},
                           {k: n for k, n in self._colors.items() if k != key})
            self._removed[key] = max(at, self._removed.get(key, at))

    def all(self) -> list[Reading]:
        """Every account's latest reading, by service and then account."""
        with self._lock:
            return sorted(self._readings.values(), key=lambda r: r.key)

    def tags(self) -> dict[Key, str]:
        """The accounts that have a tag, with it."""
        with self._lock:
            return dict(self._tags)

    def colors(self) -> dict[Key, int]:
        """Each account's color on the graph, a number from 0."""
        with self._lock:
            return dict(self._colors)

    def tag(self, keys: Collection[Key], text: str) -> None:
        """Gives these accounts a tag, or takes theirs away when the text is empty. Accounts that
        are not here are left out. Raises OSError when the file cannot be written; nothing changes
        then."""
        with self._lock:
            here = [key for key in keys if key in self._readings]
            if not here:
                return
            tags = {k: t for k, t in self._tags.items() if k not in here}
            if text := clean_tag(text):
                tags.update(dict.fromkeys(here, text))
            self._save(self._readings, tags, self._colors)

    def _save(self, readings: dict[Key, Reading], tags: dict[Key, str], colors: dict[Key, int]) -> None:
        data = {"format": FORMAT, "readings": [r.to_json() for _, r in sorted(readings.items())],
                "tags": {"/".join(key): text for key, text in sorted(tags.items())},
                "colors": {"/".join(key): n for key, n in sorted(colors.items()) if key in readings}}
        replace_file(self.path, [json.dumps(data, ensure_ascii=False, indent=1)])
        self._readings, self._tags, self._colors = readings, tags, colors

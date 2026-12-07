"""The server's readings: the latest one per account, kept in one JSON file."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

from .reading import Reading

log = logging.getLogger(__name__)
FORMAT = 1


def _last(reading: Reading) -> dt.datetime:
    """When the account was last read or tried."""
    return max(reading.read_at, reading.tried_at or reading.read_at)


class Store:
    """The latest reading of each account. Every change is written to a new temporary file next
    to the JSON file and moved over it, so a crash leaves the old file or the new one."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._readings: dict[tuple[str, str], Reading] = self._load()
        self._removed: dict[tuple[str, str], dt.datetime] = {}  # when an account was signed out

    def _load(self) -> dict[tuple[str, str], Reading]:
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
            if not isinstance(data, dict) or data.get("format") != FORMAT:
                raise ValueError(f"not format {FORMAT}")
            if not isinstance(data.get("readings"), list):
                raise ValueError("readings is not a list")
            readings: dict[tuple[str, str], Reading] = {}
            for reading in (Reading.from_json(r) for r in data["readings"]):
                kept = readings.get(reading.key)
                if kept is None or reading.read_at > kept.read_at:
                    readings[reading.key] = reading
            return readings
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
            self._set_aside(e)
            return {}

    def _set_aside(self, reason: Exception) -> None:
        """Move an unreadable file out of the way, never over an earlier one. The readings come
        back with the next reads."""
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        aside = self.path.with_name(f"{self.path.name}.bad-{stamp}")
        n = 1
        while os.path.lexists(aside):
            aside = self.path.with_name(f"{self.path.name}.bad-{stamp}-{n}")
            n += 1
        os.replace(self.path, aside)
        log.warning("%s could not be read (%s); moved to %s, starting empty", self.path, reason, aside)

    def put(self, reading: Reading) -> bool:
        """Keep the reading unless the account was already read, tried or signed out later. Returns
        whether it was kept. A failed read that brings no numbers keeps the numbers and the time
        of the reading before, takes its error and remembers when it was tried, so the page shows
        the last good numbers and a late good reading cannot clear a newer failure. A reading
        that does not say the account's email keeps the one before. Raises OSError when the
        file cannot be written; nothing changes then."""
        with self._lock:
            current = self._readings.get(reading.key)
            if current is not None and reading.read_at < _last(current):
                return False
            if reading.key in self._removed and reading.read_at <= self._removed[reading.key]:
                return False
            failed = reading.error and not reading.windows and reading.reset_passes is None
            if failed and current is not None:
                reading = dataclasses.replace(current, error=reading.error, tried_at=reading.read_at,
                                              email=reading.email or current.email)
            elif not reading.email and current is not None and current.email:
                reading = dataclasses.replace(reading, email=current.email)
            readings = {**self._readings, reading.key: reading}
            self._save(readings)
            self._readings = readings
            return True

    def remove(self, key: tuple[str, str], at: dt.datetime) -> None:
        """Forgets an account signed out at this time, unless it was read later: then it has been
        signed in again since. A reading from before that still comes in is not kept either.
        Raises OSError when the file cannot be written; nothing changes then."""
        with self._lock:
            current = self._readings.get(key)
            if current is not None and _last(current) <= at:
                readings = {k: r for k, r in self._readings.items() if k != key}
                self._save(readings)
                self._readings = readings
            self._removed[key] = max(at, self._removed.get(key, at))

    def all(self) -> list[Reading]:
        """Every account's latest reading, by service and then account."""
        with self._lock:
            return sorted(self._readings.values(), key=lambda r: r.key)

    def _save(self, readings: dict[tuple[str, str], Reading]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({"format": FORMAT, "readings": [r.to_json() for _, r in sorted(readings.items())]},
                          ensure_ascii=False, indent=1)
        # A new name each time: a leftover or a link at a fixed name could point at the file itself.
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        # The file is in place now; syncing its directory only makes the move itself durable.
        try:
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as e:
            log.warning("could not sync %s: %s", self.path.parent, e)

"""Replacing a file so that a crash leaves the old one or the new one, and moving one that
cannot be read out of the way."""

from __future__ import annotations

import datetime as dt
import logging
import os
import tempfile
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)


def replace_file(path: Path, parts: Iterable[str]) -> None:
    """Writes the parts of a text to a new temporary file next to `path` and moves it over. Raises OSError
    when that fails; the old file is untouched then."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # A new name each time: a leftover or a link at a fixed name could point at the file itself.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(parts)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    # The file is in place now; syncing its directory only makes the move itself durable.
    try:
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as e:
        log.warning("could not sync %s: %s", path.parent, e)


def set_aside(path: Path) -> Path:
    """Moves a file to a free name next to it, never over an earlier one, and gives that name."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    aside = path.with_name(f"{path.name}.bad-{stamp}")
    n = 1
    while os.path.lexists(aside):
        aside = path.with_name(f"{path.name}.bad-{stamp}-{n}")
        n += 1
    os.replace(path, aside)
    return aside

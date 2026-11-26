"""The server's settings, all from the environment."""

from __future__ import annotations

import logging
import zoneinfo
from dataclasses import dataclass
from typing import Mapping

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data: str  # the JSON file the readings are kept in
    token: str  # the watcher's bearer token; empty turns POST /api/readings off
    timezone: zoneinfo.ZoneInfo | None  # None shows times in UTC

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        host, _, port = (env.get("QUOTALENS_LISTEN") or "0.0.0.0:8080").rpartition(":")
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError(f"QUOTALENS_LISTEN needs host:port, got {env.get('QUOTALENS_LISTEN')!r}")
        name = env.get("QUOTALENS_TZ") or "UTC"
        try:
            zone = None if name == "UTC" else zoneinfo.ZoneInfo(name)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            log.warning("unknown QUOTALENS_TZ %r; showing times in UTC", name)
            zone = None
        return cls(host or "0.0.0.0", int(port), env.get("QUOTALENS_DATA") or "/data/readings.json",
                   env.get("QUOTALENS_TOKEN") or "", zone)

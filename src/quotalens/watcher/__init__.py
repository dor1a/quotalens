"""The watcher: reads each account's limits through the official tools and sends them to the
server. M0 has the loop and the sending; the readers come in M1 (Codex) and M2 (Claude)."""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

from ..reading import ACCOUNT_NAME, ACCOUNT_RULE, SERVICES, Reading

log = logging.getLogger(__name__)
DEFAULT_INTERVAL = 1800  # PLAN P2
MIN_INTERVAL = 300
MAX_INTERVAL = 24 * 60 * 60


@dataclass(frozen=True)
class Account:
    service: str
    name: str


@dataclass(frozen=True)
class Config:
    server: str  # the server's base URL
    token: str
    interval: int  # seconds between two reads of one account
    accounts: tuple[Account, ...]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        server = (env.get("QUOTALENS_SERVER") or "").rstrip("/")
        if not _is_base_url(server):
            raise ValueError(f"QUOTALENS_SERVER needs an http(s) URL, got {server!r}")
        token = env.get("QUOTALENS_TOKEN") or ""
        if not token:
            raise ValueError("QUOTALENS_TOKEN is not set")
        raw = env.get("QUOTALENS_INTERVAL") or str(DEFAULT_INTERVAL)
        if not raw.isascii() or not raw.isdigit() or not MIN_INTERVAL <= int(raw) <= MAX_INTERVAL:
            raise ValueError(f"QUOTALENS_INTERVAL needs {MIN_INTERVAL} to {MAX_INTERVAL} seconds, got {raw!r}")
        return cls(server, token, int(raw), parse_accounts(env.get("QUOTALENS_ACCOUNTS") or ""))


def _is_base_url(text: str) -> bool:
    """http(s)://host[:port][/path] with nothing else: no user, query or fragment."""
    if any(c.isspace() or c in "?#" for c in text):
        return False
    try:
        parts = urlsplit(text)
        parts.port  # raises ValueError for a port that is not a number or out of range
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc
            and not parts.query and not parts.fragment)


def parse_accounts(text: str) -> tuple[Account, ...]:
    """claude:work, codex:home → the accounts to read, each once. Empty reads none."""
    accounts: list[Account] = []
    if not text.strip():
        return ()
    for part in (p.strip() for p in text.split(",")):
        service, _, name = part.partition(":")
        if service not in SERVICES or not ACCOUNT_NAME.fullmatch(name):
            raise ValueError(f"QUOTALENS_ACCOUNTS needs service:name, comma separated, with a service of "
                             f"{', '.join(SERVICES)} and a name of {ACCOUNT_RULE}; got {part!r}")
        account = Account(service, name)
        if account in accounts:
            raise ValueError(f"QUOTALENS_ACCOUNTS names {part!r} twice")
        accounts.append(account)
    return tuple(accounts)


def send(config: Config, reading: Reading, timeout: float = 10) -> None:
    """POST one reading to the server. Raises OSError (urllib's errors among them) when it fails."""
    request = urllib.request.Request(
        f"{config.server}/api/readings", data=json.dumps(reading.to_json()).encode(), method="POST",
        headers={"Authorization": f"Bearer {config.token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 204:
            raise OSError(f"server answered {response.status}")


def read_account(account: Account) -> Reading | None:
    """One account's limits, or None while there is no reader for its service (M0)."""
    log.info("no reader for %s yet; %s/%s is skipped", account.service, account.service, account.name)
    return None


def run_once(config: Config, stop: threading.Event | None = None) -> int:
    """Read every account and send what was read, until `stop` is set. Returns how many
    readings were sent."""
    sent = 0
    for account in config.accounts:
        if stop is not None and stop.is_set():
            break
        reading = read_account(account)
        if reading is None:
            continue
        try:
            send(config, reading)
            sent += 1
        except (OSError, urllib.error.URLError) as e:
            log.warning("could not send the reading of %s/%s: %s", account.service, account.name, e)
    return sent

"""The watcher: reads each account's limits through the official tools and sends them to the
server. Codex accounts are read through `codex app-server` (codex.py), Claude accounts through
Claude Code's own `/usage` report (claude.py). Accounts are signed in and out with the login
command (__main__.py) or from the page (runner.py)."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .. import __version__
from ..reading import ACCOUNT_NAME, ACCOUNT_RULE, MAX_ERROR, SERVICES, Reading
from . import claude, codex

log = logging.getLogger(__name__)
DEFAULT_INTERVAL = 1800  # PLAN P2
MIN_INTERVAL = 300
MAX_INTERVAL = 24 * 60 * 60
ACCOUNTS_DIR = "/accounts"  # one directory per account under <service>/<name>, each its own sign-in
# The file each tool keeps its sign-in in, inside the account's directory: Claude Code's on Linux,
# and Codex's with its default store (cli_auth_credentials_store = "file").
SIGN_IN_FILES = {"claude": ".credentials.json", "codex": "auth.json"}
# Neither sign-in needs a browser here. Codex prints a link and a one-time code to enter there;
# Claude prints a link and reads the code the browser shows afterwards from its stdin.
TOOL_ARGS = {("claude", "login"): ("auth", "login"), ("claude", "logout"): ("auth", "logout"),
             ("codex", "login"): ("login", "--device-auth"), ("codex", "logout"): ("logout",)}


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
    accounts_dir: str = ACCOUNTS_DIR
    codex: str = "codex"  # the Codex CLI
    claude: str = "claude"  # the Claude Code CLI

    def binary(self, service: str) -> str:
        return self.codex if service == "codex" else self.claude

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
        return cls(server, token, int(raw), parse_accounts(env.get("QUOTALENS_ACCOUNTS") or ""),
                   env.get("QUOTALENS_ACCOUNTS_DIR") or ACCOUNTS_DIR, env.get("QUOTALENS_CODEX") or "codex",
                   env.get("QUOTALENS_CLAUDE") or "claude")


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


def account_home(accounts_dir: str, account: Account) -> Path:
    return Path(accounts_dir) / account.service / account.name


def tool_command(binary: str, service: str, home: Path, action: str) -> tuple[list[str], dict[str, str]]:
    """The service's own CLI signing this directory's account in or out: the arguments and the
    environment."""
    # The CLI starts in the account's directory, so a relative path to it is made whole first.
    if os.sep in binary and not os.path.isabs(binary):
        binary = os.path.abspath(binary)
    env = {**os.environ, "CODEX_HOME": str(home)} if service == "codex" else claude.login_env(home)
    return [binary, *TOOL_ARGS[service, action]], env


def signed_in(accounts_dir: str, account: Account) -> bool:
    """Whether the account's directory holds the service's sign-in file. Links do not count."""
    home = account_home(accounts_dir, account)
    sign_in = home / SIGN_IN_FILES[account.service]
    return sign_in.is_file() and not any(p.is_symlink() for p in (sign_in, home, home.parent))


def find_accounts(accounts_dir: str) -> tuple[Account, ...]:
    """Every account signed in under accounts_dir: a <service>/<name> directory with a name the
    watcher takes and the service's sign-in file in it, sorted so the order stays the same. A
    sign-in that never finished leaves only the directory and is not taken. Links are skipped,
    as login does not follow them either."""
    found: list[Account] = []
    for service in SERVICES:
        base = Path(accounts_dir) / service
        if base.is_symlink():
            continue
        try:
            with os.scandir(base) as entries:
                names = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
        except OSError:  # no directory for this service yet
            continue
        for name in names:
            if ACCOUNT_NAME.fullmatch(name) and signed_in(accounts_dir, Account(service, name)):
                found.append(Account(service, name))
    return tuple(found)


def read_account(config: Config, account: Account, now: dt.datetime | None = None) -> Reading:
    """One account's limits, or a reading with the error when they cannot be read."""
    # Kept to the microsecond: the server orders a failure and a late success by this time.
    when = now or dt.datetime.now(dt.timezone.utc)
    home = account_home(config.accounts_dir, account)
    # A link could point at another account's sign-in and show its limits under this name.
    if home.is_symlink() or home.parent.is_symlink():
        log.warning("not reading %s/%s: its directory is a link", account.service, account.name)
        return Reading(account.service, account.name, when,
                       error="the account's directory is a link, which quotalens does not follow; make it a plain directory")
    try:
        if account.service == "codex":
            reading = codex.read(account.name, home, [config.codex, "app-server"], __version__, when)
        else:
            reading = claude.read(account.name, home, [config.claude], when)
    except (codex.CodexError, claude.ClaudeError) as e:
        log.warning("could not read %s/%s: %s", account.service, account.name, e)
        return Reading(account.service, account.name, when, error=codex.text(e, MAX_ERROR),
                       email=getattr(e, "email", ""))
    except Exception:  # one account's failure must not stop the others
        log.exception("reading %s/%s failed", account.service, account.name)
        return Reading(account.service, account.name, when, error="quotalens failed reading this account; see the watcher log")
    log.info("read %s/%s: %d windows", account.service, account.name, len(reading.windows))
    return reading


def read_and_send(config: Config, account: Account) -> bool:
    """Read one account and send what was read, or why it could not be. Returns whether it was sent."""
    reading = read_account(config, account)
    try:
        send(config, reading)
    except (OSError, urllib.error.URLError) as e:
        log.warning("could not send the reading of %s/%s: %s", account.service, account.name, e)
        return False
    return True


def run_once(config: Config, stop: threading.Event | None = None, lock: threading.Lock | None = None) -> int:
    """Read every account and send what was read, until `stop` is set. Returns how many
    readings were sent. With no accounts set, every account signed in under the accounts
    directory is read, looked up again each time so a new sign-in shows on the next round.
    `lock` is held for each account, so none is signed in or out from the page meanwhile."""
    sent = 0
    for account in config.accounts or find_accounts(config.accounts_dir):
        if stop is not None and stop.is_set():
            break
        with lock or contextlib.nullcontext():
            # An account signed out since the round began must not come back as a failed read.
            if config.accounts or signed_in(config.accounts_dir, account):
                sent += read_and_send(config, account)
    return sent

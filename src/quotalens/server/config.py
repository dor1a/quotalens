"""The server's settings, all from the environment."""

from __future__ import annotations

import logging
import urllib.parse
import zoneinfo
from dataclasses import dataclass, field
from typing import Mapping

from ..reading import DEFAULT_INTERVAL, parse_interval
from .i18n import DEFAULT, LANGS

log = logging.getLogger(__name__)
MAX_SESSION_HOURS = 168


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    data: str  # the JSON file the readings are kept in
    token: str  # the watcher's bearer token; empty turns POST /api/readings off
    timezone: zoneinfo.ZoneInfo | None  # None shows times in UTC
    # Sign-in with OpenID Connect; an empty issuer leaves the page open.
    oidc_issuer: str = ""
    oidc_discovery_url: str = ""  # where the provider's configuration is read from
    oidc_client_id: str = ""
    oidc_client_secret: str = ""  # empty for a public client, which then relies on PKCE alone
    oidc_groups: tuple[str, ...] = ()  # any one of these lets a person in; empty lets everyone in
    public_url: str = ""  # the page's address as the browser sees it, without a trailing slash
    session_hours: int = 12
    # Any one of these also lets a person add accounts and sign them out; empty lets nobody.
    oidc_admin_groups: tuple[str, ...] = ()
    powered_by: bool = True  # the name, the version and the source link at the foot of the page
    interval: int = DEFAULT_INTERVAL  # how often the watcher reads each account, in seconds
    # Alerts (alerts.py) go to each webhook that is set. Its address is all it takes to post there,
    # so it is kept out of logs and errors.
    discord_webhook: str = field(default="", repr=False)
    teams_webhook: str = field(default="", repr=False)
    alert_lang: str = DEFAULT

    @property
    def sign_in(self) -> bool:
        return bool(self.oidc_issuer)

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
        powered_by = (env.get("QUOTALENS_POWERED_BY") or "true").strip().lower()
        if powered_by not in ("true", "false"):
            raise ValueError(f"QUOTALENS_POWERED_BY needs true or false, got {env.get('QUOTALENS_POWERED_BY')!r}")
        issuer = (env.get("QUOTALENS_OIDC_ISSUER") or "").strip()
        discovery = (env.get("QUOTALENS_OIDC_DISCOVERY_URL") or "").strip()
        client_id = (env.get("QUOTALENS_OIDC_CLIENT_ID") or "").strip()
        public_url = (env.get("QUOTALENS_PUBLIC_URL") or "").strip().rstrip("/")
        groups = _names(env.get("QUOTALENS_OIDC_GROUPS"))
        admin_groups = _names(env.get("QUOTALENS_OIDC_ADMIN_GROUPS"))
        hours = (env.get("QUOTALENS_SESSION_HOURS") or "12").strip()
        if issuer:
            if not hours.isdigit() or not 0 < int(hours) <= MAX_SESSION_HOURS:
                raise ValueError(f"QUOTALENS_SESSION_HOURS needs 1 to {MAX_SESSION_HOURS}, got {hours!r}")
            if not _web_url(issuer):
                raise ValueError(f"QUOTALENS_OIDC_ISSUER needs an http or https URL, got {issuer!r}")
            if not client_id:
                raise ValueError("QUOTALENS_OIDC_CLIENT_ID is needed with QUOTALENS_OIDC_ISSUER")
            if not _web_url(public_url) or urllib.parse.urlsplit(public_url)[3:] != ("", ""):
                raise ValueError("QUOTALENS_PUBLIC_URL needs the page's http or https address, "
                                 f"without a query or fragment, got {public_url!r}")
            # urlsplit lowers the scheme, so HTTPS:// counts as https for the Secure cookie flag.
            parts = urllib.parse.urlsplit(public_url)
            public_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if discovery and not _web_url(discovery):
                raise ValueError(f"QUOTALENS_OIDC_DISCOVERY_URL needs an http or https URL, got {discovery!r}")
            discovery = discovery or issuer.rstrip("/") + "/.well-known/openid-configuration"
        else:
            if client_id or groups or admin_groups:
                log.warning("QUOTALENS_OIDC_ISSUER is not set: sign-in is off and the page is open")
            hours = "12"  # unused without sign-in
        webhooks = {name: (env.get(name) or "").strip() for name in ("QUOTALENS_DISCORD_WEBHOOK_URL", "QUOTALENS_TEAMS_WEBHOOK_URL")}
        for name, url in webhooks.items():
            if url and not (_web_url(url) and url.isascii() and url.isprintable() and " " not in url):
                raise ValueError(f"{name} needs an http or https address")  # without the value, see above
        alert_lang = (env.get("QUOTALENS_ALERT_LANG") or DEFAULT).strip().lower()
        if alert_lang not in dict(LANGS):
            raise ValueError(f"QUOTALENS_ALERT_LANG needs {' or '.join(dict(LANGS))}, got {env.get('QUOTALENS_ALERT_LANG')!r}")
        if any(webhooks.values()) and public_url and not _web_url(public_url):
            log.warning("QUOTALENS_PUBLIC_URL is not an http or https address: alerts carry no link to the page")
            public_url = ""
        return cls(host or "0.0.0.0", int(port), env.get("QUOTALENS_DATA") or "/data/readings.json",
                   env.get("QUOTALENS_TOKEN") or "", zone, issuer, discovery, client_id,
                   env.get("QUOTALENS_OIDC_CLIENT_SECRET") or "", groups, public_url, int(hours), admin_groups,
                   powered_by == "true", parse_interval(env.get("QUOTALENS_INTERVAL")), *webhooks.values(), alert_lang)


def _names(value: str | None) -> tuple[str, ...]:
    return tuple(name.strip() for name in (value or "").split(",") if name.strip())


def _web_url(value: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(value)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False

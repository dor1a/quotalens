"""Account jobs: what the page asks the watcher to do (sign an account in, sign one out) and what
the watcher says back. The server and the watcher both check what they get against this.

The watcher asks for the open jobs every few seconds and sends what changed in the same request,
POST /api/jobs, so the server needs nothing open toward the watcher:

    → {"updates": [{"id": "…", "state": "open", "link": "https://…", "user_code": "ABCD-12345"}]}
    ← {"jobs": [{"id": "…", "kind": "sign-in", "service": "codex", "account": "", "emails": {}}]}

A job the answer no longer names was closed, and the watcher stops it. Either side can restart and
either message can get lost: a pasted code is in every answer until the watcher says it has it, and
a sign-out says what was signed out and when, so it counts also for a server that forgot the job.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .reading import ACCOUNT_NAME, SERVICES, parse_time, time_text

SIGN_IN, SIGN_OUT = "sign-in", "sign-out"
# What the watcher reports: the link is there and the person goes on, or the job has ended.
OPEN, DONE, FAILED = "open", "done", "failed"
SIGN_IN_TIME = 15 * 60  # seconds a person has to finish a sign-in; Codex's code lasts as long
# Why a job failed, and the sentence the page shows for it. Never text from a CLI.
REASONS = {
    "start": "The sign-in could not start. The watcher log has the reason.",
    "refused": "The service did not accept the sign-in. Start again to get a new link.",
    "expired": "The sign-in was not finished in time. Start again to get a new link.",
    "email": "The service did not say which account signed in. Start again to get a new link.",
    "late": "The account is signed in, but its limits did not reach the page. They come with the next read.",
    "listed": "The watcher reads a fixed list of accounts (QUOTALENS_ACCOUNTS). Leave it empty to add or sign out accounts here.",
    "files": "The account's files could not be changed. The watcher log has the reason.",
    "watcher": "The watcher does not answer. Check that it is running.",
}
# The services' own sign-in pages; a link anywhere else is not shown.
LINK_DOMAINS = {"claude": ("claude.ai", "claude.com", "anthropic.com"), "codex": ("openai.com", "chatgpt.com")}
MAX_LINK = 4096
LINK = re.compile(r"[!-~]+")
USER_CODE = re.compile(r"[A-Z0-9]{3,8}-[A-Z0-9]{3,8}")
PASTED_CODE = re.compile(r"[!-~]{1,2048}")  # the code Claude's page shows: one run of ASCII, no spaces
JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def is_link(service: str, link: object) -> bool:
    """Whether a link is an https address on one of the service's own domains."""
    if not isinstance(link, str) or len(link) > MAX_LINK or not LINK.fullmatch(link):
        return False
    try:
        parts = urlsplit(link)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc
            and any(host == d or host.endswith("." + d) for d in LINK_DOMAINS[service]))


@dataclass(frozen=True)
class Update:
    """What the watcher says about one job."""

    id: str
    state: str
    link: str = ""
    user_code: str = ""  # Codex's one-time code, entered on the page behind the link
    taken: bool = False  # the code pasted for Claude has arrived, so the server can forget it
    again: bool = False  # the code pasted for Claude was not whole; the sign-in waits for another
    service: str = ""  # with signed_out_at
    account: str = ""  # the name the account was signed in under, or the one signed out
    signed_out_at: dt.datetime | None = None  # by the watcher's clock, like the time of a reading
    reason: str = ""

    def to_json(self) -> dict[str, Any]:
        data = {k: v for k, v in vars(self).items() if v or k in ("id", "state")}
        return data if self.signed_out_at is None else {**data, "signed_out_at": time_text(self.signed_out_at)}

    @classmethod
    def from_json(cls, data: Any) -> Update:
        if not isinstance(data, dict):
            raise ValueError("an update is not an object")
        text = {k: data.get(k, "") for k in ("id", "state", "link", "user_code", "service", "account", "reason")}
        flags = {k: data.get(k, False) for k in ("taken", "again")}
        if not all(isinstance(v, str) for v in text.values()) or not all(isinstance(v, bool) for v in flags.values()):
            raise ValueError("an update has a field of the wrong kind")
        if not JOB_ID.fullmatch(text["id"]) or text["state"] not in (OPEN, DONE, FAILED):
            raise ValueError("an update needs a job id and a state")
        if text["user_code"] and not USER_CODE.fullmatch(text["user_code"]):
            raise ValueError("an update has a bad one-time code")
        if text["account"] and not ACCOUNT_NAME.fullmatch(text["account"]):
            raise ValueError("an update has a bad account name")
        if (text["state"] == FAILED) != (text["reason"] in REASONS) or (text["state"] != FAILED and text["reason"]):
            raise ValueError("a failed update needs a known reason, and no other has one")
        signed_out_at = parse_time(data.get("signed_out_at"))
        if signed_out_at is not None and (text["state"] != DONE or text["service"] not in SERVICES or not text["account"]):
            raise ValueError("a sign-out needs the account and has to be done")
        return cls(signed_out_at=signed_out_at, **text, **flags)


@dataclass(frozen=True)
class Order:
    """One open job as the watcher gets it."""

    id: str
    kind: str
    service: str
    account: str = ""  # the account to sign out; empty for a sign-in, which names it afterwards
    code: str = ""  # the code a person pasted for Claude, until the watcher has it
    emails: tuple[tuple[str, str], ...] = ()  # (account, email) of the service's accounts on the page

    def to_json(self) -> dict[str, Any]:
        return {**vars(self), "emails": dict(self.emails)}

    @classmethod
    def from_json(cls, data: Any) -> Order:
        if not isinstance(data, dict):
            raise ValueError("a job is not an object")
        text = {k: data.get(k, "") for k in ("id", "kind", "service", "account", "code")}
        emails = data.get("emails", {})
        if not all(isinstance(v, str) for v in text.values()) or not isinstance(emails, dict):
            raise ValueError("a job has a field of the wrong kind")
        if not JOB_ID.fullmatch(text["id"]) or text["kind"] not in (SIGN_IN, SIGN_OUT) or text["service"] not in SERVICES:
            raise ValueError("a job needs an id, a kind and a service")
        if text["account"] and not ACCOUNT_NAME.fullmatch(text["account"]) or text["kind"] == SIGN_OUT and not text["account"]:
            raise ValueError("a job has a bad account name")
        if text["code"] and not PASTED_CODE.fullmatch(text["code"]):
            raise ValueError("a job has a bad code")
        pairs = tuple((n, e) for n, e in emails.items() if ACCOUNT_NAME.fullmatch(n) and isinstance(e, str))
        return cls(emails=pairs, **text)

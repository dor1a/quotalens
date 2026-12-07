"""The account jobs people started on the page, kept in memory until the watcher has done them.

One job per page session: starting another closes the one before. The code a person pastes for
Claude is kept only until the watcher says it has it, a few seconds later, and is never logged.
"""

from __future__ import annotations

import dataclasses
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from ..jobs import DONE, FAILED, OPEN, PASTED_CODE, SIGN_IN, SIGN_IN_TIME, SIGN_OUT, Order, Update, is_link

WAITING, CHECKING = "waiting", "checking"  # the page's own states, next to the ones the watcher reports
SILENCE = 30  # seconds without a request from the watcher before its open jobs fail
JOB_TIME = {SIGN_IN: SIGN_IN_TIME + 120, SIGN_OUT: 300}  # the watcher's own limit, and a little more
KEPT = 600  # seconds an ended job stays for its window to show
MAX_JOBS = 20


@dataclass(frozen=True)
class Job:
    id: str
    user: str  # who started it, for the log
    kind: str
    service: str
    account: str
    started: float
    changed: float
    state: str = WAITING
    version: int = 1  # goes up with every change, so an open window knows when to load again
    link: str = ""
    user_code: str = ""
    again: bool = False
    code: str = ""
    reason: str = ""

    @property
    def mark(self) -> str:
        """What an open window compares: another job, or the same one changed."""
        return f"{self.id}.{self.version}"

    @property
    def ended(self) -> bool:
        return self.state in (DONE, FAILED)


class Board:
    """The jobs by the page session that started them, safe across request threads."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._jobs: dict[str, Job] = {}
        self._clock = clock
        self._seen = clock()  # when the watcher last asked
        self._lock = threading.Lock()

    def _set(self, owner: str, **values: object) -> Job:
        job = self._jobs[owner]
        if values.get("state") in (DONE, FAILED):
            values = {"link": "", "user_code": "", "code": "", "again": False, **values}
        job = dataclasses.replace(job, changed=self._clock(), version=job.version + 1, **values)
        self._jobs[owner] = job
        return job

    def _tidy(self) -> None:
        """Fails the jobs whose time is up and drops the ended ones nobody looks at any more."""
        now = self._clock()
        for owner, job in list(self._jobs.items()):
            if job.ended:
                if now - job.changed > KEPT:
                    del self._jobs[owner]
            elif now - max(job.started, self._seen) > SILENCE:
                self._set(owner, state=FAILED, reason="watcher")
            elif now - job.started > JOB_TIME[job.kind]:
                self._set(owner, state=FAILED, reason="expired" if job.kind == SIGN_IN else "watcher")

    def start(self, owner: str, user: str, kind: str, service: str, account: str = "") -> Job | None:
        """A new job for this session, in place of the one it had; None when too many are open."""
        with self._lock:
            self._tidy()
            self._jobs.pop(owner, None)
            if sum(not job.ended for job in self._jobs.values()) >= MAX_JOBS:
                return None
            now = self._clock()
            self._jobs[owner] = job = Job(secrets.token_urlsafe(16), user, kind, service, account, now, now)
            return job

    def of(self, owner: str) -> Job | None:
        with self._lock:
            self._tidy()
            return self._jobs.get(owner)

    def close(self, owner: str, job_id: str | None = None) -> None:
        """Forgets the session's job, or only this one: a window left open in another tab may be
        for the job before. The watcher stops it when its next answer does not name it."""
        with self._lock:
            job = self._jobs.get(owner)
            if job is not None and job_id in (None, job.id):
                del self._jobs[owner]

    def paste(self, owner: str, job_id: str, code: str) -> bool:
        """Keeps the code for the watcher's next request, or asks for it again when it cannot be
        one. False when this sign-in does not wait for a code."""
        with self._lock:
            self._tidy()
            job = self._jobs.get(owner)
            if job is None or job.id != job_id or job.state != OPEN or job.service != "claude":
                return False
            if PASTED_CODE.fullmatch(code):
                self._set(owner, state=CHECKING, code=code, again=False)
                # With the watcher gone and the window closed, no request would come to fail the
                # job and drop the code with it.
                timer = threading.Timer(SILENCE, self._not_taken, (owner, code))
                timer.daemon = True
                timer.start()
            else:
                self._set(owner, again=True)
            return True

    def _not_taken(self, owner: str, code: str) -> None:
        with self._lock:
            job = self._jobs.get(owner)
            if job is not None and job.code == code:
                self._set(owner, state=FAILED, reason="watcher")

    def update(self, update: Update) -> Job | None:
        """Takes what the watcher says about a job. Returns the job when this ended it, and None
        when it goes on, ended before or was closed."""
        with self._lock:
            owner = next((o for o, j in self._jobs.items() if j.id == update.id and not j.ended), None)
            if owner is None:
                return None
            job = self._jobs[owner]
            if update.state != OPEN:
                return self._set(owner, state=update.state, reason=update.reason, account=update.account or job.account)
            if update.taken:
                self._jobs[owner] = dataclasses.replace(job, code="")
            elif update.again:
                self._set(owner, state=OPEN, again=True)
            elif (update.link, update.user_code) != (job.link, job.user_code) and is_link(job.service, update.link):
                # Also a second one, from a watcher that restarted and began the sign-in anew.
                # Codex's link is always the same and only its code differs.
                self._set(owner, state=OPEN, link=update.link, user_code=update.user_code, again=False, code="")
            return None

    def orders(self, emails: Callable[[str], dict[str, str]]) -> list[Order]:
        """The open jobs for the watcher. `emails` gives the accounts of a service and their
        addresses, so signing an account in again finds it."""
        with self._lock:
            self._seen = self._clock()
            self._tidy()
            orders = []
            for job in self._jobs.values():
                if job.ended:
                    continue
                known = tuple(emails(job.service).items()) if job.kind == SIGN_IN else ()
                orders.append(Order(job.id, job.kind, job.service, job.account, job.code, known))
            return orders

"""Does the account jobs people start on the page: signs an account in through the service's own
CLI, and signs one out.

A sign-in runs in a new directory of its own, with no terminal: the link (and Codex's one-time
code) is read from what the CLI prints and sent to the page, and the code a person pastes for
Claude goes to the CLI's stdin. Only once the CLI has finished does the directory become the
account's, named after the email it is signed in with, so a sign-in that is closed or fails
changes nothing. A note in it (NOTE) says which job made it: a watcher that restarts before the
server heard of the end finds the account there instead of starting the sign-in again.

`lock` is held while an account's directory is read or changed, here and in the reading loop.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import http.client
import json
import logging
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import __version__
from ..jobs import DONE, FAILED, OPEN, SIGN_IN, SIGN_IN_TIME, USER_CODE, Order, Update, is_link
from ..reading import Reading
from . import (SIGN_IN_FILES, Account, Config, account_home, claude, codex, find_accounts, read_account, send, signed_in,
               tool_command)

log = logging.getLogger(__name__)
POLL = 2  # seconds between two requests for jobs
MAX_POLL = 10  # the same while the server does not answer
MAX_ANSWER = 1024 * 1024  # bytes read from one answer
LINK_TIME = 60  # seconds the CLI has to print its link
ASK_AGAIN = 3  # seconds a CLI that said something about a pasted code may go on before it counts as asking again
LOGOUT_TIME = 15
EMAIL_TIME = 20
END_TIME = 10  # seconds a CLI that closed its output has to exit
SEND_AGAIN = (2, 5, 10, 20)  # seconds between the tries to send a new account's first reading
TICK = 0.2
MAX_OUTPUT = 64 * 1024
STAGING = ".quotalens-"  # directories in the accounts directory that are not accounts, removed at the start
REPLACED = STAGING + "replaced-"  # one of them, with the sign-in a new one takes the place of as <service>/<name>
NOTE = ".quotalens.json"  # in an account's directory: the job that signed it in and the email
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
LINK = re.compile(r"https://\S+(?=\s)")
CODE = re.compile(rf"(?<!\S)({USER_CODE.pattern})(?=\s)")
NOT_NAME = re.compile(r"[^a-z0-9]+")
MAX_NAME = 40  # reading.ACCOUNT_NAME


class Failed(Exception):
    """A job that cannot be done, with one of jobs.REASONS."""


class Closed(Exception):
    """The job was closed on the page, or the watcher is stopping."""


class _Task:
    def __init__(self, order: Order) -> None:
        self.order = order
        self.closed = threading.Event()
        self.codes: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.thread: threading.Thread | None = None


def base_name(email: str, service: str) -> str:
    """An account name from the part of an email before the @: deepai_wj15@… is deepai-wj15."""
    return NOT_NAME.sub("-", email.partition("@")[0].lower()).strip("-")[:MAX_NAME].strip("-") or service


def _end(proc: subprocess.Popen) -> None:
    """Kills what is left of a CLI started in a session of its own, the processes it started too."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def find_link(service: str, output: str) -> tuple[str, str] | None:
    """The link and, for Codex, the one-time code after it, once the CLI has printed them whole."""
    text = ESCAPES.sub("", output)
    for match in LINK.finditer(text):
        if is_link(service, match[0]):
            if service != "codex":
                return match[0], ""
            code = CODE.search(text, match.end())
            return (match[0], code[1]) if code else None
    return None


class Runner:
    def __init__(self, config: Config, lock: threading.Lock) -> None:
        self._config = config
        self._lock = lock
        self._root = Path(os.path.abspath(config.accounts_dir))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._tasks: dict[str, _Task] = {}
        self._updates: list[Update] = []
        self._updates_lock = threading.Lock()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        """Asks the server for jobs until close(), then stops the ones still going."""
        self._clean()
        wait, down = POLL, False
        while not self._stop.is_set():
            try:
                orders = self._exchange()
            except (OSError, ValueError, http.client.HTTPException) as e:
                if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                    if not down:
                        log.info("the server has no account jobs: sign-in to its page is off")
                    self._apply([])
                elif not down:
                    log.warning("could not ask the server for account jobs: %s", e)
                wait, down = min(wait * 2, MAX_POLL), True
            else:
                if down:
                    log.info("the server answers about account jobs again")
                wait, down = POLL, False
                if not self._stop.is_set():
                    self._apply(orders)
            self._wake.wait(wait)
            self._wake.clear()
        for task in self._tasks.values():
            task.closed.set()
        for task in self._tasks.values():
            if task.thread is not None:
                task.thread.join()

    def _clean(self) -> None:
        """Removes what a watcher that was killed in the middle of a job left behind."""
        try:
            left = [p for p in self._root.iterdir() if p.name.startswith(STAGING) and not p.is_symlink()]
        except OSError:
            return
        for path in left:
            if self._put_back(path):
                self._discard(path)

    def _put_back(self, path: Path) -> bool:
        """Moves a sign-in back that was taken away for a new one which never took its place.
        False when that fails, and the directory has to stay."""
        for old in path.glob("*/*") if path.name.startswith(REPLACED) else ():
            account = old.relative_to(path)
            if not os.path.lexists(self._root / account):
                try:
                    if (self._root / account).parent.is_symlink():
                        raise OSError("its service's directory is a link")
                    os.rename(old, self._root / account)
                except OSError as e:
                    log.error("cannot put the sign-in of %s back from %s: %s", account, path, e.strerror or e)
                    return False
                log.warning("put the sign-in of %s back, which a new one was about to replace", account)
        return True

    def _exchange(self) -> list[Order]:
        """Sends what changed and returns the open jobs. What could not be sent goes next time."""
        with self._updates_lock:
            updates = list(self._updates)
        request = urllib.request.Request(
            f"{self._config.server}/api/jobs", data=json.dumps({"updates": [u.to_json() for u in updates]}).encode(),
            method="POST", headers={"Authorization": f"Bearer {self._config.token}", "Content-Type": "application/json"})
        refused: urllib.error.HTTPError | None = None
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.loads(response.read(MAX_ANSWER))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code != 400:
                raise
            refused = e  # it would refuse the same updates every time
        else:
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(jobs, list):
                raise ValueError("the answer has no jobs")
            orders = [Order.from_json(job) for job in jobs]
        with self._updates_lock:
            del self._updates[:len(updates)]
        if refused is not None:
            raise refused
        return orders

    def _report(self, update: Update) -> None:
        with self._updates_lock:
            self._updates.append(update)
        self._wake.set()

    def _apply(self, orders: list[Order]) -> None:
        named = {order.id for order in orders}
        for job_id, task in list(self._tasks.items()):
            if job_id not in named:
                task.closed.set()
                if task.thread is None or not task.thread.is_alive():
                    del self._tasks[job_id]
        for order in orders:
            # A task that has ended stays until the server stops naming its job, so that a job
            # whose end is still on its way there does not start twice.
            task = self._tasks.get(order.id)
            if task is None:
                # A code that comes with a job new here was for the link of a watcher before this one.
                task = self._tasks[order.id] = _Task(order)
                task.thread = threading.Thread(target=self._work, args=(task,), name=f"account-{order.kind}", daemon=True)
                task.thread.start()
            elif order.code:
                task.codes.put(order.code)
                self._report(Update(order.id, OPEN, taken=True))
            task.order = order  # with the emails as they are now

    def _work(self, task: _Task) -> None:
        order = task.order
        what = f"{order.kind} of {order.service}" + (f"/{order.account}" if order.account else "")
        log.info("starting a %s asked for on the page", what)
        try:
            if self._config.accounts:
                raise Failed("listed")
            done = self._sign_in(task) if order.kind == SIGN_IN else self._sign_out(order)
        except Closed:
            log.info("the %s was closed", what)
        except Failed as e:
            log.warning("the %s failed: %s", what, e)
            self._report(Update(order.id, FAILED, reason=str(e)))
        except Exception:
            log.exception("the %s failed", what)
            self._report(Update(order.id, FAILED, reason="start" if order.kind == SIGN_IN else "files"))
        else:
            log.info("the %s is done: %s/%s", what, order.service, done.account)
            self._report(done)

    def _staging(self, prefix: str = STAGING) -> Path:
        try:
            return Path(tempfile.mkdtemp(prefix=prefix, dir=self._root))  # made with mode 700
        except OSError as e:
            log.error("cannot make a directory in %s: %s", self._root, e.strerror or e)
            raise Failed("files") from None

    def _discard(self, path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            log.warning("could not remove all of %s; the watcher tries again when it starts", path)

    def _notes(self, service: str) -> dict[str, tuple[str, str]]:
        """The job and the email in the notes of the service's accounts, by account name."""
        notes = {}
        for account in find_accounts(str(self._root)):
            if account.service == service:
                with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
                    note = json.loads((account_home(str(self._root), account) / NOTE).read_text())
                    notes[account.name] = str(note["job"]), str(note["email"])
        return notes

    def _sign_in(self, task: _Task) -> Update:
        order = task.order
        for name, (job, email) in self._notes(order.service).items():
            if job == order.id:
                with self._lock:
                    reading = self._read(Account(order.service, name), email)
                self._show(task, reading)
                return Update(order.id, DONE, account=name)
        home = self._staging()
        try:
            self._login(task, home)
            sign_in = home / SIGN_IN_FILES[order.service]
            if not sign_in.is_file() or sign_in.is_symlink():
                log.warning("%s ended without a sign-in file", order.service)
                raise Failed("refused")
            # Without the email there is no name, and no telling whether the account is here already.
            email = self._email(order.service, home) or self._email(order.service, home)
            if not email:
                raise Failed("email")
            reading = self._keep(task, home, email)
        finally:
            self._discard(home)
        self._show(task, reading)
        return Update(order.id, DONE, account=reading.account)

    def _email(self, service: str, home: Path) -> str:
        if service == "codex":
            return codex.email(home, [self._config.codex, "app-server"], __version__, EMAIL_TIME)
        return claude.email("new sign-in", home, [self._config.claude], EMAIL_TIME)

    def _read(self, account: Account, email: str) -> Reading:
        reading = read_account(self._config, account)
        return reading if reading.email else dataclasses.replace(reading, email=email)

    def _show(self, task: _Task, reading: Reading) -> None:
        """Sends a new account's first reading, again for a while when the server does not take it:
        the next one is a whole interval away. Once the job is closed there is one more try, as a
        server that restarted has forgotten the job and still lacks the account."""
        last = False
        for wait in (*SEND_AGAIN, 0):
            try:
                send(self._config, reading)
                return
            except (OSError, http.client.HTTPException) as e:
                log.warning("could not send the first reading of %s/%s: %s", reading.service, reading.account, e)
            if last:
                break
            last = task.closed.wait(wait)
        raise Failed("late")

    def _login(self, task: _Task, home: Path) -> None:
        """Runs the service's sign-in until it has finished, passing its link to the page and the
        pasted codes to it."""
        service = task.order.service
        argv, env = tool_command(self._config.binary(service), service, home, "login")
        try:
            # A session of its own makes the CLI the leader of a process group that can be killed whole.
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, cwd=home, start_new_session=True)
        except OSError as e:
            log.error("cannot run %s: %s", argv[0], e.strerror or e)
            raise Failed("start") from None
        assert proc.stdin is not None and proc.stdout is not None
        started = time.monotonic()
        output, shown = b"", None
        codes: list[str] = []
        pasted = False  # a code went in and the CLI has not answered yet
        answered: float | None = None  # when it did
        try:
            while True:
                now = time.monotonic()
                if task.closed.is_set():
                    raise Closed
                if now - started > (SIGN_IN_TIME if shown else LINK_TIME):
                    if not shown:
                        log.warning("%s printed no sign-in link quotalens knows in %d s", argv[0], LINK_TIME)
                    raise Failed("expired" if shown else "start")
                if answered is not None and now - answered > ASK_AGAIN:
                    answered = None
                    self._report(Update(task.order.id, OPEN, again=True))
                if not task.codes.empty():
                    codes.append(task.codes.get())
                    try:
                        os.write(proc.stdin.fileno(), codes[-1].encode("ascii") + b"\n")
                    except OSError:
                        pass  # the CLI has ended; its exit code says the rest
                    pasted, answered = True, None
                ended = proc.poll() is not None
                ready = select.select([proc.stdout], [], [], 0 if ended else TICK)[0]
                chunk = os.read(proc.stdout.fileno(), MAX_OUTPUT) if ready else b""
                if not chunk:
                    if ready or ended:
                        break
                    continue
                output += chunk
                if len(output) > MAX_OUTPUT:
                    log.warning("%s printed more than a sign-in does", argv[0])
                    raise Failed("start")
                if pasted:
                    pasted, answered = False, time.monotonic()
                if shown is None and (shown := find_link(service, output.decode("utf-8", "replace"))):
                    self._report(Update(task.order.id, OPEN, link=shown[0], user_code=shown[1]))
            closed_output = time.monotonic()
            while (code := proc.poll()) is None and time.monotonic() - closed_output < END_TIME:
                if task.closed.wait(TICK):
                    raise Closed
        finally:
            _end(proc)
            proc.stdout.close()
            proc.stdin.close()
        if code != 0:
            lines = ESCAPES.sub("", output.decode("utf-8", "replace")).split("\n")
            last = next((line.strip() for line in reversed(lines) if line.strip()), "")
            for part in (p for code in codes for p in (code, *code.split("#")) if p):
                last = last.replace(part, "[code]")
            log.warning("%s ended with %s: %s", argv[0], "no exit" if code is None else f"exit {code}",
                        claude.text(CODE.sub("[code]", last + " ")).strip())
            raise Failed("refused" if shown else "start")

    def _name(self, order: Order, email: str) -> str:
        """The account's name: the one it has when this email is already on the page, or one from
        the email, with a number when another account has that."""
        # The page's word goes first: after the login command a note can be from the sign-in before.
        emails = {**{name: known for name, (_, known) in self._notes(order.service).items()}, **dict(order.emails)}
        for name, known in emails.items():
            if known.casefold() == email.casefold():
                return name
        base = base_name(email, order.service)
        taken = set(emails)
        name, n = base, 2
        while name in taken or signed_in(self._config.accounts_dir, Account(order.service, name)):
            tail = f"-{n}"
            name, n = base[:MAX_NAME - len(tail)].rstrip("-") + tail, n + 1
        return name

    def _keep(self, task: _Task, home: Path, email: str) -> Reading:
        """Makes a finished sign-in's directory the account's, in place of the account's earlier
        sign-in, and reads its limits so that the page shows it at once."""
        with self._lock:
            if task.closed.is_set():  # maybe while this waited for the lock
                raise Closed
            order = task.order
            account = Account(order.service, self._name(order, email))
            target = account_home(str(self._root), account)
            self._no_links(target)
            aside = self._staging(REPLACED)
            old = aside / account.service / account.name
            try:
                (home / NOTE).write_text(json.dumps({"job": order.id, "email": email}))
                target.parent.mkdir(mode=0o700, exist_ok=True)
                old.parent.mkdir(mode=0o700)
                if target.exists():
                    os.rename(target, old)
                os.rename(home, target)
            except OSError as e:
                log.error("cannot put the sign-in at %s: %s", target, e.strerror or e)
                raise Failed("files") from None
            finally:
                if self._put_back(aside):
                    self._discard(aside)
            return self._read(account, email)

    def _sign_out(self, order: Order) -> Update:
        """Signs the account out with the service's CLI and removes its directory. An account
        whose directory is gone already counts as done, so its line leaves the page."""
        home = account_home(str(self._root), Account(order.service, order.account))
        with self._lock:
            self._no_links(home)
            if home.exists():
                aside = self._staging()  # first, as the logout deletes the sign-in and cannot be taken back
                try:
                    self._logout(order, home)
                    os.rename(home, aside / "old")
                except OSError as e:
                    log.error("cannot remove %s: %s", home, e.strerror or e)
                    raise Failed("files") from None
                finally:
                    self._discard(aside)
            return Update(order.id, DONE, service=order.service, account=order.account,
                          signed_out_at=dt.datetime.now(dt.timezone.utc))

    def _logout(self, order: Order, home: Path) -> None:
        argv, env = tool_command(self._config.binary(order.service), order.service, home, "logout")
        try:
            proc = subprocess.Popen(argv, env=env, cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                code = proc.wait(LOGOUT_TIME)
            finally:
                _end(proc)
            problem = f"exit {code}" if code else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            problem = type(e).__name__
        if problem:
            log.warning("%s did not sign %s/%s out (%s); its files are removed all the same", argv[0],
                        order.service, order.account, problem)

    def _no_links(self, home: Path) -> None:
        """A link could point at another account's directory, which the job would then change."""
        for path in (home, home.parent):
            if path.is_symlink():
                log.error("%s is a link, which quotalens does not follow", path)
                raise Failed("files")

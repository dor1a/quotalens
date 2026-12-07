"""python -m quotalens.watcher [--once]: read the accounts every interval until stopped.
python -m quotalens.watcher login <service> <name>: sign one account in, once, into its own directory."""

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .. import __version__
from ..reading import ACCOUNT_NAME, ACCOUNT_RULE, SERVICES
from . import ACCOUNTS_DIR, SIGN_IN_FILES, Account, Config, account_home, claude, run_once

STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quotalens-watcher")
    parser.add_argument("--once", action="store_true", help="read every account once and exit")
    commands = parser.add_subparsers(dest="command")
    login = commands.add_parser("login", help="sign one account in, once, into its own directory")
    login.add_argument("service", choices=SERVICES)
    login.add_argument("name", help=ACCOUNT_RULE)
    args = parser.parse_args(argv)
    if args.command == "login":
        return sign_in(args.service, args.name)
    if not args.once:
        # Blocked from here and taken with sigwait below. A SIGTERM that comes before this line
        # is lost when this process is PID 1 (the kernel drops a signal left at its default
        # action), so the earlier the better; compose adds an init process for that window.
        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    logging.basicConfig(level=os.environ.get("QUOTALENS_LOG", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("quotalens.watcher")
    try:
        config = Config.from_env(os.environ)
    except ValueError as e:
        log.error("%s", e)
        return 2
    which = (f"{len(config.accounts)} accounts" if config.accounts
             else f"every account signed in under {config.accounts_dir}")
    log.info("quotalens watcher %s: %s every %d s, sending to %s", __version__, which, config.interval, config.server)
    if args.once:
        run_once(config)
        return 0
    # The loop runs in a thread and this one waits for the signal with sigwait. A signal handler
    # that sets an Event can wait forever on a lock this thread already holds inside Event.wait.
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            run_once(config, stop)
            stop.wait(config.interval)

    worker = threading.Thread(target=loop, name="watch")
    worker.start()
    received = signal.sigwait(STOP_SIGNALS)
    log.info("stopping on %s", signal.Signals(received).name)
    stop.set()
    worker.join()
    return 0


def sign_in(service: str, name: str) -> int:
    """Runs the service's own sign-in for one account with that account's directory, in the
    foreground, so its prompt shows in this terminal: Codex prints a link and a one-time code to
    enter there; Claude prints a link and asks for the code the browser shows afterwards."""
    if not ACCOUNT_NAME.fullmatch(name):
        print(f"bad account name {name!r}: {ACCOUNT_RULE}", file=sys.stderr)
        return 2
    # Absolute, since the sign-in runs from inside it and is handed it as its directory.
    home = Path(os.path.abspath(account_home(os.environ.get("QUOTALENS_ACCOUNTS_DIR") or ACCOUNTS_DIR,
                                             Account(service, name))))
    # A link here could point at another account's directory; signing in there would replace
    # that account's login and change its permissions.
    for path in (home, home.parent, home / SIGN_IN_FILES[service]):
        if path.is_symlink():
            print(f"{path} is a link, which quotalens does not follow; make it a plain directory", file=sys.stderr)
            return 1
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        home.chmod(0o700)  # mkdir leaves a directory that already exists as it was
    except OSError as e:
        print(f"cannot make {home}: {e.strerror or e}", file=sys.stderr)
        return 1
    if service == "codex":
        binary = os.environ.get("QUOTALENS_CODEX") or "codex"
        # Device-code sign-in: Codex prints a link and a one-time code; there is no browser here.
        argv, env = [binary, "login", "--device-auth"], {**os.environ, "CODEX_HOME": str(home)}
    else:
        binary = os.environ.get("QUOTALENS_CLAUDE") or "claude"
        # No browser here either: open the link it prints elsewhere, then paste the code back.
        argv, env = [binary, "auth", "login"], claude.login_env(home)
    # The sign-in starts in the account's directory, so a relative path to the tool is made whole first.
    if os.sep in binary and not os.path.isabs(binary):
        binary = os.path.abspath(binary)
        argv[0] = binary
    print(f"Signing {service}/{name} in with its own directory {home}.", flush=True)
    try:
        os.chdir(home)
        os.execvpe(binary, argv, env)
    except OSError as e:
        print(f"cannot run {binary}: {e.strerror or e}", file=sys.stderr)
        return 1
    return 0  # not reached: exec replaces this process


if __name__ == "__main__":
    sys.exit(main())

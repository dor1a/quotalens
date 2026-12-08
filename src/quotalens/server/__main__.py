"""python -m quotalens.server: serve the page until stopped, and send alerts when a webhook is set.
python -m quotalens.server test-alerts: send a test message to each webhook."""

import argparse
import logging
import os
import signal
import sys
import threading

from .. import __version__
from ..store import Store
from .alerts import Alerts, channels, send_test
from .app import make_server
from .config import Config

STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}


def test_alerts() -> int:
    try:
        config = Config.from_env(os.environ)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    results = send_test(config)
    for name, trouble in results.items():
        print(f"{name}: {f'not sent, {trouble}' if trouble else 'sent'}")
    if not results:
        print("no webhook is set: QUOTALENS_DISCORD_WEBHOOK_URL, QUOTALENS_TEAMS_WEBHOOK_URL", file=sys.stderr)
    return 0 if results and not any(results.values()) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quotalens-server")
    parser.add_subparsers(dest="command").add_parser("test-alerts", help="send a test message to each webhook and exit")
    if parser.parse_args(argv).command == "test-alerts":
        return test_alerts()
    # Blocked early and taken with sigwait below, not in a handler: a handler runs between any
    # two bytecodes and could wait on a lock this thread holds. Threads started later keep the
    # mask. A SIGTERM that comes before this line is lost when this process is PID 1 (the
    # kernel drops a signal left at its default action); compose adds an init process for that.
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    logging.basicConfig(level=os.environ.get("QUOTALENS_LOG", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("quotalens.server")
    try:
        config = Config.from_env(os.environ)
    except ValueError as e:
        log.error("%s", e)
        return 2
    store = Store(config.data)
    server = make_server(config, store)
    if not config.token:
        log.warning("QUOTALENS_TOKEN is not set: the watcher cannot send readings")
    if config.sign_in:
        log.info("sign-in with %s, sessions last %d hours", config.oidc_issuer, config.session_hours)
        if not config.oidc_groups:
            log.warning("QUOTALENS_OIDC_GROUPS is empty: anyone who can sign in to the provider sees the page")
    else:
        log.info("sign-in is off: the page is open to anyone who can reach it")
    workers = [threading.Thread(target=server.serve_forever, name="http")]
    stop = threading.Event()
    if found := channels(config):
        log.info("alerts go to %s", " and ".join(found))
        # A daemon, so that a webhook that does not answer cannot hold up the end.
        workers.append(threading.Thread(target=Alerts(config, store).run, args=(stop,), name="alerts", daemon=True))
    for worker in workers:
        worker.start()
    log.info("quotalens %s listening on %s:%d, readings in %s", __version__, config.host, config.port, config.data)
    received = signal.sigwait(STOP_SIGNALS)
    log.info("stopping on %s", signal.Signals(received).name)
    stop.set()
    server.shutdown()
    for worker in workers:
        worker.join(timeout=3 if worker.daemon else None)
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""python -m quotalens.server: serve the page until stopped."""

import logging
import os
import signal
import sys
import threading

from .. import __version__
from ..store import Store
from .app import make_server
from .config import Config

STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}


def main() -> int:
    # Blocked first and taken with sigwait below, not in a handler: a handler runs between any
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
    server = make_server(config, Store(config.data))
    if not config.token:
        log.warning("QUOTALENS_TOKEN is not set: the watcher cannot send readings")
    if config.sign_in:
        log.info("sign-in with %s, sessions last %d hours", config.oidc_issuer, config.session_hours)
        if not config.oidc_groups:
            log.warning("QUOTALENS_OIDC_GROUPS is empty: anyone who can sign in to the provider sees the page")
    else:
        log.info("sign-in is off: the page is open to anyone who can reach it")
    worker = threading.Thread(target=server.serve_forever, name="http")
    worker.start()
    log.info("quotalens %s listening on %s:%d, readings in %s", __version__, config.host, config.port, config.data)
    received = signal.sigwait(STOP_SIGNALS)
    log.info("stopping on %s", signal.Signals(received).name)
    server.shutdown()
    worker.join()
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

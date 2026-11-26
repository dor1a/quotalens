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
    # Serve in a thread and wait for the signal here with sigwait, not in a handler: a handler
    # runs between any two bytecodes and could wait on a lock this thread holds. The threads
    # started from here keep the signals blocked, so only sigwait sees them.
    # As PID 1 in a container the kernel drops a signal left at its default action, blocked or
    # not, so each one gets a handler that does nothing; sigwait takes it before it would run.
    for number in STOP_SIGNALS:
        signal.signal(number, lambda *_: None)
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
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

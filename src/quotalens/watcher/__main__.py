"""python -m quotalens.watcher [--once]: read the accounts every interval until stopped."""

import argparse
import logging
import os
import signal
import sys
import threading

from .. import __version__
from . import Config, run_once

STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quotalens-watcher")
    parser.add_argument("--once", action="store_true", help="read every account once and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("QUOTALENS_LOG", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("quotalens.watcher")
    try:
        config = Config.from_env(os.environ)
    except ValueError as e:
        log.error("%s", e)
        return 2
    log.info("quotalens watcher %s: %d accounts every %d s, sending to %s", __version__, len(config.accounts),
             config.interval, config.server)
    if args.once:
        run_once(config)
        return 0
    # The loop runs in a thread and this one waits for the signal with sigwait. A signal handler
    # that sets an Event can wait forever on a lock this thread already holds inside Event.wait.
    # As PID 1 in a container the kernel drops a signal left at its default action, blocked or
    # not, so each one gets a handler that does nothing; sigwait takes it before it would run.
    for number in STOP_SIGNALS:
        signal.signal(number, lambda *_: None)
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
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


if __name__ == "__main__":
    sys.exit(main())

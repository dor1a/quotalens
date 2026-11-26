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
    log.info("quotalens watcher %s: %d accounts every %d s, sending to %s", __version__, len(config.accounts),
             config.interval, config.server)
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


if __name__ == "__main__":
    sys.exit(main())

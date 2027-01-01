"""Supervise the existing dashboard and run independent loop detection."""

from __future__ import annotations

import signal
import subprocess
import sys
from threading import Event, Thread

import config
from ollama_client import Ollama
from watchdog.executor import submit
from watchdog.monitor import Monitor


def main() -> int:
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    client = Ollama(
        config.OLLAMA_URL,
        config.CHAT_MODEL,
        config.EMBEDDING_MODEL,
        timeout=90,
        generation_options=config.GENERATION_OPTIONS,
    )
    monitor = Monitor(config.JOURNAL_DB, client, submit)
    worker = Thread(
        target=monitor.run, args=(stop,), name="restart-monitor", daemon=True
    )
    with subprocess.Popen([sys.executable, "-B", "-m", "web"]) as dashboard:
        try:
            worker.start()
            while not stop.wait(0.5):
                code = dashboard.poll()
                if code is not None:
                    return code if code > 0 else 1
                if not worker.is_alive():
                    return 1
        finally:
            stop.set()
            if dashboard.poll() is None:
                dashboard.terminate()
                try:
                    dashboard.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    dashboard.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""HTTP routes for the local journal dashboard."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict
from ipaddress import IPv4Address
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from ollama_client import Ollama
from web.feed import TopicFeed
from web.monitor import Monitor
from web.server import ASSETS, STATIC, BaseHandler, BaseServer

__all__ = [
    "Monitor",
    "TopicHandler",
    "TopicServer",
    "serve_topics",
]


class TopicServer(BaseServer):
    def __init__(self, address: IPv4Address, port: int, monitor: Monitor) -> None:
        self.monitor = monitor
        super().__init__(address, port, TopicHandler)


class TopicHandler(BaseHandler):
    server: TopicServer

    def do_GET(self) -> None:
        if not self._allowed():
            return
        url = urlsplit(self.path)
        path = url.path
        if path in STATIC:
            name, mime = STATIC[path]
            self._send(200, mime, (ASSETS / name).read_bytes())
        elif path == "/api/topics":
            params = parse_qs(url.query, keep_blank_values=True)
            try:
                feed = TopicFeed(params) if "tz" in params else None
            except (ValueError, KeyError):
                self._json(400, {"error": "Invalid topic request."})
                return
            self._json(200, self.server.monitor.snapshot(feed))
        elif match := re.fullmatch(
            r"/api/(topics|compactions)/([1-9][0-9]{0,18})/entries", path
        ):
            scope, value = match.groups()
            try:
                params = parse_qs(url.query, keep_blank_values=True)
                before = int(params["before"][0]) if "before" in params else None
                if int(value) >= 2**63 or (
                    before is not None and not 0 < before < 2**63
                ):
                    raise ValueError
                result = self.server.monitor.store.entries_page(
                    scope, int(value), before
                )
            except ValueError:
                self._json(400, {"error": "Invalid entry request."})
            except sqlite3.Error:
                self._json(503, {"error": "Journal temporarily unavailable."})
            else:
                if result is None:
                    self._json(404, {"error": "Journal record not found."})
                else:
                    self._json(200, result)
        else:
            self._json(404, {"error": "Unknown route"})

    def do_POST(self) -> None:
        if not self._allowed():
            return
        if self.path != "/api/recall/settings":
            self._json(404, {"error": "Unknown route"})
            return
        monitor = self.server.monitor
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (
                not 0 < length <= 1024
                or self.headers.get_content_type() != "application/json"
            ):
                raise ValueError
            settings = monitor.set_settings(json.loads(self.rfile.read(length)))
        except ValueError:
            self._json(400, {"error": "Invalid journal settings"})
        except OSError:
            self._json(503, {"error": "Unable to save settings"})
        except sqlite3.Error:
            self._json(503, {"error": "Journal temporarily unavailable."})
        else:
            self._json(200, asdict(settings))


def serve_topics(
    host: str, port: int, path: Path, client: Ollama, minimum: float
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    monitor = Monitor(path, client, minimum)
    with TopicServer(IPv4Address(host), port, monitor) as server:
        worker = Thread(target=monitor.process, daemon=True, name="journal-topics")
        collector = Thread(target=monitor.collect, name="journal-collector")
        meter = Thread(target=monitor.energy.run, args=(monitor.stop,), name="pmic-energy")
        meter.start()
        try:
            worker.start()
            collector.start()
            server.serve_forever()
        finally:
            monitor.shutdown()
            meter.join()
            if collector.ident is not None:
                collector.join()
            if worker.ident is not None:
                worker.join(timeout=2)

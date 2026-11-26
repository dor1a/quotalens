import datetime as dt
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from quotalens.reading import Reading, Window
from quotalens.server import page
from quotalens.server.app import make_handler
from quotalens.server.config import Config
from quotalens.store import Store
from quotalens.watcher import Config as WatcherConfig
from quotalens.watcher import send

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 26, 13, tzinfo=UTC)


class ServerTest(unittest.TestCase):
    token = "secret-token"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "readings.json")
        self.start(self.token)

    def start(self, token):
        config = Config("127.0.0.1", 0, str(Path(self.dir.name) / "readings.json"), token, None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config, self.store, now=lambda: NOW))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers, r.read().decode()

    def post(self, body, token=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        request = urllib.request.Request(self.base + "/api/readings", data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def test_an_empty_page_health_and_static_files(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("No readings yet", body)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(self.get("/healthz")[2], "ok\n")
        self.assertIn("--bg", self.get("/static/style.css")[2])
        self.assertIn("quotalens-mode", self.get("/static/mode.js")[2])
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/static/../app.py")
        e.exception.close()
        self.assertEqual(e.exception.code, 404)

    def raw(self, request: bytes) -> str:
        """The status line and headers for a request sent as written, then the end of input."""
        with socket.create_connection(("127.0.0.1", self.server.server_address[1]), timeout=5) as c:
            c.sendall(request)
            c.shutdown(socket.SHUT_WR)
            data = b""
            while chunk := c.recv(65536):
                data += chunk
        return data.split(b"\r\n\r\n", 1)[0].decode()

    def test_odd_requests_get_an_answer_with_the_security_headers(self):
        auth = b"POST /api/readings HTTP/1.1\r\nAuthorization: Bearer secret-token\r\n"
        body = json.dumps(Reading("codex", "home", NOW).to_json()).encode()
        for request, status in ((b"PUT /healthz HTTP/1.0\r\n\r\n", " 501 "),
                                (b"GET http://[ HTTP/1.0\r\n\r\n", " 404 "),
                                (b"GET /missing\r\n\r\n", " 400 "),
                                (b"GET //healthz HTTP/1.0\r\n\r\n", " 404 "),
                                (b"GET /healthz#bad HTTP/1.0\r\n\r\n", " 404 "),
                                (auth + b"Content-Length: abc\r\n\r\n", " 400 "),
                                (auth + b"\r\n", " 411 "),
                                (auth + b"Content-Length: " + b"9" * 4301 + b"\r\n\r\n", " 413 "),
                                (auth + b"Content-Length: %d\r\nContent-Length: 65537\r\n\r\n" % len(body), " 400 "),
                                (auth + b"Content-Length: %d\r\n\r\n" % (len(body) + 1) + body, " 400 "),
                                (auth + b"Transfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n", " 400 "),
                                (auth + b"Transfer-Encoding: chunked\r\n\r\n10001\r\n", " 413 "),
                                (auth + b"Transfer-Encoding: chunked\r\n\r\n%x\r\n" % len(body) + body + b"\r\n",
                                 " 400 "),
                                (auth + b"Transfer-Encoding: chunked\r\n\r\n%x\r\n" % len(body) + body
                                 + b"\r\n0\r\n\r\n", " 204 ")):
            head = self.raw(request)
            self.assertIn(status, head.split("\r\n")[0], request[:120])
            self.assertIn("Content-Security-Policy: default-src 'self'", head, request[:120])
            self.assertIn("X-Content-Type-Options: nosniff", head, request[:120])

    def test_the_bearer_scheme_is_not_case_sensitive(self):
        good = Reading("codex", "home", NOW).to_json()
        request = urllib.request.Request(self.base + "/api/readings", data=json.dumps(good).encode(), method="POST",
                                         headers={"Authorization": f"bearer {self.token}"})
        with urllib.request.urlopen(request, timeout=5) as r:
            self.assertEqual(r.status, 204)
        self.assertEqual(self.post(good, self.token.upper()), 401)

    def test_a_page_that_cannot_render_is_a_500_not_a_dropped_connection(self):
        with mock.patch.object(page, "render", side_effect=RuntimeError("boom")):
            with self.assertLogs("quotalens.server.app", "ERROR"):
                head = self.raw(b"GET / HTTP/1.0\r\n\r\n")
        self.assertIn(" 500 ", head.split("\r\n")[0])

    def test_a_failed_save_is_a_500(self):
        good = Reading("codex", "home", NOW, (Window("primary", 5),)).to_json()
        with mock.patch.object(self.store, "put", side_effect=OSError("disk full")):
            with self.assertLogs("quotalens.server.app", "ERROR"):
                self.assertEqual(self.post(good, self.token), 500)

    def test_a_reading_sent_by_the_watcher_shows_on_the_page(self):
        watcher = WatcherConfig(self.base, self.token, 1800, ())
        send(watcher, Reading("claude", "work", NOW - dt.timedelta(minutes=3),
                              (Window("five_hour", 93, NOW + dt.timedelta(hours=2, minutes=5), 300),
                               Window("seven_day", 40, NOW + dt.timedelta(days=2)))))
        body = self.get("/")[2]
        self.assertIn('<span class="name">work</span>', body)
        self.assertIn("93%", body)
        self.assertIn("resets in 2h 05m · 15:05", body)
        self.assertIn("read 3m ago", body)
        self.assertIn("near limit", body)
        self.assertIn('class="w-90"', body)

    def test_posts_without_the_token_or_with_a_bad_body_are_refused(self):
        good = Reading("codex", "home", NOW, (Window("primary", 5),)).to_json()
        self.assertEqual(self.post(good), 401)
        self.assertEqual(self.post(good, "wrong"), 401)
        self.assertEqual(self.post({"service": "codex"}, self.token), 400)
        self.assertEqual(self.post(b"{not json", self.token), 400)
        self.assertEqual(self.post(b"x" * (64 * 1024 + 1), self.token), 413)
        self.assertEqual(self.store.all(), [])
        self.assertEqual(self.post(good, self.token), 204)
        self.assertEqual(len(self.store.all()), 1)

    def test_readings_are_off_without_a_token(self):
        self.server.shutdown()
        self.server.server_close()
        self.start("")
        good = Reading("codex", "home", NOW, (Window("primary", 5),)).to_json()
        self.assertEqual(self.post(good, ""), 503)


class PageTest(unittest.TestCase):
    def test_names_are_escaped_and_warnings_shown(self):
        r = Reading("claude", "work", NOW, (), error="<b>expired</b>", login_expires_at=NOW + dt.timedelta(days=1))
        html = page.render([r], NOW, None, "dev<")
        self.assertNotIn("<b>expired", html)
        self.assertIn("&lt;b&gt;expired", html)
        self.assertIn("sign-in ends in 1d 0h", html)
        self.assertIn("last read failed", html)
        self.assertIn("quotalens dev&lt;", html)

    def test_percent_is_rounded_down(self):
        r = Reading("codex", "home", NOW, (Window("primary", 99.6),))
        html = page.render([r], NOW, None, "dev")
        self.assertIn('<span class="win-pct">99%</span>', html)
        self.assertIn('class="w-95"', html)
        self.assertNotIn("100%", html)

    def test_a_reset_in_the_past_waits_for_a_new_reading(self):
        r = Reading("codex", "home", NOW, (Window("primary", 100, NOW - dt.timedelta(minutes=1)),))
        self.assertIn("waiting for a new reading", page.render([r], NOW, None, "dev"))

    def test_a_reading_from_a_clock_ahead_says_so(self):
        ahead = Reading("codex", "home", NOW + dt.timedelta(hours=2))
        self.assertIn("read at 15:00, ahead of this server&#x27;s clock", page.render([ahead], NOW, None, "dev"))
        close = Reading("codex", "home", NOW + dt.timedelta(seconds=30))
        self.assertIn("read under a minute ago", page.render([close], NOW, None, "dev"))

    def test_an_empty_page_has_the_tiles(self):
        html = page.render([], NOW, None, "dev")
        self.assertIn('<div class="tile-num">0</div><div class="tile-label">Accounts</div>', html)
        self.assertIn("No readings yet", html)


class StopTest(unittest.TestCase):
    """Both programs stop cleanly on SIGTERM."""

    def run_until_stopped(self, module, env, ready):
        root = Path(__file__).resolve().parent.parent
        process = subprocess.Popen([sys.executable, "-m", module], cwd=root, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, "PYTHONPATH": str(root / "src"), **env})
        try:
            for line in process.stderr:
                if ready in line:
                    break
            time.sleep(0.3)
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=10), 0)
        finally:
            process.kill()
            process.wait()
            process.stderr.close()

    def test_the_server_stops(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory() as d:
            self.run_until_stopped("quotalens.server", {"QUOTALENS_LISTEN": f"127.0.0.1:{port}", "QUOTALENS_TOKEN": "t",
                                                        "QUOTALENS_DATA": f"{d}/readings.json"}, "listening")

    def test_the_watcher_stops(self):
        self.run_until_stopped("quotalens.watcher", {"QUOTALENS_SERVER": "http://127.0.0.1:9", "QUOTALENS_TOKEN": "t",
                                                     "QUOTALENS_ACCOUNTS": ""}, "every 1800 s")


if __name__ == "__main__":
    unittest.main()

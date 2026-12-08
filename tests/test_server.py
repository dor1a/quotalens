import dataclasses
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
from zoneinfo import ZoneInfo

from quotalens.reading import Reading, Window
from quotalens.server import page
from quotalens.server.app import make_handler
from quotalens.server.config import Config
from quotalens.store import Store
from quotalens.watcher import Config as WatcherConfig
from quotalens.watcher import send

UTC = dt.timezone.utc


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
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
        self.assertIn("quotalens-scroll", self.get("/static/scroll.js")[2])
        self.assertTrue(body.endswith('<script src="/static/scroll.js"></script>\n</body>\n</html>'), body[-80:])
        # The logo by the name is the one the README shows; a change to one has to reach both.
        status, headers, logo = self.get("/static/logo.svg")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertEqual(logo, (Path(__file__).parents[1] / "docs" / "logo.svg").read_text())
        self.assertIn('<div class="brand"><img class="logo" src="/static/logo.svg" alt=""', body)
        self.assertIn('<link rel="icon" href="/static/logo.svg" type="image/svg+xml">', body)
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
                                (auth + b"Content-Length: " + b"0" * 5000 + b"%d\r\n\r\n" % len(body) + body,
                                 " 204 "),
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

    def test_chunked_lines_end_in_crlf_and_take_32_trailers(self):
        auth = b"POST /api/readings HTTP/1.1\r\nAuthorization: Bearer secret-token\r\nTransfer-Encoding: chunked\r\n\r\n"
        body = json.dumps(Reading("codex", "home", NOW).to_json()).encode()
        chunk = b"%x\r\n" % len(body) + body + b"\r\n"
        trailers = b"".join(b"X-T%d: 1\r\n" % i for i in range(32))
        for request, status in ((auth + b"%x\n" % len(body) + body + b"\r\n0\r\n\r\n", " 400 "),
                                (auth + b"%x\r\n" % len(body) + body + b"\n0\r\n\r\n", " 400 "),
                                (auth + chunk + b"0\r\n\n", " 400 "),
                                (auth + chunk + b"0\r\n" + trailers + b"\r\n", " 204 "),
                                (auth + chunk + b"0\r\n" + trailers + b"X-T32: 1\r\n\r\n", " 400 "),
                                (auth + b" %x\r\n" % len(body) + body + b"\r\n0\r\n\r\n", " 400 "),
                                (auth + b"%x ;ext=1\r\n" % len(body) + body + b"\r\n0\r\n\r\n", " 204 "),
                                (auth + chunk + b"0\r\nnot-a-field\r\n\r\n", " 400 ")):
            self.assertIn(status, self.raw(request).split("\r\n")[0], request[-60:])

    def test_the_language_cookie(self):
        request = urllib.request.Request(self.base + "/lang", data=b"lang=ko", method="POST")
        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as e:
            opener.open(request, timeout=5)
        e.exception.close()
        self.assertEqual(e.exception.code, 303)
        cookie = e.exception.headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("quotalens_lang=ko;"), cookie)
        self.assertIn("HttpOnly", cookie)
        with urllib.request.urlopen(urllib.request.Request(self.base + "/", headers={"Cookie": "quotalens_lang=ko"}),
                                    timeout=5) as r:
            self.assertIn("아직 읽은 값이 없어요", r.read().decode())
            self.assertIn("form-action 'self'", r.headers["Content-Security-Policy"])
        with urllib.request.urlopen(urllib.request.Request(self.base + "/", headers={"Cookie": "quotalens_lang=xx"}),
                                    timeout=5) as r:
            self.assertIn("No readings yet", r.read().decode())
        for bad in (b"lang=xx", b"lang=%ff", b"x" * 10):
            status = self.post_to("/lang", bad)
            self.assertEqual(status, 400, bad)

    def post_to(self, path, data):
        request = urllib.request.Request(self.base + path, data=data, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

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

    def test_the_graph_takes_its_time_from_the_address(self):
        self.assertNotIn('class="graph"', self.get("/")[2])  # no accounts
        r = Reading("claude", "work", NOW - dt.timedelta(days=2), (Window("seven_day", 40, None, 10080),))
        self.assertEqual(self.post(r.to_json(), self.token), 204)
        self.assertIn('range=7d" aria-current="true"', self.get("/")[2])
        self.assertIn("data-graph=", self.get("/?range=30d")[2])
        self.assertIn("Nothing to draw yet", self.get("/?range=24h")[2])
        self.assertIn("data-graph", self.get("/static/graph.js")[2])
        self.assertIn("location.reload()", self.get("/static/refresh.js")[2])

    def test_posts_without_the_token_or_with_a_bad_body_are_refused(self):
        good = Reading("codex", "home", NOW, (Window("primary", 5),)).to_json()
        self.assertEqual(self.post(good), 401)
        self.assertEqual(self.post(good, "wrong"), 401)
        self.assertEqual(self.post({"service": "codex"}, self.token), 400)
        self.assertEqual(self.post(b"{not json", self.token), 400)
        self.assertEqual(self.post(b"[" * 64 * 1024, self.token), 400)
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

    def test_an_address_in_a_stored_error_is_cut_from_the_tooltip(self):
        # a file written before the watcher masked its errors
        r = Reading("codex", "home", NOW, (), error="codex app-server refused: dev@example.com")
        html = page.render([r], NOW, None, "dev")
        self.assertIn('title="codex app-server refused: [email]"', html)
        self.assertNotIn("dev@example.com", html)

    def test_an_account_shows_its_email_before_the_at(self):
        rows = [Reading("claude", "main", NOW, email="jhkim@example.com"),
                Reading("claude", "sub", NOW),
                Reading("codex", "main", NOW, email="jhkim@example.org")]
        html = page.render(rows, NOW, None, "dev")
        self.assertIn('<div class="who"><span class="name" title="jhkim@example.com">jhkim</span></div>', html)
        self.assertIn('<div class="who"><span class="name">sub</span></div>', html)
        # The account's own name is gone once the email is known.
        self.assertNotIn(">main<", html)
        # One name in two services is no clash: each service has its own section.
        self.assertIn('<div class="who"><span class="name" title="jhkim@example.org">jhkim</span>', html)

    def test_the_signed_in_name_has_its_initial_in_a_circle(self):
        html = page.render([], NOW, None, "dev", user="jhkim")
        # The name and then the sign-out button, the last thing on the line.
        self.assertIn('<span class="me"><span class="avatar" aria-hidden="true">J</span>'
                      '<span class="mono" title="jhkim">jhkim</span></span>'
                      '<a class="button" href="/logout">Sign out</a></div>', html)
        # The title holds the whole name for when a long one is cut, escaped like the text.
        odd = page.render([], NOW, None, "dev", user='a"<b')
        self.assertIn('<span class="mono" title="a&quot;&lt;b">a&quot;&lt;b</span>', odd)
        # The first letter or digit: marks and emoji before it are passed over, an accent written
        # after it is kept, and a letter with a two-letter upper case stays one letter.
        for user, badge in (("<b", "B"), ("ärger", "Ä"), ("😀 Alice", "A"), ("ßara", "S"), ("7up", "7"),
                            ("김지호", "김"), ("👨‍👩‍👧", "?"), ("élodie", "É")):
            self.assertIn(f'<span class="avatar" aria-hidden="true">{badge}</span>',
                          page.render([], NOW, None, "dev", user=user), user)
        self.assertNotIn('class="avatar"', page.render([], NOW, None, "dev"))

    def test_the_time_zone_sits_at_the_foot(self):
        html = page.render([], NOW, ZoneInfo("Asia/Seoul"), "dev", user="jhkim")
        self.assertNotIn("All times", html.partition("</header>")[0])
        # As noroshi's foot: the version with the GitHub mark, then the time zone below.
        self.assertIn('<footer class="foot"><span class="colophon"><span class="mono">quotalens dev</span>'
                      '<a href="https://github.com/dor1a/quotalens" rel="noopener" title="GitHub" aria-label="GitHub">',
                      html)
        self.assertIn('</a></span><span class="zone">All times in Asia/Seoul</span></footer>', html)
        bare = page.render([], NOW, ZoneInfo("Asia/Seoul"), "dev", powered_by=False)
        self.assertIn('<footer class="foot"><span class="zone">All times in Asia/Seoul</span></footer>', bare)
        self.assertNotIn("github.com", bare)

    def test_the_setting_for_the_foot(self):
        for value, shown in (("", True), ("true", True), ("True ", True), ("false", False), ("FALSE", False)):
            with self.subTest(value):
                self.assertIs(Config.from_env({"QUOTALENS_POWERED_BY": value}).powered_by, shown)
        with self.assertRaises(ValueError):
            Config.from_env({"QUOTALENS_POWERED_BY": "no"})

    def test_two_accounts_of_one_service_with_one_name_before_the_at_show_whole_emails(self):
        rows = [Reading("claude", "main", NOW, email="jhkim@example.com"),
                Reading("claude", "sub", NOW, email="jhkim@example.org"),
                Reading("claude", "jhkim", NOW, email="jhkim@example.net"),
                Reading("claude", "other", NOW, email='a"<b>@example.com')]
        names = page.shown_names(rows)
        self.assertEqual([names[r.key] for r in rows],
                         ["jhkim@example.com", "jhkim@example.org", "jhkim@example.net", 'a"<b>'])
        html = page.render(rows, NOW, None, "dev")
        self.assertIn('<span class="name" title="a&quot;&lt;b&gt;@example.com">a&quot;&lt;b&gt;</span>', html)
        self.assertNotIn("<b>", html)

    def test_percent_is_rounded_down(self):
        r = Reading("codex", "home", NOW, (Window("primary", 99.6),))
        html = page.render([r], NOW, None, "dev")
        self.assertIn('<span class="win-pct">99%</span>', html)
        self.assertIn('class="w-95"', html)
        self.assertNotIn("100%", html)

    def test_percent_says_it_is_the_used_share(self):
        r = Reading("codex", "home", NOW, (Window("primary", 75),))
        self.assertIn('<span class="win-pct">75%</span><span class="win-used">used</span>',
                      page.render([r], NOW, None, "dev"))
        self.assertIn('<span class="win-pct">75%</span><span class="win-used">사용</span>',
                      page.render([r], NOW, None, "dev", lang="ko"))

    def test_reset_times_are_shown_to_the_nearest_minute(self):
        early = NOW + dt.timedelta(hours=2, minutes=4, seconds=59, microseconds=680000)
        html = page.render([Reading("claude", "work", NOW, (Window("five_hour", 10, early, 300),))], NOW, None, "dev")
        self.assertIn("resets in 2h 05m · 15:05", html)
        late = NOW + dt.timedelta(hours=2, minutes=5, seconds=20)
        html = page.render([Reading("claude", "work", NOW, (Window("five_hour", 10, late, 300),))], NOW, None, "dev")
        self.assertIn("resets in 2h 05m · 15:05", html)
        past = NOW - dt.timedelta(seconds=10)
        html = page.render([Reading("claude", "work", NOW, (Window("five_hour", 10, past, 300),))], NOW, None, "dev")
        self.assertIn("reset at 13:00, waiting for a new reading", html)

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
        self.assertNotIn("Reset passes", html)

    def test_windows_are_named_by_their_length(self):
        cases = {Window("primary", 1, None, 300): "5-hour", Window("secondary", 1, None, 10080): "Weekly",
                 Window("primary", 1, None, 1440): "Daily", Window("primary", 1, None, 43200): "Monthly",
                 Window("primary", 1): "Primary", Window("five_hour", 1): "5-hour",
                 Window("seven_day_opus", 1): "Weekly Opus", Window("seven_day_opus", 1, None, 10080): "Weekly Opus",
                 Window("gpt_bucket", 1, None, 300): "5-hour Gpt Bucket", Window("odd_name", 1): "Odd Name",
                 Window("primary", 1, None, 600): "Primary"}
        for w, label in cases.items():
            self.assertEqual(page.window_label(w), label, w)
        self.assertEqual(page.window_label(Window("seven_day_opus", 1), "ko"), "주간 Opus")

    def test_reset_passes(self):
        some = Reading("codex", "a", NOW, reset_passes=2, reset_passes_expire_at=NOW + dt.timedelta(days=3))
        one = Reading("codex", "b", NOW, reset_passes=1)
        none = Reading("codex", "c", NOW, reset_passes=0)
        unknown = Reading("claude", "d", NOW)
        html = page.render([some, one, none, unknown], NOW, None, "dev")
        self.assertIn('title="the first runs out in 3d 0h">2 reset passes</span>', html)
        self.assertIn(">1 reset pass</span>", html)
        self.assertIn(">no reset passes</span>", html)
        self.assertIn('<div class="tile-num">3</div><div class="tile-label">Reset passes</div>', html)
        self.assertEqual(html.count("reset pass"), 3)  # the reading that says nothing shows nothing

    def test_a_failed_read_after_good_numbers_says_when_it_was_tried(self):
        r = Reading("codex", "home", NOW - dt.timedelta(hours=1), (Window("primary", 5),), error="down",
                    tried_at=NOW - dt.timedelta(minutes=2))
        self.assertIn("read 1h 00m ago · last tried 2m ago", page.render([r], NOW, None, "dev"))
        self.assertIn("1시간 0분 전에 읽음 · 마지막 시도 2분 전", page.render([r], NOW, None, "dev", lang="ko"))

    def test_an_account_never_read_says_so(self):
        r = Reading("codex", "home", NOW - dt.timedelta(hours=3), error="not signed in", tried_at=NOW - dt.timedelta(minutes=2))
        html = page.render([r], NOW, None, "dev")
        self.assertIn("No limits read yet.", html)
        self.assertIn('<span class="read mono">last tried 2m ago</span>', html)
        self.assertIn("아직 한도를 읽지 못했어요.", page.render([r], NOW, None, "dev", lang="ko"))
        first = dataclasses.replace(r, tried_at=None)
        self.assertIn('<span class="read mono">last tried 3h 00m ago</span>', page.render([first], NOW, None, "dev"))
        self.assertIn("No windows in this reading.", page.render([Reading("codex", "home", NOW)], NOW, None, "dev"))
        answered = page.render([dataclasses.replace(r, answered=True)], NOW, None, "dev")
        self.assertIn("No windows in this reading.", answered)
        self.assertIn("read 3h 00m ago · last tried 2m ago", answered)

    def test_the_page_says_when_no_reading_comes_in(self):
        def html(*minutes, **more):
            return page.render([Reading("codex", f"a{n}", NOW - dt.timedelta(minutes=m), (Window("primary", 5),))
                                for n, m in enumerate(minutes)], NOW, None, "dev", **more)
        self.assertIn('<p class="notice">No reading has come in for 1h 06m. Check that the watcher is running.</p>', html(66, 600))
        self.assertIn("1시간 6분 동안 새로 읽은 값이 없어요.", html(66, lang="ko"))
        for quiet in (html(64.9, 600), html(), html(66, interval=3600)):
            self.assertNotIn('class="notice"', quiet)
        self.assertIn('class="notice"', html(16, interval=300))
        self.assertIn('class="notice"', html(65))
        self.assertIn("If none comes in, check that the watcher is running and an account is signed in.", html())
        tried = Reading("codex", "home", NOW - dt.timedelta(hours=9), (Window("primary", 5),), error="down", tried_at=NOW)
        self.assertNotIn('class="notice"', page.render([tried], NOW, None, "dev"))

    def test_the_page_loads_itself_again_but_not_under_a_window(self):
        html = page.render([], NOW, None, "dev")
        self.assertIn('<noscript><meta http-equiv="refresh" content="60"></noscript>', html)
        self.assertIn('<script src="/static/refresh.js" defer></script>', html)
        self.assertNotIn("refresh", page.render([], NOW, None, "dev", window="<div></div>"))

    def test_the_foot_counts_down_to_the_next_read(self):
        def foot(*seconds, **more):
            readings = [Reading("codex", f"a{n}", NOW - dt.timedelta(seconds=s)) for n, s in enumerate(seconds)]
            return page.render(readings, NOW, None, "dev", **more).partition('<span class="zone">')[2].partition("</footer>")[0]
        line = '<span class="countdown" data-left="{}" data-label="Next read in {{time}}">Next read in {}</span>'
        self.assertTrue(foot(65, 180).endswith(line.format(1735, "28:55")))
        self.assertTrue(foot(1801).endswith(line.format(0, "0:00")))
        self.assertTrue(foot(-30).endswith(line.format(1800, "30:00")))  # the watcher's clock is ahead
        self.assertTrue(foot(65, interval=300).endswith(line.format(235, "3:55")))
        self.assertIn('data-label="{time} 후 새로 읽음">28:55 후 새로 읽음</span>', foot(65, lang="ko"))
        for none in (foot(), foot(65 * 60), foot(65, window="<div></div>")):
            self.assertNotIn("countdown", none)

    def test_claude_and_codex_get_their_own_sections(self):
        html = page.render([Reading("codex", "home", NOW), Reading("claude", "work", NOW)], NOW, None, "dev")
        claude, codex = html.index('id="claude"'), html.index('id="codex"')
        self.assertLess(claude, codex)
        self.assertLess(claude, html.index(">work<"))
        self.assertLess(html.index(">work<"), codex)
        self.assertLess(codex, html.index(">home<"))
        only = page.render([Reading("claude", "work", NOW)], NOW, None, "dev")
        self.assertIn("No Codex accounts yet.", only)

    def test_korean(self):
        r = Reading("claude", "work", NOW - dt.timedelta(minutes=3),
                    (Window("five_hour", 93, NOW + dt.timedelta(days=1, hours=2), 300),), reset_passes=2)
        html = page.render([r], NOW, ZoneInfo("Asia/Seoul"), "dev", "alice", "ko")
        for text in ('<html lang="ko">', "모든 시각은 Asia/Seoul 기준", "1일 2시간 뒤 리셋 · 11월 28일 00:00",
                     "3분 전에 읽음", "한도 임박", "리셋권 2개", ">5시간<", ">로그아웃</a>",
                     'value="en" lang="en" class="lang-toggle" title="English"',
                     'data-label-light="밝은 화면으로"'):
            self.assertIn(text, html)
        english = page.render([r], NOW, None, "dev")
        self.assertIn('value="ko" lang="ko" class="lang-toggle" title="한국어"', english)
        self.assertIn('<html lang="en">', english)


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

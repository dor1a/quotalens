import contextlib
import datetime as dt
import json
import os
import queue
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import time
import unittest
from pathlib import Path
from unittest import mock

from quotalens.reading import MAX_WINDOWS, Reading
from quotalens.server import page
from quotalens.watcher import Account, Config, codex, read_account

NOW = dt.datetime(2026, 11, 26, 13, tzinfo=dt.timezone.utc)


def alive(pid: int) -> bool:
    """A process that has not ended; a zombie waiting for its parent counts as ended."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return False
    return state != "Z"
RESET = 1764170000  # 2026-11-26 15:13:20 UTC

# Stands in for `codex app-server`: JSON lines in, JSON lines out, as the app-server docs show.
FAKE = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, time
    mode = os.environ.get("FAKE_MODE", "ok")
    log = open(os.environ["FAKE_LOG"], "a")
    log.write(json.dumps({"argv": sys.argv[1:], "codex_home": os.environ.get("CODEX_HOME"), "pid": os.getpid()}) + "\\n")
    log.flush()

    def out(message):
        sys.stdout.write(json.dumps(message) + "\\n")
        sys.stdout.flush()

    def window(used, minutes):
        return {"usedPercent": used, "windowDurationMins": minutes, "resetsAt": %(reset)d}

    def limits():
        main = {"limitId": "codex", "limitName": None, "primary": window(112 if mode == "over" else 42, 300),
                "secondary": window(12.5, 10080), "rateLimitReachedType": None}
        other = {"limitId": "codex_other", "limitName": "codex_other", "primary": window(3, 300), "secondary": None}
        credits = [{"id": "c1", "resetType": "codexRateLimits", "status": "available", "grantedAt": 1764000000,
                    "expiresAt": 1765000000},
                   {"id": "c2", "resetType": "codexRateLimits", "status": "available", "grantedAt": 1764000000,
                    "expiresAt": 1764900000},
                   {"id": "c3", "resetType": "codexRateLimits", "status": "redeemed", "grantedAt": 1764000000,
                    "expiresAt": 1764100000}]
        return {"rateLimits": main, "rateLimitsByLimitId": {"codex": main, "codex_other": other},
                "rateLimitResetCredits": {"availableCount": 2, "credits": credits}}

    if mode == "child":
        import subprocess
        child = subprocess.Popen(["sleep", "30"])  # inherits stdout and stderr
        log.write(json.dumps({"child": child.pid}) + "\\n")
        log.flush()
    if mode == "escape":
        import subprocess
        child = subprocess.Popen(["sleep", "5"], start_new_session=True)  # leaves the group, keeps stdout
        log.write(json.dumps({"child": child.pid}) + "\\n")
        log.flush()
    if mode == "deaf":
        time.sleep(30)

    for line in sys.stdin:
        log.write(line)
        log.flush()
        message = json.loads(line)
        if "method" not in message or "id" not in message:
            continue
        method, mid = message["method"], message["id"]
        if method == "initialize":
            out({"id": mid, "result": {"userAgent": "fake/1.0"}})
        elif method == "account/read":
            if mode == "exit":
                sys.stderr.write("boom: auth store locked\\n")
                sys.exit(3)
            if mode == "noise":
                sys.stdout.write("not json at all, signed in as dev@example.com\\n")
                out({"method": "account/updated", "params": {"authMode": "chatgpt"}})
                out({"id": 12345, "result": {}})
            if mode == "ask":
                out({"id": 99, "method": "account/chatgptAuthTokens/refresh", "params": {}})
            if mode == "ask65":
                out({"id": "a" * 65, "method": "account/chatgptAuthTokens/refresh", "params": {}})
                for reply in sys.stdin:  # waits for the answer before going on
                    log.write(reply)
                    log.flush()
                    if json.loads(reply).get("id") == "a" * 65:
                        break
            if mode == "bigask":
                out({"id": "x" * 131072, "method": "account/chatgptAuthTokens/refresh", "params": {}})
                time.sleep(3)
            account = None if mode == "signed_out" else {"type": "chatgpt", "email": "a@example.com", "planType": "plus"}
            if mode == "odd_email":
                account["email"] = "two words@example.com"
            elif mode == "no_email":
                del account["email"]
            out({"id": mid, "result": {"account": account, "requiresOpenaiAuth": True}})
        elif method == "account/rateLimits/read":
            if mode == "hang":
                time.sleep(30)
            elif mode == "refuse":
                out({"id": mid, "error": {"code": -32000, "message": "rate limit fetch failed"}})
            elif mode == "badmsg":
                sys.stdout.write('{"id": %%d, "error": {"code": -1, "message": "bad \\\\ud800 text"}}\\n' %% mid)
                sys.stdout.flush()
            elif mode == "norl":
                out({"id": mid, "result": {}})
            else:
                out({"id": mid, "result": limits()})
    ''') % {"reset": RESET}


class CodexReadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.fake = root / "codex"
        self.fake.write_text(FAKE)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.log = root / "log.jsonl"
        self.home = root / "accounts" / "codex" / "home"
        self.home.mkdir(parents=True)

    def tearDown(self):
        self.dir.cleanup()

    def read(self, mode, timeout=20):
        with mock.patch.dict(os.environ, {"FAKE_MODE": mode, "FAKE_LOG": str(self.log)}):
            return codex.read("home", self.home, [str(self.fake), "app-server"], "1.2.3", NOW, timeout=timeout)

    def sent(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_a_signed_in_account(self):
        r = self.read("ok")
        self.assertEqual([(w.name, w.used_percent, w.length_minutes) for w in r.windows],
                         [("primary", 42, 300), ("secondary", 12.5, 10080), ("codex_other_primary", 3, 300)])
        self.assertEqual(r.windows[0].resets_at, dt.datetime.fromtimestamp(RESET, dt.timezone.utc))
        self.assertEqual((r.service, r.account, r.read_at, r.error), ("codex", "home", NOW, ""))
        self.assertEqual(r.email, "a@example.com")
        self.assertEqual(r.reset_passes, 2)
        self.assertEqual(r.reset_passes_expire_at, dt.datetime.fromtimestamp(1764900000, dt.timezone.utc))
        start, init, initialized, account, limits = self.sent()
        self.assertEqual({k: start[k] for k in ("argv", "codex_home")}, {"argv": ["app-server"], "codex_home": str(self.home)})
        self.assertEqual(init["method"], "initialize")
        self.assertEqual(init["params"]["clientInfo"], {"name": "quotalens", "title": "quotalens", "version": "1.2.3"})
        self.assertEqual(initialized, {"method": "initialized"})
        self.assertEqual((account["method"], account["params"]), ("account/read", {"refreshToken": False}))
        self.assertEqual(limits["method"], "account/rateLimits/read")
        self.assertNotIn("jsonrpc", init)

    def test_an_odd_or_missing_email_still_reads_the_limits(self):
        for mode in ("odd_email", "no_email"):
            with self.subTest(mode=mode):
                r = self.read(mode)
                self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))

    def test_a_failed_read_still_carries_the_email(self):
        for mode, email in (("refuse", "a@example.com"), ("norl", "a@example.com"), ("exit", "")):
            with self.subTest(mode), self.assertRaises(codex.CodexError) as e:
                with self.assertLogs("quotalens.watcher.codex", "WARNING") if mode == "norl" else contextlib.nullcontext():
                    self.read(mode)
            self.assertEqual(e.exception.email, email)
        config = Config("http://server", "t", 1800, (), accounts_dir=str(self.home.parent.parent), codex=str(self.fake))
        with mock.patch.dict(os.environ, {"FAKE_MODE": "refuse", "FAKE_LOG": str(self.log)}), \
                self.assertLogs("quotalens.watcher", "WARNING"):
            r = read_account(config, Account("codex", "home"), NOW)
        self.assertEqual((r.windows, r.email), ((), "a@example.com"))
        self.assertIn("rate limit fetch failed", r.error)

    def test_a_signed_out_account_or_a_missing_directory(self):
        with self.assertRaises(codex.CodexError) as e:
            self.read("signed_out")
        self.assertIn("login codex home", str(e.exception))
        self.home.rmdir()
        self.log.unlink()
        with self.assertRaises(codex.CodexError):
            self.read("ok")
        self.assertFalse(self.log.exists())  # nothing was started

    def test_failures_name_what_happened(self):
        for mode, words in (("refuse", "refused account/rateLimits/read: rate limit fetch failed"),
                            ("exit", "exited before answering account/read: boom: auth store locked")):
            with self.subTest(mode), self.assertRaises(codex.CodexError) as e:
                self.read(mode)
            self.assertIn(words, str(e.exception))
        started = time.monotonic()
        with self.assertRaises(codex.CodexError) as e:
            self.read("hang", timeout=3)
        self.assertIn("did not answer account/rateLimits/read in time", str(e.exception))
        self.assertLess(time.monotonic() - started, 4)  # the cleanup is inside the timeout
        for mode, words in (("badmsg", "refused account/rateLimits/read: bad ? text"),
                            ("norl", "shape quotalens does not read")):
            with self.subTest(mode), self.assertRaises(codex.CodexError) as e:
                with self.assertLogs("quotalens.watcher.codex", "WARNING") if mode == "norl" else contextlib.nullcontext():
                    self.read(mode)
            self.assertIn(words, str(e.exception))
            str(e.exception).encode("utf-8")  # page text must encode

    def test_a_missing_binary(self):
        with self.assertRaises(codex.CodexError) as e:
            codex.read("home", self.home, [str(self.fake) + "-missing", "app-server"], "dev", NOW)
        self.assertIn("could not start", str(e.exception))

    def test_noise_and_requests_from_the_server(self):
        with self.assertLogs("quotalens.watcher.codex", "DEBUG") as logs:
            self.assertEqual(len(self.read("noise").windows), 3)
        shown = "\n".join(logs.output)
        self.assertIn("not JSON: 'not json at all, signed in as [email]", shown)
        self.assertNotIn("dev@example.com", shown)
        self.assertEqual(len(self.read("ask").windows), 3)
        replies = [m for m in self.sent() if m.get("id") == 99]
        self.assertEqual(replies[0]["error"]["code"], -32601)

    def test_a_huge_request_id_from_the_server_is_not_echoed_and_the_deadline_holds(self):
        started = time.monotonic()
        with self.assertRaises(codex.CodexError):
            self.read("bigask", timeout=2.5)
        self.assertLess(time.monotonic() - started, 3.5)
        self.assertFalse(any("x" * 100 in json.dumps(m) for m in self.sent() if "error" in m))

    def test_a_server_that_does_not_read_cannot_hold_a_write(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "deaf", "FAKE_LOG": str(self.log)}):
            server = codex.AppServer([str(self.fake)], dict(os.environ), time.monotonic() + 1)
        started = time.monotonic()
        try:
            with self.assertRaises(codex.CodexError):
                server._write({"method": "x", "params": {"pad": "y" * (4 * 1024 * 1024)}})
            self.assertLess(time.monotonic() - started, 2)
        finally:
            server.close()

    def test_an_answer_queued_after_the_deadline_does_not_count(self):
        server = codex.AppServer.__new__(codex.AppServer)
        server.deadline = time.monotonic() - 1
        server._next_id = 0
        server._lines = queue.Queue()
        server._lines.put(b'{"id": 1, "result": {"ok": true}}\n')
        with mock.patch.object(server, "_write"), self.assertRaises(codex.CodexError):
            server.request("account/read")

    def test_children_of_the_server_and_its_threads_end_with_the_read(self):
        before = {t.ident for t in threading.enumerate()}
        self.assertEqual(len(self.read("child").windows), 3)
        child = next(m["child"] for m in self.sent() if "child" in m)
        self.assertFalse(alive(child), "the server's child outlived the read")
        left = [t.name for t in threading.enumerate() if t.ident not in before and t.name.startswith("codex-")]
        self.assertEqual(left, [])

    def test_a_child_that_leaves_the_group_cannot_stretch_the_read(self):
        started = time.monotonic()
        try:
            with self.assertLogs("quotalens.watcher.codex", "WARNING"):
                self.assertEqual(len(self.read("escape", timeout=3).windows), 3)
            self.assertLess(time.monotonic() - started, 3.6)
        finally:
            child = next((m["child"] for m in self.sent() if "child" in m), None)
            if child:
                try:
                    os.kill(child, 9)
                except ProcessLookupError:
                    pass

    def test_a_long_request_id_from_the_server_still_gets_an_answer(self):
        self.assertEqual(len(self.read("ask65", timeout=10).windows), 3)
        self.assertTrue(any(m.get("id") == "a" * 65 and m.get("error", {}).get("code") == -32601 for m in self.sent()))

    def test_a_failed_start_leaves_no_server(self):
        with mock.patch.dict(os.environ, {"FAKE_MODE": "ok", "FAKE_LOG": str(self.log)}), \
                mock.patch.object(codex.threading.Thread, "start", side_effect=RuntimeError("no threads")):
            with self.assertRaises(RuntimeError):
                codex.AppServer([str(self.fake)], dict(os.environ), time.monotonic() + 5)
        deadline = time.monotonic() + 3
        while not self.log.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if self.log.exists():  # the server got as far as starting; it must be gone now
            pid = self.sent()[0]["pid"]
            self.assertFalse(alive(pid))

    def test_a_message_too_long(self):
        with mock.patch.object(codex, "MAX_LINE", 40), self.assertRaises(codex.CodexError) as e:
            self.read("ok")
        self.assertIn("too long", str(e.exception))

    def test_more_than_the_whole_limit(self):
        r = self.read("over")
        self.assertEqual(r.windows[0].used_percent, 112)
        html = page.render([r], NOW, None, "dev")
        self.assertIn('<span class="win-pct">112%</span>', html)
        self.assertIn('class="w-100"', html)
        self.assertIn(">over limit</span>", html)
        self.assertNotIn(">near limit</span>", html)
        for used, shown in ((100.5, "100.5"), (100.09, "100.09"), (100.001, "100.01"), (112, "112")):
            html = page.render([Reading("codex", "x", NOW, (codex.Window("primary", used),))], NOW, None, "dev")
            self.assertIn(f'<span class="win-pct">{shown}%</span>', html, used)
            self.assertIn(">over limit</span>", html)


class ToReadingTest(unittest.TestCase):
    def test_odd_shapes(self):
        result = {"rateLimits": {"limitId": "codex", "primary": None,
                                 "secondary": {"usedPercent": 5, "windowDurationMins": True, "resetsAt": 10**20}},
                  "rateLimitsByLimitId": {"Weird Limit/ID!!": {"primary": {"usedPercent": 1}}},
                  "rateLimitResetCredits": {"availableCount": True}}
        r = codex.to_reading("a", result, NOW)
        self.assertEqual([(w.name, w.length_minutes, w.resets_at) for w in r.windows],
                         [("secondary", None, None), ("weird_limit_id_primary", None, None)])
        self.assertIsNone(r.reset_passes)
        many = {f"limit{i:02d}": {"primary": {"usedPercent": 1}, "secondary": {"usedPercent": 1}} for i in range(20)}
        self.assertEqual(len(codex.to_reading("a", {"rateLimits": {}, "rateLimitsByLimitId": many}, NOW).windows),
                         MAX_WINDOWS)
        long_id = codex.to_reading("a", {"rateLimits": {}, "rateLimitsByLimitId": {"x" * 80: {"secondary": {"usedPercent": 1}}}}, NOW)
        self.assertLessEqual(len(long_id.windows[0].name), 40)
        for bad in ([], {}, {"rateLimits": None}, {"rateLimits": "x"}):
            with self.subTest(bad), self.assertRaises(ValueError):
                codex.to_reading("a", bad, NOW)
        self.assertEqual(codex.to_reading("a", {"rateLimits": {}, "rateLimitResetCredits": {"availableCount": 5000}},
                                          NOW).reset_passes, 1000)

    def test_many_limits_with_one_name_stop_at_a_full_reading(self):
        many = {f"{'z' * 29}{i:03d}": {"primary": {"usedPercent": 1}} for i in range(100)}
        self.assertEqual(len(codex.to_reading("a", {"rateLimits": {}, "rateLimitsByLimitId": many}, NOW).windows),
                         MAX_WINDOWS)

    def test_a_window_that_is_there_but_malformed_fails_the_read(self):
        for window in ({"usedPercent": "42"}, {"usedPercent": 10**400}, {"usedPercent": float("inf")}, "x", {}):
            with self.subTest(window), self.assertRaises(ValueError):
                codex.to_reading("a", {"rateLimits": {"primary": window}}, NOW)

    def test_limit_ids_that_slug_alike_keep_their_own_windows(self):
        result = {"rateLimits": {"limitId": "codex"},
                  "rateLimitsByLimitId": {"a-b": {"primary": {"usedPercent": 11}}, "a_b": {"primary": {"usedPercent": 77}},
                                          "y" * 40: {"primary": {"usedPercent": 1}}, "y" * 41: {"primary": {"usedPercent": 2}}}}
        windows = codex.to_reading("a", result, NOW).windows
        names = [w.name for w in windows]
        self.assertEqual(len(set(names)), 4, names)
        self.assertEqual(sorted(w.used_percent for w in windows), [1, 2, 11, 77])
        self.assertTrue(all(len(n) <= 40 for n in names))


class WatcherCodexTest(unittest.TestCase):
    def test_a_failed_read_becomes_a_reading_with_the_error(self):
        with tempfile.TemporaryDirectory() as root:
            config = Config("http://server", "t", 1800, (), accounts_dir=root, codex="/nonexistent/codex")
            with self.assertLogs("quotalens.watcher", "WARNING"):
                r = read_account(config, Account("codex", "home"), NOW)
            self.assertEqual((r.windows, r.read_at), ((), NOW))
            self.assertIn("login codex home", r.error)
            with mock.patch.object(codex, "read", side_effect=RuntimeError("boom")), \
                    self.assertLogs("quotalens.watcher", "ERROR"):
                r = read_account(config, Account("codex", "home"), NOW)
            self.assertIn("see the watcher log", r.error)
            # Without a given time the reading keeps the microseconds the server orders by.
            fixed = dt.datetime(2026, 11, 26, 13, 0, 0, 123456, tzinfo=dt.timezone.utc)
            clock = types.SimpleNamespace(datetime=types.SimpleNamespace(now=lambda tz: fixed), timezone=dt.timezone)
            with mock.patch("quotalens.watcher.dt", clock), self.assertLogs("quotalens.watcher", "WARNING"):
                self.assertEqual(read_account(config, Account("codex", "home")).read_at, fixed)


class LoginTest(unittest.TestCase):
    def run_login(self, *args, **env):
        return subprocess.run([sys.executable, "-m", "quotalens.watcher", "login", *args], capture_output=True,
                              text=True, timeout=20, env={**os.environ, **env})

    def test_login_runs_device_code_sign_in_in_the_account_directory(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "bin").mkdir()
            fake = Path(root) / "bin" / "codex"
            fake.write_text('#!/bin/sh\necho "ARGS $*"\necho "HOME_DIR $CODEX_HOME"\n')
            fake.chmod(0o755)
            done = self.run_login("codex", "team-plus", QUOTALENS_ACCOUNTS_DIR=root, QUOTALENS_CODEX=str(fake))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("ARGS login --device-auth", done.stdout)
            home = Path(root) / "codex" / "team-plus"
            self.assertIn(f"HOME_DIR {home}", done.stdout)
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            home.chmod(0o755)
            self.assertEqual(self.run_login("codex", "team-plus", QUOTALENS_ACCOUNTS_DIR=root,
                                            QUOTALENS_CODEX=str(fake)).returncode, 0)
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            self.assertEqual(self.run_login("codex", "Bad Name", QUOTALENS_ACCOUNTS_DIR=root).returncode, 2)
            missing = self.run_login("codex", "x", QUOTALENS_ACCOUNTS_DIR=root, QUOTALENS_CODEX="/nonexistent/codex")
            self.assertEqual(missing.returncode, 1)


if __name__ == "__main__":
    unittest.main()

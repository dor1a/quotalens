import datetime as dt
import gc
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from quotalens.reading import MAX_WINDOWS, Window
from quotalens.server import page
from quotalens.watcher import Account, Config, claude, codex, read_account

NOW = dt.datetime(2026, 12, 1, 3, tzinfo=dt.timezone.utc)
MAX_STDERR_LINE = claude.MAX_STDERR  # the longest stderr line the watcher keeps

# Stands in for the Claude Code CLI in print mode: one stream-json user message in, the
# messages a /usage run writes out, shaped like a real run of Claude Code 2.1.332.
FAKE = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, subprocess, sys, time
    mode = os.environ.get("FAKE_MODE", "ok")
    if sys.argv[1:3] == ["auth", "status"]:
        # `claude auth status --json`, shaped like Claude Code 2.1.332's, logged apart from the reads.
        auth = os.environ.get("FAKE_AUTH", "ok")
        if os.environ.get("FAKE_AUTH_LOG"):
            with open(os.environ["FAKE_AUTH_LOG"], "a") as f:
                f.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                                    "env": {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY")}}) + "\\n")
        status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "dev@example.com",
                  "orgId": "o", "orgName": "Org", "subscriptionType": "max"}
        if auth == "out":  # 2.1.332 ends with 1 when signed out, the JSON still written
            print(json.dumps({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}, indent=2))
            sys.exit(1)
        elif auth == "apikey":  # an API key in the environment: signed in, but no address
            status = {"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}
        elif auth == "odd":
            status["email"] = "not an address"
        elif auth == "fail":
            sys.exit(1)
        elif auth == "garbled":
            print("not json")
            sys.exit(0)
        elif auth == "hang":
            time.sleep(60)
        print(json.dumps(status, indent=2))
        sys.exit(0)
    message = sys.stdin.readline()
    log = open(os.environ["FAKE_LOG"], "a")
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": message, "cwd": os.getcwd(), "pid": os.getpid(),
                          "env": {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER",
                                  "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                                  "CLAUDE_CODE_USE_BEDROCK", "AWS_BEARER_TOKEN_BEDROCK",
                                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")}}) + "\\n")
    log.flush()
    time.sleep(float(os.environ.get("FAKE_DELAY", "0")))

    def out(m):
        sys.stdout.write(json.dumps(m) + "\\n")
        sys.stdout.flush()

    def free_result(**change):
        r = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "total_cost_usd": 0,
             "duration_api_ms": 0, "result": "usage", "credential_expires_at": "2026-12-31T00:35:34.574Z",
             "modelUsage": {},
             "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                       "cache_creation_input_tokens": 0, "output_tokens_details": {"thinking_tokens": 0},
                       "server_tool_use": {"web_search_requests": 0, "web_fetch_requests": 0}}}
        r.update(change)
        return r

    if mode in ("hang", "detached"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 start_new_session=(mode == "detached"))
        log.write(json.dumps({"child": child.pid}) + "\\n")
        log.flush()
        time.sleep(60)
    if mode == "leave_child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        log.write(json.dumps({"child": child.pid}) + "\\n")
        log.flush()
    if mode == "crash":
        sys.stderr.write("first line\\nboom: sk-ant-0123456789abcdefghijklmnopqrstuvwxyz\\n\\n")
        sys.exit(1)
    if mode == "stderr_flood":
        sys.stderr.write("x" * (20 * 1024 * 1024))
        sys.stderr.flush()
    if mode == "stdout_flood":
        sys.stdout.write("y" * (20 * 1024 * 1024))
        sys.stdout.flush()
        time.sleep(60)
    out({"type": "system", "subtype": "init", "session_id": "s"})
    if mode == "noise":
        sys.stdout.write("not json\\n[1, 2]\\n")
    if mode == "late_spent":
        out(free_result(num_turns=1))
        time.sleep(60)
    if mode == "model_reply":
        out({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}],
                                              "usage": {"input_tokens": 0, "output_tokens": 0}}})
        sys.exit(0)
    if mode == "assistant_tokens":
        out({"type": "assistant", "local_command_run": {"command": "usage"},
             "message": {"role": "assistant", "content": [], "usage": {"input_tokens": 9, "output_tokens": 3}}})
        sys.exit(0)
    limits = [
        {"kind": "session", "group": "session", "percent": 12, "resets_at": "2026-12-01T05:00:00+00:00",
         "scope": None, "severity": "normal", "is_active": True},
        {"kind": "weekly_all", "group": "weekly", "percent": 77, "resets_at": "2026-12-02T10:59:59.837975+00:00",
         "scope": None, "severity": "warning", "is_active": True},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 24, "resets_at": "2026-12-02T10:59:59.838171+00:00",
         "scope": {"model": {"display_name": "Fable"}, "surface": None}, "severity": "normal", "is_active": False},
    ]
    report = {"session": {"total_cost_usd": 0}, "rate_limits": {"limits": limits, "extra_usage": None}}
    if mode == "empty":
        report["rate_limits"]["limits"] = []
    if mode == "null_limits":
        report["rate_limits"] = None
    if mode == "bad_shape":
        limits[0]["percent"] = "twelve"
    assistant = {"type": "assistant", "local_command_run": {"command": "usage", "args": ""},
                 "message": {"role": "assistant", "content": [{"type": "text", "text": "usage"}],
                             "usage": {"input_tokens": 0, "output_tokens": 0}}}
    if mode != "no_report":
        assistant["usage_report"] = report
    out(assistant)
    if mode == "two_reports":
        out(assistant)
    results = {"ok": [free_result()], "spent": [free_result(num_turns=1, total_cost_usd=0.01)],
               "no_turns": [{k: v for k, v in free_result().items() if k != "num_turns"}],
               "api_time": [free_result(duration_api_ms=120)],
               "cache": [free_result(usage={**free_result()["usage"], "cache_read_input_tokens": 12})],
               "no_usage": [{k: v for k, v in free_result().items() if k != "usage"}],
               "web": [free_result(usage={**free_result()["usage"], "server_tool_use": {"web_search_requests": 1}})],
               "two_spent_first": [free_result(num_turns=1), free_result()],
               "empty_usage": [free_result(usage={})],
               "thinking": [free_result(usage={**free_result()["usage"], "output_tokens_details": {"thinking_tokens": 9}})],
               "huge_turns": [free_result(num_turns=10**400)],
               "two_free": [free_result(), free_result()],
               "is_error": [free_result(is_error=True, subtype="error_during_execution",
                                        result="Not logged in · Please run /login")],
               "other_error": [free_result(is_error=True, result="something failed: sk-ant-0123456789abcdefghijklmnop")],
               "no_result": []}
    for r in results.get(mode, [free_result()]):
        out(r)
    if mode == "nonzero":
        sys.exit(1)
''')


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie waiting for its parent counts as ended
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return True
    return state != "Z"


class ClaudeReadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.fake = root / "claude"
        self.fake.write_text(FAKE)
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.log = root / "log.jsonl"
        self.home = root / "accounts" / "claude" / "work"
        self.home.mkdir(parents=True)
        (self.home / ".credentials.json").write_text("{}")
        claude._spending.clear()
        claude._unverified.clear()

    def tearDown(self):
        claude._spending.clear()
        claude._unverified.clear()
        self.dir.cleanup()

    def read(self, mode, timeout=20, name="work", home=None, **env):
        with mock.patch.dict(os.environ, {"FAKE_MODE": mode, "FAKE_LOG": str(self.log), **env}):
            return claude.read(name, home or self.home, [str(self.fake)], NOW, timeout=timeout)

    def runs(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_signed_in_account(self):
        r = self.read("ok", ANTHROPIC_API_KEY="sk-x", ANTHROPIC_BASE_URL="http://elsewhere", CLAUDE_CODE_OAUTH_TOKEN="t",
                      CLAUDE_CODE_USE_BEDROCK="1", AWS_BEARER_TOKEN_BEDROCK="b",
                      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        self.assertEqual((r.service, r.account, r.read_at, r.error), ("claude", "work", NOW, ""))
        self.assertEqual([(w.name, w.used_percent, w.length_minutes) for w in r.windows],
                         [("five_hour", 12.0, 300), ("weekly", 77.0, 10080), ("seven_day_fable", 24.0, 10080)])
        self.assertEqual(r.windows[1].resets_at, dt.datetime(2026, 12, 2, 10, 59, 59, 837975, tzinfo=dt.timezone.utc))
        self.assertEqual(r.login_expires_at, dt.datetime(2026, 12, 31, 0, 35, 34, 574000, tzinfo=dt.timezone.utc))
        self.assertEqual([page.window_label(w) for w in r.windows], ["5-hour", "Weekly", "Weekly Fable"])
        run, = self.runs()
        self.assertEqual(run["argv"], list(claude.ARGS))
        self.assertEqual(json.loads(run["stdin"])["message"]["content"], "/usage")
        self.assertEqual(Path(run["cwd"]).resolve(), self.home.resolve())
        # Only the account's own login: every other way to authenticate, and the switch that stops the fetch, is gone.
        self.assertEqual(run["env"], {"CLAUDE_CONFIG_DIR": str(self.home), "DISABLE_AUTOUPDATER": "1",
                                      "ANTHROPIC_API_KEY": None, "ANTHROPIC_BASE_URL": None,
                                      "CLAUDE_CODE_OAUTH_TOKEN": None, "CLAUDE_CODE_USE_BEDROCK": None,
                                      "AWS_BEARER_TOKEN_BEDROCK": None, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": None})

    def test_a_relative_account_directory_reaches_the_cli_whole(self):
        before = os.getcwd()
        os.chdir(self.dir.name)
        try:
            self.assertEqual(len(self.read("ok", home=Path("accounts/claude/work")).windows), 3)
        finally:
            os.chdir(before)
        run, = self.runs()
        self.assertTrue(Path(run["env"]["CLAUDE_CONFIG_DIR"]).is_absolute())
        self.assertEqual(Path(run["env"]["CLAUDE_CONFIG_DIR"]).resolve(), Path(run["cwd"]).resolve())

    def test_noise_on_stdout_is_skipped_and_a_flood_on_stderr_ends_the_run(self):
        self.assertEqual(len(self.read("noise").windows), 3)
        started = time.monotonic()
        with self.assertRaisesRegex(claude.ClaudeError, "more output"):
            self.read("stderr_flood")
        self.assertLess(time.monotonic() - started, 10)

    def test_no_meters_is_a_reading_with_no_windows(self):
        self.assertEqual(self.read("empty").windows, ())

    def test_a_signed_out_or_linked_account_is_not_run(self):
        (self.home / ".credentials.json").unlink()
        with self.assertRaisesRegex(claude.ClaudeError, "login claude work"):
            self.read("ok")
        other = self.home.parent / "other"
        other.mkdir()
        (other / ".credentials.json").write_text("{}")
        (self.home / ".credentials.json").symlink_to(other / ".credentials.json")
        with self.assertRaisesRegex(claude.ClaudeError, "is a link"):
            self.read("ok")
        linked = self.home.parent / "linked"
        linked.symlink_to(other)
        with self.assertRaisesRegex(claude.ClaudeError, "is a link"):
            self.read("ok", home=linked)
        self.assertEqual(self.runs(), [])

    def test_failures_show_fixed_words_and_no_cli_text(self):
        cases = {"null_limits": "could not get the plan's usage", "no_report": "no usage report.*login claude work",
                 "is_error": "^not signed in.*login claude work", "other_error": "reported an error; see the watcher log",
                 "bad_shape": "shape quotalens does not read", "crash": "without a usable result",
                 "no_result": "without a usable result", "two_free": "without a usable result",
                 "nonzero": "without a usable result"}
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append
        claude.log.addHandler(handler)
        self.addCleanup(claude.log.removeHandler, handler)
        self.addCleanup(claude.log.setLevel, claude.log.level)
        claude.log.setLevel(logging.DEBUG)
        cases["two_reports"] = "more than one usage report"
        for mode, pattern in cases.items():
            claude._unverified.clear()
            with self.subTest(mode), self.assertRaisesRegex(claude.ClaudeError, pattern) as caught:
                self.read(mode)
            self.assertNotIn("sk-ant", str(caught.exception))
        self.assertTrue(records)
        # The CLI's words reach DEBUG only, and even there long token-like runs are cut out.
        self.assertFalse([r.getMessage() for r in records if r.levelno >= logging.INFO and "boom" in r.getMessage()])
        self.assertFalse([r.getMessage() for r in records if "sk-ant" in r.getMessage()])

    def test_a_run_that_spends_stops_the_account(self):
        for mode in ("spent", "no_turns", "api_time", "cache", "no_usage", "web", "two_spent_first",
                     "model_reply", "assistant_tokens", "empty_usage", "thinking", "huge_turns"):
            claude._spending.clear()
            self.log.unlink(missing_ok=True)
            with self.subTest(mode):
                with self.assertLogs("quotalens.watcher.claude", "ERROR"), \
                        self.assertRaisesRegex(claude.ClaudeError, "stopped reading this account"):
                    self.read(mode)
                # Not run again, even when the next run would be free; another account still is.
                with self.assertRaisesRegex(claude.ClaudeError, "stopped reading this account"):
                    self.read("ok")
                self.assertEqual(len(self.runs()), 1)
                self.assertEqual(len(self.read("ok", name="home").windows), 3)

    def auth_runs(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_the_sign_in_report_gives_the_email(self):
        auth_log = Path(self.dir.name) / "auth.jsonl"
        r = self.read("ok", FAKE_AUTH_LOG=str(auth_log), ANTHROPIC_API_KEY="sk-x")
        self.assertEqual(r.email, "dev@example.com")
        run, = self.auth_runs(auth_log)
        self.assertEqual((run["argv"], run["stdin"]), (["auth", "status", "--json"], ""))
        self.assertEqual(Path(run["cwd"]).resolve(), self.home.resolve())
        self.assertEqual(Path(run["env"]["CLAUDE_CONFIG_DIR"]).resolve(), self.home.resolve())
        self.assertIsNone(run["env"]["ANTHROPIC_API_KEY"])
        self.assertEqual(len(self.runs()), 1)

    def test_no_email_when_the_sign_in_report_does_not_give_one(self):
        for auth in ("out", "apikey", "odd", "fail", "garbled"):
            with self.subTest(auth=auth):
                r = self.read("ok", FAKE_AUTH=auth)
                self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))

    def test_a_sign_in_report_that_hangs_stays_inside_the_read(self):
        started = time.monotonic()
        r = self.read("ok", timeout=6, FAKE_AUTH="hang")
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
        self.assertLess(time.monotonic() - started, 7)

    def test_a_sign_in_report_that_cannot_start_keeps_the_read(self):
        real = subprocess.Popen

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                raise OSError(11, "Resource temporarily unavailable")
            return real(args, *a, **kw)

        with mock.patch.object(claude.subprocess, "Popen", popen):
            r = self.read("ok")
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))

    def test_a_slow_start_of_the_sign_in_report_counts_against_the_read(self):
        real = subprocess.Popen

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                time.sleep(3)
            return real(args, *a, **kw)

        started = time.monotonic()
        with mock.patch.object(claude.subprocess, "Popen", popen):
            r = self.read("ok", timeout=6, FAKE_AUTH="hang")
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
        self.assertLess(time.monotonic() - started, 6.5)

    def test_a_start_that_outlasts_the_budget_is_given_up_and_the_late_cli_killed(self):
        real = subprocess.Popen
        late = []

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                time.sleep(3)
                late.append(real(args, *a, **kw))
                return late[-1]
            return real(args, *a, **kw)

        started = time.monotonic()
        with mock.patch.object(claude.subprocess, "Popen", popen):
            r = self.read("ok", timeout=4, FAKE_DELAY="1", FAKE_AUTH="hang")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
        until = time.monotonic() + 10
        while (not late or alive(late[0].pid)) and time.monotonic() < until:
            time.sleep(0.05)
        self.assertTrue(late)
        self.assertFalse(alive(late[0].pid))

    @unittest.skipUnless(os.path.isdir("/proc"), "finds the CLI through /proc")
    def test_a_cli_that_runs_before_popen_hands_it_over_ends_with_the_read(self):
        real = subprocess.Popen
        early = []

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                early.append(real(args, *a, **kw))  # the CLI runs; Popen is slow to say so
                time.sleep(5)
                return early[-1]
            return real(args, *a, **kw)

        started = time.monotonic()
        with mock.patch.object(claude.subprocess, "Popen", popen):
            r = self.read("ok", timeout=6, FAKE_DELAY="1", FAKE_AUTH="hang")
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
        self.assertTrue(early)
        self.assertFalse(alive(early[0].pid))

    def test_no_email_when_the_sign_in_is_changed_and_changed_back_during_the_read(self):
        real = subprocess.Popen
        sign_in = self.home / ".credentials.json"
        first = sign_in.read_text()

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                sign_in.write_text('{"other": 1}')  # another login, there while the report runs
                proc = real(args, *a, **kw)
                time.sleep(0.3)
                sign_in.write_text(first)  # and the first one back before the end
                return proc
            return real(args, *a, **kw)

        with mock.patch.object(claude.subprocess, "Popen", popen), \
                self.assertLogs("quotalens.watcher.claude", "WARNING") as logs:
            r = self.read("ok")
        self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
        self.assertIn("the sign-in changed during the read", "\n".join(logs.output))

    def test_a_sign_in_file_caught_in_the_middle_of_a_write_is_no_change(self):
        real = subprocess.Popen
        sign_in = self.home / ".credentials.json"
        first = sign_in.read_text()

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                for half in ("", first[:1]):  # emptied, then partly written, as a write goes
                    sign_in.write_text(half)
                    time.sleep(0.2)
                sign_in.write_text(first)
            return real(args, *a, **kw)

        with mock.patch.object(claude.subprocess, "Popen", popen):
            self.assertEqual(self.read("ok").email, "dev@example.com")

    def test_the_checks_of_the_sign_in_file_count_against_the_read(self):
        real, calls = claude._sign_in, []

        def slow(path):
            calls.append(path)
            if len(calls) == 1:
                time.sleep(3)  # a slow disk under the first look
            return real(path)

        started = time.monotonic()
        with mock.patch.object(claude, "_sign_in", slow), self.assertLogs("quotalens.watcher.claude", "WARNING"), \
                self.assertRaisesRegex(claude.ClaudeError, "in time"):
            self.read("ok", timeout=6, FAKE_DELAY="3.5")  # fits 6 seconds alone, not after the 3 spent
        self.assertLess(time.monotonic() - started, 6.5)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "looks at the open pipes through /proc")
    def test_no_pipe_stays_open_after_a_read(self):
        real_pipe, made = os.pipe, set()

        def pipe():
            ends = real_pipe()
            made.add(f"pipe:[{os.fstat(ends[0]).st_ino}]")
            return ends

        with mock.patch.object(os, "pipe", pipe), warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            self.assertEqual(self.read("ok").email, "dev@example.com")
            gc.collect()
        self.assertEqual([str(w.message) for w in caught if issubclass(w.category, ResourceWarning)], [])
        held = set()
        for fd in os.listdir("/proc/self/fd"):
            try:
                held.add(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                pass
        self.assertTrue(made)
        self.assertEqual(made & held, set())

    def test_no_thread_to_spare_stops_the_cli(self):
        real_start, real = claude._Capture.start, subprocess.Popen
        calls, pids = [], []

        def start(capture):
            calls.append(capture)
            if len(calls) in fail:
                raise RuntimeError("can't start new thread")
            real_start(capture)

        def popen(args, *a, **kw):
            pids.append(real(args, *a, **kw))
            return pids[-1]

        with mock.patch.object(claude._Capture, "start", start), mock.patch.object(claude.subprocess, "Popen", popen):
            fail = {3}  # the sign-in report's first thread: the read keeps its limits
            r = self.read("ok", FAKE_AUTH="hang")
            self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
            calls.clear()
            fail = {1}  # the /usage run's: the read fails, saying so
            with self.assertRaises(claude.ClaudeError) as e:
                self.read("ok")
            self.assertEqual(str(e.exception), claude.NO_THREAD)
        self.assertEqual(len(pids), 3)
        self.assertFalse([p.pid for p in pids if alive(p.pid)])

    def test_no_email_when_the_sign_in_changes_during_the_read(self):
        real = subprocess.Popen
        sign_in = self.home / ".credentials.json"

        def popen(args, *a, **kw):
            if args[1:3] == ["auth", "status"]:
                sign_in.write_text(written)  # a login, or the same sign-in written again
            return real(args, *a, **kw)

        with mock.patch.object(claude.subprocess, "Popen", popen):
            written = '{"other": 1}'
            with self.assertLogs("quotalens.watcher.claude", "WARNING") as logs:
                r = self.read("ok")
            self.assertEqual((r.error, r.email, len(r.windows)), ("", "", 3))
            self.assertIn("the sign-in changed during the read", "\n".join(logs.output))
            written = sign_in.read_text()
            self.assertEqual(self.read("ok").email, "dev@example.com")

    def test_a_little_time_left_still_asks_for_the_email_and_keeps_the_budget(self):
        for auth, address in (("ok", "dev@example.com"), ("hang", "")):
            with self.subTest(auth=auth):
                started = time.monotonic()
                r = self.read("ok", timeout=5, FAKE_DELAY="2.5", FAKE_AUTH=auth)
                self.assertEqual((r.error, r.email, len(r.windows)), ("", address, 3))
                self.assertLess(time.monotonic() - started, 5.3)

    def test_addresses_are_cut_out_of_cli_text(self):
        for text in (claude.text, codex.text):
            with self.subTest(text=text.__module__):
                self.assertEqual(text("Signed in as dev@example.com, ok"), "Signed in as [email] ok")
        started = time.monotonic()
        claude.text("x" * MAX_STDERR_LINE, limit=10)
        self.assertLess(time.monotonic() - started, 1)  # a long line without an @ is not slow

    def test_no_sign_in_report_after_a_failed_read(self):
        auth_log = Path(self.dir.name) / "auth.jsonl"
        with self.assertRaises(claude.ClaudeError):
            self.read("crash", FAKE_AUTH_LOG=str(auth_log))
        self.assertEqual(self.auth_runs(auth_log), [])

    def test_runs_without_a_result_stop_the_account_after_a_few_in_a_row(self):
        for mode in ("no_result", "crash"):
            with self.assertLogs("quotalens.watcher.claude", "WARNING"), self.assertRaises(claude.ClaudeError):
                self.read(mode)
        self.assertEqual(len(self.read("ok").windows), 3)  # a run with a result starts the count again
        for _ in range(claude.MAX_UNVERIFIED - 1):
            with self.assertLogs("quotalens.watcher.claude", "WARNING"), \
                    self.assertRaisesRegex(claude.ClaudeError, "without a usable result"):
                self.read("no_result")
        with self.assertLogs("quotalens.watcher.claude", "ERROR"), \
                self.assertRaisesRegex(claude.ClaudeError, "in a row ended without showing"):
            self.read("no_result")
        runs = len(self.runs())
        with self.assertRaisesRegex(claude.ClaudeError, "in a row ended without showing"):
            self.read("ok")
        self.assertEqual(len(self.runs()), runs)

    def test_a_child_that_keeps_the_output_after_the_cli_ends_is_killed(self):
        started = time.monotonic()
        self.assertEqual(len(self.read("leave_child", timeout=6).windows), 3)
        self.assertLess(time.monotonic() - started, 3)
        child = next(run["child"] for run in self.runs() if "child" in run)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and alive(child):
            time.sleep(0.05)
        self.assertFalse(alive(child))

    def test_a_relative_path_to_the_cli(self):
        before = os.getcwd()
        os.chdir(self.dir.name)
        try:
            with mock.patch.dict(os.environ, {"FAKE_MODE": "ok", "FAKE_LOG": str(self.log)}):
                self.assertEqual(len(claude.read("work", self.home, ["./claude"], NOW).windows), 3)
        finally:
            os.chdir(before)

    def test_a_timed_out_run_is_still_checked_for_spending(self):
        with self.assertLogs("quotalens.watcher.claude", "ERROR"), \
                self.assertRaisesRegex(claude.ClaudeError, "stopped reading this account"):
            self.read("late_spent", timeout=4)
        self.assertIn("work", claude._spending)

    def test_a_hung_cli_and_its_children_end_with_the_read(self):
        for mode in ("hang", "detached"):
            self.log.unlink(missing_ok=True)
            with self.subTest(mode):
                started = time.monotonic()
                with self.assertLogs("quotalens.watcher.claude", "WARNING"), \
                        self.assertRaisesRegex(claude.ClaudeError, "in time"):
                    self.read(mode, timeout=4)
                self.assertLess(time.monotonic() - started, 4.5)
                deadline = time.monotonic() + 5
                pids = [run.get("pid") or run.get("child") for run in self.runs()]
                while time.monotonic() < deadline and any(alive(p) for p in pids):
                    time.sleep(0.05)
                self.assertFalse([p for p in pids if alive(p)])
                self.assertNotIn("work", claude._spending)

    def test_output_past_the_cap_ends_the_run(self):
        started = time.monotonic()
        with mock.patch.object(claude, "MAX_OUTPUT", 1024 * 1024), \
                self.assertRaisesRegex(claude.ClaudeError, "more output"):
            self.read("stdout_flood", timeout=20)
        self.assertLess(time.monotonic() - started, 10)

    def test_a_missing_binary(self):
        with self.assertRaisesRegex(claude.ClaudeError, "could not start"):
            claude.read("work", self.home, ["/nonexistent/claude"], NOW)


def row(kind, percent=10, group="other", model=None, surface=None, resets_at="2026-12-02T11:00:00+00:00"):
    scope = {"model": {"display_name": model} if model else None,
             "surface": {"display_name": surface} if surface else None} if model or surface else None
    return {"kind": kind, "group": group, "percent": percent, "resets_at": resets_at, "scope": scope,
            "severity": "normal", "is_active": True}


def without(r, key):
    return {k: v for k, v in r.items() if k != key}


class ToWindowsTest(unittest.TestCase):
    def names(self, rows):
        return [(w.name, w.length_minutes) for w in claude.to_windows(rows)]

    def test_kinds_take_the_names_the_page_labels(self):
        self.assertEqual(self.names([row("session", group="session"), row("weekly_all", group="weekly"),
                                     row("weekly_scoped", group="weekly", model="Opus 4.1"),
                                     row("weekly_scoped", group="weekly"),
                                     row("weekly_scoped", group="weekly", model="Fable", surface="Claude Code"),
                                     row("session", group="session", model="Fable"),
                                     row("monthly_spend", group="billing")]),
                         [("five_hour", 300), ("weekly", 10080), ("seven_day_opus_4_1", 10080),
                          ("seven_day_scoped", 10080), ("seven_day_fable_claude_code", 10080),
                          ("five_hour_fable", 300), ("monthly_spend", None)])

    def test_names_stay_unique_short_and_labelled(self):
        long = "x" * 60
        windows = claude.to_windows([row("weekly_all"), row("weekly_all"), row(long), row(long)])
        names = [w.name for w in windows]
        self.assertEqual(names[:2], ["weekly", "seven_day_2"])
        self.assertEqual([page.window_label(w) for w in windows[:2]], ["Weekly", "Weekly 2"])
        self.assertEqual(len(set(names)), 4)
        self.assertTrue(all(len(n) <= 40 for n in names))

    def test_values(self):
        w = claude.to_windows([row("weekly_all", percent=1200), row("session", percent=-3, resets_at=None),
                               row("weekly_all", percent=55.5, resets_at="2026-12-02T11:00:00Z")])
        self.assertEqual([x.used_percent for x in w], [1000.0, 0.0, 55.5])
        self.assertEqual(w[1].resets_at, None)
        self.assertEqual(w[2].resets_at, dt.datetime(2026, 12, 2, 11, tzinfo=dt.timezone.utc))

    def test_more_rows_than_a_reading_holds_fail_the_read(self):
        self.assertEqual(len(claude.to_windows([row(f"kind_{i}") for i in range(MAX_WINDOWS)])), MAX_WINDOWS)
        for extra in (row("one_more"), None):
            with self.subTest(extra), self.assertRaises(ValueError):
                claude.to_windows([row(f"kind_{i}") for i in range(MAX_WINDOWS)] + [extra])

    def test_malformed_rows_fail_the_read(self):
        bad_rows = [None, {"percent": 1}, {"kind": "", "percent": 1}, row("session", percent=True),
                    row("session", percent=float("nan")), row("session", percent=None), row("session", group=3),
                    {**row("session"), "scope": "x"}, {**row("session"), "scope": {"model": "Fable"}},
                    {**row("session"), "scope": {"model": {"display_name": 5}}}, row("session", resets_at="garbage"),
                    row("session", resets_at="2026-12-02T11:00:00"), row("session", resets_at=1764000000),
                    row("session", resets_at="0001-01-01T00:00:00+00:00"), row("session", group=None),
                    {**row("session"), "severity": 123}, {**row("session"), "is_active": "false"},
                    row("session", percent=10**400)] + [without(row("session"), k) for k in claude.ROW_FIELDS]
        for bad in bad_rows:
            with self.subTest(bad), self.assertRaises(ValueError):
                claude.to_windows([row("weekly_all"), bad])
        with self.assertRaises(ValueError):
            claude.to_windows("rows")


class SpentTest(unittest.TestCase):
    FREE = {"num_turns": 0, "total_cost_usd": 0, "duration_api_ms": 0, "modelUsage": {},
            "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                      "server_tool_use": {"web_search_requests": 0}, "service_tier": "standard"}}

    def test_spent(self):
        self.assertFalse(claude.spent(self.FREE))
        self.assertFalse(claude.spent({**self.FREE, "usage": {**self.FREE["usage"], "input_tokens": 0}}))
        without_model_usage = {k: v for k, v in self.FREE.items() if k != "modelUsage"}
        self.assertFalse(claude.spent(without_model_usage))
        for usage in ({"iterations": []}, {"iterations": [{"input_tokens": 0, "output_tokens": 0}]},
                      {"tags": ["a", 1]}):
            with self.subTest(usage):
                self.assertFalse(claude.spent({**self.FREE, "usage": {**self.FREE["usage"], **usage}}))
        for change in ({"num_turns": 1}, {"num_turns": None}, {"num_turns": "0"}, {"total_cost_usd": 0.001},
                       {"total_cost_usd": None}, {"duration_api_ms": 5}, {"duration_api_ms": None},
                       {"usage": {"input_tokens": 3}}, {"usage": {"cache_creation_input_tokens": 1}},
                       {"usage": {"server_tool_use": {"web_fetch_requests": 1}}}, {"usage": {"output_tokens": "0"}},
                       {"usage": None}, {"usage": {}}, {"usage": {"input_tokens": 0}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "output_tokens_details": {"thinking_tokens": 9}}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "iterations": [{"input_tokens": 2}]}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "iterations": [[{"output_tokens": 1}]]}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "cache_tokens": [0, 4]}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "cache_tokens": ["0"]}},
                       {"usage": {"input_tokens": [], "output_tokens": 0}},
                       {"usage": {"input_tokens": [[]], "output_tokens": 0}},
                       {"usage": {"input_tokens": {}, "output_tokens": 0}},
                       {"usage": {"input_tokens": 0, "output_tokens": 0, "iterations": [[{"cache_tokens": {}}]]}},
                       {"modelUsage": {"claude-opus-5-5": {"inputTokens": 3}}}, {"modelUsage": None},
                       {"modelUsage": []}, {"modelUsage": "x"},
                       {"num_turns": 10**400}):
            with self.subTest(change):
                self.assertTrue(claude.spent({**self.FREE, **change}))
        self.assertTrue(claude.spent({}))

    def test_deep_usage_is_walked_without_overflowing(self):
        in_lists, in_objects = {"output_tokens": 1}, {"output_tokens": 1}
        for _ in range(5000):
            in_lists, in_objects = [in_lists], {"x": in_objects}
        for deep in (in_lists, in_objects):
            usage = {**self.FREE["usage"], "iterations": deep}
            self.assertTrue(claude.spent({**self.FREE, "usage": usage}))

    def test_a_line_too_deep_to_read_counts_as_a_model_turn(self):
        # Python 3.14 bounds recursion by the C stack, so the depth json gives up at depends on
        # the platform: the error is raised here instead of built from a deep line.
        free = json.dumps({"type": "result", **self.FREE}).encode()
        self.assertFalse(claude._parse(free).model_turn)
        loads = json.loads

        def too_deep(raw, *args, **kwargs):
            if raw == b"deep":
                raise RecursionError("maximum recursion depth exceeded")
            return loads(raw, *args, **kwargs)

        with mock.patch.object(claude.json, "loads", side_effect=too_deep):
            stream = claude._parse(free + b"\ndeep")
        self.assertTrue(stream.model_turn)
        self.assertEqual(len(stream.results), 1)

    def test_a_deep_result_that_parses_still_counts_as_spent(self):
        deep = {"type": "result", "x": [[[[[]]]]]}
        stream = claude._parse(json.dumps(deep).encode())
        self.assertFalse(stream.model_turn)
        self.assertTrue(any(claude.spent(r) for r in stream.results))


class WatcherClaudeTest(unittest.TestCase):
    def test_a_claude_account_is_read_and_a_failure_becomes_a_reading(self):
        with tempfile.TemporaryDirectory() as root:
            config = Config("http://server", "t", 1800, (), accounts_dir=root, claude="/nonexistent/claude")
            with self.assertLogs("quotalens.watcher", "WARNING"):
                r = read_account(config, Account("claude", "work"), NOW)
            self.assertEqual((r.service, r.windows, r.read_at), ("claude", (), NOW))
            self.assertIn("login claude work", r.error)
            good = claude.Reading("claude", "work", NOW, (Window("weekly", 5.0),))
            with mock.patch.object(claude, "read", return_value=good) as read:
                self.assertIs(read_account(config, Account("claude", "work"), NOW), good)
            self.assertEqual(read.call_args.args[:3], ("work", Path(root) / "claude" / "work", ["/nonexistent/claude"]))
        self.assertEqual(Config.from_env({"QUOTALENS_SERVER": "http://s", "QUOTALENS_TOKEN": "t",
                                          "QUOTALENS_CLAUDE": "/opt/claude/bin/claude"}).claude,
                         "/opt/claude/bin/claude")


class LoginTest(unittest.TestCase):
    def test_login_runs_claude_auth_login_from_the_account_directory(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "bin").mkdir()
            fake = Path(root) / "bin" / "claude"
            fake.write_text('#!/bin/sh\necho "ARGS $*"\necho "DIR $CLAUDE_CONFIG_DIR"\necho "CWD $(pwd -P)"\n'
                            'echo "KEY [$ANTHROPIC_API_KEY] TOKEN [$CLAUDE_CODE_OAUTH_TOKEN]"\n')
            fake.chmod(0o755)
            done = subprocess.run([sys.executable, "-m", "quotalens.watcher", "login", "claude", "work"],
                                  capture_output=True, text=True, timeout=20, cwd=root,
                                  env={**os.environ, "QUOTALENS_ACCOUNTS_DIR": ".", "QUOTALENS_CLAUDE": str(fake),
                                       "ANTHROPIC_API_KEY": "sk-x", "CLAUDE_CODE_OAUTH_TOKEN": "t",
                                       "PYTHONPATH": os.pathsep.join(sys.path)})
            self.assertEqual(done.returncode, 0, done.stderr)
            home = (Path(root) / "claude" / "work").resolve()
            self.assertIn("ARGS auth login", done.stdout)
            self.assertIn(f"CWD {home}", done.stdout)
            self.assertTrue(any(line.startswith("DIR /") and Path(line[4:]).resolve() == home
                                for line in done.stdout.splitlines()), done.stdout)
            self.assertIn("KEY [] TOKEN []", done.stdout)
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            relative = subprocess.run([sys.executable, "-m", "quotalens.watcher", "login", "claude", "work"],
                                      capture_output=True, text=True, timeout=20, cwd=root,
                                      env={**os.environ, "QUOTALENS_ACCOUNTS_DIR": ".", "QUOTALENS_CLAUDE": "./bin/claude",
                                           "PYTHONPATH": os.pathsep.join(sys.path)})
            self.assertEqual(relative.returncode, 0, relative.stderr)
            self.assertIn("ARGS auth login", relative.stdout)
            other = Path(root) / "claude" / "other"
            other.mkdir(mode=0o755)
            other.chmod(0o755)
            (Path(root) / "claude" / "link").symlink_to(other)
            linked = subprocess.run([sys.executable, "-m", "quotalens.watcher", "login", "claude", "link"],
                                    capture_output=True, text=True, timeout=20, cwd=root,
                                    env={**os.environ, "QUOTALENS_ACCOUNTS_DIR": ".", "QUOTALENS_CLAUDE": str(fake),
                                         "PYTHONPATH": os.pathsep.join(sys.path)})
            self.assertEqual(linked.returncode, 1)
            self.assertIn("is a link", linked.stderr)
            self.assertNotIn("ARGS", linked.stdout)
            self.assertEqual(stat.S_IMODE(other.stat().st_mode), 0o755)
            # A plain directory whose sign-in file links to another account's is refused too.
            plain = Path(root) / "claude" / "plain"
            plain.mkdir()
            (plain / ".credentials.json").symlink_to(other / ".credentials.json")
            linked_file = subprocess.run([sys.executable, "-m", "quotalens.watcher", "login", "claude", "plain"],
                                         capture_output=True, text=True, timeout=20, cwd=root,
                                         env={**os.environ, "QUOTALENS_ACCOUNTS_DIR": ".",
                                              "QUOTALENS_CLAUDE": str(fake), "PYTHONPATH": os.pathsep.join(sys.path)})
            self.assertEqual(linked_file.returncode, 1)
            self.assertIn("is a link", linked_file.stderr)
            self.assertNotIn("ARGS", linked_file.stdout)


if __name__ == "__main__":
    unittest.main()

"""Adding accounts and signing them out from the page: the messages, the server's board, the
windows over HTTP, and the watcher's side with stand-ins for the two CLIs."""

import datetime as dt
import http.client
import json
import os
import re
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from quotalens.jobs import DONE, FAILED, OPEN, REASONS, SIGN_IN, SIGN_OUT, Order, Update, is_link
from quotalens.reading import Reading, Window
from quotalens.server import i18n, window
from quotalens.server.app import make_handler
from quotalens.server.board import CHECKING, JOB_TIME, KEPT, MAX_JOBS, SILENCE, WAITING, Board
from quotalens.server.oidc import Session, SignIn, SignInError
from quotalens.server.tags import COLORS, colors
from quotalens.store import Store
from quotalens.watcher import Account, run_once, runner
from quotalens.watcher import Config as WatcherConfig
from quotalens.watcher.runner import Runner, base_name, find_link
from test_oidc import NOW, FakeProvider, claims, config

WHEN = dt.datetime.fromtimestamp(NOW, dt.timezone.utc)
CLAUDE_LINK = "https://claude.ai/oauth/authorize?code=true&state=s-1"
CODEX_LINK = "https://auth.openai.com/codex/device"


def none(service):
    return {}


class MessagesTest(unittest.TestCase):
    def test_links_on_the_services_own_domains_only(self):
        for service, link in (("claude", CLAUDE_LINK), ("claude", "https://platform.claude.com/x"), ("codex", CODEX_LINK)):
            self.assertTrue(is_link(service, link), link)
        for link in ("http://claude.ai/x", "https://claude.ai.evil.test/x", "https://evilclaude.ai/x", "javascript:alert(1)",
                     "https://claude.ai@evil.test/", "https://claude.ai:8443/x", "https://claude.ai/a b", "https://[",
                     "https://claude.ai/" + "a" * 5000, CODEX_LINK, None, ""):
            self.assertFalse(is_link("claude", link), link)

    def test_updates_and_orders_come_back_as_they_went(self):
        for update in (Update("j", OPEN, link=CODEX_LINK, user_code="ABCD-12345"), Update("j", OPEN, again=True),
                       Update("j", DONE, account="work"), Update("j", FAILED, reason="refused")):
            self.assertEqual(Update.from_json(json.loads(json.dumps(update.to_json()))), update)
        for order in (Order("j", SIGN_IN, "claude", code="a#b", emails=(("work", "w@example.com"),)),
                      Order("j", SIGN_OUT, "codex", "home")):
            self.assertEqual(Order.from_json(json.loads(json.dumps(order.to_json()))), order)

    def test_bad_updates_and_orders_are_refused(self):
        for data in (None, {}, {"id": "j"}, {"id": "j", "state": "waiting"}, {"id": "a b", "state": DONE}, {"id": 1, "state": DONE},
                     {"id": "j", "state": FAILED}, {"id": "j", "state": FAILED, "reason": "<b>"},
                     {"id": "j", "state": DONE, "reason": "start"}, {"id": "j", "state": OPEN, "user_code": "<b>"},
                     {"id": "j", "state": OPEN, "again": "yes"}, {"id": "j", "state": DONE, "account": "../x"},
                     {"id": "j", "state": OPEN, "taken": 1}, {"id": "j", "state": DONE, "signed_out_at": "2026-12-07T03:00:00Z"},
                     {"id": "j", "state": DONE, "service": "claude", "account": "work", "signed_out_at": "today"},
                     {"id": "j", "state": OPEN, "service": "claude", "account": "work", "signed_out_at": "2026-12-07T03:00:00Z"}):
            with self.assertRaises(ValueError, msg=data):
                Update.from_json(data)
        for data in (None, {"id": "j", "kind": "x", "service": "claude"}, {"id": "j", "kind": SIGN_IN, "service": "gemini"},
                     {"id": "j", "kind": SIGN_OUT, "service": "claude"}, {"id": "j", "kind": SIGN_OUT, "service": "claude", "account": ".."},
                     {"id": "j", "kind": SIGN_IN, "service": "claude", "code": "a\nb"}, {"id": "j", "kind": SIGN_IN, "service": "claude", "emails": []}):
            with self.assertRaises(ValueError, msg=data):
                Order.from_json(data)


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.board = Board(lambda: self.now[0])

    def test_a_claude_sign_in_from_start_to_end(self):
        job = self.board.start("s", "alice", SIGN_IN, "claude")
        self.assertEqual(self.board.of("s").state, WAITING)
        self.assertFalse(self.board.paste("s", job.id, "a#b"))  # no link yet
        self.assertEqual(self.board.orders(lambda s: {"work": "w@example.com"}),
                         [Order(job.id, SIGN_IN, "claude", emails=(("work", "w@example.com"),))])
        self.assertIsNone(self.board.update(Update(job.id, OPEN, link=CLAUDE_LINK)))
        self.assertEqual((self.board.of("s").state, self.board.of("s").link), (OPEN, CLAUDE_LINK))
        self.assertTrue(self.board.paste("s", job.id, "a b"))  # cannot be a code: asked for again
        self.assertEqual((self.board.of("s").state, self.board.of("s").again), (OPEN, True))
        self.assertTrue(self.board.paste("s", job.id, "a#b"))
        self.assertEqual(self.board.of("s").state, CHECKING)
        self.assertEqual(self.board.orders(none)[0].code, "a#b")
        self.assertEqual(self.board.orders(none)[0].code, "a#b")  # the answer before may have been lost
        version = self.board.of("s").version
        self.board.update(Update(job.id, OPEN, taken=True))
        self.assertEqual((self.board.orders(none)[0].code, self.board.of("s").code), ("", ""))
        self.assertEqual((self.board.of("s").state, self.board.of("s").version), (CHECKING, version))
        self.board.update(Update(job.id, OPEN, again=True))
        self.assertTrue(self.board.of("s").again)
        ended = self.board.update(Update(job.id, DONE, account="work"))
        self.assertEqual((ended.state, ended.account, ended.user, ended.link), (DONE, "work", "alice", ""))
        self.assertEqual(self.board.orders(none), [])
        self.assertIsNone(self.board.update(Update(job.id, FAILED, reason="start")))  # ended once
        self.assertEqual(self.board.of("s").state, DONE)

    def test_the_version_goes_up_only_when_something_changed(self):
        job = self.board.start("s", "alice", SIGN_IN, "codex")
        self.board.orders(none)
        self.assertEqual(self.board.of("s").version, 1)
        update = Update(job.id, OPEN, link=CODEX_LINK, user_code="ABCD-12345")
        self.board.update(update)
        self.board.update(update)  # sent twice after a lost answer
        self.assertEqual(self.board.of("s").version, 2)

    def test_a_link_elsewhere_is_not_taken(self):
        job = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(job.id, OPEN, link="https://evil.test/"))
        self.assertEqual((self.board.of("s").state, self.board.of("s").link), (WAITING, ""))

    def test_a_watcher_that_restarted_brings_a_new_link(self):
        job = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(job.id, OPEN, link=CLAUDE_LINK))
        self.board.paste("s", job.id, "a#b")
        self.board.update(Update(job.id, OPEN, link=CLAUDE_LINK + "2"))
        found = self.board.of("s")
        self.assertEqual((found.state, found.link, found.code), (OPEN, CLAUDE_LINK + "2", ""))
        job = self.board.start("s", "alice", SIGN_IN, "codex")  # whose link stays the same
        for code in ("ABCD-12345", "WXYZ-98765"):
            self.board.update(Update(job.id, OPEN, link=CODEX_LINK, user_code=code))
            self.assertEqual(self.board.of("s").user_code, code)

    def test_a_window_of_the_job_before_does_not_reach_this_one(self):
        first = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(first.id, OPEN, link=CLAUDE_LINK))
        mark = self.board.of("s").mark
        second = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(second.id, OPEN, link=CLAUDE_LINK + "2"))
        self.assertNotEqual(self.board.of("s").mark, mark)
        self.assertFalse(self.board.paste("s", first.id, "a#b"))
        self.board.close("s", first.id)
        self.assertEqual((self.board.of("s").id, self.board.of("s").state), (second.id, OPEN))
        self.board.close("s", second.id)
        self.assertIsNone(self.board.of("s"))

    def test_a_code_nobody_fetches_is_dropped(self):
        job = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(job.id, OPEN, link=CLAUDE_LINK))
        with mock.patch("quotalens.server.board.threading.Timer") as timer:
            self.board.paste("s", job.id, "a#b")
        wait, check, args = timer.call_args.args
        self.now[0] += wait - 1
        self.board.orders(none)  # the watcher got it and ended before it could say so
        self.now[0] += 1
        check(*args)
        self.assertEqual((self.board._jobs["s"].state, self.board._jobs["s"].code), (FAILED, ""))

    def test_a_silent_watcher_fails_the_job(self):
        self.board.start("s", "alice", SIGN_IN, "claude")
        self.now[0] += SILENCE
        self.board.orders(none)
        self.now[0] += SILENCE
        self.assertEqual(self.board.of("s").state, WAITING)
        self.now[0] += 1
        self.assertEqual((self.board.of("s").state, self.board.of("s").reason), (FAILED, "watcher"))

    def test_a_job_runs_out_and_is_forgotten_later(self):
        job = self.board.start("s", "alice", SIGN_IN, "claude")
        self.board.update(Update(job.id, OPEN, link=CLAUDE_LINK))
        self.now[0] += JOB_TIME[SIGN_IN] + 1
        self.assertEqual(self.board.orders(none), [])
        self.assertEqual((self.board.of("s").reason, self.board.of("s").link), ("expired", ""))
        self.now[0] += KEPT + 1
        self.assertIsNone(self.board.of("s"))

    def test_one_job_per_session_and_a_cap(self):
        first = self.board.start("s", "alice", SIGN_IN, "claude")
        second = self.board.start("s", "alice", SIGN_IN, "codex")
        self.assertEqual([o.id for o in self.board.orders(none)], [second.id])
        self.assertIsNone(self.board.update(Update(first.id, DONE)))
        for i in range(MAX_JOBS - 1):
            self.assertIsNotNone(self.board.start(f"s{i}", "bob", SIGN_IN, "claude"))
        self.assertIsNone(self.board.start("one more", "bob", SIGN_IN, "claude"))
        self.board.close("s")
        self.assertIsNotNone(self.board.start("one more", "bob", SIGN_IN, "claude"))


class WordsTest(unittest.TestCase):
    def test_every_sentence_has_a_korean_one(self):
        source = Path(window.__file__).read_text()
        used = set(re.findall(r'tr\(lang, "([^"]+)"', source)) | set(re.findall(r'"([A-Z][^"]+…)"', source))
        self.assertGreater(len(used), 12)
        for text in used | set(REASONS.values()) | {"Add account", "Close", "Cancel"}:
            self.assertIn(text, i18n.KO)


class HttpTest(unittest.TestCase):
    """A server with an admin and a reader signed in."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = Store(self.root / "readings.json")
        self.config = config(oidc_admin_groups=("quotalens-admin",))
        self.signin = SignIn(self.config, fetch=FakeProvider(), clock=lambda: NOW)
        self.board = Board()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
            self.config, self.store, now=lambda: WHEN, signin=self.signin, board=self.board))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.admin = self.session("alice", True)
        self.reader = self.session("bob", False)

    def session(self, user, admin):
        return self.signin._sessions.add(Session(user, "id-token", NOW + 3600, admin, f"form-{user}"), NOW + 3600)

    def request(self, method, path, sid="", form=None, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            if form is not None:
                body = urllib.parse.urlencode(form)
            conn.request(method, path, body=body, headers={**({"Cookie": f"quotalens_session={sid}"} if sid else {}), **(headers or {})})
            r = conn.getresponse()
            return r.status, r.getheader("Location", ""), r.read().decode()
        finally:
            conn.close()

    def jobs(self, *updates, token="secret-token"):
        status, _, body = self.request("POST", "/api/jobs", headers={"Authorization": f"Bearer {token}"},
                                       body=json.dumps({"updates": list(updates)}))
        return json.loads(body)["jobs"] if status == 200 else status

    def add(self, service):
        self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": service})

    def form(self, **values):
        """The fields of a form in the window that is open now."""
        return {"token": "form-alice", "job": self.board.of(self.admin).id, **values}

    def signed_out(self, job, at=None):
        return {"id": job["id"], "state": "done", "service": job["service"], "account": job["account"],
                "signed_out_at": (at or dt.datetime.now(dt.timezone.utc)).isoformat()}


class WindowsTest(HttpTest):
    def test_only_an_admin_gets_the_buttons_and_the_windows(self):
        self.store.put(Reading("claude", "work", WHEN, email="w@example.com"))
        _, _, page = self.request("GET", "/", self.admin)
        self.assertIn('<a class="button" href="/accounts/new">+ Add account</a><a class="button" href="/logout">', page)
        self.assertIn('href="/accounts/sign-out?service=claude&amp;account=work">Sign out account</a>', page)
        self.assertIn('http-equiv="refresh"', page)
        _, _, page = self.request("GET", "/", self.reader)
        self.assertNotIn("/accounts/", page)
        for path in ("/accounts/new", "/accounts/job", "/accounts/job/mark", "/accounts/tag?service=claude&account=work",
                     "/accounts/sign-out?service=claude&account=work"):
            self.assertEqual(self.request("GET", path, self.reader)[0], 403, path)
            self.assertEqual(self.request("GET", path)[:2], (303, "/login"), path)
        for path in ("/accounts/new", "/accounts/code", "/accounts/close", "/accounts/sign-out", "/accounts/tag"):
            form = {"token": "form-bob", "service": "claude", "account": "work", "tag": "mine"}
            self.assertEqual(self.request("POST", path, self.reader, form)[0], 403, path)
            self.assertEqual(self.request("POST", path, "", form)[:2], (303, "/login"), path)
        self.assertEqual(self.jobs(), [])

    def test_a_form_without_the_sessions_token_does_nothing(self):
        self.store.put(Reading("claude", "work", WHEN))
        for token in ({}, {"token": ""}, {"token": "form-bob"}, {"token": "\u00e9"}):
            for path in ("/accounts/new", "/accounts/sign-out", "/accounts/tag"):
                form = {**token, "service": "claude", "account": "work", "tag": "mine"}
                self.assertEqual(self.request("POST", path, self.admin, form)[0], 403)
        self.assertEqual((self.jobs(), self.store.tags()), ([], {}))

    def test_tagging_an_account(self):
        self.store.put(Reading("claude", "work", WHEN, email="w_1@example.com"))
        link = 'href="/accounts/tag?service=claude&amp;account=work"'
        self.assertIn(f'<a class="tag-add" {link}>+ Add tag</a>', self.request("GET", "/", self.admin)[2])
        self.assertNotIn('class="tag', self.request("GET", "/", self.reader)[2])
        window = self.request("GET", "/accounts/tag?service=claude&account=work", self.admin)[2]
        self.assertIn('name="account" value="claude:work" checked><span class="pick-name">w_1</span><span class="pick-service">Claude</span></label>', window)
        form = {"token": "form-alice", "account": "claude:work", "tag": ' <개발> \n "팀" '}
        self.assertEqual(self.request("POST", "/accounts/tag", self.admin, form)[:2], (303, "/"))
        tag = "&lt;개발&gt; &quot;팀&quot;"
        style = colors(['<개발> "팀"'])['<개발> "팀"']
        self.assertIn(f'<span class="{style}">{tag}</span>', self.request("GET", "/", self.reader)[2])
        self.assertIn(f'<a class="{style}" {link} title="Change the tag">{tag}</a>', self.request("GET", "/", self.admin)[2])
        self.assertIn(f'value="{tag}"', self.request("GET", "/accounts/tag?service=claude&account=work", self.admin)[2])
        with mock.patch("quotalens.store.replace_file", side_effect=OSError("full")), self.assertLogs("quotalens.server.app", "ERROR"):
            self.assertEqual(self.request("POST", "/accounts/tag", self.admin, {**form, "tag": "other"})[0], 500)
        self.assertEqual(self.store.tags(), {("claude", "work"): '<개발> "팀"'})
        self.request("POST", "/accounts/tag", self.admin, {**form, "tag": " "})
        self.assertEqual(self.store.tags(), {})
        # Signed out in another window meanwhile.
        self.assertEqual(self.request("POST", "/accounts/tag", self.admin, {**form, "account": "claude:other"})[:2], (303, "/"))
        self.assertEqual(self.request("GET", "/accounts/tag?service=claude&account=other", self.admin)[:2], (302, "/"))
        self.assertEqual(self.store.tags(), {})

    def test_tagging_accounts_together(self):
        keys = [("claude", "work")] + [("codex", f"a{n:02}") for n in range(40)]
        for key in keys:
            self.store.put(Reading(*key, WHEN, email=f"{key[1]}@example.com"))
        self.store.tag([("codex", "a03")], "Ops")
        window = self.request("GET", "/accounts/tag?service=codex&account=a02", self.admin)[2]
        listed = re.findall(r'name="account" value="([^"]+)"( checked)?>', window)
        self.assertEqual(listed[:3], [("codex:a02", " checked"), ("claude:work", ""), ("codex:a00", "")])
        self.assertEqual(len(listed), len(keys))
        self.assertIn(f'a03</span><span class="pick-service">Codex</span><span class="{colors(["Ops"])["Ops"]}">Ops</span></label>', window)
        form = [("token", "form-alice"), ("tag", "Dev")] + [("account", ":".join(key)) for key in keys[:30]] + [("account", "codex:gone"), ("account", "x")]
        self.assertEqual(self.request("POST", "/accounts/tag", self.admin, form)[:2], (303, "/"))
        self.assertEqual(self.store.tags(), dict.fromkeys(keys[:30], "Dev"))
        self.assertEqual(self.request("POST", "/accounts/tag", self.admin, form[:2])[:2], (303, "/"))  # none checked
        self.assertEqual(len(self.store.tags()), 30)
        self.assertEqual(self.request("POST", "/accounts/tag", self.admin, form + [("account", "x")] * 1000)[0], 400)

    def test_the_graph_stays_as_picked(self):
        self.store.put(Reading("claude", "work", WHEN))
        view, shown = "range=24h&show=claude:work&sort=usage", "range=24h&amp;show=claude:work&amp;sort=usage"
        page = self.request("GET", f"/?{view}", self.admin)[2]
        for address in (f"/accounts/tag?service=claude&amp;account=work&amp;{shown}", f"/accounts/sign-out?service=claude&amp;account=work&amp;{shown}",
                        f"/accounts/new?{shown}"):
            with self.subTest(address):
                self.assertIn(f'href="{address}"', page)
                window = self.request("GET", address.replace("&amp;", "&"), self.admin)[2]
                self.assertIn(f'<a class="button" href="/?{shown}"', window)
        self.assertIn(f'action="/lang?{shown}"', page)
        self.assertEqual(self.request("POST", f"/lang?{view}", form={"lang": "ko"})[:2], (303, f"/?{view}"))
        form = {"token": "form-alice", "account": "claude:work", "tag": "Dev"}
        self.assertEqual(self.request("POST", f"/accounts/tag?{view}", self.admin, form)[:2], (303, f"/?{view}"))
        odd = "range=1y&show=%22%3E%3Cb%3E%0D%0AX-Odd:%201"
        self.assertEqual(self.request("POST", f"/accounts/tag?{odd}", self.admin, form)[:2], (303, "/?show=%22%3E%3Cb%3E%0D%0AX-Odd:+1"))
        self.assertNotIn("<b>", self.request("GET", f"/?{odd}", self.admin)[2])

    def test_an_account_window_keeps_the_view(self):
        view = "range=24h&show=claude&sort=usage&graph=full"
        shown = view.replace("&", "&amp;")
        self.assertIn(f'action="/accounts/new?{shown}"', self.request("GET", f"/accounts/new?{view}", self.admin)[2])
        self.assertEqual(self.request("POST", f"/accounts/new?{view}", self.admin, {"token": "form-alice", "service": "claude"})[:2],
                         (303, f"/accounts/job?{view}"))
        job, = self.jobs()
        self.jobs({"id": job["id"], "state": "open", "link": CLAUDE_LINK})
        page = self.request("GET", f"/accounts/job?{view}", self.admin)[2]
        self.assertIn(f'action="/accounts/code?{shown}"', page)
        self.assertIn(f'action="/accounts/close?{shown}"', page)
        self.assertEqual(self.request("POST", f"/accounts/code?{view}", self.admin, self.form(code="c#s"))[:2], (303, f"/accounts/job?{view}"))
        self.assertEqual(self.request("POST", f"/accounts/close?{view}", self.admin, self.form())[:2], (303, f"/?{view}"))
        self.assertEqual(self.request("GET", f"/accounts/job?{view}", self.admin)[:2], (302, f"/?{view}"))
        self.store.put(Reading("claude", "work", WHEN))
        self.assertIn(f'action="/accounts/sign-out?{shown}"',
                      self.request("GET", f"/accounts/sign-out?service=claude&account=work&{view}", self.admin)[2])

    def test_tag_colors(self):
        tags = [f"team {n}" for n in range(COLORS)]
        self.assertEqual(sorted(colors(tags).values()), sorted(f"tag tag-{n + 1}" for n in range(COLORS)))
        self.assertEqual(colors(tags), colors(tags[::-1] + tags))
        self.assertEqual(len(colors(tags + ["one more"])), COLORS + 1)
        self.assertEqual(colors([]), {})
        css = self.request("GET", "/static/style.css")[2]
        for n in range(COLORS):
            self.assertIn(f".tag-{n + 1} {{", css)

    def test_adding_a_codex_account(self):
        status, _, page = self.request("GET", "/accounts/new", self.admin)
        self.assertEqual(status, 200)
        self.assertIn('role="dialog"', page)
        self.assertIn("<div inert>", page)
        self.assertNotIn('http-equiv="refresh"', page)
        self.assertNotIn('name="account"', page)  # the name comes from the email
        self.assertEqual(self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": "gemini"})[0], 400)
        self.assertEqual(self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": "codex"})[:2],
                         (303, "/accounts/job"))
        self.assertIn("Getting the sign-in link", self.request("GET", "/accounts/job", self.admin)[2])
        self.assertEqual(self.request("GET", "/accounts/job/mark", self.admin)[2], self.board.of(self.admin).mark + "\n")
        job, = self.jobs()
        before = self.request("GET", "/accounts/job/mark", self.admin)[2]
        self.jobs({"id": job["id"], "state": "open", "link": CODEX_LINK, "user_code": "ABCD-12345"})
        mark = self.request("GET", "/accounts/job/mark", self.admin)[2]
        self.assertNotEqual(mark, before)
        page = self.request("GET", "/accounts/job", self.admin)[2]
        self.assertIn(f'href="{CODEX_LINK}" target="_blank" rel="noopener noreferrer"', page)
        self.assertIn("ABCD-12345", page)
        self.assertIn(f'data-job-mark="{mark.strip()}"', page)
        self.assertIn("/static/window.js", page)
        # Another admin's session has a job of its own.
        self.assertEqual(self.request("GET", "/accounts/job", self.session("carol", True))[:2], (302, "/"))
        self.assertEqual(self.jobs({"id": job["id"], "state": "done", "account": "home"}), [])
        self.assertEqual(self.request("GET", "/accounts/job", self.admin)[:2], (302, "/"))

    def test_pasting_the_claude_code(self):
        self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": "claude"})
        job, = self.jobs()
        self.jobs({"id": job["id"], "state": "open", "link": CLAUDE_LINK})
        page = self.request("GET", "/accounts/job", self.admin)[2]
        self.assertIn(CLAUDE_LINK.replace("&", "&amp;"), page)
        self.assertIn('name="code"', page)
        self.assertEqual(page.count(f'<input type="hidden" name="job" value="{job["id"]}">'), 2)  # to paste and to cancel
        with self.assertLogs("quotalens", "DEBUG") as logs:
            self.request("POST", "/accounts/code", self.admin, self.form(code=" the-code#state \n"))
            self.assertIn("Checking the sign-in", self.request("GET", "/accounts/job", self.admin)[2])
            self.assertEqual(self.jobs()[0]["code"], "the-code#state")
        self.assertNotIn("the-code", "".join(logs.output))
        self.jobs({"id": job["id"], "state": "open", "again": True})
        self.assertIn("not the whole code", self.request("GET", "/accounts/job", self.admin)[2])
        with self.assertLogs("quotalens.server.app", "WARNING"):
            self.jobs({"id": job["id"], "state": "failed", "reason": "refused"})
        page = self.request("GET", "/accounts/job", self.admin)[2]
        self.assertIn("did not accept the sign-in", page)
        self.assertNotIn("data-job-mark", page)  # nothing more to wait for

    def test_closing_a_window_takes_the_job_from_the_watcher(self):
        self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": "claude"})
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.request("POST", "/accounts/close", self.admin, self.form(job="another"))[:2], (303, "/"))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.request("POST", "/accounts/close", self.admin, self.form())[:2], (303, "/"))
        self.assertEqual(self.jobs(), [])
        self.request("POST", "/accounts/new", self.admin, {"token": "form-alice", "service": "claude"})
        self.request("GET", "/logout", self.admin)
        self.assertEqual(self.jobs(), [])

    def test_signing_an_account_out_takes_its_line_away(self):
        self.store.put(Reading("claude", "work", WHEN, email="w_1@example.com"))
        self.store.put(Reading("codex", "work", WHEN))
        page = self.request("GET", "/accounts/sign-out?service=claude&account=work", self.admin)[2]
        self.assertIn("Claude · w_1</p>", page)
        self.assertEqual(self.request("GET", "/accounts/sign-out?service=claude&account=other", self.admin)[:2], (302, "/"))
        form = {"token": "form-alice", "service": "claude", "account": "work"}
        self.assertEqual(self.request("POST", "/accounts/sign-out", self.admin, form)[:2], (303, "/accounts/job"))
        job, = self.jobs()
        self.assertEqual((job["kind"], job["service"], job["account"]), (SIGN_OUT, "claude", "work"))
        self.assertIn("Signing the account out", self.request("GET", "/accounts/job", self.admin)[2])
        self.assertEqual(len(self.store.all()), 2)  # until the watcher has done it
        self.jobs(self.signed_out(job))
        self.assertEqual([r.key for r in self.store.all()], [("codex", "work")])
        self.assertEqual([r.key for r in Store(self.store.path).all()], [("codex", "work")])
        self.assertEqual(self.request("POST", "/accounts/sign-out", self.admin, form)[:2], (303, "/"))

    def test_a_sign_out_counts_by_its_time_not_by_when_it_arrives(self):
        self.store.put(Reading("claude", "work", WHEN))
        job = {"id": "forgotten", "service": "claude", "account": "work"}  # the server restarted since
        out = WHEN + dt.timedelta(minutes=1)
        self.jobs(self.signed_out(job, out))
        self.assertEqual(self.store.all(), [])
        self.assertFalse(self.store.put(Reading("claude", "work", WHEN)))  # read before, here only now
        self.assertEqual(self.store.all(), [])
        self.assertTrue(self.store.put(Reading("claude", "work", out + dt.timedelta(seconds=1))))  # signed in again
        self.jobs(self.signed_out(job, out))
        self.assertEqual(len(self.store.all()), 1)

    def test_a_line_that_cannot_be_taken_away_is_a_failure(self):
        self.store.put(Reading("claude", "work", WHEN))
        self.request("POST", "/accounts/sign-out", self.admin, {"token": "form-alice", "service": "claude", "account": "work"})
        job, = self.jobs()
        with mock.patch.object(self.store, "_save", side_effect=OSError("full")), self.assertLogs("quotalens.server.app", "ERROR"):
            self.jobs(self.signed_out(job))
        self.assertIn("files could not be changed", self.request("GET", "/accounts/job", self.admin)[2])
        self.assertEqual(len(self.store.all()), 1)

    def test_the_watchers_request_needs_the_token_and_good_updates(self):
        self.assertEqual(self.jobs(token="wrong"), 401)
        self.assertEqual(self.jobs({"id": "j", "state": "?"}), 400)
        self.assertEqual(self.request("POST", "/api/jobs", headers={"Authorization": "Bearer secret-token"}, body="[]")[0], 400)
        self.assertEqual(self.jobs({"id": "unknown", "state": "done"}), [])

    def test_without_sign_in_there_are_no_windows(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(config(oidc_issuer=""), self.store))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server, kept = server, self.server
        self.addCleanup(setattr, self, "server", kept)
        self.assertEqual(self.request("GET", "/accounts/new")[0], 404)
        self.assertEqual(self.request("POST", "/accounts/new", form={"service": "claude"})[0], 404)
        self.assertNotIn("/accounts/", self.request("GET", "/")[2])
        self.assertEqual(self.jobs(), 404)


class AdminGroupTest(unittest.TestCase):
    def finish(self, groups, **changes):
        fake = FakeProvider()
        signin = SignIn(config(**changes), fetch=fake, clock=lambda: NOW)
        state, location = signin.start()
        fake.claims = claims(nonce=urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["nonce"][0], groups=groups)
        return signin.session(signin.finish(state, state, "c"))

    def test_the_admin_group(self):
        admins = {"oidc_admin_groups": ("quotalens-admin",)}
        self.assertFalse(self.finish(["/quotalens"], **admins).admin)
        self.assertTrue(self.finish(["/quotalens", "/quotalens-admin"], **admins).admin)
        self.assertTrue(self.finish(["quotalens-admin"], **admins).admin)  # sees the page too
        self.assertFalse(self.finish(["/quotalens"]).admin)  # no admin group set: nobody
        self.assertFalse(self.finish([], oidc_groups=()).admin)
        with self.assertLogs("quotalens.server.oidc", "WARNING"), self.assertRaises(SignInError):
            self.finish(["other"], **admins)
        first, second = self.finish(["/quotalens"]), self.finish(["/quotalens"])
        self.assertGreater(len(first.form_token), 30)
        self.assertNotEqual(first.form_token, second.form_token)


# Stands in for both CLIs. The Claude side takes "<name>#ok" as the code and signs <name> in;
# the Codex side waits for a file that says the person has entered the code.
CLI = '''\
    #!/usr/bin/env python3
    import json, os, pathlib, sys, time
    args = sys.argv[1:]
    home = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["CODEX_HOME"])
    control = pathlib.Path(__file__).parent
    with open(control / "calls", "a") as f:
        f.write(" ".join(args) + "\\n")
    if args == ["auth", "login"]:
        (home / ".claude.json").write_text("{}")
        print("Opening browser to sign in…\\nIf the browser didn't open, visit:", flush=True)
        sys.stdout.write("https://claude.ai/oauth/auth"); sys.stdout.flush(); time.sleep(0.1)
        sys.stdout.write("orize?code=true&state=s-1\\nPaste code here if prompted > "); sys.stdout.flush()
        for line in sys.stdin:
            name, sep, state = line.strip().partition("#")
            if not sep:
                print("That doesn't look like the full code.", file=sys.stderr, flush=True)
                continue
            if state != "ok":
                print("Couldn't log in: That code wasn't accepted.", file=sys.stderr)
                sys.exit(1)
            (home / ".credentials.json").write_text(json.dumps({"email": name + "@example.com"}))
            print("Login successful.")
            sys.exit(0)
        sys.exit(1)
    if args == ["auth", "status", "--json"]:
        print(json.dumps({"loggedIn": True, **json.loads((home / ".credentials.json").read_text())}))
        sys.exit(0)
    if args in (["auth", "logout"], ["logout"]):
        sys.exit(1 if (control / "logout-fails").exists() else 0)
    if args == ["login", "--device-auth"]:
        print("\\n1. Open this link\\n   \\x1b[94mhttps://auth.openai.com/codex/device\\x1b[0m\\n\\n"
              "2. Enter this one-time code \\x1b[90m(expires in 15 minutes)\\x1b[0m\\n   \\x1b[94mABCD-12345\\x1b[0m\\n", flush=True)
        while not (control / "entered").exists():
            time.sleep(0.05)
        (home / "auth.json").write_text("{}")
        sys.exit(0)
    sys.exit(3)
'''


class NamesTest(unittest.TestCase):
    def test_a_name_from_an_email(self):
        for email, name in (("deepai_wj15@example.com", "deepai-wj15"), ("A.B+c@example.com", "a-b-c"),
                            ("_x_@example.com", "x"), ("김@example.com", "claude"), ("", "claude"),
                            ("a" * 60 + "@example.com", "a" * 40), ("a" * 39 + "_b@example.com", "a" * 39)):
            self.assertEqual(base_name(email, "claude"), name)

    def test_the_link_is_taken_once_it_is_whole(self):
        self.assertIsNone(find_link("claude", "visit:\n" + CLAUDE_LINK))
        self.assertEqual(find_link("claude", f"visit:\n{CLAUDE_LINK}\nPaste"), (CLAUDE_LINK, ""))
        self.assertIsNone(find_link("claude", "visit https://evil.test/ now"))
        colour = f"see https://help.test/x \n\x1b[94m{CODEX_LINK}\x1b[0m\n ONE-TIME0 "
        self.assertIsNone(find_link("codex", f"AAAA-BBBBB {CODEX_LINK}\n\x1b[94mABCD-123"))
        self.assertEqual(find_link("codex", colour), (CODEX_LINK, "ONE-TIME0"))
        self.assertEqual(find_link("codex", f"{CODEX_LINK}\n  \x1b[94mABCD-12345\x1b[0m\n"), (CODEX_LINK, "ABCD-12345"))


class RunnerTest(HttpTest):
    """The page, the server and the watcher together, with the stand-in CLIs."""

    def setUp(self):
        super().setUp()
        self.accounts = self.root / "accounts"
        self.accounts.mkdir()
        (self.root / "bin").mkdir()
        self.cli = self.root / "bin/cli"
        self.cli.write_text(textwrap.dedent(CLI))
        self.cli.chmod(0o755)
        self.lock = threading.Lock()
        for name, value in (("POLL", 0.05), ("ASK_AGAIN", 0.3), ("TICK", 0.02)):
            patch = mock.patch.object(runner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        # The readers have their own tests; here a read only has to bring a line to the page.
        read = mock.patch("quotalens.watcher.read_account", side_effect=lambda config, account: Reading(
            account.service, account.name, dt.datetime.now(dt.timezone.utc), (Window("primary", 5.0),)))
        self.read = read.start()
        self.addCleanup(read.stop)
        same = mock.patch.object(runner, "read_account", self.read)
        same.start()
        self.addCleanup(same.stop)
        email = mock.patch("quotalens.watcher.codex.email", return_value="home@example.com")
        email.start()
        self.addCleanup(email.stop)

    def new_runner(self, accounts=()):
        self.watcher = WatcherConfig(f"http://127.0.0.1:{self.server.server_address[1]}", "secret-token", 1800, accounts,
                                     str(self.accounts), str(self.cli), str(self.cli))
        return Runner(self.watcher, self.lock)

    def watch(self, accounts=()):
        self.runner = self.new_runner(accounts)
        thread = threading.Thread(target=self.runner.run)
        thread.start()

        def stop():
            self.runner.close()
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.addCleanup(stop)

    def until(self, check, what):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if found := check():
                return found
            time.sleep(0.02)
        self.fail(f"{what} did not happen; the job is {self.board.of(self.admin)}")

    def state(self, *states):
        def check():
            job = self.board.of(self.admin)
            return job if job is not None and job.state in states else None
        return self.until(check, f"state {states}")

    def paste(self, code):
        self.request("POST", "/accounts/code", self.admin, self.form(code=code))

    def staging(self):
        return [p.name for p in self.accounts.iterdir() if p.name.startswith(".")]

    def sign_in_claude(self, code):
        self.add("claude")
        self.state(OPEN)
        self.paste(code)
        return self.state(DONE, FAILED)

    def test_a_claude_account_shows_once_signed_in(self):
        self.watch()
        self.add("claude")
        self.assertEqual(self.state(OPEN).link, CLAUDE_LINK)
        self.paste("half")
        self.until(lambda: (j := self.board.of(self.admin)).state == OPEN and j.again, "asking again")
        self.assertEqual(list((self.accounts).glob("claude/*")), [])
        self.paste("deepai_wj15#ok")
        self.assertEqual(self.state(DONE, FAILED).account, "deepai-wj15")
        reading, = self.store.all()
        self.assertEqual((reading.key, reading.email), (("claude", "deepai-wj15"), "deepai_wj15@example.com"))
        home = self.accounts / "claude/deepai-wj15"
        self.assertEqual(home.stat().st_mode & 0o777, 0o700)
        self.assertTrue((home / ".credentials.json").is_file())
        self.until(lambda: not self.staging(), "the clean-up")

    def test_a_codex_account_shows_once_the_code_is_entered(self):
        self.watch()
        self.add("codex")
        job = self.state(OPEN)
        self.assertEqual((job.link, job.user_code), (CODEX_LINK, "ABCD-12345"))
        (self.root / "bin/entered").touch()
        self.assertEqual(self.state(DONE, FAILED).account, "home")
        self.assertEqual([r.key for r in self.store.all()], [("codex", "home")])

    def test_signing_in_again_replaces_the_sign_in_under_the_same_name(self):
        old = self.accounts / "claude/my-own-name"
        old.mkdir(parents=True)
        (old / ".credentials.json").write_text("old")
        self.store.put(Reading("claude", "my-own-name", WHEN, email="Work@example.com"))
        self.watch()
        self.assertEqual(self.sign_in_claude("work#ok").account, "my-own-name")
        self.assertIn("work@example.com", (old / ".credentials.json").read_text())
        self.assertEqual([p.name for p in (self.accounts / "claude").iterdir()], ["my-own-name"])
        self.assertEqual(len(self.store.all()), 1)

    def test_another_email_with_the_same_name_gets_a_number(self):
        self.store.put(Reading("claude", "a-b", WHEN, email="a_b@elsewhere.test"))
        taken = self.accounts / "claude/a-b-2"
        taken.mkdir(parents=True)
        (taken / ".credentials.json").write_text("{}")
        self.watch()
        self.assertEqual(self.sign_in_claude("a.b#ok").account, "a-b-3")
        self.assertEqual((taken / ".credentials.json").read_text(), "{}")

    def test_a_refused_code_changes_nothing(self):
        self.watch()
        with self.assertLogs("quotalens", "WARNING") as logs:
            job = self.sign_in_claude("someone#wrong")
        self.assertEqual((job.state, job.reason), (FAILED, "refused"))
        self.assertIn("wasn't accepted", "".join(logs.output))
        self.until(lambda: not self.staging(), "the clean-up")
        self.assertEqual(list(self.accounts.iterdir()), [])
        self.assertEqual(self.store.all(), [])

    def test_closing_the_window_ends_the_cli(self):
        self.watch()
        self.add("claude")
        self.state(OPEN)
        self.assertEqual(len(self.staging()), 1)
        self.request("POST", "/accounts/close", self.admin, self.form())
        self.until(lambda: not self.staging(), "the clean-up")
        self.until(lambda: not self.runner._tasks, "forgetting the job")

    def test_a_cli_that_cannot_start_or_prints_no_link(self):
        self.watch()
        with self.assertLogs("quotalens", "WARNING"), mock.patch.object(runner, "LINK_TIME", 0.2):
            self.cli.write_text("#!/bin/sh\necho https://evil.test/\nsleep 30\n")
            self.add("claude")
            self.assertEqual(self.state(DONE, FAILED).reason, "start")
            self.cli.chmod(0o644)
            self.add("claude")
            self.assertEqual(self.state(DONE, FAILED).reason, "start")
        self.until(lambda: not self.staging(), "the clean-up")

    def test_a_sign_in_runs_out(self):
        self.watch()
        with mock.patch.object(runner, "SIGN_IN_TIME", 0.5), self.assertLogs("quotalens", "WARNING"):
            self.add("claude")
            self.assertEqual(self.state(DONE, FAILED).reason, "expired")

    def test_a_fixed_list_of_accounts_is_left_alone(self):
        self.watch((Account("claude", "work"),))
        with self.assertLogs("quotalens", "WARNING"):
            self.add("claude")
            self.assertEqual(self.state(DONE, FAILED).reason, "listed")
        self.assertFalse((self.root / "bin/calls").exists())

    def sign_out(self, name):
        self.store.put(Reading("claude", name, WHEN))
        self.request("POST", "/accounts/sign-out", self.admin, {"token": "form-alice", "service": "claude", "account": name})
        return self.state(DONE, FAILED)

    def test_signing_out_removes_the_directory_and_the_line(self):
        for name in ("work", "other"):
            (self.accounts / "claude" / name).mkdir(parents=True)
            (self.accounts / "claude" / name / ".credentials.json").write_text("{}")
        self.watch()
        self.assertEqual(self.sign_out("work").state, DONE)
        self.assertEqual((self.root / "bin/calls").read_text(), "auth logout\n")
        self.assertEqual([p.name for p in (self.accounts / "claude").iterdir()], ["other"])
        self.assertEqual((self.staging(), self.store.all()), ([], []))
        self.assertEqual(self.sign_out("work").state, DONE)  # no directory any more: the line goes
        (self.root / "bin/logout-fails").touch()
        with self.assertLogs("quotalens", "WARNING"):
            self.assertEqual(self.sign_out("other").state, DONE)
        self.assertEqual(list((self.accounts / "claude").iterdir()), [])

    def test_a_linked_directory_is_not_followed(self):
        real = self.accounts / "claude/real"
        real.mkdir(parents=True)
        (real / ".credentials.json").write_text("{}")
        os.symlink(real, self.accounts / "claude/alias")
        self.store.put(Reading("claude", "alias", WHEN, email="x@example.com"))
        self.watch()
        with self.assertLogs("quotalens", "ERROR"):
            self.assertEqual(self.sign_out("alias").reason, "files")
            self.store.put(Reading("claude", "alias", dt.datetime.now(dt.timezone.utc), email="x@example.com"))
            self.assertEqual(self.sign_in_claude("x#ok").reason, "files")
        self.assertEqual((real / ".credentials.json").read_text(), "{}")

    def test_a_round_skips_an_account_signed_out_since_it_began(self):
        for name in ("a", "b"):
            (self.accounts / "claude" / name).mkdir(parents=True)
            (self.accounts / "claude" / name / ".credentials.json").write_text("{}")
        self.watch()

        def first(config, account):
            (self.accounts / "claude/b/.credentials.json").unlink()
            self.assertTrue(self.lock.locked())
            return Reading(account.service, account.name, WHEN)
        self.read.side_effect = first
        self.assertEqual(run_once(self.watcher, lock=self.lock), 1)
        self.assertEqual([r.account for r in self.store.all()], ["a"])

    def test_a_server_that_comes_back_gets_what_it_missed(self):
        self.watch()
        self.add("claude")
        self.state(OPEN)
        real = runner.urllib.request.urlopen
        with self.assertLogs("quotalens.watcher.runner", "INFO") as logs:
            with mock.patch.object(runner.urllib.request, "urlopen", side_effect=OSError("down")):
                self.until(lambda: any("could not ask" in line for line in logs.output), "noticing")
                self.runner._report(Update(self.board.of(self.admin).id, OPEN, again=True))
                time.sleep(0.1)
            self.assertIs(runner.urllib.request.urlopen, real)
            self.until(lambda: self.board.of(self.admin).again, "the update")
            self.until(lambda: any("answers about account jobs again" in line for line in logs.output), "the log line")
        self.assertEqual(sum("could not ask" in line for line in logs.output), 1)

    def test_leftovers_of_a_killed_watcher_are_removed(self):
        (self.accounts / ".quotalens-x/old").mkdir(parents=True)
        (self.accounts / ".cache").mkdir()
        self.watch()
        self.until(lambda: self.staging() == [".cache"], "the clean-up")

    def test_a_sign_in_moved_away_by_a_killed_watcher_goes_back(self):
        for name, there in (("only", False), ("both", True)):
            old = self.accounts / f".quotalens-replaced-{name}/claude" / name
            old.mkdir(parents=True)
            (old / ".credentials.json").write_text("old")
            if there:
                (self.accounts / "claude" / name).mkdir(parents=True)
                (self.accounts / "claude" / name / ".credentials.json").write_text("new")
        with self.assertLogs("quotalens.watcher.runner", "WARNING"):
            self.watch()
            self.until(lambda: not self.staging(), "the clean-up")
        self.assertEqual((self.accounts / "claude/only/.credentials.json").read_text(), "old")
        self.assertEqual((self.accounts / "claude/both/.credentials.json").read_text(), "new")

    def test_putting_a_sign_in_back_does_not_follow_a_link(self):
        old = self.accounts / ".quotalens-replaced-x/claude/work"
        old.mkdir(parents=True)
        (self.root / "elsewhere").mkdir()
        os.symlink(self.root / "elsewhere", self.accounts / "claude")
        with self.assertLogs("quotalens.watcher.runner", "ERROR"):
            self.new_runner()._clean()
        self.assertEqual(list((self.root / "elsewhere").iterdir()), [])
        self.assertTrue(old.is_dir())

    def test_a_sign_out_without_room_to_work_changes_nothing(self):
        home = self.accounts / "claude/work"
        home.mkdir(parents=True)
        one = self.new_runner()
        with mock.patch.object(runner.tempfile, "mkdtemp", side_effect=OSError("full")), self.assertLogs("quotalens", "ERROR"):
            with self.assertRaises(runner.Failed):
                one._sign_out(Order("j", SIGN_OUT, "claude", "work"))
        self.assertFalse((self.root / "bin/calls").exists())  # the CLI's logout would have deleted the sign-in

    def test_a_stopping_watcher_starts_nothing(self):
        one = self.new_runner()

        def exchange():
            one.close()
            return [Order("j", SIGN_OUT, "claude", "work")]
        with mock.patch.object(one, "_exchange", exchange):
            one.run()
        self.assertEqual(one._tasks, {})

    def test_a_server_that_turned_page_sign_in_off_ends_the_jobs(self):
        self.watch()
        self.add("codex")
        self.state(OPEN)
        gone = runner.urllib.error.HTTPError("", 404, "not found", {}, None)
        self.addCleanup(gone.close)
        with mock.patch.object(self.runner, "_exchange", side_effect=gone):
            self.until(lambda: not self.staging(), "the end of the sign-in")

    def test_closing_ends_a_cli_that_closed_its_output(self):
        self.cli.write_text(f"#!/bin/sh\necho '{CLAUDE_LINK} '\nexec sleep 60 >&- 2>&-\n")
        self.watch()
        self.add("claude")
        self.state(OPEN)
        time.sleep(0.2)
        started = time.monotonic()
        self.request("POST", "/accounts/close", self.admin, self.form())
        self.until(lambda: not self.staging(), "the clean-up")
        self.assertLess(time.monotonic() - started, 3)

    def test_a_sign_in_that_cannot_take_its_place_leaves_the_old_one(self):
        old = self.accounts / "claude/work"
        old.mkdir(parents=True)
        (old / ".credentials.json").write_text("old")
        self.store.put(Reading("claude", "work", WHEN, email="work@example.com"))
        self.watch()
        real = os.rename

        def rename(source, target):
            if Path(target) == old and Path(source).parent == self.accounts:  # the new sign-in
                raise OSError("no")
            real(source, target)
        with mock.patch.object(runner.os, "rename", rename), self.assertLogs("quotalens", "WARNING"):
            self.assertEqual(self.sign_in_claude("work#ok").reason, "files")
            self.until(lambda: not self.staging(), "the clean-up")
        self.assertEqual((old / ".credentials.json").read_text(), "old")

    def test_a_restarted_watcher_finds_the_sign_in_it_finished(self):
        (self.root / "bin/entered").touch()
        order = Order("the-job", SIGN_IN, "codex")
        for _ in range(2):  # the second one never heard that the first was done
            one = self.new_runner()
            one._apply([order])
            one._tasks[order.id].thread.join(10)
            self.assertEqual(one._updates[-1], Update(order.id, DONE, account="home"))
        self.assertEqual((self.root / "bin/calls").read_text(), "login --device-auth\n")
        self.assertEqual([p.name for p in (self.accounts / "codex").iterdir()], ["home"])

    def test_two_sign_ins_of_one_email_end_under_one_name(self):
        (self.root / "bin/entered").touch()
        one = self.new_runner()
        for job in ("a", "b"):  # both from before the page knew the account
            one._apply([Order(job, SIGN_IN, "codex")])
            one._tasks[job].thread.join(10)
            self.assertEqual(one._updates[-1], Update(job, DONE, account="home"))

    def test_a_code_for_the_watcher_before_is_not_used(self):
        one = self.new_runner()
        order = Order("the-job", SIGN_IN, "claude", code="old#ok")
        one._apply([order])
        self.until(lambda: one._updates, "the link")
        self.assertEqual([u.link for u in one._updates], [CLAUDE_LINK])
        self.assertTrue(one._tasks[order.id].codes.empty())
        one._apply([order])  # now it is for this link
        one._tasks[order.id].thread.join(10)
        self.assertEqual(one._updates[1:], [Update(order.id, OPEN, taken=True), Update(order.id, DONE, account="old")])

    def test_a_job_closed_while_it_waits_for_the_lock_changes_nothing(self):
        self.watch()
        self.add("claude")
        self.state(OPEN)
        with self.lock:
            with mock.patch.object(self.runner, "_keep", side_effect=self.runner._keep) as keep:
                self.paste("late#ok")
                self.until(lambda: keep.called, "the end of the sign-in")
            self.request("POST", "/accounts/close", self.admin, self.form())
            self.until(lambda: all(t.closed.is_set() for t in self.runner._tasks.values()), "closing")
        self.until(lambda: not self.staging(), "the clean-up")
        self.assertFalse((self.accounts / "claude").exists())
        self.assertEqual(self.store.all(), [])

    def test_an_account_without_an_email_is_not_kept(self):
        self.watch()
        with mock.patch("quotalens.watcher.claude.email", return_value="") as email, self.assertLogs("quotalens", "WARNING"):
            self.assertEqual(self.sign_in_claude("work#ok").reason, "email")
        self.assertEqual(email.call_count, 2)
        self.until(lambda: not self.staging(), "the clean-up")
        self.assertFalse((self.accounts / "claude").exists())

    def test_the_first_reading_is_sent_until_it_arrives(self):
        self.watch()
        real, tries = runner.send, []

        def send(config, reading):
            tries.append(reading)
            if len(tries) < 3:
                raise OSError("down")
            real(config, reading)
        with mock.patch.object(runner, "SEND_AGAIN", (0.01, 0.01)), self.assertLogs("quotalens", "WARNING"):
            with mock.patch.object(runner, "send", send):
                self.assertEqual(self.sign_in_claude("work#ok").state, DONE)
            self.assertEqual([r.key for r in self.store.all()], [("claude", "work")])
            with mock.patch.object(runner, "send", side_effect=OSError("down")):
                self.assertEqual(self.sign_in_claude("other#ok").reason, "late")
        self.assertTrue((self.accounts / "claude/other/.credentials.json").is_file())

    def test_a_pasted_code_stays_out_of_the_log(self):
        self.cli.write_text(self.cli.read_text().replace("\"Couldn't log in: That code wasn't accepted.\"", '"bad code", line.strip(), "for", name'))
        self.watch()
        with self.assertLogs("quotalens", "DEBUG") as logs:
            self.assertEqual(self.sign_in_claude("half-one#half-two").reason, "refused")
        self.assertIn("bad code [code] for [code]", "".join(logs.output))
        self.assertNotIn("half-", "".join(logs.output))

    def test_a_logout_leaves_no_process(self):
        home = self.accounts / "claude/work"
        home.mkdir(parents=True)
        (home / ".credentials.json").write_text("{}")
        self.cli.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {self.root}/child\n")
        self.watch()
        self.assertEqual(self.sign_out("work").state, DONE)
        stat = Path(f"/proc/{(self.root / 'child').read_text().strip()}/stat")
        if Path("/proc/self").exists():
            self.until(lambda: not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z", "its end")

    def test_a_server_without_page_sign_in_is_said_once(self):
        gone = runner.urllib.error.HTTPError("", 404, "not found", {}, None)
        self.addCleanup(gone.close)
        with self.assertLogs("quotalens.watcher.runner", "INFO") as logs:
            with mock.patch.object(Runner, "_exchange", side_effect=gone) as exchange:
                self.watch()
                self.until(lambda: exchange.call_count > 2, "asking")
                self.runner.close()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("sign-in to its page is off", logs.output[0])


if __name__ == "__main__":
    unittest.main()

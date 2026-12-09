import contextlib
import dataclasses
import datetime as dt
import io
import json
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from quotalens.reading import Reading, Window
from quotalens.server import notify
from quotalens.server.__main__ import main
from quotalens.server.alerts import EVERY, Alerts, State, groups, look
from quotalens.server.config import Config
from quotalens.server.notify import BAD, WARN, Group, Line
from quotalens.store import Store

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 8, 3, tzinfo=UTC)
INTERVAL = 1800
HOUR = dt.timedelta(hours=1)
DAY = dt.timedelta(days=1)
RESET = NOW + 3 * DAY


def read(percent, at=NOW, resets_at=RESET, name="weekly", account="work", **more):
    return Reading("claude", account, at, (Window(name, percent, resets_at),), **more)


def kinds(events):
    return [e.kind for e in events]


class LookTest(unittest.TestCase):
    """What is told: each case goes through readings one after another."""

    def follow(self, *steps, since=NOW - DAY):
        """The kinds told at each step, a step being the time and the readings then."""
        state, told = State(), []
        for now, readings in steps:
            events, state = look(readings, state, now, since, INTERVAL)
            state = State.from_json(json.loads(json.dumps(state.to_json())))  # as after a restart
            told.append(kinds(events))
        return told

    def test_a_window_is_told_at_90_and_at_100_once_each(self):
        steps = [(NOW + n * HOUR / 2, [read(p, NOW + n * HOUR / 2)]) for n, p in enumerate((50, 89.9, 90, 95, 99.9, 100, 104, 100))]
        self.assertEqual(self.follow(*steps), [[], [], ["near"], [], [], ["full"], [], []])

    def test_a_window_first_seen_full_is_told_once(self):
        self.assertEqual(self.follow((NOW, [read(100)]), (NOW + HOUR / 2, [read(100, NOW + HOUR / 2)])), [["full"], []])

    def test_a_reset_is_told_only_after_the_window_was(self):
        later = RESET + HOUR / 4
        new = RESET + 7 * DAY
        self.assertEqual(self.follow((NOW, [read(92)]), (later, [read(2, later, new)]), (later + HOUR / 2, [read(3, later + HOUR / 2, new)])),
                         [["near"], ["reset"], []])
        self.assertEqual(self.follow((NOW, [read(80)]), (later, [read(2, later, new)])), [[], []])

    def test_the_next_period_is_told_anew(self):
        later = RESET + DAY
        new = RESET + 7 * DAY
        self.assertEqual(self.follow((NOW, [read(100)]), (later, [read(93, later, new)])), [["full"], ["near"]])

    def test_a_small_drop_or_a_shifted_time_is_no_reset(self):
        steps = [(NOW, [read(91)]), (NOW + HOUR / 2, [read(88, NOW + HOUR / 2, RESET + HOUR / 2)]), (NOW + HOUR, [read(92, NOW + HOUR, RESET)])]
        self.assertEqual(self.follow(*steps), [["near"], [], []])

    def test_numbers_from_before_a_passed_reset_say_nothing(self):
        failed = read(95, NOW, NOW + HOUR, error="down", tried_at=NOW + HOUR, failures=2)
        self.assertEqual(self.follow((NOW + 2 * HOUR, [failed])), [["failing"]])
        self.assertEqual(self.follow((NOW, [read(95, NOW, NOW + HOUR)]), (NOW + HOUR, [read(95, NOW, NOW + HOUR)])), [["near"], []])

    def test_a_window_without_a_reset_time(self):
        steps = [(NOW + n * HOUR / 2, [read(p, NOW + n * HOUR / 2, None)]) for n, p in enumerate((91, 92, 5, 90))]
        self.assertEqual(self.follow(*steps), [["near"], [], ["reset"], ["near"]])

    def test_a_window_gone_from_the_report_is_reset_once_its_time_has_passed(self):
        both = Reading("claude", "work", NOW, (Window("five_hour", 100, NOW + HOUR), Window("weekly", 20, RESET)))
        steps = [(NOW, [both]), (NOW + HOUR / 2, [read(20, NOW + HOUR / 2)]), (NOW + 2 * HOUR, [read(20, NOW + 2 * HOUR)]),
                 (NOW + 3 * HOUR, [read(20, NOW + 3 * HOUR)])]
        self.assertEqual(self.follow(*steps), [["full"], [], ["reset"], []])

    def test_another_account_under_the_same_name_starts_anew(self):
        steps = [(NOW, [read(95, email="a@example.com")]), (NOW + HOUR, [read(3, NOW + HOUR, email="b@example.com")]),
                 (NOW + 2 * HOUR, [read(95, NOW + 2 * HOUR, email="b@example.com")])]
        self.assertEqual(self.follow(*steps), [["near"], [], ["near"]])
        ends = NOW + DAY
        steps = [(NOW, [read(1, NOW - HOUR, email="a@example.com", error="down", tried_at=NOW, failures=2, login_expires_at=ends)]),
                 (NOW + HOUR, [read(1, NOW + HOUR, email="b@example.com", login_expires_at=ends)])]
        self.assertEqual(self.follow(*steps), [["ending", "failing"], ["ending"]])

    def test_an_account_signed_out_is_forgotten_without_a_word(self):
        other = read(1, account="other")
        failing = read(95, NOW - 2 * HOUR, error="down", tried_at=NOW, login_expires_at=NOW + DAY, failures=2)
        self.assertEqual(self.follow((NOW, [failing, other]), (NOW, [other]), (NOW, [])), [["near", "ending", "failing"], [], []])

    def test_an_account_back_within_the_hour_is_told_nothing_twice(self):
        minute = dt.timedelta(minutes=1)

        def back(after, percent=95, email="a@example.com", **more):
            steps = [(NOW, [read(95, email="a@example.com")]), (NOW + 5 * minute, []), (NOW + 10 * minute, [])]
            return self.follow(*steps, (NOW + after, [read(percent, NOW + after, email=email, **more)]))[-1]

        self.assertEqual(back(15 * minute), [])
        self.assertEqual(back(15 * minute, email=""), [])
        self.assertEqual(back(15 * minute, 100), ["full"])
        self.assertEqual(back(15 * minute, email="b@example.com"), ["near"])
        self.assertEqual(back(66 * minute), ["near"])
        # It was back in time, and the look came after that.
        told = State()
        for now, readings, expected in ((NOW, [read(95)], ["near"]), (NOW + 5 * minute, [], []), (NOW + 65 * minute, [read(95, NOW + 63 * minute)], [])):
            events, told = look(readings, told, now, NOW, INTERVAL)
            self.assertEqual(kinds(events), expected)
        # Its first read fails: that says nothing about the window.
        failed = Reading("claude", "work", NOW + 15 * minute, error="down", failures=1)
        steps = [(NOW, [read(95, NOW, NOW + 6 * minute)]), (NOW + 5 * minute, []), (failed.read_at, [failed]), (NOW + HOUR, [read(3, NOW + HOUR, RESET)])]
        self.assertEqual(self.follow(*steps), [["near"], [], [], ["reset"]])
        # A file from the first 0.1.0 images does not say when an account went.
        told = look([read(95)], State(), NOW, NOW, INTERVAL)[1].to_json()
        del told["accounts"]["claude/work"]["gone_at"]
        self.assertEqual(look([read(96)], State.from_json(told), NOW, NOW, INTERVAL)[0], [])

    def test_a_reset_that_moves_the_next_one_by_less_than_an_hour(self):
        later, soon = NOW + HOUR / 2, dt.timedelta(minutes=50)
        # A reset pass used 50 minutes into the window.
        self.assertEqual(self.follow((NOW, [read(95)]), (later, [read(80, later, RESET + soon)])), [["near"], ["reset"]])
        self.assertEqual(self.follow((NOW, [read(100)]), (later, [read(92, later, RESET + soon)])), [["full"], ["near"]])
        # The time it was told with has passed.
        self.assertEqual(self.follow((NOW, [read(91, NOW, NOW + HOUR / 4)]), (later, [read(88, later, NOW + HOUR)])), [["near"], ["reset"]])

    def test_a_report_without_any_window_is_a_reset_once_the_time_has_passed(self):
        soon, later = NOW + HOUR / 2, NOW + 2 * HOUR
        steps = [(NOW, [read(95, NOW, NOW + HOUR)]), (soon, [Reading("claude", "work", soon)]), (later, [Reading("claude", "work", later)]),
                 (later + HOUR, [Reading("claude", "work", later + HOUR)])]
        self.assertEqual(self.follow(*steps), [["near"], [], ["reset"], []])

    def test_a_sign_in_is_told_before_it_ends_and_when_it_has(self):
        ends = NOW + 4 * DAY
        steps = [(now, [read(1, now, now + DAY, login_expires_at=ends)]) for now in (NOW, NOW + DAY, NOW + 2 * DAY)]
        steps += [(now, [read(1, now, now + DAY, login_expires_at=ends)]) for now in (ends, ends + HOUR)]
        steps += [(ends + DAY, [read(1, ends + DAY, ends + 2 * DAY, login_expires_at=ends + 30 * DAY)])]
        steps += [(ends + 28 * DAY, [read(1, ends + 28 * DAY, ends + 29 * DAY, login_expires_at=ends + 30 * DAY)])]
        self.assertEqual(self.follow(*steps), [[], ["ending"], [], ["ended"], [], [], ["ending"]])

    def test_a_failure_is_told_at_the_second_try_and_its_end(self):
        good = read(5, NOW)
        tried = [dataclasses.replace(good, error="down", tried_at=NOW + n * HOUR / 2, failures=n) for n in (1, 2, 3)]
        steps = [(NOW, [good])] + [(r.tried_at, [r]) for r in tried] + [(NOW + 2 * HOUR, [read(6, NOW + 2 * HOUR)])]
        self.assertEqual(self.follow(*steps), [[], [], ["failing"], [], ["readable"]])
        one = [(NOW, [good]), (NOW + HOUR / 2, [tried[0]]), (NOW + HOUR, [read(6, NOW + HOUR)])]
        self.assertEqual(self.follow(*one), [[], [], []])
        # The first try after a long break is one try.
        late = dataclasses.replace(good, error="down", tried_at=NOW + 9 * HOUR, failures=1)
        self.assertEqual(self.follow((late.tried_at, [late])), [[]])
        never = [Reading("codex", "home", NOW, error="not signed in", tried_at=NOW + n * HOUR / 2, failures=n + 1) for n in (0, 1)]
        self.assertEqual(self.follow(*((r.last_at, [r]) for r in never)), [[], ["failing"]])

    def test_a_sign_in_that_ended_is_not_told_as_a_failure_too(self):
        r = read(5, NOW - 2 * HOUR, error="signed out", tried_at=NOW, login_expires_at=NOW - HOUR, failures=4)
        self.assertEqual(self.follow((NOW, [r])), [["ended"]])

    def test_readings_that_stop_and_start_again(self):
        quiet = NOW + HOUR + dt.timedelta(minutes=6)
        steps = [(NOW + HOUR, [read(1)]), (quiet, [read(1)]), (quiet + HOUR, [read(1)]), (quiet + 2 * HOUR, [read(1, quiet + 2 * HOUR)])]
        self.assertEqual(self.follow(*steps), [[], ["quiet"], [], ["back"]])
        # The server itself was down: it waits as long again, and does not take its own start for a reading.
        self.assertEqual(self.follow((quiet, [read(1)]), (quiet + HOUR, [read(1)]), since=quiet), [[], []])
        self.assertEqual(self.follow((quiet, [read(1)]), (quiet + HOUR + HOUR / 4, [read(1)]), since=quiet), [[], ["quiet"]])
        limit = NOW + dt.timedelta(minutes=65)
        self.assertEqual(self.follow((limit - dt.timedelta(seconds=1), [read(1)]), (limit, [read(1)])), [[], ["quiet"]])
        told = look([read(1)], State(quiet=True), quiet, quiet, INTERVAL)
        self.assertEqual((kinds(told[0]), told[1].quiet), ([], True))
        self.assertEqual(self.follow((NOW, [])), [[]])


class WordsTest(unittest.TestCase):
    def lines(self, readings, tags=None, lang="en", zone=None, state=State(), now=NOW):
        events, _ = look(readings, state, now, NOW - DAY, INTERVAL)
        return [(g.title, [(line.name, line.text, line.details) for line in g.lines])
                for g in groups(events, readings, tags or {}, now, zone, lang)]

    def test_each_kind_names_the_account_as_the_page_does(self):
        codex = Reading("codex", "home", NOW - 2 * HOUR, (Window("primary", 93.7, RESET, 10080),), email="me@example.com",
                        error="refresh token\nof me@example.com revoked " + "x" * 200, tried_at=NOW, failures=3)
        claude = read(100, email="me@example.com", login_expires_at=NOW + DAY)
        shown = self.lines([claude, codex], {("claude", "work"): "dev team"})
        self.assertEqual([title for title, _ in shown], ["Limit reached", "Near a limit", "Sign-in ending", "Cannot be read"])
        self.assertEqual(shown[0][1], [("me", "(Claude, dev team)", ("Weekly 100% used", "Dec 11 03:00 (resets in 3d 0h)"))])
        self.assertEqual(shown[1][1], [("me", "(Codex)", ("Weekly 93% used", "Dec 11 03:00 (resets in 3d 0h)"))])
        self.assertEqual(shown[2][1], [("me", "(Claude, dev team)", ("sign-in ends in 1d 0h", "Dec 09 03:00"))])
        (_, text, (ago, reason)), = shown[3][1]
        self.assertEqual((text, ago), ("(Codex)", "not read for 2h 00m"))
        self.assertTrue(reason.startswith("refresh token of [email] revoked xxx"), reason)
        self.assertTrue(reason.endswith("x…"))
        self.assertLess(len(reason), 200)

    def test_in_korean_and_in_the_pages_zone(self):
        shown = self.lines([read(90)], lang="ko", zone=ZoneInfo("Asia/Seoul"))
        self.assertEqual(shown, [("한도에 가까움", [("work", "(Claude)", ("주간 90% 사용", "12월 11일 12:00 (3일 0시간 뒤 리셋)"))])])

    def test_a_reset_says_how_much_is_used_when_that_is_known(self):
        both = [Reading("claude", "work", NOW, (Window("five_hour", 100, NOW + HOUR), Window("weekly", 95, RESET)))]
        _, state = look(both, State(), NOW, NOW - DAY, INTERVAL)
        later = NOW + 2 * HOUR
        self.assertEqual(self.lines([read(4, later)], state=state, now=later),
                         [("Limit reset", [("work", "(Claude)", ("Weekly 4% used", "5-hour"))])])

    def test_one_account_full_in_two_windows_is_named_once(self):
        both = Reading("claude", "work", NOW, (Window("five_hour", 100, NOW + HOUR), Window("weekly", 100, RESET)))
        other = read(100, account="home")
        self.assertEqual(self.lines([both, other]), [("Limit reached", [
            ("work", "(Claude)", ("5-hour 100% used", "04:00 (resets in 1h 00m)", "Weekly 100% used", "Dec 11 03:00 (resets in 3d 0h)")),
            ("home", "(Claude)", ("Weekly 100% used", "Dec 11 03:00 (resets in 3d 0h)"))])])

    def test_an_account_never_read_and_readings_that_stopped(self):
        never = Reading("codex", "home", NOW - 2 * HOUR, error="not signed in", tried_at=NOW, failures=4)
        self.assertEqual(self.lines([never]), [("Cannot be read", [("home", "(Codex)", ("not read yet", "not signed in"))])])
        self.assertEqual(self.lines([read(1, NOW - 2 * HOUR)]),
                         [("No readings coming in", [("", "No reading has come in for 2h 00m. Check that the watcher is running.", ())])])

    def test_every_word_is_there_in_korean(self):
        from quotalens.server.alerts import KINDS
        from quotalens.server.i18n import KO
        for title, _ in KINDS.values():
            self.assertIn(title, KO)
        source = Path(notify.__file__).read_text() + Path(notify.__file__).with_name("alerts.py").read_text()
        for text in re.findall(r"""tr\(lang, (?:"([^"]+)"|'([^']+)')""", source):
            self.assertIn(text[0] or text[1], KO)


class MessageTest(unittest.TestCase):
    def test_discord_shows_names_as_they_are_and_mentions_nobody(self):
        group = Group("Near a limit", BAD, (Line("my_work*", "(Claude, @everyone <@1> https://x.example [a](b) :tada:) resets 09:00"),))
        message = notify.discord([group], "https://page.example/(q)", "en")
        self.assertEqual(message["allowed_mentions"], {"parse": []})
        self.assertEqual(message["embeds"][0]["description"],
                         "**my\\_work\\*** (Claude, \\@everyone \\<\\@1\\> https\\://x.example \\[a\\](b) \\:tada\\:) resets 09:00\n"
                         "[Open the page](https://page.example/(q%29)")
        self.assertNotIn("Open", json.dumps(notify.discord([group], "", "en")))

    def test_teams_gets_a_card_with_plain_text_runs(self):
        message = notify.teams([Group("한도 도달", BAD, (Line("my_work*", "(Claude) **x**"), Line("", "y")))], "https://page.example", "ko")
        card = message["attachments"][0]["content"]
        self.assertEqual((message["type"], card["type"], card["version"]), ("message", "AdaptiveCard", "1.4"))
        self.assertEqual([b["type"] for b in card["body"]], ["TextBlock", "TextBlock", "RichTextBlock", "RichTextBlock"])
        self.assertEqual([run["text"] for run in card["body"][2]["inlines"]], ["my_work* ", "(Claude) **x**"])
        self.assertEqual(card["actions"], [{"type": "Action.OpenUrl", "title": "페이지 열기", "url": "https://page.example"}])

    def test_an_account_takes_a_line_for_each_detail_and_a_gap_after_it(self):
        lines = (Line("wj02", "(Claude, lab)", ("Weekly 100% used", "Dec 09 00:00 (resets in 7h 51m)")),
                 Line("wj05", "(Codex)", ("5-hour 100% used",)), Line("", "and 1 more"))
        body = notify.teams([Group("Limit reached", BAD, lines)], "", "en")["attachments"][0]["content"]["body"]
        self.assertEqual([([run["text"] for run in b["inlines"]], b["spacing"]) for b in body[2:]], [
            (["wj02 ", "(Claude, lab)"], "Small"), (["Weekly 100% used"], "None"), (["Dec 09 00:00 (resets in 7h 51m)"], "None"),
            (["wj05 ", "(Codex)"], "Medium"), (["5-hour 100% used"], "None"), (["and 1 more"], "Medium")])
        description = notify.discord([Group("Limit reached", BAD, lines)], "", "en")["embeds"][0]["description"]
        self.assertEqual(description, "**wj02** (Claude, lab)\nWeekly 100% used\nDec 09 00:00 (resets in 7h 51m)\n\n"
                                      "**wj05** (Codex)\n5-hour 100% used\n\nand 1 more")

    def test_a_detail_that_starts_like_a_list_stays_text_in_discord(self):
        line = Line("work", "(Claude)", ("not read for 2h 00m", "- timeout", "+ retry", "1. first", "2) second", "-1% used"))
        description = notify.discord([Group("Cannot be read", BAD, (line,))], "", "en")["embeds"][0]["description"]
        self.assertEqual(description.split("\n")[1:], ["not read for 2h 00m", "\\- timeout", "\\+ retry", "1\\. first", "2\\) second", "-1% used"])

    def test_a_long_message_is_cut_to_what_the_service_takes(self):
        long = [Group(f"Title {n}", BAD, tuple(Line("가_" * 40, "나*" * 120) for _ in range(60))) for n in range(9)]
        embeds = notify.discord(long, "https://page.example", "en")["embeds"]
        self.assertLessEqual(sum(len(e["title"]) + len(e["description"]) for e in embeds), 6000)
        for e in embeds:
            self.assertTrue(e["description"].removesuffix("\n[Open the page](https://page.example)").endswith(
                f"and {60 - e['description'].count('나') // 120} more"))
        card = notify.teams(long, "https://page.example", "en")
        self.assertLessEqual(len(json.dumps(card, ensure_ascii=False).encode()), 28 * 1024)
        def lines(count):
            return [Group("Title", BAD, tuple(Line(f"account-{n}", "(Claude)", ("Weekly 95% used", "Dec 11 03:00 (resets in 3d 0h)"))
                                              for n in range(count)))]

        for build in (notify.discord, notify.teams):
            text = json.dumps(build(lines(30), "", "en"))
            self.assertIn("account-29", text)
            self.assertNotIn("more", text)
        # As many as fit, not a round number: what is left is less than one more account's lines.
        description = notify.discord(lines(500), "", "en")["embeds"][0]["description"]
        account = len("\n\n**account-100** (Claude)\nWeekly 95% used\nDec 11 03:00 (resets in 3d 0h)")
        self.assertTrue(4096 - account < len(description) <= 4096, len(description))
        self.assertTrue(description.endswith(f"\nand {500 - description.count('account-')} more"))

    def test_room_that_long_lines_leave_goes_to_short_ones(self):
        groups = [Group("Near", WARN, tuple(Line(f"near-{n}", "95%") for n in range(400))),
                  Group("Failing", BAD, tuple(Line(f"failing-{n}", "x" * 160) for n in range(400)))]
        near, failing = (e["description"] for e in notify.discord(groups, "", "en")["embeds"])
        self.assertGreater(near.count("near-"), 2 * failing.count("failing-"))
        self.assertGreater(failing.count("failing-"), 10)
        self.assertTrue(6000 - 180 < len(near + failing) + len("NearFailing") <= 6000)
        for text, word in ((near, "near-"), (failing, "failing-")):
            self.assertTrue(text.endswith(f"\nand {400 - text.count(word)} more"), text[-40:])

    def test_an_address_that_is_too_long_is_left_out(self):
        group = [Group("Title", BAD, (Line("work", "x"),))]
        for build in (notify.discord, notify.teams):
            self.assertIn("Open the page", json.dumps(build(group, "https://page.example/" + "x" * 1000, "en")))
            for tail in ("x" * 4100, ")" * 1900 + "x" * 28000):
                self.assertNotIn("Open the page", json.dumps(build(group, "https://page.example/" + tail, "en")))
        self.assertNotIn("Open", json.dumps(notify.discord(group, "https://page.example/" + ")" * 1900, "en")))  # three characters each there


class Receiver:
    """A webhook on this machine that answers with `status` and keeps what it took."""

    def __init__(self, status=204):
        self.status, self.taken, receiver = status, [], self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                receiver.taken.append((self.path, self.headers["User-Agent"], self.headers["Content-Type"], body))
                self.send_response(receiver.status)
                if receiver.status in (302, 307):
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/hooks/secret-part"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PostTest(unittest.TestCase):
    def setUp(self):
        self.receiver = Receiver()
        self.addCleanup(self.receiver.close)

    def test_a_message_is_posted_as_json(self):
        for status in (200, 202, 204):
            self.receiver.status = status
            self.assertEqual(notify.post(self.receiver.url, {"a": "한"}), "")
        path, agent, kind, body = self.receiver.taken[0]
        self.assertEqual((path, kind, body), ("/hooks/secret-part", "application/json", {"a": "한"}))
        self.assertTrue(agent.startswith("quotalens/"))

    def test_a_failure_is_named_without_the_address(self):
        for status in (302, 307, 400, 404, 429, 500):
            self.receiver.status = status
            self.assertEqual(notify.post(self.receiver.url, {}), f"HTTP {status}")
        self.assertEqual(len(self.receiver.taken), 6)  # no redirect was followed
        for url in ("http://127.0.0.1:1/secret-part", "http://no-such-host.invalid/secret-part", "http://127.0.0.1:99999/secret-part",
                    "secret-part", "http://127.0.0.1/secret part"):
            why = notify.post(url, {})
            self.assertTrue(why, url)
            self.assertNotIn("secret", why)


class AlertsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "readings.json"
        self.store = Store(self.path)
        self.now, self.awake, self.sent, self.answer = NOW, 0.0, [], {}
        self.config = Config("127.0.0.1", 0, str(self.path), "", None, discord_webhook="https://d.example/secret-d",
                             teams_webhook="https://t.example/secret-t")

    def post(self, webhook, message):
        name = "discord" if webhook.endswith("-d") else "teams"
        if not self.answer.get(name):
            self.sent.append((name, message))
        return self.answer.get(name, "")

    def alerts(self, config=None):
        return Alerts(config or self.config, self.store, lambda: self.now, self.post, lambda: self.awake)

    def after(self, minutes, asleep=False):
        self.now += dt.timedelta(minutes=minutes)
        self.awake += 0 if asleep else 60 * minutes

    def test_each_channel_is_told_once_across_restarts(self):
        self.store.put(read(95))
        with self.assertLogs("quotalens.server.alerts", "INFO") as logs:
            alerts = self.alerts()
            alerts.check()
            alerts.check()
            self.alerts().check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams"])
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn("secret", "".join(logs.output))

    def test_a_channel_that_fails_is_told_later_and_the_other_is_not_told_twice(self):
        self.store.put(read(95))
        self.answer = {"teams": "HTTP 500"}
        with self.assertLogs("quotalens.server.alerts", "INFO") as logs:
            alerts = self.alerts()
            alerts.check()
            alerts.check()
            self.answer = {}
            alerts.check()
            alerts.check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams"])
        self.assertEqual(sum("did not take" in line for line in logs.output), 1)  # not once for every try

    def test_nothing_is_sent_or_written_when_there_is_no_news(self):
        self.store.put(read(50))
        self.alerts().check()
        self.assertEqual(self.sent, [])
        self.assertFalse(self.path.with_suffix(".alerts.json").exists())

    def test_a_broken_file_is_set_aside(self):
        file = self.path.with_suffix(".alerts.json")
        self.store.put(read(95))
        self.alerts().check()
        key = next(iter(json.loads(file.read_text())["channels"]))
        for broken in ("{", "[]", '{"format": 2}', '{"format": 1, "channels": []}', '{"format": 1, "channels": {"KEY": {"accounts": 1}}}',
                       '{"format": 1, "channels": {"KEY": {"accounts": {"x": {}}, "quiet": false}}}', "[" * 100_000):
            file.write_text(broken.replace("KEY", key))
            self.sent.clear()
            with self.assertLogs("quotalens.server.alerts", "WARNING"):
                alerts = self.alerts()
            alerts.check()
            self.assertEqual(len(self.sent), 2, broken)
            self.alerts()  # what was written since can be read
        self.assertEqual(len(list(file.parent.glob("*.bad-*"))), 7)

    def test_a_broken_file_that_cannot_be_moved_does_not_stop_the_server(self):
        self.path.with_suffix(".alerts.json").write_text("{")
        with mock.patch("quotalens.server.alerts.set_aside", side_effect=PermissionError), self.assertLogs("quotalens.server.alerts", "WARNING"):
            self.alerts()

    def test_a_disk_that_is_full_does_not_repeat_a_message(self):
        self.store.put(read(95))
        alerts = self.alerts()
        with mock.patch("quotalens.server.alerts.replace_file", side_effect=OSError("full")), \
                self.assertLogs("quotalens.server.alerts", "ERROR") as logs:
            alerts.check()
            alerts.check()
        self.assertEqual(len(logs.output), 1)
        alerts.check()  # there is room again
        self.alerts().check()
        self.assertEqual(len(self.sent), 2)

    def test_another_webhook_in_its_place_starts_anew(self):
        self.store.put(read(95))
        self.alerts().check()
        self.alerts(dataclasses.replace(self.config, discord_webhook="https://d.example/secret-new-d")).check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams", "discord"])
        self.assertNotIn("secret", self.path.with_suffix(".alerts.json").read_text())

    def test_time_asleep_does_not_count_as_time_without_readings(self):
        self.store.put(read(1))
        alerts = self.alerts()
        for minutes, asleep in ((55, False), (600, True), (5, False), (16, True), (4, False)):
            self.after(minutes, asleep)
            alerts.check()
            self.assertEqual(self.sent, [], minutes)
        self.after(1)  # 65 minutes awake
        alerts.check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams"])

    def test_a_reading_right_after_sleep_is_counted_from(self):
        self.store.put(read(1))
        alerts = self.alerts()
        self.after(480, asleep=True)
        self.store.put(read(1, self.now))
        for minutes in (5, 55, 4):
            self.after(minutes)
            alerts.check()
            self.assertEqual(self.sent, [], minutes)
        self.after(1)
        alerts.check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams"])

    def test_a_server_that_was_held_up_goes_on_counting(self):
        self.store.put(read(1))
        alerts = self.alerts()
        self.after(55)
        alerts.check()
        self.after(16)
        alerts.check()
        self.assertEqual([name for name, _ in self.sent], ["discord", "teams"])

    def test_the_thread_goes_on_after_an_error_and_stops(self):
        alerts, stop = self.alerts(), threading.Event()
        looks = []

        def check():
            looks.append(1)
            if len(looks) == 2:
                stop.set()
            raise RuntimeError("x")

        with mock.patch.object(alerts, "check", check), mock.patch("quotalens.server.alerts.EVERY", 0.01), \
                self.assertLogs("quotalens.server.alerts", "ERROR"):
            alerts.run(stop)
        self.assertEqual(len(looks), 2)


class SettingsTest(unittest.TestCase):
    def test_webhooks_and_the_language(self):
        config = Config.from_env({})
        self.assertEqual((config.discord_webhook, config.teams_webhook, config.alert_lang, config.interval), ("", "", "en", 1800))
        config = Config.from_env({"QUOTALENS_DISCORD_WEBHOOK_URL": " https://d.example/secret ", "QUOTALENS_TEAMS_WEBHOOK_URL": "https://t.example/secret?sig=1",
                                  "QUOTALENS_ALERT_LANG": "ko", "QUOTALENS_INTERVAL": "600", "QUOTALENS_PUBLIC_URL": "https://page.example/"})
        self.assertEqual((config.discord_webhook, config.teams_webhook, config.alert_lang, config.interval, config.public_url),
                         ("https://d.example/secret", "https://t.example/secret?sig=1", "ko", 600, "https://page.example"))
        self.assertNotIn("example/secret", repr(config))

    def test_bad_settings_are_refused_without_the_address(self):
        for name in ("QUOTALENS_DISCORD_WEBHOOK_URL", "QUOTALENS_TEAMS_WEBHOOK_URL"):
            for url in ("secret", "ftp://d.example/secret", "https://", "https://d.example/sec ret", "https://d.example/secret\n1", "https://d.example/비밀"):
                with self.assertRaises(ValueError) as caught:
                    Config.from_env({name: url})
                self.assertEqual(str(caught.exception), f"{name} needs an http or https address")
        for env in ({"QUOTALENS_ALERT_LANG": "fr"}, {"QUOTALENS_INTERVAL": "10"}):
            self.assertRaises(ValueError, Config.from_env, env)

    def test_a_bad_page_address_only_takes_the_link_away(self):
        with self.assertLogs("quotalens.server.config", "WARNING"):
            config = Config.from_env({"QUOTALENS_DISCORD_WEBHOOK_URL": "https://d.example/x", "QUOTALENS_PUBLIC_URL": "page"})
        self.assertEqual(config.public_url, "")


class CommandTest(unittest.TestCase):
    def run_command(self, env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return main(["test-alerts"]), out.getvalue(), err.getvalue()

    def test_a_test_message_goes_to_each_webhook(self):
        good, bad = Receiver(), Receiver(404)
        self.addCleanup(good.close)
        self.addCleanup(bad.close)
        self.assertEqual(self.run_command({"QUOTALENS_DISCORD_WEBHOOK_URL": good.url}), (0, "discord: sent\n", ""))
        self.assertIn("Test message", json.dumps(good.taken[0][3]))
        self.assertEqual(self.run_command({"QUOTALENS_DISCORD_WEBHOOK_URL": good.url, "QUOTALENS_TEAMS_WEBHOOK_URL": bad.url}),
                         (1, "discord: sent\nteams: not sent, HTTP 404\n", ""))

    def test_without_a_webhook_it_says_so(self):
        code, out, err = self.run_command({})
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no webhook is set", err)
        self.assertEqual(self.run_command({"QUOTALENS_ALERT_LANG": "fr"})[0], 2)


if __name__ == "__main__":
    unittest.main()

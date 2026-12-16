import datetime as dt
import html
import json
import re
import tempfile
import unicodedata
import unittest
from itertools import accumulate
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from quotalens.history import DAY, KEEP, History
from quotalens.reading import Reading, Window
from quotalens.server import app, graph, lines, page
from quotalens.store import Store

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 26, 13, tzinfo=UTC)
AT = int(NOW.timestamp())
WORK, HOME = ("claude", "work"), ("codex", "home")


def reading(key=WORK, ago=0.0, percent=50.0, **values):
    """A reading from `ago` hours before NOW, named and sized as each service sends it."""
    name = "seven_day" if key[0] == "claude" else "primary"
    values = {"windows": (Window(name, percent, None, 10080),), **values}
    return Reading(*key, NOW - dt.timedelta(hours=ago), **values)


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "data" / "readings.history.jsonl"

    def open(self, at=AT):
        return History(self.path, clock=lambda: at)

    def shares(self, history, key=WORK):
        return [(at - AT, windows[0][1]) for at, windows in history.since(key, 0)]

    def test_points_survive_a_restart(self):
        history = self.open()
        for ago, percent in ((2, 10), (1, 20.5), (0, 30)):
            history.add(reading(ago=ago, percent=percent))
        history.add(reading(HOME, percent=7))
        for h in (history, self.open()):
            self.assertEqual(self.shares(h), [(-7200, 10), (-3600, 20.5), (0, 30)])
            self.assertEqual(self.shares(h, HOME), [(0, 7)])
            self.assertEqual((h.first(WORK), h.first(("codex", "none"))), (AT - 7200, None))
            self.assertEqual(len(h.since(WORK, AT - 3600)), 2)
        self.assertEqual(json.loads(self.path.read_text().splitlines()[0]), [AT - 7200, "claude", "work", [["seven_day", 10, 10080]]])

    def test_what_is_left_out(self):
        history = self.open()
        history.add(reading(percent=10))
        history.add(reading(percent=11))  # the same one sent again
        history.add(reading(ago=1))
        history.add(reading(HOME, windows=(), error="no answer"))
        history.add(reading(HOME, ago=-1))  # from a clock an hour ahead
        self.assertEqual((self.shares(history), self.shares(history, HOME)), ([(0, 10)], []))

    def test_points_older_than_a_year_go(self):
        history = self.open()
        for ago, percent in ((KEEP / 3600 + 2, 1), (KEEP / 3600 + 1, 2), (KEEP / 3600 - 1, 3), (0, 4)):
            history.add(reading(ago=ago, percent=percent))
        self.assertEqual([p for _, p in self.shares(history)], [1, 3, 4])  # the account's first one stays
        self.assertEqual(len(self.path.read_text().splitlines()), 3)
        # Nothing was read for two years: what was there stays.
        self.assertEqual(len(self.shares(self.open(AT + 2 * KEEP))), 3)

    def test_shares_are_kept_to_a_tenth(self):
        history = self.open()
        history.add(reading(percent=12.3456))
        self.assertEqual((self.shares(history), self.shares(self.open())), ([(0, 12.3)], [(0, 12.3)]))

    def test_the_file_is_added_to_and_written_anew_once_a_day(self):
        history = self.open()
        with mock.patch("quotalens.history.replace_file", wraps=__import__("quotalens.files").files.replace_file) as anew:
            for half_hours in range(96, -1, -1):
                history.add(reading(ago=half_hours / 2))
            self.assertEqual(anew.call_count, 2)
        self.assertEqual(len(self.shares(self.open())), 97)

    def test_broken_lines_are_left_out(self):
        history = self.open()
        history.add(reading(ago=1, percent=10))
        good = self.path.read_text()
        bad = ("{}", "[]", "nonsense", "\xff", f'[{AT},"claude","../x",[]]', f'["{AT}","claude","work",[]]', f'[{AT},"other","work",[]]',
               f'[{AT},"claude","work",[["seven_day",NaN,10080]]]', f'[{AT},"claude","work",[["seven_day"]]]', f'[{AT},"claude",5,[]]',
               f'[{AT},"claude","work",[["seven_day",5')
        self.path.write_bytes((good + "\n".join(bad)).encode("latin-1"))
        with self.assertLogs("quotalens.history", "WARNING") as logs:
            history = self.open()
        self.assertIn(f"{len(bad)} lines", logs.output[0])
        history.add(reading(percent=20))
        self.assertEqual(self.shares(self.open()), [(-3600, 10), (0, 20)])

    def test_a_file_that_cannot_be_read_is_moved_aside(self):
        self.path.mkdir(parents=True)
        with self.assertLogs("quotalens.history", "ERROR"):
            history = self.open()
        history.add(reading())
        self.assertEqual(len(self.shares(self.open())), 1)
        self.assertEqual(len(list(self.path.parent.glob("*.bad-*"))), 1)

    def test_a_failed_write_is_made_up_by_the_next(self):
        history = self.open()
        history.add(reading(ago=2, percent=10))
        with mock.patch("quotalens.history.open", side_effect=OSError("disk full"), create=True), \
                self.assertLogs("quotalens.history", "ERROR"):
            history.add(reading(ago=1, percent=20))
        self.assertEqual(len(self.shares(history)), 2)
        history.add(reading(percent=30))
        self.assertEqual([p for _, p in self.shares(self.open())], [10, 20, 30])

    def test_a_forgotten_account_starts_anew(self):
        history = self.open()
        history.add(reading(ago=1, percent=10))
        history.add(reading(HOME, ago=1, percent=40))
        history.forget(WORK)
        history.forget(("codex", "none"))
        self.assertEqual((self.shares(history), self.shares(self.open())), ([], []))
        history.add(reading(percent=20))
        again = self.open()
        self.assertEqual((self.shares(again), self.shares(again, HOME)), ([(0, 20)], [(-3600, 40)]))


    def test_a_forgotten_account_leaves_the_file(self):
        history = self.open()
        history.add(reading(ago=1))
        history.add(reading(HOME))
        with mock.patch("quotalens.history.replace_file", side_effect=OSError("disk full")), self.assertRaises(OSError):
            history.forget(WORK)
        self.assertEqual((len(self.shares(history)), len(self.shares(self.open()))), (1, 1))
        history.forget(WORK)
        self.assertNotIn("work", self.path.read_text())


class StoreHistoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "readings.json")

    def count(self, key=WORK):
        return len(self.store.history.since(key, 0))

    def test_good_readings_are_kept(self):
        self.store.put(reading(ago=1))
        self.store.put(reading(ago=0.5, windows=(), error="no answer"))
        self.store.put(reading(ago=2))  # late
        self.store.put(reading())
        self.assertEqual(self.count(), 2)
        self.assertEqual(sorted(p.name for p in Path(self.dir.name).iterdir()), ["readings.history.jsonl", "readings.json"])

    def test_a_sign_out_takes_the_history_along(self):
        self.store.put(reading(ago=1))
        self.store.remove(WORK, NOW - dt.timedelta(hours=2))  # signed in again since
        self.assertEqual(self.count(), 1)
        self.store.remove(WORK, NOW)
        self.assertEqual(self.count(), 0)

    def test_another_account_under_the_same_name_starts_anew(self):
        self.store.put(reading(ago=3, email="one@example.com"))
        self.store.put(reading(ago=2))
        self.store.put(reading(ago=1, email="one@example.com"))
        self.assertEqual(self.count(), 3)
        # A crash before the new reading is saved leaves neither account's points under the name.
        with mock.patch.object(self.store, "_save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.put(reading(email="two@example.com"))
        self.assertEqual(len(Store(self.store.path).history.since(WORK, 0)), 0)
        self.store.put(reading(email="two@example.com"))
        self.assertEqual(self.count(), 1)


    def test_colors_are_kept(self):
        a, b, c, d = ("claude", "a"), ("codex", "b"), ("claude", "c"), ("codex", "d")
        for n, key in enumerate((a, b, c)):
            self.store.put(reading(key, ago=3 - n))
        self.assertEqual(self.store.colors(), {a: 0, b: 1, c: 2})
        self.store.remove(a, NOW)  # signed out: the others keep theirs
        self.assertEqual(self.store.colors(), {b: 1, c: 2})
        self.store.put(reading(d, ago=0.5))  # takes the first free one
        self.assertEqual(Store(self.store.path).colors(), {b: 1, c: 2, d: 0})

    def test_colors_of_a_file_from_before_they_were_kept(self):
        for key, ago in ((("codex", "b"), 3), (("claude", "a"), 2), (("claude", "z"), 4)):
            self.store.put(reading(key, ago=ago))  # z was read first but got last
        data = json.loads(self.store.path.read_text())
        del data["colors"]
        self.store.path.write_text(json.dumps(data))
        # As they were drawn until then: by the time of their first point.
        self.assertEqual(Store(self.store.path).colors(), {("claude", "z"): 0, ("codex", "b"): 1, ("claude", "a"): 2})


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.history = History(Path(self.dir.name) / "h.jsonl", clock=lambda: AT)
        self.readings = {}

    def add(self, key=WORK, ago=0.0, percent=50.0, **values):
        r = reading(key, ago, percent, **values)
        self.history.add(r)
        self.readings[key] = r

    def render(self, picked="7d", lang="en", zone=None, show="", sort="", full=False):
        return graph.render(self.history, list(self.readings.values()), NOW, zone, lang, picked, show, sort, full)

    @staticmethod
    def data(page):
        """What the script gets, each account's values as [time, percent] again."""
        data = json.loads(html.unescape(re.search(r'data-graph="([^"]*)"', page)[1]))
        for s in data["series"]:
            s["values"] = [[at, p] for at, p in zip(accumulate(s["values"][::2]), s["values"][1::2], strict=True)]
        return data

    @staticmethod
    def times(page):
        return re.findall(r">([^<]+)</text>", page.partition('class="graph-times"')[2])

    def test_without_points(self):
        self.readings[WORK] = reading()
        self.assertIn("Nothing to draw yet", self.render())
        self.add(ago=48)
        self.assertIn("Nothing to draw yet", self.render("24h"))
        self.assertNotIn("Nothing to draw yet", self.render("7d"))

    def test_a_line_per_account_from_the_weekly_window(self):
        both = (Window("five_hour", 90, None, 300), Window("seven_day", 20, None, 10080), Window("seven_day_opus", 70, None, 10080))
        self.add(ago=84, windows=both, email="me@example.com")
        self.add(ago=83, percent=25, email="me@example.com")
        self.add(HOME, ago=1, percent=60.9)
        page = self.render()
        second, first = self.data(page)["series"]
        self.assertEqual((first["name"], first["service"], [v[1] for v in first["values"]]), ("home", "Codex", [60]))
        self.assertEqual((second["name"], second["service"], [v[1] for v in second["values"]]), ("me", "Claude", [20, 25]))
        self.assertIn('d="M500.0 800.0L506.0 750.0"', page)
        self.assertIn('h0"', page)  # a single point is a dot
        self.assertIn('aria-label="Weekly usage, last 7d: me (Claude) 25%, home (Codex) 60%"', page)
        self.assertNotIn("style=", page)  # the Content-Security-Policy refuses it

    def test_an_account_without_a_weekly_window_has_no_line(self):
        self.add(windows=(Window("five_hour", 90, None, 300),))
        self.assertIn("Nothing to draw yet", self.render())

    def test_a_line_is_broken_where_nothing_was_read(self):
        for ago in (20, 19.5, 19, 10, 9.5, 9):
            self.add(ago=ago)
        self.assertEqual(re.search(r'<path class="line-1 line-dashed" d="([^"]+)"', self.render("24h").partition("graph-plot")[2])[1].count("M"), 2)
        # An account read every 6 hours has no gaps at that distance.
        for ago in range(48, -1, -6):
            self.add(HOME, ago=ago)
        self.assertEqual(re.search(r'<path class="line-2" d="([^"]+)"', self.render().partition("graph-plot")[2])[1].count("M"), 1)

    def test_the_script_knows_where_nothing_was_read(self):
        for hours in (40, 39.5, 39, 10, 9.5):
            self.add(WORK, hours, 10)
        at = int(NOW.timestamp())
        self.assertEqual(self.data(self.render())["series"][0]["runs"], [[at - 40 * 3600, at - 39 * 3600], [at - 10 * 3600, at - 34200]])

    def test_three_months_show_a_gap_of_half_a_day(self):
        for half_hours in range(90 * 48 - 1, -1, -1):
            if not 1000 <= half_hours < 1024:
                self.add(ago=half_hours / 2)
        page = self.render("90d")
        self.assertEqual(re.search(r'<path class="line-1 line-dashed" d="([^"]+)"', page.partition("graph-plot")[2])[1].count("M"), 2)
        values = [v[0] for v in self.data(page)["series"][0]["values"]]
        self.assertIn(AT - 1024 * 1800, values)
        self.assertIn(AT - 999 * 1800, values)

    def test_three_months_keep_the_highest_points(self):
        for half_hours in range(90 * 48 - 1, -1, -1):
            self.add(ago=half_hours / 2, percent=99 if half_hours == 2001 else half_hours % 336 / 10)
        values = self.data(self.render("90d"))["series"][0]["values"]
        self.assertLessEqual(len(values), graph.VALUES + 2)
        self.assertIn([AT - 2001 * 1800, 99], values)
        self.assertEqual(values[-1], [AT, 0])
        self.assertEqual(values, sorted(values, key=lambda v: v[0]))

    def test_a_month_of_reads_is_all_there_for_the_script(self):
        for half_hours in range(30 * 48 - 1, -1, -1):
            self.add(ago=half_hours / 2, percent=half_hours % 336 / 4)
        page = self.render("30d")
        self.assertEqual(self.data(page)["series"][0]["values"], [[AT - n * 1800, n % 336 // 4] for n in range(30 * 48 - 1, -1, -1)])
        line = re.search(r'<path class="line-1 line-dashed" d="([^"]+)"', page.partition("graph-plot")[2])[1]
        self.assertLessEqual(line.count("L"), 2 * graph.BUCKETS + 2)

    def test_past_100_the_scale_grows(self):
        def top(rendered):
            # The pointer reads the percent at its height from the scale's top.
            return json.loads(html.unescape(re.search(r'data-graph="([^"]*)"', rendered)[1]))["top"]

        self.add(percent=100)
        rendered = self.render()
        self.assertEqual(re.findall(r">(\d+%)</text>", rendered), ["100%", "75%", "50%", "25%", "0%"])
        self.assertEqual(top(rendered), 100)
        self.add(HOME, percent=130.5)
        rendered = self.render()
        self.assertEqual(re.findall(r">(\d+%)</text>", rendered), ["200%", "150%", "100%", "50%", "0%"])
        self.assertEqual(top(rendered), 200)

    def test_the_times_below(self):
        self.add()
        seoul = ZoneInfo("Asia/Seoul")  # NOW is Thursday 22:00 there
        self.assertEqual(self.times(self.render("24h", zone=seoul)), ["20:00", "16:00", "12:00", "08:00", "04:00", "00:00"])
        self.assertEqual(self.times(self.render("7d", zone=seoul)), ["Thu", "Wed", "Tue", "Mon", "Sun", "Sat", "Fri"])
        self.assertEqual(self.times(self.render("7d", "ko", seoul)), list("목수화월일토금"))
        self.assertEqual(self.times(self.render("30d", zone=seoul)), ["Nov 26", "Nov 21", "Nov 16", "Nov 11", "Nov 6", "Nov 1"])
        self.assertEqual(self.times(self.render("90d", "ko", seoul)), ["11/26", "11/11", "10/27", "10/12", "9/27", "9/12"])

    def test_the_picked_time(self):
        self.add()
        for picked, shown in (("90d", "90d"), ("24h", "24h"), ("", "7d"), ("<b>", "7d")):
            self.assertEqual(re.findall(r'range=(\w+)" aria-current="true"', self.render(picked)), [shown])
        self.assertIn(">90일</a>", self.render(lang="ko"))

    def test_colors_stay_when_accounts_come(self):
        def colors():
            return {s["name"]: s["color"] for s in self.data(self.render())["series"]}
        self.add(("claude", "m"), ago=3, percent=10)
        self.add(("claude", "z"), ago=2, percent=20)
        before = colors()
        self.add(("claude", "a"), ago=1, percent=99)
        self.assertEqual(colors(), {**before, "a": "line-3 line-dashed"})
        for n in range(graph.COLORS - 2):
            self.add(("codex", f"x{n:02}"), ago=0.9 - n / 100)
        # A color of its own for every account of either service, until they run out.
        self.assertEqual([colors()[f"x{n:02}"] for n in (0, graph.COLORS - 4, graph.COLORS - 3)],
                         ["line-4", f"line-{graph.COLORS}", "line-rest"])
        self.add(("claude", "b"), ago=0.1)
        self.assertEqual(colors()["b"], "line-rest line-dashed")
        self.assertEqual({name: colors()[name] for name in before}, before)

    def test_two_accounts_first_read_in_one_second(self):
        z, a = ("claude", "z"), ("claude", "a")
        self.add(z, ago=1)
        self.add(a, ago=1 - 0.5 / 3600)  # half a second later: the history keeps whole seconds
        self.assertEqual(self.history.first(z), self.history.first(a))
        expected = {"z": "line-1 line-dashed", "a": "line-2 line-dashed"}
        self.assertEqual({s["name"]: s["color"] for s in self.data(self.render())["series"]}, expected)
        self.history = History(self.history.path, clock=lambda: AT)  # a restart reads the file again
        self.assertEqual({s["name"]: s["color"] for s in self.data(self.render())["series"]}, expected)

    def test_an_account_read_earlier_but_got_later_comes_after(self):
        z, a = ("claude", "z"), ("codex", "a")
        self.add(z, ago=30 / 3600)
        self.add(a, ago=40 / 3600)  # its read began first but ended later
        self.assertEqual({s["name"]: s["color"] for s in self.data(self.render())["series"]}, {"z": "line-1 line-dashed", "a": "line-2"})

    def test_the_colors_the_store_keeps(self):
        self.add(WORK)
        self.add(HOME)
        page_ = graph.render(self.history, list(self.readings.values()), NOW, None, "en", colors={WORK: 5})
        self.assertEqual({s["name"]: s["color"] for s in self.data(page_)["series"]}, {"work": "line-6 line-dashed", "home": "line-rest"})

    def test_the_limit_pill_sits_by_its_window(self):
        r = reading(WORK, windows=(Window("seven_day", 50, None, 10080), Window("seven_day_fable", 100, None, 10080)))
        self.assertEqual(re.findall(r'win-name">([^<]+)</span><span class="pill pill-danger">([^<]+)<', page.render([r], NOW, None, "dev")),
                         [("Weekly Fable", "limit reached")])

    def test_the_line_colors(self):
        for dark in (False, True):
            made = lines.colors(dark)
            self.assertEqual(len(set(made)), graph.COLORS)
            self.assertTrue(all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in made))
        self.assertEqual(lines.colors()[:2], ["#007dd6", "#ff611b"])  # made the same every time
        self.assertEqual(lines.css().count(".line-1 {"), 3)  # light, dark by the system, dark by the toggle
        self.assertIn(f".line-{graph.COLORS} {{", app._static()["style.css"].decode())

    def test_colors_stay_when_the_first_points_are_older_than_a_year(self):
        m, z = ("claude", "m"), ("claude", "z")
        for key, days in ((m, 367), (z, 366), (z, 20), (m, 10), (m, 0), (z, 0)):
            self.add(key, ago=days * 24)
        self.assertEqual({s["name"]: s["color"] for s in self.data(self.render("90d"))["series"]}, {"m": "line-1 line-dashed", "z": "line-2 line-dashed"})

    def test_the_graph_alone(self):
        self.add()
        self.add(HOME)
        zoom = r'class="graph-zoom" href="([^"]+)" data-full="(\w+)"'
        whole, alone = self.render(), self.render(full=True)
        self.assertEqual(re.findall(zoom, whole), [("/?range=7d&amp;graph=full", "false")])
        self.assertEqual(re.findall(zoom, alone), [("/?range=7d", "true")])
        self.assertIn('<section class="graph graph-full">', alone)
        # The graph's other links keep it alone, or not.
        for drawn, kept in ((whole, False), (alone, True)):
            links = re.findall(r'<a href="(/\?[^"]*)"', drawn)
            self.assertTrue(links)
            self.assertEqual({"graph=full" in link for link in links}, {kept})
        self.assertEqual(graph.view("24h", "codex", "usage", True), "range=24h&show=codex&sort=usage&graph=full")
        readings = list(self.readings.values())
        self.assertIn('id="claude"', page.render(readings, NOW, None, "dev", graph="GRAPH"))
        self.assertNotIn('id="claude"', page.render(readings, NOW, None, "dev", graph="GRAPH", full=True))
        self.assertIn("GRAPH", page.render(readings, NOW, None, "dev", graph="GRAPH", full=True))
        # With no account the graph still fills the page and leads back.
        alone = page.render([], NOW, None, "dev", graph="GRAPH", full=True)
        self.assertIn("GRAPH", alone)
        self.assertIn("No readings yet", alone)

    def test_only_some_accounts(self):
        other = ("codex", "other")
        for key, percent in ((WORK, 150), (HOME, 60), (other, 30)):
            self.add(key, ago=1, percent=percent)
        everything = self.render()

        def look(show):
            page = self.render(show=show)
            listed = re.findall(r'<li><a href="([^"]+)"( class="graph-off")?( aria-current="true")? title="([^"]+)"', page)
            tabs = re.findall(r'<a href="([^"]+)" aria-current="true">(\w+)</a>', page.partition("graph-filter")[2].partition("</nav>")[0])
            return [s["name"] for s in self.data(page)["series"]], listed, tabs, page

        drawn, listed, tabs, page = look("")
        self.assertEqual((drawn, tabs), (["work", "home", "other"], [("/?range=7d", "All")]))
        self.assertEqual(listed[1], ("/?range=7d&amp;show=codex:home", "", "", "home"))
        self.assertIn(">200%</text>", page)

        drawn, listed, tabs, page = look("codex")
        self.assertEqual((drawn, [row[3] for row in listed], tabs), (["home", "other"], ["home", "other"], [("/?range=7d&amp;show=codex", "Codex")]))
        self.assertEqual(listed[0][0], "/?range=7d&amp;show=codex,codex:home")
        self.assertIn('href="/?range=90d&amp;show=codex"', page)
        self.assertNotIn(">200%</text>", page)  # the scale is for what is drawn

        # A picked account is drawn alone, in its own color. Another click adds or drops one.
        drawn, listed, tabs, page = look("codex:home")
        self.assertEqual((drawn, tabs), (["home"], []))
        self.assertEqual([(row[0], bool(row[1]), bool(row[2])) for row in listed],
                         [("/?range=7d&amp;show=claude:work,codex:home", True, False), ("/?range=7d", False, True),
                          ("/?range=7d&amp;show=codex:home,codex:other", True, False)])
        self.assertEqual(self.data(page)["series"][0]["color"], self.data(everything)["series"][1]["color"])
        self.assertIn('aria-label="Weekly usage, last 7d: home (Codex) 60%"', page)
        self.assertEqual(look("codex,codex:home,codex:other")[0], ["home", "other"])

        # What is not on the page is as if not asked for.
        for show in ("gemini", "codex:gone", '"><b>', ",,"):
            with self.subTest(show):
                self.assertEqual(self.render(show=show), everything)

    def test_the_order_of_the_list(self):
        self.add(("codex", "b"), percent=30)
        self.assertNotIn("sort=", self.render())  # nothing to sort
        for key, percent in ((("codex", "c"), 10), (("codex", "a"), 20), (("claude", "z"), 5), (("claude", "y"), 90)):
            self.add(key, percent=percent, email="C@example.com" if key[1] == "c" else "")

        def look(**picked):
            page = self.render(**picked)
            side = page.partition('<div class="graph-side">')[2]
            return re.findall(r'<li><a [^>]*title="([^"]+)"', side), re.findall(r'<a href="([^"]+)"( aria-current="true")?>(By \w+)</a>', side), page

        names, tabs, _ = look()
        self.assertEqual((names, tabs), (list("yzabC"), [("/?range=7d", ' aria-current="true"', "By name"), ("/?range=7d&amp;sort=usage", "", "By usage")]))
        names, tabs, page = look(sort="usage", show="codex")
        self.assertEqual(names, list("baC"))
        self.assertEqual(tabs, [("/?range=7d&amp;show=codex", "", "By name"), ("/?range=7d&amp;show=codex&amp;sort=usage", ' aria-current="true"', "By usage")])
        for address in ("/?range=24h&amp;show=codex&amp;sort=usage", "/?range=7d&amp;sort=usage", "/?range=7d&amp;show=codex,codex:b&amp;sort=usage"):
            self.assertIn(f'href="{address}"', page)
        self.assertEqual(self.render(sort='"><b>'), self.render())

    def test_what_is_picked_stays_without_points_in_this_time(self):
        self.add(ago=1)
        self.add(HOME, ago=48)
        for show in ("codex:home", "codex"):
            with self.subTest(show):
                page = self.render("24h", show=show)
                self.assertIn("These accounts have no reading in this time.", page)
                self.assertIn(f'href="/?range=7d&amp;show={show}"', page)
                self.assertIn('<a href="/?range=24h">All</a>', page)
        self.assertEqual([s["name"] for s in self.data(self.render("24h", show="codex:home,claude:work"))["series"]], ["work"])

    def test_the_filter_needs_two_services_or_a_picked_account(self):
        self.add(HOME)
        self.assertNotIn("graph-filter", self.render())
        self.assertIn('<a href="/?range=7d">All</a></nav>', self.render(show="codex:home"))
        self.assertIn('<a href="/?range=7d">전체</a></nav>', self.render(show="codex:home", lang="ko"))

    def test_the_list_has_every_account(self):
        for n in range(30):
            self.add(("codex", f"a{n}"))
        page = self.render()
        self.assertEqual(page[page.index('<ul class="graph-list">'):].count("<li>"), 30)

    def test_names_are_escaped(self):
        self.add(email="<b>&\"'@example.com")
        page = self.render()
        self.assertNotIn("<b>", page)
        self.assertEqual(self.data(page)["series"][0]["name"], "<b>&\"'")

    @staticmethod
    def listed(page):
        """Each account in the list: the name on hover, the label read out, and the name's start
        and end as shown."""
        side = page.partition('<ul class="graph-list">')[2]
        rows = re.findall(r'title="([^"]*)" aria-label="([^"]*)">.*?<span class="graph-name">(.*?)</span><span class="graph-service">', side)
        return [(html.unescape(title), html.unescape(label), tuple(map(html.unescape, re.findall(r'<span class="graph-name-(?:start|end)">([^<]*)</span>', name))))
                for title, label, name in rows]

    def assert_apart(self, page):
        """No end the list keeps is the end of another name of the same service and first character,
        so ends tell apart what the starts, cut short, do not."""
        rows = [(name, label.rsplit(" ", 2)[1], parts) for name, label, parts in self.listed(page)]
        for name, service, parts in rows:
            others = [other for other, other_service, _ in rows if other_service == service and other != name and other[0] == name[0]]
            self.assertFalse(len(parts) == 2 and any(other.endswith(parts[1]) for other in others), (name, parts))

    def test_names_alike_keep_the_end_that_tells_them_apart(self):
        for n, (local, percent) in enumerate((("studio_ab02", 87), ("studio_ab11", 5), ("studio_ab1", 100))):
            self.add(("claude", f"a{n}"), percent=percent, email=f"{local}@example.com")
        self.add(("codex", "b"), percent=100, email="studio-ab02@example.com")
        page = self.render()
        self.assertEqual(self.listed(page), [
            ("studio_ab02", "studio_ab02 Claude 87%", ("studio_", "ab02")),
            ("studio_ab1", "studio_ab1 Claude 100%", ("studio", "_ab1")),
            ("studio_ab11", "studio_ab11 Claude 5%", ("studio_", "ab11")),
            ("studio-ab02", "studio-ab02 Codex 100%", ("studio-ab02",))])  # alone among Codex's
        # The values under the pointer and the Korean page name them whole, the same way.
        self.assertEqual([s["name"] for s in self.data(page)["series"]], ["studio_ab02", "studio_ab1", "studio_ab11", "studio-ab02"])
        self.assertEqual(self.listed(self.render(lang="ko")), self.listed(page))
        self.assert_apart(page)
        css = app._static()["style.css"].decode()
        for part in ("start", "end"):
            self.assertIn(f".graph-name-{part} {{", css)

    def test_whole_emails_keep_the_end_that_differs(self):
        self.add(("claude", "p"), email="jhkim@example.com")
        self.add(("claude", "q"), email="jhkim@example.org")
        self.assertEqual([row[2] for row in self.listed(self.render())], [("jhkim@example", ".com"), ("jhkim@example", ".org")])

    def test_short_names_and_names_that_part_early_stay_whole(self):
        self.add(WORK, email="studio_ab02@example.com")
        self.assertEqual(self.listed(self.render()), [("studio_ab02", "studio_ab02 Claude 50%", ("studio_ab02",))])  # alone
        for key, email in ((HOME, "me@example.com"), (("codex", "m"), "mo@example.com"), (("claude", "k"), "kim.jonathan.dev@example.com"),
                           (("claude", "j"), "kim.jane.dev@example.com"), (("codex", "d"), "stud@example.com")):
            self.add(key, email=email)
        # Parting within the first characters, which a cut at the end leaves in sight.
        self.assertEqual({row[0]: row[2] for row in self.listed(self.render())},
                         {"studio_ab02": ("studio_ab02",), "me": ("me",), "mo": ("mo",), "kim.jonathan.dev": ("kim.jonathan.dev",),
                          "kim.jane.dev": ("kim.jane.dev",), "stud": ("stud",)})

    def test_names_alike_with_markup_in_them(self):
        for n in (1, 2):
            self.add(("claude", f"a{n}"), email=f"<b>&\"'_ab0{n}@example.com")
        page = self.render()
        self.assertNotIn("<b>", page)
        self.assertIn('title="&lt;b&gt;&amp;&quot;&#x27;_ab01" aria-label="&lt;b&gt;&amp;&quot;&#x27;_ab01 Claude 50%">', page)
        self.assertIn('<span class="graph-name-start">&lt;b&gt;&amp;&quot;&#x27;_</span><span class="graph-name-end">ab01</span>', page)
        self.assertEqual([row[2] for row in self.listed(page)], [("<b>&\"'_", "ab01"), ("<b>&\"'_", "ab02")])

    def test_a_name_is_not_cut_inside_a_character(self):
        accent, heart, thumb, flag, jamo = "e\u0301", "\u2764\ufe0f", "\U0001f44d\U0001f3fd", "\U0001f1f0\U0001f1f7", chr(0x1100) + chr(0x1161)
        for base, ends in ((f"abcdefghij{accent}xy", "wz"), (f"abcdefgh{heart}01", "23"), (f"abcdefgh{thumb}01", "23"),
                           (f"abcdef{flag}01", "23"), (f"abcdef{jamo}01", "23")):
            with self.subTest(base):
                self.readings.clear()
                for n, end in enumerate(ends):
                    self.add(("claude", f"a{n}"), email=f"{base}{end}@example.com")
                start, rest = self.listed(self.render())[0][2]
                self.assertTrue(start)
                self.assertEqual(start + rest, base + ends[0])
                self.assertNotIn(unicodedata.category(rest[0]), graph.JOINED)
                self.assertFalse(graph._joins(start + rest, len(start)))

    def test_names_alike_in_two_places(self):
        for place in ("east", "west"):
            for number in ("02", "11"):
                self.add(("claude", f"{place}{number}"), email=f"studio_production_{place}_ab{number}@example.com")
        page = self.render()
        self.assertEqual([row[2] for row in self.listed(page)], [
            ("studio_production_e", "ast_ab02"), ("studio_production_e", "ast_ab11"),
            ("studio_production_w", "est_ab02"), ("studio_production_w", "est_ab11")])
        self.assert_apart(page)

    def test_the_other_service_does_not_count(self):
        # The same name in both services: each line names its service, so the name stays whole.
        self.add(WORK, email="studio_production_ab02@example.com")
        self.add(HOME, email="studio_production_ab02@example.com")
        self.assertEqual([row[2] for row in self.listed(self.render())], [("studio_production_ab02",)] * 2)
        # Either service alone shows its names as the whole list does.
        for place in ("east", "west"):
            for service in ("claude", "codex"):
                self.add((service, place), email=f"studio_production_{place}_ab02@example.com")
        whole = self.listed(self.render())
        self.assertEqual(whole, self.listed(self.render(show="claude")) + self.listed(self.render(show="codex")))
        self.assert_apart(self.render())

    def test_an_end_that_is_another_name(self):
        for n, local in enumerate(("studio_marketing-international", "studio_sales-international", "marketing-international")):
            self.add(("claude", f"a{n}"), email=f"{local}@example.com")
        page = self.render()
        self.assertEqual([row[2] for row in self.listed(page)], [
            ("marketing-international",), ("studio_marketin", "g-international"), ("studio_sale", "s-international")])
        self.assert_apart(page)
        # An end too long for the list leaves room for the start's ellipsis.
        self.assertIn("max-width: calc(100% - 1em)", app._static()["style.css"].decode())

    def test_a_name_that_ends_another_keeps_its_end(self):
        # A name inside another that starts otherwise: the starts tell them apart, the ends their numbers.
        for local in ("studio_production_ab02", "studio_production_ab11", "old_studio_production_ab02", "old_studio_production_ab11"):
            self.add(("claude", local[:3] + local[-2:]), email=f"{local}@example.com")
        page = self.render()
        self.assertEqual([row[2] for row in self.listed(page)], [
            ("old_studio_production_", "ab02"), ("old_studio_production_", "ab11"), ("studio_production_", "ab02"), ("studio_production_", "ab11")])
        self.assert_apart(page)

    def test_short_starts_stay_whole(self):
        # A start that would keep fewer than HEAD narrow characters: the name stays as it was.
        for n, local in enumerate(("a가나가1", "a가나가2", "abcdef1", "abcdef2", "xycdef1", "xycdef2")):
            self.add(("claude", f"a{n}"), email=f"{local}@example.com")
        self.assertEqual([row[2] for row in self.listed(self.render())], [
            ("abcdef1",), ("abcdef2",), ("a가나가1",), ("a가나가2",), ("xycdef1",), ("xycdef2",)])

    def test_a_name_that_is_the_end_of_another_stays_whole(self):
        # All of the short name is the long one's end, so its cut falls before its start.
        flag = "\U0001f1f0\U0001f1f7"
        for n, local in enumerate((f"abcdef{flag}", f"abcdef{flag}Xabcdef{flag}")):
            self.add(("claude", f"a{n}"), email=f"{local}@example.com")
        self.assertEqual([row[2] for row in self.listed(self.render())], [
            (f"abcdef{flag}",), (f"abcdef{flag}", f"Xabcdef{flag}")])

    def test_wide_letters_count_twice(self):
        for n, letter in enumerate("갑을병"):
            self.add(("claude", f"a{n}"), email=f"가나다라마{letter}-studio-team@example.com")
        page = self.render()
        self.assertEqual([row[2] for row in self.listed(page)], [
            ("가나다라마", "갑-studio-team"), ("가나다라마", "병-studio-team"), ("가나다라마", "을-studio-team")])
        self.assert_apart(page)
        # Told apart within six narrow characters only when the one that differs is counted too.
        self.readings.clear()
        for n, letter in enumerate("갑을"):
            self.add(("claude", f"b{n}"), email=f"가나a{letter}-studio-team@example.com")
        self.assertEqual([row[2] for row in self.listed(self.render())], [("가나a", "갑-studio-team"), ("가나a", "을-studio-team")])


if __name__ == "__main__":
    unittest.main()

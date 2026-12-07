import datetime as dt
import unittest
from zoneinfo import ZoneInfo

from quotalens.reading import Reading, Window

UTC = dt.timezone.utc


def reading(**kw):
    base = {"service": "claude", "account": "work", "read_at": "2026-11-26T13:00:00Z",
            "windows": [{"name": "five_hour", "used_percent": 42, "resets_at": "2026-11-26T15:00:00Z",
                         "length_minutes": 300}]}
    base.update(kw)
    return base


class ReadingTest(unittest.TestCase):
    def test_round_trip(self):
        r = Reading.from_json(reading(login_expires_at="2026-12-20T00:00:00+09:00"))
        self.assertEqual(r.windows[0], Window("five_hour", 42, dt.datetime(2026, 11, 26, 15, tzinfo=UTC), 300))
        self.assertEqual(r.login_expires_at, dt.datetime(2026, 12, 19, 15, tzinfo=UTC))
        self.assertEqual(Reading.from_json(r.to_json()), r)
        self.assertEqual(r.to_json()["read_at"], "2026-11-26T13:00:00Z")

    def test_email_round_trips_and_is_optional(self):
        r = Reading.from_json(reading(email="dev@example.com"))
        self.assertEqual(r.email, "dev@example.com")
        self.assertEqual(Reading.from_json(r.to_json()), r)
        self.assertEqual(Reading.from_json(reading()).email, "")  # an older watcher sends none

    def test_an_email_that_is_not_an_address_is_refused(self):
        for bad in ("no-at-sign", "two@at@example.com", "@example.com", "dev@", "a b@example.com",
                    "dev@example.com\n", "dev\x00@example.com", "x" * 65 + "@example.com",
                    "a@" + "b" * 253, None, 7):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                Reading.from_json(reading(email=bad))

    def test_bad_readings_are_refused(self):
        bad = [reading(service="gemini"), reading(account="Work"), reading(account="a" * 41),
               reading(read_at="2026-11-26T13:00:00"), reading(read_at=None),
               reading(windows=[{"name": "five_hour", "used_percent": 1001}]),
               reading(windows=[{"name": "five_hour", "used_percent": float("nan")}]),
               reading(windows=[{"name": "five_hour", "used_percent": True}]),
               reading(windows=[{"name": "five hour", "used_percent": 1}]),
               reading(windows=[{"name": "a", "used_percent": 1}, {"name": "a", "used_percent": 2}]),
               reading(windows=[{"name": f"w{i}", "used_percent": 1} for i in range(17)]),
               reading(windows=[{"name": "a", "used_percent": 1, "length_minutes": 0}]),
               reading(windows="x"), reading(error="x" * 301), {"service": "claude"}, [],
               reading(windows=False), reading(windows=0), reading(windows={}), reading(windows=""),
               reading(error=False), reading(error=chr(0xD800)), reading(windows=[{"used_percent": 1}]),
               reading(read_at="0001-01-01T00:00:00+01:00"), reading(read_at="1999-12-31T23:59:59Z"),
               reading(windows=[{"name": "a", "used_percent": 1, "resets_at": "9999-12-31T23:59:59Z"}]),
               reading(login_expires_at="9000-01-01T00:00:00Z"), reading(login_expires_at=5),
               reading(read_at="2026-11-26T13:00:00+00:99"), reading(read_at="2026-11-26T13:00:00+24:00"),
               reading(read_at="2026-11-26 13:00:00Z"), reading(read_at="20261126T130000Z"),
               reading(account="-home")]
        for data in bad:
            with self.assertRaises(ValueError, msg=data):
                Reading.from_json(data)

    def test_bad_values_are_refused_when_built_directly(self):
        now = dt.datetime(2026, 11, 26, 13, tzinfo=UTC)
        bad = [lambda: Window("primary", 1, dt.datetime(2026, 11, 26)),
               lambda: Window.from_json({"used_percent": 1}),
               lambda: Reading("codex", "x", now, login_expires_at="soon"),
               lambda: Reading("codex", "x", now, windows=({},)),
               lambda: Reading("codex", "x", now, windows=[Window("primary", 1)]),
               lambda: Reading("codex", "x", dt.datetime(1, 1, 1, tzinfo=dt.timezone(dt.timedelta(hours=1))))]
        for build in bad:
            with self.assertRaises(ValueError):
                build()

    def test_times_are_kept_in_utc(self):
        new_york = ZoneInfo("America/New_York")
        first = dt.datetime(2026, 11, 1, 1, 50, tzinfo=new_york)  # before the clocks go back, 05:50 UTC
        second = dt.datetime(2026, 11, 1, 1, 10, fold=1, tzinfo=new_york)  # after, 06:10 UTC
        a, b = Reading("codex", "x", first), Reading("codex", "x", second)
        self.assertEqual((a.read_at.tzinfo, a.read_at.hour, b.read_at.hour), (UTC, 5, 6))
        self.assertLess(a.read_at, b.read_at)
        self.assertEqual(Reading.from_json(a.to_json()), a)
        self.assertEqual(Window("primary", 1, second).resets_at, dt.datetime(2026, 11, 1, 6, 10, tzinfo=UTC))

    def test_the_account_rule_is_in_the_message(self):
        with self.assertRaisesRegex(ValueError, "starting with a letter or digit"):
            Reading.from_json(reading(account="-home"))

    def test_no_windows_is_a_reading(self):
        r = Reading.from_json(reading(windows=[], error="sign-in expired"))
        self.assertEqual((r.windows, r.error), ((), "sign-in expired"))


if __name__ == "__main__":
    unittest.main()


class ResetPassTest(unittest.TestCase):
    def test_tried_at_round_trips(self):
        when = dt.datetime(2026, 11, 30, 1, tzinfo=dt.timezone.utc)
        r = Reading("codex", "home", when, error="down", tried_at=when + dt.timedelta(minutes=5))
        self.assertEqual(Reading.from_json(r.to_json()).tried_at, when + dt.timedelta(minutes=5))

    def test_reset_passes_round_trip_and_limits(self):
        when = dt.datetime(2026, 11, 30, 1, tzinfo=dt.timezone.utc)
        r = Reading("codex", "home", when, reset_passes=3, reset_passes_expire_at=when)
        back = Reading.from_json(r.to_json())
        self.assertEqual((back.reset_passes, back.reset_passes_expire_at), (3, when))
        self.assertIsNone(Reading.from_json(Reading("codex", "home", when).to_json()).reset_passes)
        for bad in (-1, 1001, True, 2.0, "2"):
            with self.subTest(bad), self.assertRaises(ValueError):
                Reading("codex", "home", when, reset_passes=bad)

    def test_a_share_past_the_whole_limit_is_kept(self):
        self.assertEqual(Window("primary", 112).used_percent, 112)


import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from quotalens.reading import Reading, Window
from quotalens.store import JOINER, MAX_TAG, Store

NOW = dt.datetime(2026, 11, 26, 13, tzinfo=dt.timezone.utc)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "data" / "readings.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_the_latest_reading_per_account_survives_a_restart(self):
        store = Store(self.path)
        store.put(Reading("codex", "home", NOW, (Window("primary", 10),)))
        store.put(Reading("claude", "work", NOW, (Window("five_hour", 20),)))
        store.put(Reading("claude", "work", NOW, (Window("five_hour", 30),)))
        again = Store(self.path).all()
        self.assertEqual([(r.service, r.account, r.windows[0].used_percent) for r in again],
                         [("claude", "work", 30), ("codex", "home", 10)])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertEqual(json.loads(self.path.read_text())["format"], 1)

    def test_the_email_stays_until_a_reading_says_another(self):
        store = Store(self.path)
        later = [NOW + dt.timedelta(minutes=n) for n in range(4)]
        store.put(Reading("claude", "work", later[0], (Window("five_hour", 20),), email="dev@example.com"))
        store.put(Reading("claude", "work", later[1], (Window("five_hour", 25),)))
        self.assertEqual(store.all()[0].email, "dev@example.com")
        store.put(Reading("claude", "work", later[2], error="not signed in"))
        self.assertEqual((store.all()[0].email, store.all()[0].error), ("dev@example.com", "not signed in"))
        store.put(Reading("claude", "work", later[3], (Window("five_hour", 5),), email="new@example.com"))
        self.assertEqual(Store(self.path).all()[0].email, "new@example.com")
        # A failed read that says the same email keeps the numbers before; one that says another does
        # not, since they are the other account's.
        failed = [later[3] + dt.timedelta(minutes=n) for n in (1, 2)]
        store.put(Reading("claude", "work", failed[0], error="boom", email="new@example.com"))
        kept = Store(self.path).all()[0]
        self.assertEqual((kept.read_at, kept.tried_at, kept.error, kept.windows[0].used_percent), (later[3], failed[0], "boom", 5))
        store.put(Reading("claude", "work", failed[1], error="boom", email="other@example.com"))
        self.assertEqual(Store(self.path).all(), [Reading("claude", "work", failed[1], error="boom", email="other@example.com", failures=1)])

    def test_failures_in_a_row_are_counted(self):
        def put(minute, **more):
            store.put(Reading("codex", "home", NOW + dt.timedelta(minutes=minute), failures=7, **more))
            return store.all()[0].failures
        store = Store(self.path)
        self.assertEqual([put(0, error="x"), put(1, error="x"), put(2, windows=(Window("primary", 1),), email="a@example.com"),
                          put(3, error="x"), put(4, error="x", email="a@example.com")], [1, 2, 0, 1, 2])
        store = Store(self.path)
        self.assertEqual([put(5, error="x"), put(6, error="x", email="b@example.com")], [3, 1])
        # A file from before they were counted.
        data = json.loads(self.path.read_text())
        del data["readings"][0]["failures"]
        self.path.write_text(json.dumps(data))
        store = Store(self.path)
        self.assertEqual(put(7, error="x"), 2)
        self.assertEqual([put(7, error="x"), put(8, error="x"), put(8, error="x")], [2, 3, 3])  # sent twice, tried once

    def test_a_good_read_without_numbers_is_remembered(self):
        later = [NOW + dt.timedelta(minutes=n) for n in range(5)]
        store = Store(self.path)
        store.put(Reading("codex", "home", later[0], error="down", answered=True))  # only the store says so
        self.assertTrue(store.all()[0].never_read)
        store.put(Reading("codex", "home", later[1]))
        for at in later[2:4]:
            store.put(Reading("codex", "home", at, error="down"))
            store = Store(self.path)
            kept = store.all()[0]
            self.assertEqual((kept.never_read, kept.read_at, kept.tried_at), (False, later[1], at))
        # Another account under the name has not been read.
        store.put(Reading("codex", "work", later[0], email="a@example.com"))
        store.put(Reading("codex", "work", later[1], error="down", email="b@example.com"))
        self.assertTrue(store.all()[1].never_read)

    def test_tags(self):
        work, home = ("claude", "work"), ("codex", "home")
        store = Store(self.path)
        store.tag([work], "nobody here")
        self.assertEqual(store.tags(), {})
        store.put(Reading(*work, NOW, email="dev@example.com"))
        store.put(Reading(*home, NOW))
        store.tag([work], "  개발\t팀\u202e ")
        store.tag([home], "x" * 100)
        store.put(Reading(*work, NOW + dt.timedelta(minutes=1), email="dev@example.com"))
        self.assertEqual(store.tags(), {work: "개발 팀", home: "x" * MAX_TAG})
        self.assertEqual(Store(self.path).tags(), store.tags())
        woman_at_a_computer = chr(0x1F469) + JOINER + chr(0x1F4BB)
        store.tag([home], woman_at_a_computer + " team")
        self.assertEqual(store.tags()[home], woman_at_a_computer + " team")
        store.tag([home], JOINER)
        self.assertNotIn(home, store.tags())
        store.tag([home, ("codex", "gone"), work], "both")
        self.assertEqual((store.tags(), Store(self.path).tags()), ({home: "both", work: "both"},) * 2)
        # They go with the account: another one under the same name, or a sign-out.
        store.put(Reading(*work, NOW + dt.timedelta(minutes=2), email="new@example.com"))
        store.remove(home, NOW)
        self.assertEqual((store.tags(), Store(self.path).tags()), ({}, {}))

    def test_a_file_without_tags_or_with_bad_ones_keeps_its_readings(self):
        Store(self.path).put(Reading("claude", "work", NOW))
        data = json.loads(self.path.read_text())
        for tags in (None, [], "x", {"claude/work": 5}, {"claude/work": " "}, {"codex/gone": "x"}):
            self.path.write_text(json.dumps({**data, "tags": tags}))
            store = Store(self.path)
            self.assertEqual((len(store.all()), store.tags()), (1, {}))
        del data["tags"]
        self.path.write_text(json.dumps(data))
        self.assertEqual(len(Store(self.path).all()), 1)

    def test_a_broken_file_is_moved_aside(self):
        self.path.parent.mkdir(parents=True)
        for broken in (b"{not json", b"\xff", b'{"format":1,"readings":null}', b'{"format":1}',
                       b'{"format":1,"readings":[{"service":"codex"}]}', b"[" * 100_000):
            self.path.write_bytes(broken)
            with self.assertLogs("quotalens.store", "WARNING"):
                store = Store(self.path)
            self.assertEqual(store.all(), [], broken)
            self.assertFalse(self.path.exists())
        # Each one is kept under its own name.
        self.assertEqual(len(list(self.path.parent.glob("readings.json.bad-*"))), 6)

    def test_a_failed_write_changes_nothing(self):
        store = Store(self.path)
        store.put(Reading("codex", "home", NOW))
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.put(Reading("codex", "work", NOW))
        self.assertEqual([r.account for r in store.all()], ["home"])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        store.put(Reading("claude", "work", NOW))
        self.assertEqual([r.key for r in Store(self.path).all()], [("claude", "work"), ("codex", "home")])

    def test_a_link_at_the_old_temporary_name_is_left_alone(self):
        store = Store(self.path)
        store.put(Reading("codex", "home", NOW))
        before = self.path.read_bytes()
        os.symlink(self.path.name, self.path.with_name("readings.json.tmp"))
        with mock.patch("os.fsync", side_effect=OSError("EIO")):
            with self.assertRaises(OSError):
                store.put(Reading("codex", "home", NOW + dt.timedelta(hours=1)))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(store.all()[0].read_at, NOW)

    def test_a_file_that_cannot_be_opened_is_moved_aside(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{}")
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("denied")):
            with self.assertLogs("quotalens.store", "WARNING"):
                self.assertEqual(Store(self.path).all(), [])
        self.assertEqual(len(list(self.path.parent.glob("readings.json.bad-*"))), 1)

    def test_a_broken_link_at_the_aside_name_is_kept(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        when = dt.datetime(2026, 11, 26, 13, tzinfo=dt.timezone.utc)
        taken = self.path.with_name(f"readings.json.bad-{when:%Y%m%dT%H%M%S%f}Z")
        os.symlink("nowhere", taken)
        with mock.patch("quotalens.files.dt") as fake:
            fake.datetime.now.return_value = when
            fake.timezone = dt.timezone
            with self.assertLogs("quotalens.store", "WARNING"):
                Store(self.path)
        self.assertTrue(taken.is_symlink())
        self.assertTrue(taken.with_name(taken.name + "-1").exists())

    def test_the_later_of_two_lines_for_one_account_is_loaded(self):
        self.path.parent.mkdir(parents=True)
        later = Reading("codex", "home", NOW, (Window("primary", 50),)).to_json()
        earlier = Reading("codex", "home", NOW - dt.timedelta(days=1), (Window("primary", 10),)).to_json()
        self.path.write_text(json.dumps({"format": 1, "readings": [later, earlier]}))
        self.assertEqual(Store(self.path).all()[0].windows[0].used_percent, 50)

    def test_an_older_reading_does_not_replace_a_later_one(self):
        store = Store(self.path)
        self.assertTrue(store.put(Reading("codex", "home", NOW, (Window("primary", 50),))))
        self.assertFalse(store.put(Reading("codex", "home", NOW - dt.timedelta(hours=1), (Window("primary", 10),))))
        self.assertEqual(store.all()[0].windows[0].used_percent, 50)

    def test_a_failed_read_keeps_the_last_good_numbers(self):
        store = Store(self.path)
        good = Reading("codex", "home", NOW, (Window("primary", 50),), reset_passes=2)
        store.put(good)
        later = NOW + dt.timedelta(minutes=30)
        self.assertTrue(store.put(Reading("codex", "home", later, error="codex app-server did not answer")))
        kept = Store(self.path).all()[0]
        self.assertEqual((kept.windows, kept.read_at, kept.reset_passes), (good.windows, NOW, 2))
        self.assertEqual(kept.error, "codex app-server did not answer")
        # The next good read clears the error.
        store.put(Reading("codex", "home", later + dt.timedelta(minutes=30), (Window("primary", 60),)))
        self.assertEqual(store.all()[0].error, "")
        # A late good reading older than the failure does not clear it.
        store.put(Reading("codex", "late", NOW, (Window("primary", 5),)))
        store.put(Reading("codex", "late", NOW + dt.timedelta(minutes=20), error="down"))
        self.assertFalse(store.put(Reading("codex", "late", NOW + dt.timedelta(minutes=10), (Window("primary", 6),))))
        late = [r for r in store.all() if r.account == "late"][0]
        self.assertEqual((late.error, late.windows[0].used_percent, late.tried_at),
                         ("down", 5, NOW + dt.timedelta(minutes=20)))
        # Within one second too: a success started before a failure is refused.
        base = NOW + dt.timedelta(hours=2)
        store.put(Reading("codex", "subsec", base, (Window("primary", 5),)))
        store.put(Reading("codex", "subsec", base + dt.timedelta(microseconds=900000), error="down"))
        self.assertFalse(store.put(Reading("codex", "subsec", base + dt.timedelta(microseconds=100000),
                                           (Window("primary", 9),))))
        # A failure takes only its error and time; the sign-in end stays as last read.
        store.put(Reading("codex", "login", NOW, (Window("primary", 5),), login_expires_at=NOW + dt.timedelta(days=9)))
        store.put(Reading("codex", "login", later, error="down", login_expires_at=NOW + dt.timedelta(days=1)))
        self.assertEqual([r.login_expires_at for r in store.all() if r.account == "login"], [NOW + dt.timedelta(days=9)])
        # Reset passes alone are numbers too.
        store.put(Reading("codex", "passes", NOW, reset_passes=2, reset_passes_expire_at=later))
        store.put(Reading("codex", "passes", later, error="down"))
        passes = [r for r in store.all() if r.account == "passes"][0]
        self.assertEqual((passes.reset_passes, passes.reset_passes_expire_at, passes.read_at), (2, later, NOW))
        # With nothing before, the failed read is kept as it came.
        store.put(Reading("codex", "new", later, error="not signed in"))
        self.assertEqual([r.error for r in store.all() if r.account == "new"], ["not signed in"])


if __name__ == "__main__":
    unittest.main()

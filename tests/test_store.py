import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from quotalens.reading import Reading, Window
from quotalens.store import Store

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

    def test_a_broken_file_is_moved_aside(self):
        self.path.parent.mkdir(parents=True)
        for broken in (b"{not json", b"\xff", b'{"format":1,"readings":null}', b'{"format":1}',
                       b'{"format":1,"readings":[{"service":"codex"}]}'):
            self.path.write_bytes(broken)
            with self.assertLogs("quotalens.store", "WARNING"):
                store = Store(self.path)
            self.assertEqual(store.all(), [], broken)
            self.assertFalse(self.path.exists())
        # Each one is kept under its own name.
        self.assertEqual(len(list(self.path.parent.glob("readings.json.bad-*"))), 5)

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
        with mock.patch("quotalens.store.dt") as fake:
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


if __name__ == "__main__":
    unittest.main()

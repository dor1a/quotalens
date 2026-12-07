import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from quotalens.watcher import Account, Config, find_accounts, parse_accounts, run_once

GOOD = {"QUOTALENS_SERVER": "http://server:8080", "QUOTALENS_TOKEN": "t"}


class WatcherConfigTest(unittest.TestCase):
    def test_accounts_and_defaults(self):
        config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS": "claude:work, codex:home"})
        self.assertEqual(config.accounts, (Account("claude", "work"), Account("codex", "home")))
        self.assertEqual(config.interval, 1800)
        self.assertEqual(Config.from_env({**GOOD, "QUOTALENS_SERVER": "http://server:8080/"}).server,
                         "http://server:8080")
        for url in ("https://quotalens.example.com/base", "http://[::1]:8080", "http://10.0.0.5"):
            self.assertEqual(Config.from_env({**GOOD, "QUOTALENS_SERVER": url}).server, url)

    def test_bad_settings_are_refused(self):
        bad = [{**GOOD, "QUOTALENS_SERVER": ""}, {**GOOD, "QUOTALENS_SERVER": "server:8080"},
               {**GOOD, "QUOTALENS_TOKEN": ""}, {**GOOD, "QUOTALENS_INTERVAL": "60"},
               {**GOOD, "QUOTALENS_INTERVAL": "ten"}, {**GOOD, "QUOTALENS_ACCOUNTS": "gemini:x"},
               {**GOOD, "QUOTALENS_ACCOUNTS": "claude:Work"}, {**GOOD, "QUOTALENS_ACCOUNTS": "claude:a,claude:a"},
               {**GOOD, "QUOTALENS_SERVER": "http://:8080"}, {**GOOD, "QUOTALENS_SERVER": "http://localhost:abc"},
               {**GOOD, "QUOTALENS_SERVER": "http://[broken"}, {**GOOD, "QUOTALENS_SERVER": "ftp://server"},
               {**GOOD, "QUOTALENS_SERVER": "http://u:p@server"}, {**GOOD, "QUOTALENS_SERVER": "http://server/?x=1"},
               {**GOOD, "QUOTALENS_INTERVAL": "100000000000"}, {**GOOD, "QUOTALENS_INTERVAL": "86401"},
               {**GOOD, "QUOTALENS_SERVER": "http://server?"}, {**GOOD, "QUOTALENS_SERVER": "http://server#"},
               {**GOOD, "QUOTALENS_ACCOUNTS": "claude:work,,codex:home"},
               {**GOOD, "QUOTALENS_ACCOUNTS": "claude:work,"}]
        for env in bad:
            with self.assertRaises(ValueError, msg=env):
                Config.from_env(env)

    def test_account_directory_and_codex_settings(self):
        config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS_DIR": "/srv/q", "QUOTALENS_CODEX": "/opt/codex"})
        self.assertEqual((config.accounts_dir, config.codex), ("/srv/q", "/opt/codex"))
        self.assertEqual((Config.from_env(GOOD).accounts_dir, Config.from_env(GOOD).codex), ("/accounts", "codex"))

    def test_a_failed_read_is_sent_too(self):
        config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS": "claude:work", "QUOTALENS_ACCOUNTS_DIR": "/nonexistent"})
        with mock.patch("quotalens.watcher.send") as send, self.assertLogs("quotalens.watcher", "WARNING"):
            self.assertEqual(run_once(config), 1)
        self.assertIn("login claude work", send.call_args.args[1].error)
        self.assertEqual(parse_accounts(""), ())
        self.assertEqual(parse_accounts("  "), ())


def sign_in(base: Path, service: str, name: str) -> Path:
    """An account directory with the service's sign-in file in it, as login leaves it."""
    home = base / service / name
    home.mkdir(parents=True)
    (home / {"claude": ".credentials.json", "codex": "auth.json"}[service]).write_text("{}")
    return home


class FindAccountsTest(unittest.TestCase):
    def test_signed_in_directories_are_found_and_others_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            for service, name in (("claude", "work"), ("claude", "home"), ("codex", "team-2"),
                                  ("claude", "Bad"), ("claude", "a_b")):
                sign_in(base, service, name)
            (base / "claude/note.txt").write_text("not an account")
            os.symlink(base / "claude/work", base / "claude/linked")
            (base / "claude/started").mkdir()  # a sign-in that never finished
            (base / "codex/wrong-file").mkdir()
            (base / "codex/wrong-file/.credentials.json").write_text("{}")  # Claude's file, not Codex's
            (base / "claude/linked-sign-in").mkdir()
            os.symlink(base / "claude/work/.credentials.json", base / "claude/linked-sign-in/.credentials.json")
            (base / "gemini/x").mkdir(parents=True)  # not a service the watcher reads
            (base / "gemini/x/auth.json").write_text("{}")
            self.assertEqual(find_accounts(root), (Account("claude", "home"), Account("claude", "work"),
                                                   Account("codex", "team-2")))

    def test_a_linked_service_directory_and_a_missing_one(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as elsewhere:
            sign_in(Path(elsewhere), "codex", "work")
            os.symlink(Path(elsewhere) / "codex", Path(root) / "codex")
            self.assertEqual(find_accounts(root), ())
            self.assertEqual(find_accounts(str(Path(root) / "nonexistent")), ())

    def test_no_accounts_set_reads_what_is_signed_in_each_round(self):
        with tempfile.TemporaryDirectory() as root:
            config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS_DIR": root})
            self.assertEqual(config.accounts, ())
            with mock.patch("quotalens.watcher.read_account") as read, mock.patch("quotalens.watcher.send"):
                self.assertEqual(run_once(config), 0)
                (Path(root) / "claude/work").mkdir(parents=True)  # login has started
                self.assertEqual(run_once(config), 0)
                (Path(root) / "claude/work/.credentials.json").write_text("{}")  # and finished
                self.assertEqual(run_once(config), 1)
            self.assertEqual(read.call_args.args[1], Account("claude", "work"))

    def test_a_linked_account_directory_is_not_read(self):
        with tempfile.TemporaryDirectory() as root:
            real = sign_in(Path(root), "codex", "real")
            os.symlink(real, Path(root) / "codex/alias")
            config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS": "codex:alias", "QUOTALENS_ACCOUNTS_DIR": root})
            with mock.patch("quotalens.watcher.codex.read") as read, mock.patch("quotalens.watcher.send") as send, \
                    self.assertLogs("quotalens.watcher", "WARNING"):
                self.assertEqual(run_once(config), 1)
            read.assert_not_called()
            self.assertIn("is a link", send.call_args.args[1].error)

    def test_accounts_set_are_read_alone(self):
        with tempfile.TemporaryDirectory() as root:
            sign_in(Path(root), "claude", "other")
            config = Config.from_env({**GOOD, "QUOTALENS_ACCOUNTS": "codex:home", "QUOTALENS_ACCOUNTS_DIR": root})
            with mock.patch("quotalens.watcher.read_account") as read, mock.patch("quotalens.watcher.send"):
                run_once(config)
            self.assertEqual([c.args[1] for c in read.call_args_list], [Account("codex", "home")])


if __name__ == "__main__":
    unittest.main()

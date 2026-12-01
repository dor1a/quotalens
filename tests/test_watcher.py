import unittest
from unittest import mock

from quotalens.watcher import Account, Config, parse_accounts, run_once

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


if __name__ == "__main__":
    unittest.main()

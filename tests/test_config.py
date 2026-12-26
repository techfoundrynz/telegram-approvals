import http.client
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from approvalbot.__main__ import ConfigError, InstanceLock, configure
from approvalbot.http import HTTP, NoRedirect, ProtocolError, RemoteError, retry_read

from .fakes import fake_http

ENV = {"BOT_ENABLE_NETWORK": "1", "TELEGRAM_USER_ID": "1001", "TELEGRAM_CHAT_ID": "1001",
       "TELEGRAM_BOT_TOKEN": "123:synthetic", "SEERR_URL": "http://seerr.invalid:5055",
       "SPOKARR_URL": "http://spokarr.invalid", "SEERR_EMAIL": "bot@example.invalid", "SEERR_PASSWORD": "x",
       "SPOKARR_USERNAME": "bot", "SPOKARR_PASSWORD": "x"}


class Config(unittest.TestCase):
    def test_valid_modes(self):
        self.assertEqual(configure(ENV)["interval"], 30)
        self.assertFalse(configure(ENV)["issue_writes"])
        self.assertTrue(configure({**ENV, "BOT_ENABLE_ISSUE_WRITES": "1"})["issue_writes"])
        with self.assertRaises(ConfigError):
            configure({**ENV, "BOT_ENABLE_ISSUE_WRITES": "true"})
        env = {k: v for k, v in ENV.items() if not k.startswith("SEERR_")}
        env.update(SEERR_URL=ENV["SEERR_URL"], SEERR_AUTH_MODE="api_key", SEERR_API_KEY="k")
        self.assertEqual(configure(env)["headers"], {"X-Api-Key": "k"})

    def test_unsafe_or_missing_settings_are_refused(self):
        for key in ENV:
            with self.subTest(missing=key), self.assertRaises(ConfigError):
                configure({k: v for k, v in ENV.items() if k != key})
        for change in ({"BOT_ENABLE_NETWORK": "0"}, {"TELEGRAM_CHAT_ID": "-100"}, {"TELEGRAM_USER_ID": "abc"},
                       {"SEERR_URL": "ftp://x"}, {"SEERR_URL": "http://u:p@x"}, {"SEERR_API_KEY": "k"},
                       {"SEERR_AUTH_MODE": "x"}, {"BOT_STATE_PATH": "../x"}, {"BOT_POLL_SECONDS": "0"}):
            with self.subTest(change=change), self.assertRaises(ConfigError):
                configure({**ENV, **change})

    def test_disabled_by_default_as_a_program(self):
        # Do not inspect or inherit developer credentials during offline tests.
        env = {"BOT_ENABLE_NETWORK": "0"}
        result = subprocess.run([sys.executable, "-B", "-m", "approvalbot"], env=env, capture_output=True, text=True,
                                timeout=30, cwd=Path(__file__).parent.parent)
        self.assertEqual(result.returncode, 2)
        self.assertIn("network disabled", result.stderr)

    def test_single_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = InstanceLock(Path(folder) / "s")
            with self.assertRaises(ConfigError):
                InstanceLock(Path(folder) / "s")
            lock.close()
            InstanceLock(Path(folder) / "s").close()


class Transport(unittest.TestCase):
    def test_errors_carry_no_details(self):
        for failure in (OSError("secret"), http.client.BadStatusLine("secret"), TimeoutError("secret")):
            def handler(*args, failure=failure):
                raise failure
            with self.assertRaises(RemoteError) as caught:
                fake_http("http://x.invalid", handler).request("GET", "/")
            self.assertNotIn("secret", str(caught.exception))

    def test_no_redirects_absolute_urls_or_huge_bodies(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "http://x"))
        for path in ("//x", "http://x"):
            with self.assertRaises(ProtocolError):
                HTTP("http://x.invalid").request("GET", path)
        with self.assertRaises(ProtocolError):
            fake_http("http://x.invalid", lambda *a: b"1" * 2_000_001).request("GET", "/")

    def test_retry_policy(self):
        for status, attempts in ((0, 3), (429, 3), (503, 3), (400, 1), (403, 1)):
            calls = []

            def fail(status=status, calls=calls):
                calls.append(1)
                raise RemoteError(status)
            with self.assertRaises(RemoteError):
                retry_read(fail, lambda s: None)
            self.assertEqual(len(calls), attempts)

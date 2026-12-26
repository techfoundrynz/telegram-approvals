import contextlib
import io
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from approvalbot import recovery
from approvalbot.__main__ import InstanceLock
from approvalbot.state import State
from .fakes import CHAT, TOKEN, World


class DeliveryRecovery(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "state.sqlite3"
        self.w = World(self.path)
        self.addCleanup(self.w.close)
        self.w.seerr.add(1)

    def delivery(self, ident="1", kind="request"):
        return self.w.state.db.execute("SELECT delivery_status,notified,message_id FROM notices "
                                      "WHERE source='seerr' AND kind=? AND request_id=?", (kind, ident)).fetchone()

    def test_accept_then_lost_ack_is_not_resent_even_after_restart(self):
        for photo in (False, True):
            with self.subTest(photo=photo):
                if photo:
                    self.setUp()
                    self.w.seerr.details["/api/v1/movie/501"]["posterPath"] = "/p.jpg"
                self.w.telegram.after_send = TimeoutError("synthetic lost reply")
                self.w.bot.poll()
                self.assertEqual(len(self.w.telegram.sent), 1)
                self.assertEqual(self.delivery(), ("uncertain", 0, None))
                self.w.telegram.after_send = None
                self.w.bot.poll()
                self.w.restart()
                self.w.bot.poll()
                self.assertEqual(len(self.w.telegram.sent), 1)
                self.w.tap("d")  # Authorized receipt confirms delivery, not a second send.
                self.assertEqual(self.delivery(), ("sent", 1, 7))
                self.w.tap("a")
                self.assertEqual(self.w.decisions(), ["/api/v1/request/1/decline"])

    def test_crash_after_send_and_before_ack_is_held_on_restart(self):
        self.w.telegram.after_send = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.w.bot.poll()
        self.assertEqual(self.delivery()[0], "sending")
        self.w.telegram.after_send = None
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(self.delivery()[0], "uncertain")
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_crash_after_ack_before_local_commit_is_also_held(self):
        with patch.object(self.w.state, "sent", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.w.bot.poll()
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(self.delivery()[0], "uncertain")
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_crash_after_claim_before_io_may_omit_notice_until_manual_retry(self):
        with patch.object(self.w.bot.telegram, "notify", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.w.bot.poll()
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(self.w.telegram.sent, [])
        self.assertEqual(self.delivery()[0], "uncertain")
        self.assertTrue(self.w.state.resolve_delivery("seerr", "request", "1", retry=True))
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_unknown_send_failure_is_never_retried_automatically(self):
        for failure in (500, TimeoutError(), b"not JSON", {"ok": False},
                        {"ok": True, "result": True},
                        {"ok": True, "result": {"message_id": 7, "chat": {"id": CHAT + 1}}}):
            with self.subTest(failure=failure):
                self.setUp()
                self.w.telegram.fail["sendMessage"] = failure
                self.w.bot.poll()
                self.w.telegram.fail.clear()
                self.w.restart()
                self.w.bot.poll()
                self.assertEqual(self.delivery()[0], "uncertain")
                self.assertEqual(self.w.telegram.sent, [])

    def test_definite_text_refusal_is_blocked_until_explicit_recovery(self):
        self.w.telegram.fail["sendMessage"] = {"ok": False, "error_code": 400}
        self.w.bot.poll()
        self.w.telegram.fail.clear()
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(self.delivery()[0], "blocked")
        self.assertEqual(self.w.telegram.sent, [])

    def test_photo_refusal_text_lost_ack_does_not_retry_either_message(self):
        self.w.seerr.details["/api/v1/movie/501"]["posterPath"] = "/p.jpg"
        self.w.telegram.fail["sendPhoto"] = 400
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        opener = self.w.telegram_http.opener
        self.assertEqual(opener.count("POST", "/bot" + TOKEN + "/sendPhoto"), 1)
        self.assertEqual(opener.count("POST", "/bot" + TOKEN + "/sendMessage"), 1)
        self.w.telegram.after_send = None
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual([s["method"] for s in self.w.telegram.sent], ["sendMessage"])
        self.assertEqual(self.w.telegram_http.opener.count("POST", "/bot" + TOKEN + "/sendPhoto"), 0)
        self.assertEqual(self.w.telegram_http.opener.count("POST", "/bot" + TOKEN + "/sendMessage"), 0)
        self.assertEqual(self.delivery()[0], "uncertain")
        self.w.tap()
        self.assertEqual(len(self.w.decisions()), 1)

    def test_photo_fallback_checkpoint_survives_restart(self):
        self.w.seerr.details["/api/v1/movie/501"]["posterPath"] = "/p.jpg"
        self.w.telegram.fail["sendPhoto"] = 400
        claim = self.w.state.claim_delivery
        calls = []

        def crash_before_text(token):
            calls.append(token)
            if len(calls) == 2:
                raise KeyboardInterrupt()
            return claim(token)

        with patch.object(self.w.state, "claim_delivery", side_effect=crash_before_text):
            with self.assertRaises(KeyboardInterrupt):
                self.w.bot.poll()
        self.assertEqual(self.delivery()[0], "pending")
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual([s["method"] for s in self.w.telegram.sent], ["sendMessage"])

    def test_explicit_retry_uses_same_claim_and_survives_restart(self):
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        token = self.w.token()
        self.w.telegram.after_send = None
        self.assertTrue(self.w.state.resolve_delivery("seerr", "request", "1", retry=True))
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 2)  # Explicitly accepted duplicate risk.
        self.assertEqual(self.w.token(), token)
        self.w.tap("a", index=0)
        self.w.tap("d", index=1)
        self.assertEqual(len(self.w.decisions()), 1)

    def test_issue_lost_ack_confirmed_locally_without_replay(self):
        self.w.seerr.requests.clear()
        self.w.seerr.issues = [{"id": 1}]
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        self.assertNotIn("reply_markup", self.w.telegram.sent[0])
        self.w.telegram.after_send = None
        self.w.restart()
        self.assertTrue(self.w.state.resolve_delivery("seerr", "issue", "1"))
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)
        self.w.seerr.issues.append({"id": 2})
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 2)

    def test_recovery_cannot_unlock_ambiguous_decision(self):
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        self.w.telegram.after_send = None
        self.w.seerr.decision = TimeoutError()
        self.w.tap()
        # Force a held delivery to exercise eligibility independently of callback confirmation.
        self.w.state.db.execute("UPDATE notices SET delivery_status='uncertain'")
        self.w.state.db.commit()
        self.assertFalse(self.w.state.resolve_delivery("seerr", "request", "1", retry=True))
        self.assertEqual(self.w.state.lookup(self.w.token())[-1], "uncertain")

    def test_delivery_claim_is_exclusive_across_connections(self):
        self.w.bot.poll()
        token = self.w.token()
        self.w.state.db.execute("UPDATE notices SET notified=0,delivery_status='pending'")
        self.w.state.db.commit()
        other = State(self.path)
        self.addCleanup(other.close)
        self.assertTrue(self.w.state.claim_delivery(token))
        self.assertFalse(other.claim_delivery(token))

    def test_recovery_command_is_local_locked_and_requires_explicit_risk(self):
        self.w.telegram.fail["sendMessage"] = 500
        self.w.bot.poll()
        self.w.close()
        output = io.StringIO()
        with patch.object(recovery, "ROOT", Path(self.folder.name)), contextlib.redirect_stdout(output):
            self.assertEqual(recovery.main(["--state-path", "state.sqlite3", "list"]), 0)
            self.assertIn("seerr request 1 ready uncertain", output.getvalue())
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.main(["--state-path", "state.sqlite3", "retry"])
            args = ["--state-path", "state.sqlite3", "retry", "--source", "seerr", "--kind", "request", "--id", "1"]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.main(args)
            self.assertEqual(recovery.main(args + ["--acknowledge-duplicate-risk"]), 0)
        self.w.start()
        self.w.telegram.fail.clear()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_recovery_refuses_an_active_instance_and_confirm_is_durable(self):
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        self.w.telegram.after_send = None
        with patch.object(recovery, "ROOT", Path(self.folder.name)), contextlib.redirect_stdout(io.StringIO()):
            lock = InstanceLock(self.path)
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(recovery.main(["--state-path", "state.sqlite3", "list"]), 2)
            finally:
                lock.close()
            self.assertEqual(recovery.main(["--state-path", "state.sqlite3", "confirm", "--source", "seerr",
                                            "--kind", "request", "--id", "1"]), 0)
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(self.delivery()[:2], ("sent", 1))
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_simultaneous_approve_decline_claims_have_one_winner(self):
        self.w.bot.poll()
        token, barrier = self.w.token(), threading.Barrier(2)
        winners, errors = [], []

        def decide(action):
            state = None
            try:
                state = State(self.path)
                barrier.wait(timeout=10)
                if state.claim(token):
                    winners.append(action)
                    state.finish(token, action)
            except Exception as error:
                errors.append(type(error).__name__)
                barrier.abort()
            finally:
                if state:
                    state.close()

        workers = [threading.Thread(target=decide, args=(action,)) for action in ("approved", "declined")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.w.state.lookup(token)[-1], winners[0])


class Migration(unittest.TestCase):
    def test_interrupted_migration_rolls_back_schema_and_data_together(self):
        class FailMigration(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql.startswith("UPDATE notices SET delivery_status=CASE"):
                    raise RuntimeError("synthetic migration interruption")
                return super().execute(sql, *args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            db = sqlite3.connect(path, factory=FailMigration)
            db.execute("CREATE TABLE notices (source TEXT,kind TEXT,request_id TEXT,token TEXT UNIQUE,title TEXT,"
                       "artwork TEXT,status TEXT DEFAULT 'ready',notified INTEGER DEFAULT 0,created REAL,"
                       "PRIMARY KEY(source,kind,request_id))")
            db.commit()
            try:
                with patch("approvalbot.state.sqlite3.connect", return_value=db), self.assertRaises(RuntimeError):
                    State(path)
                columns = {row[1] for row in db.execute("PRAGMA table_info(notices)")}
                self.assertNotIn("delivery_status", columns)
                self.assertNotIn("message_id", columns)
            finally:
                db.close()
            state = State(path)  # The next startup can finish the migration safely.
            state.close()

    def test_legacy_confirmed_notices_stay_sent_and_unknown_ones_require_review(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE notices (source TEXT,kind TEXT,request_id TEXT,token TEXT UNIQUE,title TEXT,"
                       "artwork TEXT,status TEXT DEFAULT 'ready',notified INTEGER DEFAULT 0,created REAL,"
                       "PRIMARY KEY(source,kind,request_id))")
            for ident, sent in (("1", 1), ("2", 0)):
                db.execute("INSERT INTO notices VALUES ('seerr','request',?,?, 'Synthetic',NULL,'ready',?,0)",
                           (ident, ident * 32, sent))
            db.commit()
            db.close()
            state = State(path)
            try:
                self.assertEqual(state.unsent("seerr", "request"), [])
                self.assertEqual(state.delivery_report(), [("seerr", "request", "2", "ready", "uncertain", None)])
                self.assertEqual(state.db.execute("SELECT delivery_status FROM notices WHERE request_id='1'").fetchone(), ("sent",))
            finally:
                state.close()

import tempfile
import unittest
from pathlib import Path

from .fakes import CHAT, USER, World


class Callbacks(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.seerr.add(1)
        self.w.bot.poll()

    def test_polling_never_decides(self):
        for _ in range(3):
            self.w.bot.poll()
        self.assertEqual(self.w.decisions(), [])
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_approve_and_decline_both_services(self):
        self.w.seerr.add(2)
        self.w.spokarr.add("abc1")
        self.w.spokarr.add("abc2")
        self.w.bot.poll()
        for message, action in enumerate("adad"):
            self.w.tap(action, index=message)
        self.assertEqual(self.w.decisions(), ["/api/v1/request/1/approve", "/api/v1/request/2/decline",
                                              "/api/requests/abc1/approve", "/api/requests/abc2/decline"])
        self.assertEqual([e["text"].split("Outcome: ")[1] for e in self.w.telegram.edits],
                         ["Approved", "Declined", "Approved (download started)", "Declined"])
        self.assertTrue(all(e["reply_markup"] == {"inline_keyboard": []} for e in self.w.telegram.edits))

    def test_requires_both_user_and_private_chat(self):
        good = {"message_id": 7, "chat": {"id": CHAT, "type": "private"}}
        for changes in ({"from": {"id": 5}}, {"from": {"id": str(USER)}}, {"from": None}, {"from": {"id": True}},
                        {"message": {**good, "chat": {"id": 5, "type": "private"}}},
                        {"message": {**good, "chat": {"id": CHAT, "type": "group"}}},
                        {"message": {**good, "chat": {"id": str(CHAT), "type": "private"}}},
                        {"message": None}, {"message": {}}):
            with self.subTest(changes=changes):
                before = len(self.w.seerr_http.opener.calls)
                self.w.tap(**changes)
                self.assertEqual(self.w.telegram.acks[-1]["text"], "Rejected")
                self.assertEqual(len(self.w.seerr_http.opener.calls), before)
        self.w.tap()  # The real owner can still decide afterwards.
        self.assertEqual(len(self.w.decisions()), 1)

    def test_malformed_and_unknown_data(self):
        for data in (None, 5, "", "a:", "x:" + "A" * 32, "a:" + "A" * 31, "a:" + "A" * 32, "a:" + "A" * 32 + "\n"):
            with self.subTest(data=data):
                self.w.tap(data=data)
        self.assertEqual(self.w.decisions(), [])

    def test_replay_and_opposite_button_send_one_decision(self):
        self.w.tap("a")
        self.w.tap("a")
        self.w.tap("d")
        self.assertEqual(self.w.decisions(), ["/api/v1/request/1/approve"])
        self.assertEqual(self.w.telegram.acks[-1]["text"], "Already approved")

    def test_claim_is_exclusive(self):
        token = self.w.token()
        self.assertTrue(self.w.state.claim(token))
        self.assertFalse(self.w.state.claim(token))

    def test_handled_elsewhere_is_not_decided(self):
        self.w.seerr.requests[0]["status"] = 2
        self.w.tap()
        self.assertEqual(self.w.decisions(), [])
        self.assertIn("No longer pending", self.w.telegram.edits[-1]["text"])

    def test_conflict_between_check_and_decision(self):
        self.w.seerr.decision = 409
        self.w.tap()
        self.assertIn("already handled", self.w.telegram.edits[-1]["text"])

    def test_failed_check_changes_nothing_and_can_be_retried(self):
        self.w.seerr.before_page = lambda skip: (_ for _ in ()).throw(TimeoutError())
        self.w.tap()
        self.assertIn("nothing changed", self.w.telegram.acks[-1]["text"])
        self.assertEqual(self.w.telegram.edits, [])
        self.w.seerr.before_page = None
        self.w.tap()
        self.assertEqual(len(self.w.decisions()), 1)

    def test_ambiguous_decision_is_locked(self):
        for failure in (TimeoutError(), 500, 404, b"<html>", {"id": 999}, b""):
            with self.subTest(failure=failure):
                w = World()
                self.addCleanup(w.close)
                w.seerr.add(1)
                w.bot.poll()
                w.seerr.decision = failure
                w.tap()
                w.seerr.decision = None
                w.bot.poll()
                w.tap("a", index=0)
                w.tap("d", index=0)
                self.assertEqual(len(w.decisions()), 1)
                self.assertEqual(len(w.telegram.sent), 1)
                self.assertIn("uncertain", w.telegram.edits[0]["text"])

    def test_refused_account_keeps_buttons_for_another_tap(self):
        self.w.seerr.decision = 403
        self.w.tap()
        edit = self.w.telegram.edits[-1]
        self.assertIn("Not applied", edit["text"])
        self.assertTrue(edit["reply_markup"]["inline_keyboard"])
        self.w.seerr.decision = None
        self.w.tap()
        self.assertEqual(self.w.seerr.requests[0]["status"], 2)

    def test_issues_have_no_buttons_and_no_decisions(self):
        self.w.seerr.issues.append({"id": 4, "issueType": 1, "media": {"mediaType": "movie", "tmdbId": 501}})
        self.w.bot.poll()
        self.assertNotIn("reply_markup", self.w.telegram.sent[-1])
        token = self.w.state.db.execute("SELECT token FROM notices WHERE kind='issue'").fetchone()[0]
        self.w.tap(token=token, index=0)
        self.assertEqual(self.w.decisions(), [])

    def test_tap_is_answered_before_a_slow_decision(self):
        order = []
        self.w.telegram.fail["answerCallbackQuery"] = lambda body: order.append("ack")
        self.w.seerr.decision = None
        original = self.w.services["seerr"].decide
        self.w.services["seerr"].decide = lambda *a: (order.append("decide"), original(*a))[1]
        self.w.tap()
        self.assertEqual(order, ["ack", "decide"])
        self.assertIn(180, self.w.seerr_http.opener.timeouts)

    def test_failed_outcome_can_be_refreshed_without_a_new_send_or_decision(self):
        self.w.telegram.fail["editMessageText"] = 400
        self.w.tap()
        self.assertEqual(len(self.w.telegram.sent), 1)
        self.w.telegram.fail.clear()
        self.w.tap()
        self.assertIn("Outcome: Already approved", self.w.telegram.edits[-1]["text"])
        self.assertEqual(len(self.w.decisions()), 1)


class Restart(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.w = World(Path(folder.name) / "state.sqlite3")
        self.addCleanup(self.w.close)
        self.w.seerr.add(1)
        self.w.bot.poll()

    def test_no_repeat_message_and_button_still_works_much_later(self):
        self.w.clock.now += 30 * 86400
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)
        self.w.tap()
        self.assertEqual(len(self.w.decisions()), 1)

    def test_processed_updates_are_not_replayed(self):
        self.w.tap()
        self.w.restart()
        self.w.bot.updates()
        self.assertEqual(self.w.decisions(), [])

    def test_crash_during_decision_is_never_retried(self):
        self.w.seerr.decision = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.w.tap()
        self.w.seerr.decision = None
        self.w.restart()
        self.w.bot.updates()  # Telegram delivers the same tap again.
        self.assertEqual(self.w.decisions(), [])
        self.assertIn("uncertain", self.w.telegram.edits[-1]["text"])

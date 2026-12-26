import html
import json
import re
import unittest

from .fakes import TOKEN, World


class Delivery(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def poster(self):
        self.w.seerr.add(1)
        self.w.seerr.details["/api/v1/movie/501"]["posterPath"] = "/p.jpg"

    def test_photo_and_caption_outcome(self):
        self.poster()
        self.w.bot.poll()
        self.assertEqual(self.w.telegram.sent[0]["method"], "sendPhoto")
        self.w.tap()
        self.assertEqual(self.w.telegram.edits[0]["method"], "editMessageCaption")

    def fail_edits(self, *failures):
        """Fail that many edits, then let the rest through. Returns the list of attempts."""
        self.poster()
        self.w.bot.poll()
        attempts, left = [], list(failures)
        self.w.telegram.fail["editMessageCaption"] = lambda body: (attempts.append(body), left.pop(0) if left else None)[1]
        return attempts

    def test_brief_failure_retries_the_edit_instead_of_sending_a_new_message(self):
        for failure in (TimeoutError(), 502, 429):
            with self.subTest(failure=failure):
                self.setUp()
                attempts = self.fail_edits(failure)
                with self.assertLogs("approvalbot", "WARNING") as logs:
                    self.w.tap()
                self.assertEqual((len(attempts), len(self.w.telegram.edits), len(self.w.telegram.sent)), (2, 1, 1))
                self.assertEqual(len(logs.output), 1)
                self.assertIn("edit_failed", logs.output[0])
                self.assertEqual(len(self.w.decisions()), 1)

    def test_edit_that_arrived_without_an_answer_sends_no_new_message(self):
        attempts = self.fail_edits(TimeoutError(), 400)
        self.w.tap()
        self.assertEqual((len(attempts), len(self.w.telegram.sent)), (2, 1))

    def test_edit_that_keeps_failing_does_not_start_an_untracked_send(self):
        for failures, tries in (([TimeoutError()] * 3, 3), ([400], 1), ([{"ok": False}], 1), ([429, 400], 2)):
            with self.subTest(failures=failures):
                self.setUp()
                attempts = self.fail_edits(*failures)
                self.w.tap()
                self.assertEqual((len(attempts), len(self.w.telegram.sent)), (tries, 1))
                self.w.telegram.fail.clear()
                self.w.tap()
                self.assertIn("Outcome: Already approved", self.w.telegram.edits[-1]["caption"])
                self.assertEqual(len(self.w.decisions()), 1)

    def test_refused_photo_falls_back_to_text_with_buttons(self):
        self.poster()
        self.w.telegram.fail["sendPhoto"] = 400
        self.w.bot.poll()
        self.assertEqual(self.w.telegram.sent[0]["method"], "sendMessage")
        self.assertTrue(self.w.token())

    def test_explicit_rate_limit_retries_at_next_poll(self):
        self.w.seerr.add(1)
        for failure in (429, {"ok": False, "error_code": 429}):
            self.w.telegram.fail["sendMessage"] = failure
            self.w.bot.poll()
            self.assertEqual(self.w.telegram.sent, [])
        self.w.telegram.fail.clear()
        self.w.bot.poll()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_one_refused_message_does_not_block_others(self):
        self.w.seerr.add(1)
        self.w.seerr.add(2)
        self.w.telegram.fail["sendMessage"] = lambda body: 400 if "Film 1" in body["text"] else None
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_one_service_down_does_not_block_the_other(self):
        self.w.seerr.password_ok = False
        self.w.spokarr.add("a1")
        with self.assertLogs("approvalbot", "WARNING"):
            self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)

    def test_failed_poll_does_not_retire_buttons(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        self.w.seerr.before_page = lambda skip: (_ for _ in ()).throw(TimeoutError())
        self.w.bot.poll()
        self.w.seerr.before_page = None
        self.w.tap()
        self.assertEqual(len(self.w.decisions()), 1)

    def test_reopened_request_gets_one_new_message_and_old_button_stays_dead(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        self.w.tap("d")
        self.w.bot.poll()
        self.w.seerr.requests[0]["status"] = 1
        self.w.bot.poll()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 2)
        self.assertIn("Film 1", self.w.telegram.sent[1]["text"])
        self.w.tap("a", index=0)
        self.assertEqual(self.w.decisions(), ["/api/v1/request/1/decline"])
        self.w.tap("a", index=1)
        self.assertEqual(self.w.decisions()[-1], "/api/v1/request/1/approve")

    def test_issue_is_announced_once_and_new_ones_are_detected(self):
        self.w.seerr.issues = [{"id": n} for n in (1, 2, 3)]
        self.w.bot.poll()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 3)
        self.w.seerr.issues.append({"id": 4})
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 4)

    def test_untrusted_text_is_escaped_bounded_and_scrubbed(self):
        self.w.seerr.add(1)
        self.w.seerr.details["/api/v1/movie/501"] = {
            "title": "<a href='x'>T</a>\u202e", "overview": f"{TOKEN} http://10.0.0.5:5055/x www.example.invalid " + "<&>" * 900}
        self.w.bot.poll()
        text = self.w.telegram.sent[0]["text"]
        self.assertTrue(text.startswith("<b>📥 SEERR — REQUEST</b>\nTitle: &lt;a href="))
        plain = html.unescape(re.sub(r"</?b>", "", text))
        self.assertLessEqual(len(plain), 900)
        for leaked in (TOKEN, "10.0.0.5", "www.example", "\u202e"):
            self.assertNotIn(leaked, text)
        self.w.tap()
        self.assertTrue(self.w.telegram.edits[0]["text"].endswith("Outcome: Approved"))

    def test_logs_contain_no_personal_or_secret_data(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        self.w.seerr.decision = 500
        with self.assertLogs("approvalbot", "WARNING") as logs:
            self.w.tap()
            self.w.telegram.fail["getUpdates"] = 500
            self.w.bot.updates()
        output = json.dumps(logs.output)
        for private in (TOKEN, "p-seerr", "Film", "Reader", ".invalid", "1001"):
            self.assertNotIn(private, output)

    def test_step_keeps_listening_between_polls(self):
        due = self.w.bot.step(float("-inf"), 30, self.w.clock, self.w.clock.sleep)
        polls = self.w.spokarr_http.opener.count("GET", "/api/requests")
        self.assertEqual(self.w.bot.step(due, 30, self.w.clock, self.w.clock.sleep), due)
        self.assertEqual(self.w.spokarr_http.opener.count("GET", "/api/requests"), polls)
        self.assertEqual(self.w.clock.slept, [])
        self.w.clock.now = due
        self.w.bot.step(due, 30, self.w.clock, self.w.clock.sleep)
        self.assertEqual(self.w.spokarr_http.opener.count("GET", "/api/requests"), polls + 1)

    def test_bad_update_batch_is_not_acknowledged(self):
        self.w.telegram.fail["getUpdates"] = lambda body: {"ok": True, "result": [{"update_id": "x"}]}
        self.assertFalse(self.w.bot.updates())
        self.assertEqual(self.w.state.offset(), 0)

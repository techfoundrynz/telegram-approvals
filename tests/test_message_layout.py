"""Synthetic message layouts, including issue-only content and durable delivery."""
import html
from pathlib import Path
import re
import tempfile
import unittest

from .fakes import TOKEN, World


class MessageLayout(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.w = World(Path(folder.name) / "state.sqlite3")
        self.addCleanup(self.w.close)

    def issue(self):
        self.w.seerr.details["/api/v1/tv/77"] = {"name": "Example Show"}
        self.w.seerr.issues = [{"id": 9, "issueType": 2, "problemSeason": 1, "problemEpisode": 3,
                                "media": {"mediaType": "tv", "tmdbId": 77},
                                "comments": [{"message": "Dialogue is missing."}, {"message": "Later comment"}]}]

    def test_issue_is_a_prominent_labeled_informational_alert(self):
        self.issue()
        self.w.bot.poll()
        message, = self.w.telegram.sent
        self.assertEqual(message["text"], "<b>🚨 SEERR — ISSUE REPORTED</b>\nTitle: Example Show\n"
                         "Issue ID: 9\nType: Audio · Season: 1 · Episode: 3\n\nDescription: Dialogue is missing."
                         "\n\nInformational only.")
        self.assertEqual((message["method"], message["parse_mode"]), ("sendMessage", "HTML"))
        self.assertNotIn("reply_markup", message)
        self.assertEqual(self.w.decisions(), [])

    def test_both_request_sources_share_the_layout_and_keep_photo_buttons(self):
        self.w.seerr.add(1)
        self.w.seerr.details["/api/v1/movie/501"]["posterPath"] = "/example.jpg"
        self.w.spokarr.add("a1", cover="https://m.media-amazon.com/images/I/example.jpg")
        self.w.bot.poll()
        for message, source, title in zip(self.w.telegram.sent, ("SEERR", "SPOKARR"), ("Film 1", "Book a1")):
            self.assertEqual(message["method"], "sendPhoto")
            self.assertTrue(message["caption"].startswith(f"<b>📥 {source} — REQUEST</b>\nTitle: {title}\n"))
            buttons = message["reply_markup"]["inline_keyboard"][0]
            self.assertEqual([button["text"] for button in buttons], ["Approve", "Decline"])
            self.assertEqual([button["callback_data"][:2] for button in buttons], ["a:", "d:"])
            self.assertNotIn("Informational only.", message["caption"])
        self.assertEqual(len(self.w.telegram.sent), 2)

    def test_issue_missing_fields_have_clear_fallbacks(self):
        self.w.seerr.issues = [{"id": 9}]
        self.w.bot.poll()
        self.assertEqual(self.w.telegram.sent[0]["text"],
                         "<b>🚨 SEERR — ISSUE REPORTED</b>\nTitle: Issue #9\nIssue ID: 9\nType: Unknown\n\n"
                         "Description: No description available\n\nInformational only.")
        self.assertNotIn("reply_markup", self.w.telegram.sent[0])

    def test_issue_text_is_escaped_scrubbed_bounded_and_keeps_footer(self):
        self.issue()
        self.w.seerr.details["/api/v1/tv/77"]["name"] = "<b>Example & Show</b>\u202e"
        self.w.seerr.issues[0]["comments"][0]["message"] = (
            f"{TOKEN} http://service.invalid/private <script>markup</script> " + "<&>" * 900)
        self.w.bot.poll()
        text = self.w.telegram.sent[0]["text"]
        self.assertIn("Title: &lt;b&gt;Example &amp; Show&lt;/b&gt;", text)
        self.assertIn("Description: [redacted] [link removed] &lt;script&gt;", text)
        self.assertTrue(text.endswith("\n\nInformational only."))
        self.assertLessEqual(len(html.unescape(re.sub(r"</?b>", "", text))), 900)
        for unsafe in (TOKEN, "service.invalid", "<script>", "\u202e"):
            self.assertNotIn(unsafe, text)
        self.assertNotIn("reply_markup", self.w.telegram.sent[0])

    def test_issue_alert_lost_ack_is_held_after_restart_without_reannouncing(self):
        self.issue()
        self.w.telegram.after_send = TimeoutError()
        self.w.bot.poll()
        self.w.telegram.after_send = None
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)
        self.assertTrue(self.w.telegram.sent[0]["text"].startswith("<b>🚨 SEERR — ISSUE REPORTED</b>"))
        self.assertEqual(self.w.state.delivery_report(), [("seerr", "issue", "9", "ready", "uncertain", None)])
        self.assertTrue(self.w.state.resolve_delivery("seerr", "issue", "9"))
        self.w.restart()
        self.w.bot.poll()
        self.assertEqual(len(self.w.telegram.sent), 1)
        self.assertEqual(self.w.decisions(), [])

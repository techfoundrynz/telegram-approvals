"""Neutral synthetic v3.5.2 issue fixtures; every HTTP call uses a fake opener."""
import contextlib
import io
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from approvalbot import recovery
from approvalbot.services import Pending
from approvalbot.state import State
from .fakes import CHAT, TOKEN, USER, World


class IssueWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "state.sqlite3"
        self.w = World(self.path, issue_writes=True)
        self.addCleanup(self.w.close)
        self.w.seerr.add_issue(1)
        self.w.seerr.add_issue(2)
        self.w.bot.poll()

    def notice_token(self, ident=1):
        return self.w.state.db.execute("SELECT token FROM notices WHERE kind='issue' AND request_id=?",
                                       (str(ident),)).fetchone()[0]

    def query(self, data, index=0, **changes):
        notice = self.w.telegram.sent[index]
        query = {"id": "synthetic-callback", "from": {"id": USER}, "data": data,
                 "message": {"message_id": notice["message_id"], "chat": {"id": CHAT, "type": "private"},
                             "text": notice["text"]}}
        query.update(changes)
        return query

    def call(self, data, index=0, **changes):
        query = self.query(data, index, **changes)
        self.w.telegram.updates.append({"update_id": len(self.w.telegram.updates) + 1, "callback_query": query})
        self.w.bot.updates()
        return query

    def op(self):
        token = self.w.state.db.execute("SELECT token FROM issue_operations ORDER BY operation_id DESC LIMIT 1").fetchone()[0]
        return self.w.state.issue_ops.get(token)

    def start(self, action="c", ident=1, index=0):
        self.call("i:" + action + ":" + self.notice_token(ident), index)
        return self.op()

    def input(self, op, body="Example reply.", **changes):
        message = {"message_id": 100 + len(self.w.telegram.updates), "from": {"id": USER},
                   "chat": {"id": CHAT, "type": "private"},
                   "reply_to_message": {"message_id": op["message_id"]},
                   "text": f"/comment {op['issue_id']} {op['code']} {body}"}
        message.update(changes)
        self.w.telegram.updates.append({"update_id": len(self.w.telegram.updates) + 1, "message": message})
        self.w.bot.updates()
        return message

    def staged(self, body="Example reply."):
        op = self.start()
        self.input(op, body)
        return self.w.state.issue_ops.get(op["token"])

    def confirm(self, op, index=0):
        return self.call(("j:s:" if op["action"] == "comment" else "j:y:") + op["token"], index)

    def test_feature_is_explicitly_disabled_by_default(self):
        w = World()
        self.addCleanup(w.close)
        w.seerr.add_issue(1)
        w.bot.poll()
        self.assertNotIn("reply_markup", w.telegram.sent[0])
        query = self.query("i:c:" + self.notice_token())
        w.bot.callback(query)
        self.assertEqual(w.telegram.acks[-1]["text"], "Issue writes are disabled")
        self.assertEqual(w.seerr.issue_posts, [])

    def test_issue_controls_identity_and_comment_need_explicit_confirmation(self):
        message = self.w.telegram.sent[0]
        self.assertTrue(message["text"].startswith("<b>🚨 SEERR — ISSUE REPORTED</b>\nTitle:"))
        self.assertIn("Issue ID: 1", message["text"])
        self.assertIn("Actions require confirmation.", message["text"])
        buttons = [b["text"] for row in message["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(buttons, ["Reply", "Resolve", "Reopen", "Refresh"])
        op = self.staged()
        self.assertEqual(op["phase"], "preview")
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.assertIn("Example reply.", self.w.telegram.edits[-1]["text"])
        self.confirm(op)
        self.assertEqual(self.w.seerr.issue_posts, [("/api/v1/issue/1/comment", {"message": "Example reply."})])
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)
        self.assertIn("Comment sent (comment ID: 101)", self.w.telegram.edits[-1]["text"])

    def test_resolve_and_reopen_are_confirmed_no_body_posts(self):
        op = self.start("r")
        self.assertEqual(self.w.seerr.issues[0]["status"], 1)
        self.confirm(op)
        self.assertEqual(self.w.seerr.issues[0]["status"], 2)
        self.assertIn("Issue resolved.", self.w.telegram.edits[-1]["text"])
        op = self.start("o")
        self.assertEqual(self.w.seerr.issues[0]["status"], 2)
        self.confirm(op)
        self.assertEqual(self.w.seerr.issues[0]["status"], 1)
        self.assertEqual(self.w.seerr.issue_posts, [("/api/v1/issue/1/resolved", None), ("/api/v1/issue/1/open", None)])
        self.assertIn("Issue reopened.", self.w.telegram.edits[-1]["text"])

    def test_matching_status_and_refresh_do_not_write(self):
        self.call("i:o:" + self.notice_token())
        self.call("i:v:" + self.notice_token())
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.assertIn("Status: Open", self.w.telegram.edits[-1]["text"])

    def test_wrong_owner_or_chat_never_reads_or_writes_issue(self):
        for changes in ({"from": {"id": USER + 1}}, {"from": {"id": str(USER)}}, {"from": {"id": True}},
                        {"message": {"message_id": 7, "chat": {"id": CHAT + 1, "type": "private"}}},
                        {"message": {"message_id": 7, "chat": {"id": CHAT, "type": "group"}}},
                        {"message": {"message_id": 7, "chat": {"id": str(CHAT), "type": "private"}}}):
            before = len(self.w.seerr_http.opener.calls)
            self.call("i:c:" + self.notice_token(), **changes)
            self.assertEqual(len(self.w.seerr_http.opener.calls), before)
            self.assertEqual(self.w.telegram.acks[-1]["text"], "Rejected")
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_confirmation_requires_owner_and_exact_bound_message(self):
        op = self.staged()
        for changes in ({"from": {"id": USER + 1}},
                        {"message": {"message_id": 8, "chat": {"id": CHAT, "type": "private"}}}):
            self.call("j:s:" + op["token"], **changes)
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.confirm(op)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_notice_token_on_a_different_issues_message_is_rejected(self):
        before = len(self.w.seerr_http.opener.calls)
        self.call("i:c:" + self.notice_token(1), index=1)
        self.assertEqual(len(self.w.seerr_http.opener.calls), before)
        self.assertEqual(self.w.state.db.execute("SELECT COUNT(*) FROM issue_operations").fetchone()[0], 0)
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_comment_input_requires_owner_private_chat_reply_id_issue_and_code(self):
        op = self.start()
        for changes in ({"from": {"id": USER + 1}}, {"chat": {"id": CHAT + 1, "type": "private"}},
                        {"chat": {"id": CHAT, "type": "group"}}, {"reply_to_message": None},
                        {"reply_to_message": {"message_id": 8}},
                        {"text": f"/comment 2 {op['code']} Wrong issue"},
                        {"text": "/comment 1 000000000000 Unknown draft"}):
            before = len(self.w.seerr_http.opener.calls)
            self.input(op, **changes)
            self.assertEqual(len(self.w.seerr_http.opener.calls), before)
            self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "awaiting_text")
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_comment_confirmation_replay_never_duplicates_comment(self):
        op = self.staged()
        self.confirm(op)
        self.confirm(op)
        self.call("j:y:" + op["token"])
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)
        self.assertIn("No write repeated", self.w.telegram.edits[-1]["text"])

    def test_old_confirmation_cannot_resolve_again_after_reopen(self):
        resolved = self.start("r")
        self.confirm(resolved)
        reopened = self.start("o")
        self.confirm(reopened)
        self.confirm(resolved)
        self.assertEqual(self.w.seerr.issues[0]["status"], 1)
        self.assertEqual(len(self.w.seerr.issue_posts), 2)

    def test_cancel_and_superseding_action_invalidate_old_draft(self):
        op = self.staged()
        self.call("j:x:" + op["token"])
        self.confirm(op)
        self.assertEqual(self.w.seerr.issue_posts, [])
        old = self.staged()
        new = self.start("r")
        self.confirm(old)
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.confirm(new)
        self.assertEqual(self.w.seerr.issues[0]["status"], 2)

    def test_draft_expiry_does_not_expire_the_issue_notice(self):
        op = self.staged()
        self.w.clock.now += 1801
        self.confirm(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "expired")
        self.assertEqual(self.w.seerr.issue_posts, [])
        new = self.start("r")
        self.confirm(new)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_changed_issue_blocks_comment_or_status_before_post(self):
        for action in ("c", "r"):
            op = self.staged() if action == "c" else self.start(action)
            self.w.seerr.issues[0]["comments"].append({"id": 500 + len(self.w.seerr.issues[0]["comments"]), "message": "Another comment"})
            self.confirm(op)
            self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "stale")
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_change_while_composing_blocks_staging(self):
        op = self.start()
        self.w.seerr.issues[0]["status"] = 2
        self.input(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "stale")
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_unknown_status_or_malformed_get_fails_closed(self):
        self.w.seerr.issues[0]["status"] = 99
        self.call("i:r:" + self.notice_token())
        self.assertEqual(self.w.state.db.execute("SELECT COUNT(*) FROM issue_operations").fetchone()[0], 0)
        self.w.seerr.issues[0]["status"] = 1
        self.w.seerr.issues[0]["comments"] = [{"message": "No ID"}]
        self.call("i:c:" + self.notice_token())
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_failed_fresh_get_preserves_preview_for_explicit_retry(self):
        op = self.staged()
        handler = self.w.seerr_http.opener.handler
        self.w.seerr_http.opener.handler = lambda method, path, query, body: 500 if path == "/api/v1/issue/1" else handler(method, path, query, body)
        self.confirm(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "preview")
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.assertEqual(self.w.telegram.edits[-1]["reply_markup"]["inline_keyboard"][0][0]["text"], "Send comment")
        self.w.seerr_http.opener.handler = handler
        self.confirm(op)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_missing_manage_permission_refuses_other_users_issue_without_retries(self):
        self.w.seerr.issue_manage = False
        self.w.seerr.issue_create = True
        for action in ("c", "r"):
            op = self.staged() if action == "c" else self.start(action)
            self.confirm(op)
            self.confirm(op)
            self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "refused")
        self.assertEqual(len(self.w.seerr.issue_posts), 2)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 1)
        self.assertEqual(self.w.seerr.issues[0]["status"], 1)
        self.assertFalse(self.w.seerr.issue_manage)

    def test_read_only_issue_permission_cannot_post_or_change_status(self):
        self.w.seerr.issue_manage, self.w.seerr.issue_create = False, False
        op = self.staged()
        self.confirm(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "refused")
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 1)
        self.assertEqual(self.w.seerr.issues[0]["status"], 1)

    def test_create_issue_permission_allows_only_owned_issue_writes(self):
        self.w.seerr.issue_manage, self.w.seerr.issue_create = False, True
        self.w.seerr.issues[0]["createdBy"]["id"] = 9
        self.confirm(self.staged())
        self.confirm(self.start("r"))
        self.assertEqual(self.w.seerr.issues[0]["status"], 2)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)

    def test_comment_and_status_success_allow_new_explicit_operations(self):
        self.confirm(self.staged("First explicit reply."))
        self.confirm(self.staged("Second explicit reply."))
        self.confirm(self.start("r"))
        self.assertEqual(len(self.w.seerr.issue_posts), 3)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 3)

    def test_lost_comment_ack_locks_issue_and_survives_restart(self):
        op = self.staged()
        self.w.seerr.after_issue_write = TimeoutError()
        self.confirm(op)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)
        self.w.seerr.after_issue_write = None
        self.w.restart()
        self.w.bot.updates()
        self.confirm(op)
        self.start("r")
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(len(self.w.telegram.sent), 2)
        self.assertIn("Outcome uncertain", self.w.telegram.edits[-1]["text"])

    def test_crash_after_comment_applied_never_retries_on_update_replay(self):
        op = self.staged()
        self.w.seerr.after_issue_write = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.confirm(op)
        self.w.seerr.after_issue_write = None
        self.w.restart()
        self.w.bot.updates()
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)

    def test_crash_before_post_requires_manual_review_too(self):
        op = self.staged()
        with patch.object(self.w.services["seerr"], "write_issue", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.confirm(op)
        self.w.restart()
        self.w.bot.updates()
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
        self.assertEqual(self.w.seerr.issue_posts, [])

    def test_crash_after_success_response_before_recording_is_held(self):
        op = self.staged()
        with patch.object(self.w.state.issue_ops, "finish", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.confirm(op)
        self.w.restart()
        self.w.bot.updates()
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(len(self.w.seerr.issues[0]["comments"]), 2)

    def test_draft_and_preview_survive_restart_and_old_input_cannot_replace_body(self):
        op = self.start()
        self.w.restart()
        message = self.input(op, "Original draft.")
        self.w.restart()
        self.input(op, "Replacement must not overwrite.", message_id=message["message_id"])
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["body"], "Original draft.")
        self.confirm(op)
        self.assertEqual(self.w.seerr.issue_posts[0][1], {"message": "Original draft."})

    def test_unknown_write_result_is_held_without_automatic_retry(self):
        for failure in (500, TimeoutError(), b"not JSON", {"id": 1},
                        {"id": 2, "status": 1, "comments": []},
                        {"id": 1, "status": 99, "comments": []}):
            with self.subTest(failure=type(failure).__name__):
                self.setUp()
                op = self.staged()
                self.w.seerr.issue_write_result = failure
                self.confirm(op)
                self.w.seerr.issue_write_result = None
                self.confirm(op)
                self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
                self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_response_without_a_new_matching_comment_is_uncertain(self):
        op = self.staged("Example problem.")  # Already present on the issue.
        self.w.seerr.issue_write_result = dict(self.w.seerr.issues[0])
        self.confirm(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")

    def test_lost_status_ack_is_not_reapplied(self):
        op = self.start("r")
        self.w.seerr.after_issue_write = TimeoutError()
        self.confirm(op)
        self.w.seerr.after_issue_write = None
        self.w.restart()
        self.confirm(op)
        self.call("i:o:" + self.notice_token())
        self.assertEqual(self.w.seerr.issues[0]["status"], 2)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_status_success_response_must_match_requested_target(self):
        op = self.start("r")
        self.w.seerr.issue_write_result = dict(self.w.seerr.issues[0])
        self.confirm(op)
        self.confirm(op)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")
        self.assertEqual(len(self.w.seerr.issue_posts), 1)

    def test_uncertain_issue_does_not_block_another_issue(self):
        op = self.staged()
        self.w.seerr.after_issue_write = TimeoutError()
        self.confirm(op)
        self.w.seerr.after_issue_write = None
        other = self.start("c", ident=2, index=1)
        self.input(other, "Another issue reply.")
        self.confirm(other, index=1)
        self.assertEqual(self.w.state.issue_ops.get(other["token"])["phase"], "complete")
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "uncertain")

    def test_outcome_edit_failure_does_not_send_fallback_or_repeat_write(self):
        op = self.staged()
        self.w.telegram.fail["editMessageText"] = 500
        self.confirm(op)
        self.w.telegram.fail.clear()
        self.confirm(op)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(len(self.w.telegram.sent), 2)
        self.assertIn("Comment sent", self.w.telegram.edits[-1]["text"])

    def test_comment_validation_and_safe_escaped_preview(self):
        op = self.start()
        for body in (" " * 2, "x" * 401, "Control\x00text", "Control\ttext", "Configured " + TOKEN):
            self.input(op, body)
            self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "awaiting_text")
        self.input(op, "<b>Example & text</b> https://example.invalid/reference")
        text = self.w.telegram.edits[-1]["text"]
        self.assertIn("&lt;b&gt;Example &amp; text&lt;/b&gt;", text)
        self.assertNotIn("example.invalid", text)
        self.assertIn("links hidden; original text will be posted", text)
        self.confirm(op)
        self.assertEqual(self.w.seerr.issue_posts[-1][1]["message"], "<b>Example & text</b> https://example.invalid/reference")

    def test_full_bounded_preview_survives_long_legacy_title_and_markup(self):
        self.w.state.db.execute("UPDATE notices SET title=? WHERE request_id='1' AND kind='issue'", ("T" * 600,))
        self.w.state.db.commit()
        body = "<&>" * 132 + "END!"
        op = self.staged(body)
        self.assertIn("END!", self.w.telegram.edits[-1]["text"])
        self.assertIn("Tap Send comment", self.w.telegram.edits[-1]["text"])
        self.confirm(op)
        self.assertEqual(self.w.seerr.issue_posts[-1][1], {"message": body})

    def test_known_old_notice_can_be_refreshed_without_resending(self):
        self.input({"issue_id": "1", "code": "unused", "message_id": 7}, text="/issue 1")
        self.assertIn("Status: Open", self.w.telegram.edits[-1]["text"])
        self.assertIn("Reply", str(self.w.telegram.edits[-1]["reply_markup"]))
        before = len(self.w.telegram.edits)
        self.input({"issue_id": "2", "code": "unused", "message_id": 7}, text="/issue 2")
        self.assertEqual(len(self.w.telegram.edits), before)
        self.assertEqual(len(self.w.telegram.sent), 2)

    def test_request_claims_and_issue_notifications_remain_independent(self):
        self.w.seerr.add(1)
        self.w.bot.poll()
        self.w.tap("a", index=2)
        self.confirm(self.staged())
        self.w.bot.poll()
        self.assertEqual(self.w.decisions(), ["/api/v1/request/1/approve"])
        self.assertEqual(len(self.w.telegram.sent), 3)

    def test_issue_claim_race_has_only_one_winner(self):
        op = self.staged()
        barrier, winners, errors = threading.Barrier(2), [], []

        def claim():
            state = None
            try:
                state = State(self.path, self.w.clock)
                barrier.wait(timeout=10)
                winners.append(state.issue_ops.claim(op["token"]))
            except Exception as error:
                errors.append(type(error).__name__)
                barrier.abort()
            finally:
                if state:
                    state.close()

        workers = [threading.Thread(target=claim) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(winners), [False, True])

    def test_same_input_message_racing_across_issues_is_staged_only_once(self):
        first, second = self.start(), self.start(ident=2, index=1)
        barrier, winners, errors = threading.Barrier(2), [], []

        def stage(op):
            state = None
            try:
                state = State(self.path, self.w.clock)
                barrier.wait(timeout=10)
                winners.append(state.issue_ops.stage(op["token"], "Synthetic input.", 500))
            except Exception as error:
                errors.append(type(error).__name__)
                barrier.abort()
            finally:
                if state:
                    state.close()

        workers = [threading.Thread(target=stage, args=(op,)) for op in (first, second)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(winners), [False, True])

    def test_recovery_records_review_but_never_retries_or_resurrects_old_confirmation(self):
        op = self.staged()
        self.w.seerr.after_issue_write = TimeoutError()
        self.confirm(op)
        self.w.seerr.after_issue_write = None
        with patch.object(recovery, "ROOT", Path(self.folder.name)), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(recovery.main(["--state-path", "state.sqlite3", "issue-list"]), 0)
            self.assertIn("1 1 comment uncertain", output.getvalue())
            args = ["--state-path", "state.sqlite3", "issue-record", "--operation", str(op["operation_id"]),
                    "--verified-result", "applied"]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.main(args)
            self.assertEqual(recovery.main(args + ["--acknowledge-review"]), 0)
        self.confirm(op)
        self.assertEqual(len(self.w.seerr.issue_posts), 1)
        self.assertEqual(self.w.state.issue_ops.get(op["token"])["phase"], "reconciled")
        self.confirm(self.start("r"))
        self.assertEqual(len(self.w.seerr.issue_posts), 2)

    def test_legacy_notice_binding_is_explicit_and_never_sends_or_unlocks_writes(self):
        self.w.state.db.execute("UPDATE notices SET message_id=NULL WHERE kind='issue' AND request_id='1'")
        self.w.state.db.commit()
        with patch.object(recovery, "ROOT", Path(self.folder.name)), contextlib.redirect_stdout(io.StringIO()):
            args = ["--state-path", "state.sqlite3", "issue-bind", "--id", "1", "--message-id", "7"]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.main(args)
            self.assertEqual(recovery.main(args + ["--acknowledge-review"]), 0)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(recovery.main(["--state-path", "state.sqlite3", "issue-bind", "--id", "2",
                                                "--message-id", "7", "--acknowledge-review"]), 2)
        self.assertEqual(len(self.w.telegram.sent), 2)
        self.assertEqual(self.w.seerr.issue_posts, [])
        self.input({"issue_id": "1", "code": "unused", "message_id": 7}, text="/issue 1")
        self.assertIn("Issue ID: 1", self.w.telegram.edits[-1]["text"])

    def test_secret_safe_error_logs(self):
        op = self.staged("Neutral operator text.")
        self.w.seerr.issue_write_result = TimeoutError("synthetic secret")
        with self.assertLogs("approvalbot", "WARNING") as logs:
            self.confirm(op)
        output = " ".join(logs.output)
        for private in (TOKEN, op["token"], op["code"], "Neutral operator text", "synthetic secret", "example.invalid"):
            self.assertNotIn(private, output)


class IssueMigrationTests(unittest.TestCase):
    def test_prior_layout_database_migrates_without_resetting_delivery_or_offset(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            state = State(path)
            state.advance(20)
            state.observe("seerr", "request", [Pending("3", "Synthetic request")])
            token = state.unsent("seerr", "request")[0][0]
            state.sent(token, 30)
            state.claim(token)
            state.finish(token, "uncertain")
            state.db.execute("DROP TABLE issue_operations")
            state.db.commit()
            state.close()
            state = State(path)
            try:
                self.assertEqual(state.offset(), 21)
                self.assertEqual(state.issue_ops.report(), [])
                self.assertEqual(state.lookup(token)[-1], "uncertain")
                self.assertEqual(state.db.execute("SELECT delivery_status,message_id FROM notices WHERE token=?",
                                                 (token,)).fetchone(), ("sent", 30))
                columns = {row[1] for row in state.db.execute("PRAGMA table_info(notices)")}
                self.assertIn("delivery_status", columns)
            finally:
                state.close()

    def test_new_issue_table_and_index_are_created_atomically(self):
        class FailIssueIndex(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql.startswith("CREATE UNIQUE INDEX IF NOT EXISTS issue_operation_active"):
                    raise RuntimeError("synthetic schema interruption")
                return super().execute(sql, *args, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.sqlite3"
            db = sqlite3.connect(path, factory=FailIssueIndex)
            try:
                with patch("approvalbot.state.sqlite3.connect", return_value=db), self.assertRaises(RuntimeError):
                    State(path)
                self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='issue_operations'").fetchone())
            finally:
                db.close()
            state = State(path)
            self.assertEqual(state.issue_ops.report(), [])
            state.close()

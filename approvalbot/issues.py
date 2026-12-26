"""Explicit, issue-bound Telegram drafts and single-attempt Seerr issue writes."""
import logging
import re

from .http import ProtocolError, RemoteError
from .services import label

LOG = logging.getLogger("approvalbot")
FAILURES = (ProtocolError, RemoteError)
STATUS = {1: "Open", 2: "Resolved"}
HELD = "Outcome uncertain. Do not resend; review Seerr and reconcile locally."


class IssueWorkflow:
    def __init__(self, bot):
        self.bot, self.state, self.telegram = bot, bot.state, bot.telegram
        self.ops = self.state.issue_ops
        self.service = bot.services.get("seerr")

    @staticmethod
    def buttons(token):
        return {"inline_keyboard": [[{"text": "Reply", "callback_data": "i:c:" + token},
                                     {"text": "Resolve", "callback_data": "i:r:" + token},
                                     {"text": "Reopen", "callback_data": "i:o:" + token}],
                                    [{"text": "Refresh", "callback_data": "i:v:" + token}]]}

    @staticmethod
    def confirmation(op):
        return {"inline_keyboard": [[
            {"text": "Send comment" if op["action"] == "comment" else "Confirm " + ("resolve" if op["action"] == "resolved" else "reopen"),
             "callback_data": ("j:s:" if op["action"] == "comment" else "j:y:") + op["token"]},
            {"text": "Cancel", "callback_data": "j:x:" + op["token"]}]]}

    def notice(self, token):
        row = self.state.db.execute("SELECT request_id,title FROM notices WHERE token=? AND source='seerr' AND kind='issue'",
                                    (token,)).fetchone()
        return {"id": row[0], "title": label(row[1].split("\n")[0], "Title unavailable", 150), "token": token} if row else None

    def notice_matches(self, notice, message_id):
        known = self.state.db.execute("SELECT message_id FROM notices WHERE token=?", (notice["token"],)).fetchone()[0]
        conflict = self.state.db.execute("SELECT 1 FROM notices WHERE message_id=? AND token!=?",
                                        (message_id, notice["token"])).fetchone()
        return not conflict and (known is None or known == message_id)

    def show(self, notice, message_id, text, buttons=None):
        content = (f"🚨 SEERR — ISSUE REPORTED\nIssue ID: {notice['id']}\nTitle: {notice['title']}\n\n" + text)
        if not self.telegram.edit("editMessageText", {
                "chat_id": self.bot.chat_id, "message_id": message_id, "parse_mode": "HTML",
                "text": self.telegram.render(content),
                "reply_markup": buttons if buttons is not None else self.buttons(notice["token"])}):
            LOG.warning("issue_edit_failed")

    def read(self, notice, message_id, buttons=None):
        try:
            return self.service.issue_snapshot(notice["id"])
        except FAILURES:
            LOG.warning("issue_read_failed")
            self.show(notice, message_id, "Could not verify this issue. Nothing changed; try again later.", buttons)
            return None

    def bound(self, op, query):
        return (op is not None and self.bot.authorized(query)
                and op["user_id"] == query["from"]["id"] and op["chat_id"] == query["message"]["chat"]["id"]
                and type(query["message"].get("message_id")) is int
                and op["message_id"] == query["message"]["message_id"])

    def available(self, op, notice):
        if op["phase"] in ("awaiting_text", "preview") and op["expires"] < self.state.now():
            self.ops.finish(op["token"], "expired")
            op["phase"] = "expired"
        if op["phase"] not in ("awaiting_text", "preview"):
            if op["phase"] in ("claimed", "uncertain"):
                text = HELD
            elif op["phase"] == "complete":
                text = self.success(op["action"], op["remote_ref"]) + " No write repeated."
            else:
                text = "This draft/action is " + op["phase"] + ". Start a new action if needed."
            self.show(notice, op["message_id"], text)
            return False
        return True

    @staticmethod
    def success(action, remote_ref):
        return (f"Comment sent (comment ID: {remote_ref})." if action == "comment" else
                "Issue resolved." if action == "resolved" else "Issue reopened.")

    def callback(self, query):
        if not self.bot.authorized(query) or self.service is None:
            return self.bot.ack(query, "Rejected")
        data = query.get("data", "")
        match = re.fullmatch(r"([ij]):([crovsyx]):([A-Za-z0-9_-]{32})", data)
        if not match:
            return self.bot.ack(query, "Rejected")
        mode, action, token = match.groups()
        message_id = query["message"].get("message_id")
        if type(message_id) is not int or message_id <= 0:
            return self.bot.ack(query, "Rejected")
        if mode == "i" and action in "crov":
            notice = self.notice(token)
            if not notice or not self.notice_matches(notice, message_id):
                return self.bot.ack(query, "No such issue notice")
            self.state.sent(token, message_id)  # Authorized callback proves delivery.
            self.bot.ack(query, "Checking issue " + notice["id"])
            snapshot = self.read(notice, message_id)
            if snapshot is None:
                return
            if action == "v":
                held = self.state.db.execute("SELECT 1 FROM issue_operations WHERE issue_id=? "
                                             "AND phase IN ('claimed','uncertain')", (notice["id"],)).fetchone()
                return self.show(notice, message_id, "Status: " + STATUS[snapshot.status] + ("\n" + HELD if held else "\nChoose an action; writes require confirmation."))
            target = {"c": "comment", "r": "resolved", "o": "open"}[action]
            if (target == "resolved" and snapshot.status == 2) or (target == "open" and snapshot.status == 1):
                return self.show(notice, message_id, "Status: " + STATUS[snapshot.status] + ". Already in that state; nothing sent.")
            op = self.ops.begin(token, notice["id"], target, snapshot.revision, snapshot.status,
                                self.bot.user_id, self.bot.chat_id, message_id)
            if op is None:
                return self.show(notice, message_id, HELD)
            if target == "comment":
                cancel = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "j:x:" + op["token"]}]]}
                return self.show(notice, message_id,
                                 f"Status: {STATUS[snapshot.status]}\nReply to THIS message with:\n"
                                 f"/comment {notice['id']} {op['code']} your comment\n\n"
                                 "Up to 400 characters. Review and tap Send comment next; nothing has been posted.", cancel)
            self.show(notice, message_id, f"Status: {STATUS[snapshot.status]}\nConfirm {'resolve' if target == 'resolved' else 'reopen'} issue {notice['id']}? Nothing has changed yet.", self.confirmation(op))
            return
        if mode != "j" or action not in "syx":
            return self.bot.ack(query, "Rejected")
        op = self.ops.get(token)
        if not self.bound(op, query):
            return self.bot.ack(query, "Rejected")
        notice = self.notice(op["notice_token"])
        if not notice or notice["id"] != op["issue_id"] or not self.notice_matches(notice, message_id):
            return self.bot.ack(query, "No such issue notice")
        self.bot.ack(query, "Checking issue " + notice["id"])
        if not self.available(op, notice):
            return
        if action == "x":
            self.ops.cancel(token)
            return self.show(notice, message_id, "Cancelled. Nothing sent.")
        if op["phase"] != "preview" or (action == "s") != (op["action"] == "comment"):
            return self.show(notice, message_id, "Rejected: no matching confirmed draft. Nothing sent.")
        snapshot = self.read(notice, message_id, self.confirmation(op))
        if snapshot is None:
            return
        if snapshot.revision != op["revision"] or snapshot.status != op["base_status"]:
            self.ops.finish(token, "stale")
            return self.show(notice, message_id, "Issue changed since this action began. Nothing sent; review and start again.")
        if not self.ops.claim(token):
            return self.show(notice, message_id, "Already being handled or expired. No additional write sent.")
        try:
            remote_ref = self.service.write_issue(snapshot, op["action"], op["body"])
        except FAILURES as error:
            status = getattr(error, "status", 0)
            LOG.warning("issue_write_failed status=%s", status)
            refused = status in (400, 401, 403)
            self.ops.finish(token, "refused" if refused else "uncertain")
            self.show(notice, message_id,
                      "Write refused. Check the dedicated account's issue permissions; nothing was retried. Start a new action only after review."
                      if refused else HELD)
        else:
            self.ops.finish(token, "complete", remote_ref)
            self.show(notice, message_id, self.success(op["action"], remote_ref))

    def message(self, message):
        query = {"from": message.get("from"), "message": message}
        if not self.bot.authorized(query) or self.service is None:
            return
        text, reply = message.get("text"), message.get("reply_to_message")
        ident = message.get("message_id")
        if not isinstance(text, str) or not isinstance(reply, dict) or type(ident) is not int or ident <= 0:
            return
        reply_id = reply.get("message_id")
        if type(reply_id) is not int or reply_id <= 0:
            return
        # Restore controls on an existing, known issue notice without resending it.
        refresh = re.fullmatch(r"/issue ([1-9][0-9]*)", text)
        if refresh:
            row = self.state.db.execute("SELECT token FROM notices WHERE source='seerr' AND kind='issue' "
                                        "AND request_id=? AND message_id=?", (refresh[1], reply_id)).fetchone()
            if row:
                # No callback ID exists for a text message: just refresh without an acknowledgement call.
                notice = self.notice(row[0])
                snapshot = self.read(notice, reply_id)
                if snapshot:
                    held = self.state.db.execute("SELECT 1 FROM issue_operations WHERE issue_id=? "
                                                 "AND phase IN ('claimed','uncertain')", (notice["id"],)).fetchone()
                    self.show(notice, reply_id, "Status: " + STATUS[snapshot.status] +
                              ("\n" + HELD if held else ". Choose an action; writes require confirmation."))
            return
        match = re.fullmatch(r"/comment ([1-9][0-9]*) ([0-9a-f]{12}) ([\s\S]+)", text)
        if not match:
            return
        issue_id, code, body = match.groups()
        op = self.ops.by_code(code)
        bound_query = {"from": message["from"], "message": {"chat": message["chat"], "message_id": reply_id}}
        if not self.bound(op, bound_query) or op["issue_id"] != issue_id or op["action"] != "comment":
            return
        notice = self.notice(op["notice_token"])
        if not notice or not self.notice_matches(notice, reply_id) or not self.available(op, notice):
            return
        if op["phase"] != "awaiting_text":
            return self.preview(notice, op)
        if (not body.strip() or len(body) > 400 or any(not c.isprintable() and c != "\n" for c in body)
                or any(secret in body for secret in self.telegram.secrets)):
            return self.show(notice, reply_id, "Invalid comment: use 1–400 characters without control characters or configured secrets. Nothing sent.")
        snapshot = self.read(notice, reply_id)
        if snapshot is None:
            return
        if snapshot.revision != op["revision"]:
            self.ops.finish(op["token"], "stale")
            return self.show(notice, reply_id, "Issue changed while composing. Nothing sent; start a new draft.")
        if not self.ops.stage(op["token"], body, ident):
            return self.show(notice, reply_id, "Input already handled or draft expired. Nothing sent.")
        self.preview(notice, self.ops.get(op["token"]))

    def preview(self, notice, op):
        self.show(notice, op["message_id"], "Comment preview (links hidden; original text will be posted):\n" + op["body"] +
                  "\n\nTap Send comment to explicitly post this to issue " + op["issue_id"] + ".", self.confirmation(op))

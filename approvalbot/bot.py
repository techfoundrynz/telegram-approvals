import html
import logging
import re
import time

from .http import ProtocolError, RemoteError, retry_read
from .services import safe_artwork

LOG = logging.getLogger("approvalbot")
FAILURES = (RemoteError, ProtocolError)
TEXT_LIMIT = 900  # Telegram photo captions allow 1024 characters.
EDIT_TIMEOUT = 10  # Seconds per attempt. Other taps wait meanwhile.
OUTCOME = "\n\nOutcome: "
SETTLED = {"approved": "Already approved", "declined": "Already declined", "stale": "No longer pending",
           "claimed": "Already being handled", "uncertain": "Outcome uncertain; check the service"}


def log_failure(event, source, kind, error):
    # Fixed words and an HTTP status only: never URLs, titles, IDs, payloads or exception text.
    LOG.warning("%s source=%s kind=%s status=%s", event, source, kind, getattr(error, "status", "invalid"))


class Telegram:
    def __init__(self, http, chat_id, sleep=time.sleep, secrets=()):
        self.http, self.chat_id, self.sleep = http, chat_id, sleep
        self.secrets = sorted((s for s in secrets if s), key=len, reverse=True)
        self.issue_writes = False

    def clean(self, value, limit=TEXT_LIMIT):
        for secret in self.secrets:
            value = value.replace(secret, "[redacted]")
        value = re.sub(r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>]+", "[link removed]", value)
        value = "".join(c for c in value if c.isprintable() or c == "\n")
        return value[:limit - 1] + "…" if len(value) > limit else value

    def render(self, value, suffix=""):
        """Escaped HTML with a bold first line. The suffix always survives truncation."""
        value = self.clean(value, TEXT_LIMIT - len(suffix))
        heading, newline, rest = value.partition("\n")
        return f"<b>{html.escape(heading)}</b>{newline}{html.escape(rest)}{html.escape(suffix)}"

    def call(self, method, payload, timeout=None):
        result = self.http.request("POST", "/" + method, payload, timeout=timeout)
        if not isinstance(result, dict) or result.get("ok") is not True:
            code = result.get("error_code") if isinstance(result, dict) else None
            if type(code) is int and 400 <= code <= 599:
                raise RemoteError(code)
            raise ProtocolError("Telegram API failure")
        return result.get("result")

    def updates(self, offset):
        updates = retry_read(lambda: self.call("getUpdates", {
            "offset": offset, "timeout": 20,
            "allowed_updates": ["callback_query", "message"] if self.issue_writes else ["callback_query"]}), self.sleep)
        if not isinstance(updates, list):
            raise ProtocolError("invalid updates")
        return updates

    @staticmethod
    def buttons(token):
        return {"inline_keyboard": [[{"text": "Approve", "callback_data": "a:" + token},
                                     {"text": "Decline", "callback_data": "d:" + token}]] if token else []}

    def notify(self, source, kind, title, token, artwork=None):
        heading = (f"📥 {source.upper()} — REQUEST" if kind == "request" else
                   f"🚨 {source.upper()} — ISSUE REPORTED")
        payload = {"chat_id": self.chat_id, "parse_mode": "HTML"}
        if kind == "request":
            payload["reply_markup"] = self.buttons(token)
        elif self.issue_writes:
            from .issues import IssueWorkflow
            payload["reply_markup"] = IssueWorkflow.buttons(token)
        text = self.render(heading + "\nTitle: " + title,
                           ("\n\nActions require confirmation." if self.issue_writes else "\n\nInformational only.")
                           if kind == "issue" else "")
        if kind == "request" and safe_artwork(artwork):
            result = self.call("sendPhoto", {**payload, "photo": artwork, "caption": text})
        else:
            result = self.call("sendMessage", {**payload, "text": text})
        ident = result.get("message_id") if isinstance(result, dict) else None
        chat = result.get("chat") if isinstance(result, dict) else None
        if (type(ident) is not int or ident <= 0 or not isinstance(chat, dict)
                or type(chat.get("id")) is not int or chat["id"] != self.chat_id):
            raise ProtocolError("delivery not confirmed")
        return ident

    def outcome(self, query, answer, token=None):
        """Write the result into the message. Buttons stay only if a token is given."""
        message = query["message"]
        key = "caption" if message.get("photo") else "text"
        original = message.get(key)
        original = original.split(OUTCOME)[0] if isinstance(original, str) else "Request"
        if self.edit("editMessageCaption" if key == "caption" else "editMessageText", {
                "chat_id": self.chat_id, "message_id": message.get("message_id"), "parse_mode": "HTML",
                key: self.render(original, OUTCOME + answer), "reply_markup": self.buttons(token)}):
            return
        # An untracked fallback send has the same lost-acknowledgement problem as a new notice.
        # The decision is durable; a later tap can safely retry this edit without a new decision.
        raise ProtocolError("outcome edit unconfirmed")

    def edit(self, method, payload):
        """Repeating the same edit is harmless, so retry it. Returns False if it did not get through."""
        for attempt in range(3):
            if attempt:
                self.sleep(attempt)
            try:
                self.call(method, payload, timeout=EDIT_TIMEOUT)
                return True
            except FAILURES as error:
                status = getattr(error, "status", None)
                log_failure("edit_failed", "telegram", "outcome", error)
                if status is None or (status not in (0, 408, 429) and status < 500):
                    return False
        return False

    def ack(self, callback_id, text):
        retry_read(lambda: self.call("answerCallbackQuery", {
            "callback_query_id": callback_id, "text": text}), self.sleep)


class Bot:
    def __init__(self, state, services, telegram, user_id, chat_id, issue_writes=False):
        if type(user_id) is not int or type(chat_id) is not int or user_id <= 0 or chat_id <= 0:
            raise ValueError("positive numeric private user and chat IDs required")
        self.state, self.services, self.telegram = state, services, telegram
        self.user_id, self.chat_id = user_id, chat_id
        self.telegram.issue_writes = issue_writes
        from .issues import IssueWorkflow
        self.issues = IssueWorkflow(self) if issue_writes else None

    def poll(self):
        for source, service in self.services.items():
            for kind in ("request", "issue") if hasattr(service, "issues") else ("request",):
                try:
                    known = self.state.known(source, kind)
                    items = service.pending(known) if kind == "request" else service.issues(known)
                except FAILURES as error:
                    log_failure("poll_failed", source, kind, error)
                    continue
                self.state.observe(source, kind, items)
                self.deliver(source, kind)

    def deliver(self, source, kind):
        for token, title, artwork in self.state.unsent(source, kind):
            if not self.state.claim_delivery(token):
                continue
            try:
                message_id = self.telegram.notify(source, kind, title, token, artwork)
            except FAILURES as error:
                if getattr(error, "status", 0) == 400 and kind == "request" and safe_artwork(artwork):
                    # A definitive photo refusal permits text, with its own durable send claim.
                    if self.state.photo_refused(token) and self.state.claim_delivery(token):
                        try:
                            message_id = self.telegram.notify(source, kind, title, token)
                        except FAILURES as fallback_error:
                            error = fallback_error
                        else:
                            self.state.sent(token, message_id)
                            continue
                log_failure("notify_failed", source, kind, error)
                code = getattr(error, "status", 0)
                # Telegram's explicit 429 means not accepted. Other ambiguous errors are held.
                disposition = "pending" if code == 429 else "blocked" if code in (400, 401, 403, 404) else "uncertain"
                self.state.delivery_failed(token, disposition)
                if disposition == "uncertain":
                    LOG.warning("delivery_review_required")
                if code == 429:
                    return
                continue  # Other notices/services need not be held by one ambiguous delivery.
            self.state.sent(token, message_id)

    def authorized(self, query):
        sender, message = query.get("from"), query.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        return (isinstance(sender, dict) and isinstance(chat, dict)
                and type(sender.get("id")) is int and sender["id"] == self.user_id
                and type(chat.get("id")) is int and chat["id"] == self.chat_id
                and chat.get("type") == "private")

    def ack(self, query, text):
        try:
            self.telegram.ack(query["id"], text)
        except FAILURES:
            LOG.warning("callback_ack_failed")

    def outcome(self, query, text, token=None):
        try:
            self.telegram.outcome(query, text, token)
        except FAILURES:
            LOG.warning("outcome_failed")

    def callback(self, query):
        if not isinstance(query.get("id"), str) or not query["id"]:
            return
        data = query.get("data")
        if not self.authorized(query) or not isinstance(data, str):
            return self.ack(query, "Rejected")
        if data.startswith(("i:", "j:")):
            return self.issues.callback(query) if self.issues else self.ack(query, "Issue writes are disabled")
        if not re.fullmatch(r"[ad]:[A-Za-z0-9_-]{32}", data):
            return self.ack(query, "Rejected")
        action, token = "approve" if data[0] == "a" else "decline", data[2:]
        source, kind, ident, status = self.state.lookup(token) or (None, None, None, None)
        service = self.services.get(source)
        if service is None or kind != "request":
            return self.ack(query, "No longer available")
        message_id = query["message"].get("message_id")
        if type(message_id) is int and message_id > 0:
            # An authorized tap proves this notice reached the configured chat, even if its ack was lost.
            self.state.sent(token, message_id)
        if status != "ready":
            self.ack(query, SETTLED[status])
            return self.outcome(query, SETTLED[status])
        try:
            pending = service.pending_ids()
        except FAILURES as error:
            log_failure("check_failed", source, kind, error)
            return self.ack(query, "Could not check the service; nothing changed. Try again later.")
        if ident not in pending:
            self.state.finish(token, "stale")
            self.ack(query, SETTLED["stale"])
            return self.outcome(query, SETTLED["stale"])
        if not self.state.claim(token):
            return self.ack(query, SETTLED["claimed"])
        # Answer now: Spokarr can take over a minute and Telegram stops waiting long before that.
        self.ack(query, "Approving…" if action == "approve" else "Declining…")
        self.decide(query, token, service, ident, action)

    def decide(self, query, token, service, ident, action):
        try:
            note = service.decide(ident, action)
        except FAILURES as error:
            log_failure("decision_failed", service.name, "request", error)
            code = getattr(error, "status", 0)
            if code in (401, 403):  # Refused before anything ran, so another tap is safe.
                self.state.finish(token, "ready")
                return self.outcome(query, "Not applied: the bot's account was refused. You can try again.", token)
            if code == 409:
                self.state.finish(token, "stale")
                return self.outcome(query, "Not applied: already handled in the service")
            # Timeouts and other errors may have been applied. Never retry automatically.
            self.state.finish(token, "uncertain")
            return self.outcome(query, SETTLED["uncertain"])
        done = "approved" if action == "approve" else "declined"
        self.state.finish(token, done)
        self.outcome(query, done.capitalize() + (f" ({note})" if note else ""))

    def updates(self):
        """Handle one long poll. Returns False if Telegram could not be read."""
        try:
            updates = self.telegram.updates(self.state.offset())
        except FAILURES as error:
            log_failure("updates_failed", "telegram", "callback", error)
            return False
        # Validate the entire batch before advancing the Telegram offset.
        if any(not isinstance(u, dict) or type(u.get("update_id")) is not int or u["update_id"] < 0 for u in updates):
            LOG.warning("updates_invalid")
            return False
        for update in sorted(updates, key=lambda item: item["update_id"]):
            if update["update_id"] < self.state.offset():
                continue
            if isinstance(update.get("callback_query"), dict):
                self.callback(update["callback_query"])
            elif self.issues and isinstance(update.get("message"), dict):
                self.issues.message(update["message"])
            self.state.advance(update["update_id"])
        return True

    def step(self, next_poll, interval, clock=time.monotonic, sleep=time.sleep):
        """Poll services when due, and otherwise keep listening so taps are answered at once."""
        if clock() >= next_poll:
            self.poll()
            next_poll = clock() + interval
        if not self.updates():
            sleep(5)
        return next_poll

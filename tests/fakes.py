"""Synthetic fixtures. All HTTP is faked at the urllib opener, so no test can reach a network."""
import io
import json
import urllib.error
from urllib.parse import parse_qs, urlsplit

from approvalbot.bot import Bot, Telegram
from approvalbot.http import HTTP
from approvalbot.services import Seerr, Spokarr
from approvalbot.state import State

USER, CHAT = 1001, 1001
TOKEN = "123:synthetic-token"


class Clock:
    def __init__(self):
        self.now, self.slept = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class FakeOpener:
    """handler(method, path, query, body) returns JSON data, an int HTTP status, or raises."""

    def __init__(self, handler):
        self.handler, self.calls, self.timeouts = handler, [], []

    def open(self, request, timeout=None):
        parts = urlsplit(request.full_url)
        body = json.loads(request.data) if request.data else None
        self.calls.append((request.get_method(), parts.path, body))
        self.timeouts.append(timeout)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        result = self.handler(request.get_method(), parts.path, query, body)
        if type(result) is int:
            raise urllib.error.HTTPError(request.full_url, result, "synthetic", {}, io.BytesIO(b"{}"))
        return io.BytesIO(result if isinstance(result, bytes) else json.dumps(result).encode())

    def count(self, method, path):
        return sum(call[:2] == (method, path) for call in self.calls)


def fake_http(base, handler):
    http = HTTP(base)
    http.opener = FakeOpener(handler)
    return http


class SeerrServer:
    def __init__(self):
        self.requests, self.issues, self.details = [], [], {}
        self.session, self.password_ok, self.permitted = False, True, True
        self.decision = None  # Override: status, bytes or exception.
        self.before_page = None
        self.issue_manage, self.issue_create = True, False
        self.issue_write_result, self.after_issue_write = None, None
        self.issue_posts = []

    def add_issue(self, ident, status=1, **extra):
        self.issues.append({"id": ident, "status": status, "issueType": 2,
                            "createdBy": {"id": 20}, "updatedAt": "synthetic-revision-1",
                            "comments": [{"id": ident * 100, "message": "Example problem."}], **extra})

    def add(self, ident, tmdb=None, **extra):
        tmdb = tmdb or ident + 500
        self.requests.append({"id": ident, "status": 1, "type": "movie", "requestedBy": {"displayName": "Reader One"},
                              "media": {"tmdbId": tmdb, "mediaType": "movie"}, **extra})
        self.details.setdefault(f"/api/v1/{extra.get('type', 'movie')}/{tmdb}",
                                {"title": f"Film {ident}", "name": f"Show {ident}"})

    def __call__(self, method, path, query, body):
        if path == "/api/v1/auth/local":
            self.session = self.password_ok
            return {"id": 9} if self.password_ok else 403
        if not self.session or not self.permitted:
            return 403
        if path in ("/api/v1/request", "/api/v1/issue"):
            if self.before_page:
                self.before_page(int(query["skip"]))
            rows = ([r for r in self.issues if query.get("filter") != "open" or r.get("status", 1) == 1]
                    if path.endswith("issue") else [r for r in self.requests if r["status"] == 1])
            start = int(query["skip"])
            return {"pageInfo": {"results": len(rows)}, "results": rows[start:start + int(query["take"])]}
        if path.startswith("/api/v1/issue/"):
            ident = int(path.split("/")[4])
            row = next((r for r in self.issues if r["id"] == ident), None)
            if row is None:
                return 500  # Tagged GET/write handlers report missing issues as 500.
            if method == "GET":
                return row
            action = path.rsplit("/", 1)[-1]
            self.issue_posts.append((path, body))
            if not self.issue_manage and not self.issue_create:
                return 403
            if not self.issue_manage and row["createdBy"]["id"] != 9:
                return 403 if action == "comment" else 401
            if self.issue_write_result is not None:
                if isinstance(self.issue_write_result, BaseException):
                    raise self.issue_write_result
                return self.issue_write_result
            if action == "comment":
                comment_id = max([c["id"] for c in row["comments"]] + [0]) + 1
                row["comments"].append({"id": comment_id, "message": body["message"]})
            elif action in ("resolved", "open"):
                row["status"] = 2 if action == "resolved" else 1
            else:
                return 400
            row["updatedAt"] = row["updatedAt"] + "-changed"
            if self.after_issue_write is not None:
                raise self.after_issue_write
            return row
        if method == "POST":
            if isinstance(self.decision, BaseException):
                raise self.decision
            if self.decision is not None:
                return self.decision
            ident, action = path.split("/")[-2:]
            row = next(r for r in self.requests if r["id"] == int(ident))
            if row["status"] != 1:
                return 409
            row["status"] = {"approve": 2, "decline": 3}[action]
            return row
        return self.details.get(path, 500)


class SpokarrServer:
    def __init__(self):
        self.requests, self.session, self.password_ok = [], False, True
        self.approved_status = "downloading"

    def add(self, ident, **book):
        self.requests.append({"id": ident, "status": "pending", "requestedBy": {"id": "u1", "username": "reader"},
                              "book": {"title": f"Book {ident}", "authors": ["Author One"], **book}})

    def __call__(self, method, path, query, body):
        if path == "/api/auth/login":
            self.session = self.password_ok
            return {"user": {"id": "svc"}} if self.password_ok else 401
        if not self.session:
            return 401
        if method == "GET":
            return self.requests
        ident, action = path.split("/")[-2:]
        row = next((r for r in self.requests if r["id"] == ident), None)
        if row is None:
            return 404
        if row["status"] != "pending":
            return 409
        row["status"] = self.approved_status if action == "approve" else "declined"
        return row


class TelegramServer:
    def __init__(self):
        self.updates, self.fail = [], {}
        self.sent, self.edits, self.acks = [], [], []
        self.after_send = None  # Simulate acceptance followed by a lost reply or process crash.

    def __call__(self, method, path, query, body):
        name = path.rsplit("/", 1)[-1]
        if name in self.fail:
            failure = self.fail[name](body) if callable(self.fail[name]) else self.fail[name]
            if failure is not None:
                if isinstance(failure, Exception):
                    raise failure
                return failure
        if name == "getUpdates":
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= body["offset"]]}
        target = {"answerCallbackQuery": self.acks, "editMessageText": self.edits, "editMessageCaption": self.edits}
        if name in ("sendMessage", "sendPhoto"):
            ident = len(self.sent) + 7
            self.sent.append({"method": name, **body, "message_id": ident})
            if self.after_send is not None:
                raise self.after_send
            return {"ok": True, "result": {"message_id": ident, "chat": {"id": CHAT, "type": "private"}}}
        target.get(name, self.sent).append({"method": name, **body})
        return {"ok": True, "result": True}


class World:
    """A complete bot wired to synthetic servers."""

    def __init__(self, path=":memory:", issue_writes=False):
        self.clock, self.path = Clock(), path
        self.issue_writes = issue_writes
        self.seerr, self.spokarr, self.telegram = SeerrServer(), SpokarrServer(), TelegramServer()
        self.start()

    def start(self):
        self.state = State(self.path, self.clock)
        self.state.recover()
        timing = {"sleep": self.clock.sleep, "clock": self.clock}
        self.seerr_http = fake_http("http://seerr.invalid", self.seerr)
        self.spokarr_http = fake_http("http://spokarr.invalid", self.spokarr)
        self.telegram_http = fake_http("https://telegram.invalid/bot" + TOKEN, self.telegram)
        self.services = {
            "seerr": Seerr(self.seerr_http, "/api/v1/auth/local", {"email": "bot@example.invalid", "password": "p-seerr"},
                           page_size=2, **timing),
            "spokarr": Spokarr(self.spokarr_http, "/api/auth/login", {"username": "bot", "password": "p-spokarr"}, **timing)}
        self.bot = Bot(self.state, self.services,
                       Telegram(self.telegram_http, CHAT, self.clock.sleep, (TOKEN, "p-seerr", "p-spokarr")), USER, CHAT,
                       self.issue_writes)

    def close(self):
        self.state.close()

    def restart(self):
        self.close()
        self.start()

    def token(self, index=-1):
        return self.telegram.sent[index]["reply_markup"]["inline_keyboard"][0][0]["callback_data"][2:]

    def tap(self, action="a", token=None, index=-1, **changes):
        sent = self.telegram.sent[index]
        key = "caption" if "caption" in sent else "text"
        query = {"id": "cb", "from": {"id": USER}, "data": f"{action}:{token or self.token(index)}",
                 "message": {"message_id": sent.get("message_id", 7), "chat": {"id": CHAT, "type": "private"}, key: sent[key],
                             **({"photo": [{}]} if key == "caption" else {})}}
        query.update(changes)
        self.telegram.updates.append({"update_id": len(self.telegram.updates) + 1, "callback_query": query})
        return self.bot.updates()

    def decisions(self):
        return [call[1] for http in (self.seerr_http, self.spokarr_http) for call in http.opener.calls
                if call[0] == "POST" and call[1].endswith(("/approve", "/decline"))]

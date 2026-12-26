"""Adapters for Seerr v3.5.2 and Spokarr v0.16.1. Every response field is untrusted."""
import re
import time
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import urlencode

from .http import ProtocolError, RemoteError, retry_read

# Spokarr searches for a release while the approve call is open, which can take over a minute.
DECISION_TIMEOUT = 180
# Spokarr locks sign-in after 8 failures in 15 minutes; one try per 5 minutes stays below that.
LOGIN_COOLDOWN = 300
ARTWORK = (
    re.compile(r"https://image\.tmdb\.org/t/p/w500/[A-Za-z0-9_-]+\.(?:jpg|png|webp)"),
    re.compile(r"https://m\.media-amazon\.com/images/I/[A-Za-z0-9+_,-][A-Za-z0-9+_.,-]*\.(?:jpg|jpeg|png)"),
)


@dataclass(frozen=True)
class Pending:
    id: str
    title: str  # First line is the heading; the rest is review context.
    artwork: str | None = None


@dataclass(frozen=True)
class IssueSnapshot:
    id: str
    status: int
    revision: str
    comment_ids: frozenset


def safe_artwork(value):
    """Allow only two public image hosts. The bot never downloads these; Telegram does."""
    if isinstance(value, str) and len(value) <= 300 and any(p.fullmatch(value) for p in ARTWORK):
        return value
    return None


def numeric_id(value):
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ProtocolError("invalid numeric identifier")
    return str(value)


def label(value, fallback, limit=300):
    """One bounded line of printable text."""
    if not isinstance(value, str):
        return fallback
    value = "".join(c for c in " ".join(value.split()) if c.isprintable()).strip()
    return (value[:limit - 1] + "…" if len(value) > limit else value) or fallback


def names(value, key=None, limit=5):
    if not isinstance(value, list):
        return ""
    found = [row.get(key) if key and isinstance(row, dict) else row for row in value[:limit]]
    return ", ".join(filter(None, (label(name, "", 60) for name in found)))


def number(value):
    return value if type(value) in (int, float) and 0 < value < 1_000_000 else None


def duration(minutes):
    minutes = number(minutes)
    if minutes is None:
        return ""
    hours, rest = divmod(int(minutes), 60)
    return f"{hours} h {rest} min" if hours else f"{rest} min"


def rating(value, scale):
    value = number(value)
    return f"Rated {value:.1f}/{scale}" if value is not None and value <= scale else ""


def year(value):
    return value[:4] if isinstance(value, str) and re.match(r"[0-9]{4}(-|$)", value) else ""


def review(title, facts, lines, synopsis):
    """Heading, then a facts line, then labelled lines. Missing details are left out."""
    body = [title, " · ".join(filter(None, facts))]
    body += [f"{name}: {value}" for name, value in lines if value]
    return "\n".join(body) + "\n\n" + label(synopsis, "Synopsis unavailable", 450)


class SessionService:
    def __init__(self, http, login_path=None, credentials=None, sleep=time.sleep, clock=time.monotonic):
        self.http = http
        self.login_path = login_path
        self.credentials = credentials
        self.authenticated = False
        self.sleep = sleep
        self.clock = clock
        self.login_blocked_until = None

    def _login_blocked(self):
        return self.login_blocked_until is not None and self.clock() < self.login_blocked_until

    def _login(self):
        self.authenticated = False
        if self._login_blocked():
            raise RemoteError(401)
        self.http.clear_cookies()
        try:
            self.http.request("POST", self.login_path, self.credentials)
        except RemoteError as error:
            if error.status:  # Answered and refused: back off so the account is not locked out.
                self.login_blocked_until = self.clock() + (60 if error.status >= 500 else LOGIN_COOLDOWN)
            raise
        self.authenticated = True

    def _read_once(self, path):
        fresh = False
        if self.login_path and not self.authenticated:
            self._login()
            fresh = True
        try:
            return self.http.request("GET", path)
        except RemoteError as error:
            # Seerr answers 403, not 401, when a session has expired.
            if error.status not in (401, 403) or not self.login_path:
                raise
            if not fresh:
                if self._login_blocked():
                    raise
                self._login()
                try:
                    return self.http.request("GET", path)
                except RemoteError as again:
                    if again.status not in (401, 403):
                        raise
            # A brand-new session was refused too: a missing permission, not an expired session.
            self.login_blocked_until = self.clock() + LOGIN_COOLDOWN
            raise

    def read(self, path):
        return retry_read(lambda: self._read_once(path), self.sleep)

    def decide(self, request_id, action):
        """Send one decision, once. The caller has just re-read pending state."""
        if action not in ("approve", "decline"):
            raise ProtocolError("invalid action")
        try:
            result = self.http.request("POST", self.decision_path(request_id, action), timeout=DECISION_TIMEOUT)
        except RemoteError as error:
            if error.status in (401, 403):
                self.authenticated = False
            raise
        if not isinstance(result, dict) or str(result.get("id")) != request_id:
            raise ProtocolError("decision not confirmed")
        return self.decision_note(result) if action == "approve" else ""

    def decision_note(self, result):
        return ""


class Seerr(SessionService):
    name = "seerr"

    def __init__(self, http, login_path=None, credentials=None, page_size=50, **kwargs):
        super().__init__(http, login_path, credentials, **kwargs)
        self.page_size = page_size

    def pages(self, endpoint, filters):
        """Return a complete, consistent snapshot or fail. Partial lists would orphan requests."""
        rows, seen, expected = [], set(), None
        for _ in range(1000):
            query = urlencode({"take": self.page_size, "skip": len(rows), "sort": "added", **filters})
            data = self.read(f"/api/v1/{endpoint}?{query}")
            page = data.get("results") if isinstance(data, dict) else None
            info = data.get("pageInfo") if isinstance(data, dict) else None
            total = info.get("results") if isinstance(info, dict) else None
            if not isinstance(page, list) or type(total) is not int:
                raise ProtocolError("invalid page")
            if expected is None:
                expected = total
            if total != expected:
                # A row was added or removed between pages, so another row may have been skipped.
                raise ProtocolError("unstable pagination")
            for row in page:
                ident = numeric_id(row.get("id") if isinstance(row, dict) else None)
                if ident in seen:
                    raise ProtocolError("unstable pagination")
                seen.add(ident)
                rows.append(row)
            if len(rows) == expected:
                return rows
            if not page or len(rows) > expected:
                raise ProtocolError("truncated pagination")
        raise ProtocolError("page limit exceeded")

    def pending_rows(self):
        rows = self.pages("request", {"filter": "pending"})
        # Seerr request status 1 = pending; unknown or missing statuses fail closed.
        if any(type(row.get("status")) is not int for row in rows):
            raise ProtocolError("invalid request status")
        return [row for row in rows if row["status"] == 1]

    def details(self, row):
        """Title lookup. One bad title must never hide a request, so failures use a fallback."""
        media = row.get("media") if isinstance(row.get("media"), dict) else {}
        kind = row.get("type") or media.get("mediaType")
        if kind not in ("movie", "tv"):
            return "", "", {}
        name = "Movie" if kind == "movie" else "TV series"
        try:
            ident = numeric_id(media.get("tmdbId"))
        except ProtocolError:
            return "", name, {}
        fallback = f"{name} (TMDB {ident})"
        try:
            details = self.read(f"/api/v1/{kind}/{ident}")
        except (RemoteError, ProtocolError):
            return fallback, name, {}
        details = details if isinstance(details, dict) else {}
        title = label(details.get("title" if kind == "movie" else "name"), "", 150)
        when = year(details.get("releaseDate" if kind == "movie" else "firstAirDate"))
        return (f"{title} ({when})" if title and when else title or fallback), name, details

    def pending(self, known=frozenset()):
        result = []
        for row in self.pending_rows():
            ident = numeric_id(row["id"])
            if ident in known:  # Already recorded; no need to look its title up again.
                result.append(Pending(ident, ""))
                continue
            title, kind, details = self.details(row)
            requester = row.get("requestedBy") if isinstance(row.get("requestedBy"), dict) else {}
            seasons = row.get("seasons") if isinstance(row.get("seasons"), list) else []
            seasons = sorted({s["seasonNumber"] for s in seasons if isinstance(s, dict)
                              and type(s.get("seasonNumber")) is int and 0 <= s["seasonNumber"] < 10000})
            shown = ", ".join("Specials" if n == 0 else str(n) for n in seasons[:30])
            context = review(
                title or f"Request #{ident}",
                [kind or "Unknown type", "4K" if row.get("is4k") is True else "",
                 duration(details.get("runtime")), names(details.get("genres"), "name", 3),
                 rating(details.get("voteAverage"), 10)],
                [("Seasons", shown + ("…" if len(seasons) > 30 else "")),
                 ("Requested by", label(requester.get("displayName") or requester.get("username"),
                                        "Unknown requester", 80))],
                details.get("overview"))
            poster = details.get("posterPath")
            artwork = safe_artwork("https://image.tmdb.org/t/p/w500" + poster) if isinstance(poster, str) else None
            result.append(Pending(ident, context, artwork))
        return result

    def pending_ids(self):
        return {numeric_id(row["id"]) for row in self.pending_rows()}

    def issues(self, known=frozenset()):
        result = []
        for row in self.pages("issue", {"filter": "open"}):
            ident = numeric_id(row["id"])
            if ident in known:
                result.append(Pending(ident, ""))
                continue
            title, _, _ = self.details({"media": row.get("media")})
            comments = row.get("comments")
            first = comments[0] if isinstance(comments, list) and comments else {}
            value = row.get("issueType")
            kinds = {1: "Video", 2: "Audio", 3: "Subtitles", 4: "Other"}
            facts = ["Type: " + (kinds.get(value, "Unknown") if type(value) is int else "Unknown")]
            for key, text in (("problemSeason", "Season"), ("problemEpisode", "Episode")):
                if type(row.get(key)) is int and 0 < row[key] < 10000:  # 0 means "all".
                    facts.append(f"{text}: {row[key]}")
            message = label(first.get("message") if isinstance(first, dict) else None,
                            "No description available", 450)
            result.append(Pending(ident, f"{title or f'Issue #{ident}'}\nIssue ID: {ident}\n{' · '.join(facts)}\n\nDescription: {message}"))
        return result

    @staticmethod
    def validate_issue(data, ident):
        if (not isinstance(data, dict) or numeric_id(data.get("id")) != ident
                or type(data.get("status")) is not int or data["status"] not in (1, 2)
                or not isinstance(data.get("comments"), list)):
            raise ProtocolError("unrecognized issue response")
        ids = []
        for comment in data["comments"]:
            if not isinstance(comment, dict) or not isinstance(comment.get("message"), str):
                raise ProtocolError("invalid issue comment")
            ids.append(numeric_id(comment.get("id")))
        if len(set(ids)) != len(ids):
            raise ProtocolError("duplicate issue comment")
        return frozenset(ids)

    def issue_snapshot(self, ident):
        ident = numeric_id(ident)
        data = self.read(f"/api/v1/issue/{ident}")
        ids = self.validate_issue(data, ident)
        try:
            canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        except (ValueError, TypeError):
            raise ProtocolError("invalid issue state") from None
        return IssueSnapshot(ident, data["status"], hashlib.sha256(canonical).hexdigest(), ids)

    def write_issue(self, snapshot, action, message=None):
        """Verified v3.5.2 routes. One POST; never retry or reauthenticate a write."""
        if action not in ("comment", "resolved", "open"):
            raise ProtocolError("invalid issue action")
        if action == "comment" and (not isinstance(message, str) or not message.strip() or len(message) > 400):
            raise ProtocolError("invalid comment text")
        try:
            data = self.http.request("POST", f"/api/v1/issue/{numeric_id(snapshot.id)}/{action}",
                                     {"message": message} if action == "comment" else None)
        except RemoteError as error:
            if error.status in (401, 403):
                self.authenticated = False
            raise
        ids = self.validate_issue(data, snapshot.id)
        if action != "comment":
            if data["status"] != (2 if action == "resolved" else 1):
                raise ProtocolError("issue status not confirmed")
            return action
        added = [c for c in data["comments"] if numeric_id(c["id"]) not in snapshot.comment_ids]
        if len(added) != 1 or added[0]["message"] != message or not snapshot.comment_ids.issubset(ids):
            raise ProtocolError("comment not confirmed")
        return numeric_id(added[0]["id"])

    def decision_path(self, ident, action):
        return f"/api/v1/request/{numeric_id(ident)}/{action}"


class Spokarr(SessionService):
    name = "spokarr"

    @staticmethod
    def ident(value):
        if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9]{1,64}", value):
            raise ProtocolError("invalid Spokarr identifier")
        return value

    def pending_rows(self):
        rows = self.read("/api/requests")
        if not isinstance(rows, list):
            raise ProtocolError("invalid Spokarr requests")
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("status"), str):
                raise ProtocolError("invalid Spokarr request")
            ident = self.ident(row.get("id"))
            if ident in seen:
                raise ProtocolError("duplicate Spokarr identifier")
            seen.add(ident)
        return [row for row in rows if row["status"] == "pending"]

    def pending(self, known=frozenset()):
        result = []
        for row in self.pending_rows():
            ident = row["id"]
            if ident in known:
                result.append(Pending(ident, ""))
                continue
            book = row.get("book") if isinstance(row.get("book"), dict) else {}
            requester = row.get("requestedBy") if isinstance(row.get("requestedBy"), dict) else {}
            series = book.get("series")
            series = series[0] if isinstance(series, list) and series and isinstance(series[0], dict) else {}
            series_text, position = label(series.get("title"), "", 100), label(series.get("seq"), "", 20)
            context = review(
                label(book.get("title"), f"Book request {ident}", 150),
                ["Audiobook", year(book.get("release")), duration(book.get("minutes")),
                 "Abridged" if book.get("abridged") is True else "", rating(book.get("rating"), 5)],
                [("Subtitle", label(book.get("subtitle"), "", 100)),
                 ("Author", names(book.get("authors")) or "Unavailable"),
                 ("Narrator", names(book.get("narrators"), limit=3)),
                 ("Series", series_text + (f", book {position}" if series_text and position else "")),
                 ("Requested by", label(requester.get("username"), "Unknown requester", 80))],
                book.get("summary"))
            artwork = safe_artwork(book.get("coverSmall")) or safe_artwork(book.get("cover"))
            result.append(Pending(ident, context, artwork))
        return result

    def pending_ids(self):
        return {row["id"] for row in self.pending_rows()}

    def decision_path(self, ident, action):
        return f"/api/requests/{self.ident(ident)}/{action}"

    def decision_note(self, result):
        return {"downloading": "download started", "not_found": "no release available yet",
                "failed": "download failed; check Spokarr"}.get(str(result.get("status")), "")

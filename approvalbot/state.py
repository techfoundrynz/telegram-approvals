import secrets
import sqlite3
import time

from .issue_state import IssueOperations


class State:
    """Durable record of notices and decisions.

    ready -> claimed -> approved | declined | uncertain
    Anything no longer pending in a full snapshot becomes stale; if it is pending again
    later it gets a new token and one new message, so old buttons stay dead.
    """

    def __init__(self, path, now=time.time):
        self.now = now
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notices (
                source TEXT NOT NULL, kind TEXT NOT NULL, request_id TEXT NOT NULL,
                token TEXT UNIQUE NOT NULL, title TEXT NOT NULL, artwork TEXT,
                status TEXT NOT NULL DEFAULT 'ready', notified INTEGER NOT NULL DEFAULT 0,
                delivery_status TEXT NOT NULL DEFAULT 'pending', message_id INTEGER,
                created REAL NOT NULL, PRIMARY KEY(source, kind, request_id));
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(notices)")}
        with self.db:
            # Python does not implicitly begin a transaction for ALTER TABLE.
            # Keep schema additions and conservative legacy delivery classification atomic.
            self.db.execute("BEGIN IMMEDIATE")
            if "delivery_status" not in columns:
                self.db.execute("ALTER TABLE notices ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'pending'")
                # The old schema cannot distinguish an unsent notice from a lost acknowledgement.
                # Preserve confirmed deliveries; require review of unconfirmed legacy notices.
                self.db.execute("UPDATE notices SET delivery_status=CASE WHEN notified=1 THEN 'sent' ELSE 'uncertain' END")
            if "message_id" not in columns:
                self.db.execute("ALTER TABLE notices ADD COLUMN message_id INTEGER")
        self.issue_ops = IssueOperations(self.db, self.now)

    def close(self):
        self.db.close()

    def recover(self):
        """At startup, a leftover claim means a crash mid-decision: never retry it."""
        with self.db:
            self.db.execute("UPDATE notices SET status='uncertain' WHERE status='claimed'")
            self.db.execute("UPDATE notices SET delivery_status='uncertain' WHERE delivery_status='sending'")
            self.db.execute("UPDATE issue_operations SET phase='uncertain' WHERE phase='claimed'")

    def offset(self):
        row = self.db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
        return int(row[0]) if row else 0

    def advance(self, update_id):
        with self.db:
            self.db.execute("INSERT INTO meta VALUES ('offset', ?) ON CONFLICT(key) DO UPDATE "
                            "SET value=excluded.value WHERE CAST(meta.value AS INTEGER) < CAST(excluded.value AS INTEGER)",
                            (str(update_id + 1),))

    def known(self, source, kind):
        """IDs whose details are already stored. Stale ones need fresh details if they return."""
        return {row[0] for row in self.db.execute(
            "SELECT request_id FROM notices WHERE source=? AND kind=? AND status!='stale'", (source, kind))}

    def observe(self, source, kind, items):
        # A full snapshot must be fetched successfully before calling observe.
        with self.db:
            for item in items:
                self.db.execute(
                    "INSERT INTO notices (source,kind,request_id,token,title,artwork,created) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(source,kind,request_id) DO UPDATE SET token=excluded.token, title=excluded.title, "
                    "artwork=excluded.artwork, created=excluded.created, status='ready', notified=0, "
                    "delivery_status='pending', message_id=NULL "
                    "WHERE notices.status='stale'",
                    (source, kind, item.id, secrets.token_urlsafe(24), item.title, item.artwork, self.now()))
            if kind == "request":
                active = {item.id for item in items}
                for ident in self.known(source, kind) - active:
                    self.db.execute("UPDATE notices SET status='stale' WHERE source=? AND kind=? AND request_id=?",
                                    (source, kind, ident))

    def unsent(self, source, kind):
        return self.db.execute("SELECT token,title,artwork FROM notices WHERE source=? AND kind=? "
                               "AND notified=0 AND status='ready' AND delivery_status='pending' ORDER BY created,rowid",
                               (source, kind)).fetchall()

    def sent(self, token, message_id=None):
        with self.db:
            self.db.execute("UPDATE notices SET notified=1, delivery_status='sent', "
                            "message_id=COALESCE(?,message_id) WHERE token=?", (message_id, token))

    def claim_delivery(self, token):
        """Commit before any send. A crash after this point requires review, even before I/O."""
        with self.db:
            return self.db.execute("UPDATE notices SET delivery_status='sending' WHERE token=? "
                                   "AND status='ready' AND delivery_status='pending' AND notified=0",
                                   (token,)).rowcount == 1

    def delivery_failed(self, token, status):
        if status not in ("pending", "uncertain", "blocked"):
            raise ValueError("invalid delivery status")
        with self.db:
            self.db.execute("UPDATE notices SET delivery_status=? WHERE token=? AND delivery_status='sending'",
                            (status, token))

    def photo_refused(self, token):
        """Checkpoint a definitive photo rejection before claiming a separate text attempt."""
        with self.db:
            return self.db.execute("UPDATE notices SET artwork=NULL, delivery_status='pending' "
                                   "WHERE token=? AND delivery_status='sending'", (token,)).rowcount == 1

    def delivery_report(self):
        # No titles, tokens, credentials or URLs in the local recovery listing.
        return self.db.execute("SELECT source,kind,request_id,status,delivery_status,message_id FROM notices "
                               "WHERE delivery_status IN ('uncertain','blocked') ORDER BY source,kind,request_id").fetchall()

    def resolve_delivery(self, source, kind, ident, retry=False):
        """Never reset a decision claim. Retry retains the original mutually exclusive token."""
        with self.db:
            row = self.db.execute("SELECT token,status,delivery_status FROM notices "
                                  "WHERE source=? AND kind=? AND request_id=?", (source, kind, ident)).fetchone()
            if not row or row[2] not in ("uncertain", "blocked") or (retry and row[1] != "ready"):
                return False
            self.db.execute("UPDATE notices SET delivery_status=?, notified=? WHERE token=?",
                            ("pending" if retry else "sent", 0 if retry else 1, row[0]))
            return True

    def lookup(self, token):
        return self.db.execute("SELECT source,kind,request_id,status FROM notices WHERE token=?",
                               (token,)).fetchone()

    def claim(self, token):
        """One claim covers Approve and Decline, so only one of them can ever be sent."""
        with self.db:
            result = self.db.execute("UPDATE notices SET status='claimed' WHERE token=? AND kind='request' "
                                     "AND status='ready'", (token,))
            return result.rowcount == 1

    def finish(self, token, status):
        with self.db:
            self.db.execute("UPDATE notices SET status=? WHERE token=?", (status, token))

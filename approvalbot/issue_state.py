"""Durable issue drafts and single-attempt writes, separate from request claims."""
import secrets


class IssueOperations:
    def __init__(self, db, now):
        self.db, self.now = db, now
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS issue_operations (
                operation_id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, code TEXT UNIQUE NOT NULL,
                notice_token TEXT NOT NULL, issue_id TEXT NOT NULL, action TEXT NOT NULL,
                phase TEXT NOT NULL, revision TEXT NOT NULL, base_status INTEGER NOT NULL,
                user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                body TEXT, input_message_id INTEGER, expires REAL NOT NULL, remote_ref TEXT,
                UNIQUE(chat_id,input_message_id))""")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS issue_operation_active ON issue_operations(issue_id) "
                       "WHERE phase IN ('awaiting_text','preview','claimed','uncertain')")

    def _one(self, sql, parameters):
        cursor = self.db.execute(sql, parameters)
        row = cursor.fetchone()
        return dict(zip((column[0] for column in cursor.description), row)) if row else None

    def get(self, token):
        return self._one("SELECT * FROM issue_operations WHERE token=?", (token,))

    def by_code(self, code):
        return self._one("SELECT * FROM issue_operations WHERE code=?", (code,))

    def begin(self, notice_token, issue_id, action, revision, base_status, user_id, chat_id, message_id):
        if action not in ("comment", "resolved", "open"):
            raise ValueError("invalid issue action")
        token, code = secrets.token_urlsafe(24), secrets.token_hex(6)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            held = self.db.execute("SELECT 1 FROM issue_operations WHERE issue_id=? "
                                   "AND phase IN ('claimed','uncertain')", (issue_id,)).fetchone()
            if held:
                return None
            # Selecting a new workflow explicitly cancels earlier unsent drafts for this issue.
            self.db.execute("UPDATE issue_operations SET phase='cancelled' WHERE issue_id=? "
                            "AND phase IN ('awaiting_text','preview')", (issue_id,))
            self.db.execute("INSERT INTO issue_operations "
                            "(token,code,notice_token,issue_id,action,phase,revision,base_status,user_id,chat_id,message_id,expires) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (token, code, notice_token, issue_id, action,
                             "awaiting_text" if action == "comment" else "preview", revision, base_status,
                             user_id, chat_id, message_id, self.now() + 1800))
        return self.get(token)

    def stage(self, token, body, input_message_id):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Duplicate input message IDs are refused across all drafts, including after restart.
            used = self.db.execute("SELECT 1 FROM issue_operations WHERE chat_id=(SELECT chat_id "
                                   "FROM issue_operations WHERE token=?) AND input_message_id=?",
                                   (token, input_message_id)).fetchone()
            if used:
                return False
            return self.db.execute("UPDATE issue_operations SET body=?,input_message_id=?,phase='preview' "
                                   "WHERE token=? AND phase='awaiting_text' AND expires>=?",
                                   (body, input_message_id, token, self.now())).rowcount == 1

    def claim(self, token):
        with self.db:
            return self.db.execute("UPDATE issue_operations SET phase='claimed' WHERE token=? "
                                   "AND phase='preview' AND expires>=?", (token, self.now())).rowcount == 1

    def finish(self, token, phase, remote_ref=None):
        if phase not in ("complete", "uncertain", "refused", "stale", "cancelled", "expired"):
            raise ValueError("invalid issue phase")
        with self.db:
            self.db.execute("UPDATE issue_operations SET phase=?,remote_ref=? WHERE token=?",
                            (phase, remote_ref, token))

    def cancel(self, token):
        with self.db:
            return self.db.execute("UPDATE issue_operations SET phase='cancelled' WHERE token=? "
                                   "AND phase IN ('awaiting_text','preview')", (token,)).rowcount == 1

    def report(self):
        return self.db.execute("SELECT operation_id,issue_id,action,phase,remote_ref FROM issue_operations "
                               "WHERE phase IN ('claimed','uncertain') ORDER BY operation_id").fetchall()

    def reconcile(self, operation_id, result):
        if result not in ("applied", "not_applied"):
            return False
        with self.db:
            return self.db.execute("UPDATE issue_operations SET phase='reconciled',remote_ref=? "
                                   "WHERE operation_id=? AND phase='uncertain'",
                                   (result, operation_id)).rowcount == 1

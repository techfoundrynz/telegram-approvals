"""Local delivery/issue reconciliation. No environment credentials or service calls."""
import argparse
from pathlib import Path
import sys

from .__main__ import ConfigError, InstanceLock, ROOT
from .state import State


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review held deliveries and issue writes. Stop the bot first.")
    parser.add_argument("--state-path", default="data/state.sqlite3")
    parser.add_argument("action", choices=("list", "confirm", "retry", "issue-list", "issue-record", "issue-bind"))
    parser.add_argument("--source", choices=("seerr", "spokarr"))
    parser.add_argument("--kind", choices=("request", "issue"))
    parser.add_argument("--id")
    parser.add_argument("--acknowledge-duplicate-risk", action="store_true")
    parser.add_argument("--operation", type=int)
    parser.add_argument("--message-id", type=int)
    parser.add_argument("--verified-result", choices=("applied", "not_applied"))
    parser.add_argument("--acknowledge-review", action="store_true")
    args = parser.parse_args(argv)
    path = (ROOT / Path(args.state_path)).resolve()
    if not path.is_relative_to(ROOT) or not path.is_file():
        parser.error("state file must already exist inside the project")
    if args.action in ("confirm", "retry") and not all((args.source, args.kind, args.id)):
        parser.error("confirm/retry require --source, --kind and --id")
    if args.action == "retry" and not args.acknowledge_duplicate_risk:
        parser.error("retry may duplicate a message; pass --acknowledge-duplicate-risk after reviewing the chat")
    if args.action == "issue-record" and (not args.operation or args.operation <= 0 or
                                            not args.verified_result or not args.acknowledge_review):
        parser.error("issue-record requires a positive operation ID, --verified-result and --acknowledge-review")
    if args.action == "issue-bind" and (not args.id or not args.id.isascii() or not args.id.isdecimal() or
                                          int(args.id) <= 0 or not args.message_id or args.message_id <= 0 or
                                          not args.acknowledge_review):
        parser.error("issue-bind requires a numeric issue ID, positive --message-id and --acknowledge-review")
    lock = state = None
    try:
        lock = InstanceLock(path)
        state = State(path)
        state.recover()
        if args.action == "issue-list":
            for row in state.issue_ops.report():
                print(" ".join(str(value) if value is not None else "-" for value in row))
            print("Columns: operation_id issue_id action phase remote_reference")
        elif args.action == "issue-record":
            if not state.issue_ops.reconcile(args.operation, args.verified_result):
                print("No uncertain issue operation; no change.", file=sys.stderr)
                return 2
            print("Manual review recorded. No write retried; start a new Telegram action only if needed.")
        elif args.action == "issue-bind":
            row = state.db.execute("SELECT token FROM notices WHERE source='seerr' AND kind='issue' AND request_id=?",
                                   (str(int(args.id)),)).fetchone()
            conflict = state.db.execute("SELECT 1 FROM notices WHERE message_id=? AND token!=?",
                                        (args.message_id, row[0] if row else "")).fetchone()
            if not row or conflict:
                print("No eligible issue notice or message ID already bound; no change.", file=sys.stderr)
                return 2
            state.sent(row[0], args.message_id)
            print("Reviewed issue notice bound locally. No message sent and no write unlocked.")
        elif args.action == "list":
            for row in state.delivery_report():
                print(" ".join(str(value) if value is not None else "-" for value in row))
            print("Columns: source kind request_id decision delivery message_id")
        elif not state.resolve_delivery(args.source, args.kind, args.id, args.action == "retry"):
            print("No eligible held delivery; no change.", file=sys.stderr)
            return 2
        else:
            print("Delivery confirmed locally." if args.action == "confirm" else
                  "One retry queued with the same buttons. A duplicate message is possible.")
        return 0
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Recovery failed; no exception details logged.", file=sys.stderr)
        return 1
    finally:
        if state is not None:
            state.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())

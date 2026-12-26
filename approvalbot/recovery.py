"""Local delivery recovery only. No environment credentials, HTTP clients or service calls."""
import argparse
from pathlib import Path
import sys

from .__main__ import ConfigError, InstanceLock, ROOT
from .state import State


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review held Telegram deliveries. Stop the bot first.")
    parser.add_argument("--state-path", default="data/state.sqlite3")
    parser.add_argument("action", choices=("list", "confirm", "retry"))
    parser.add_argument("--source", choices=("seerr", "spokarr"))
    parser.add_argument("--kind", choices=("request", "issue"))
    parser.add_argument("--id")
    parser.add_argument("--acknowledge-duplicate-risk", action="store_true")
    args = parser.parse_args(argv)
    path = (ROOT / Path(args.state_path)).resolve()
    if not path.is_relative_to(ROOT) or not path.is_file():
        parser.error("state file must already exist inside the project")
    if args.action != "list" and not all((args.source, args.kind, args.id)):
        parser.error("confirm/retry require --source, --kind and --id")
    if args.action == "retry" and not args.acknowledge_duplicate_risk:
        parser.error("retry may duplicate a message; pass --acknowledge-duplicate-risk after reviewing the chat")
    lock = state = None
    try:
        lock = InstanceLock(path)
        state = State(path)
        state.recover()
        if args.action == "list":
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

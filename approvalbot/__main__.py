import logging
import os
from pathlib import Path
import re
import signal
import sys
from urllib.parse import urlsplit

from .bot import Bot, Telegram
from .http import HTTP
from .services import Seerr, Spokarr
from .state import State

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(Exception):
    pass


def required(env, key):
    value = env.get(key, "")
    if not value or not value.strip():
        raise ConfigError("missing configuration")
    return value


def positive(env, key, default=None, maximum=2**63 - 1):
    value = env.get(key, str(default) if default is not None else "")
    if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > maximum:
        raise ConfigError("invalid numeric configuration")
    return int(value)


def base_url(env, key):
    value = required(env, key).rstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
        if (parts.scheme not in ("http", "https") or not parts.hostname or
                parts.username is not None or parts.password is not None or
                parts.query or parts.fragment or parts.path not in ("", "/") or
                any(c.isspace() or ord(c) < 32 for c in value)):
            raise ValueError()
        del port
    except ValueError:
        raise ConfigError("invalid service URL") from None
    return value


def configure(env):
    # Validation is pure: no I/O or network access until all settings pass.
    if env.get("BOT_ENABLE_NETWORK") != "1":
        raise ConfigError("network disabled; explicitly set BOT_ENABLE_NETWORK=1 for later use")
    if env.get("BOT_ENABLE_ISSUE_WRITES", "0") not in ("0", "1"):
        raise ConfigError("invalid issue write setting")
    user_id = positive(env, "TELEGRAM_USER_ID")
    chat_id = positive(env, "TELEGRAM_CHAT_ID")
    token = required(env, "TELEGRAM_BOT_TOKEN")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ConfigError("invalid bot token format")
    seerr_url, spokarr_url = base_url(env, "SEERR_URL"), base_url(env, "SPOKARR_URL")
    mode = env.get("SEERR_AUTH_MODE", "local")
    if mode == "local":
        if env.get("SEERR_API_KEY"):
            raise ConfigError("conflicting Seerr authentication settings")
        seerr_auth = ("/api/v1/auth/local", {
            "email": required(env, "SEERR_EMAIL"), "password": required(env, "SEERR_PASSWORD")})
        headers = {}
    elif mode == "api_key":
        if env.get("SEERR_EMAIL") or env.get("SEERR_PASSWORD"):
            raise ConfigError("conflicting Seerr authentication settings")
        headers = {"X-Api-Key": required(env, "SEERR_API_KEY")}
        seerr_auth = (None, None)
    else:
        raise ConfigError("invalid Seerr authentication mode")
    spokarr_auth = ("/api/auth/login", {
        "username": required(env, "SPOKARR_USERNAME"), "password": required(env, "SPOKARR_PASSWORD")})
    path = (ROOT / env.get("BOT_STATE_PATH", "data/state.sqlite3")).resolve()
    if not path.is_relative_to(ROOT) or path == ROOT:
        raise ConfigError("state path must be inside the project")
    return dict(user_id=user_id, chat_id=chat_id, token=token, seerr_url=seerr_url,
                spokarr_url=spokarr_url, seerr_auth=seerr_auth, headers=headers,
                spokarr_auth=spokarr_auth, path=path,
                interval=positive(env, "BOT_POLL_SECONDS", 30, 3600),
                issue_writes=env.get("BOT_ENABLE_ISSUE_WRITES", "0") == "1")


class InstanceLock:
    """OS-managed lock is released after a crash. Keep one process per state file."""
    def __init__(self, path):
        self.file = open(str(path) + ".lock", "a+b")
        self.file.seek(0)
        if os.name == "nt":
            import msvcrt
            try:  # Windows can lock a byte past the end, so the file may stay empty.
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                self.file.close()
                raise ConfigError("another instance is running") from None
        else:
            import fcntl
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.file.close()
                raise ConfigError("another instance is running") from None

    def close(self):
        self.file.close()


def main():
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    state = lock = None
    # Let "docker stop" end the process promptly; an interrupted decision is recovered as uncertain.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        cfg = configure(os.environ)
        cfg["path"].parent.mkdir(parents=True, exist_ok=True)
        lock = InstanceLock(cfg["path"])
        state = State(cfg["path"])
        state.recover()
        if state.delivery_report():
            logging.warning("delivery_review_required")
        if state.issue_ops.report():
            logging.warning("issue_write_review_required")
        services = {
            "seerr": Seerr(HTTP(cfg["seerr_url"], cfg["headers"]), *cfg["seerr_auth"]),
            "spokarr": Spokarr(HTTP(cfg["spokarr_url"]), *cfg["spokarr_auth"])}
        sensitive = [cfg["token"], *cfg["headers"].values(),
                     *(cfg["seerr_auth"][1] or {}).values(), cfg["spokarr_auth"][1]["password"]]
        telegram = Telegram(HTTP("https://api.telegram.org/bot" + cfg["token"], timeout=30), cfg["chat_id"], secrets=sensitive)
        bot = Bot(state, services, telegram, cfg["user_id"], cfg["chat_id"], cfg["issue_writes"])
        next_poll = float("-inf")
        while True:
            next_poll = bot.step(next_poll, cfg["interval"])
    except ConfigError as error:
        # Only static, developer-authored configuration messages may be printed.
        print(str(error), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    except Exception:
        # Suppress traceback: urllib errors can contain the Telegram token in URLs.
        logging.error("fatal_error")
        return 1
    finally:
        if state is not None:
            state.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    sys.exit(main())

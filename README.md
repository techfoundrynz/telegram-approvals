# Telegram approvals for Seerr and Spokarr

A small bot that sends each pending Seerr or Spokarr request to one private Telegram chat, with **Approve** and **Decline** buttons. It also announces reported Seerr issues. It never decides anything by itself.

**Status: prototype.** Prior deployment testing reportedly confirmed sign-in, message delivery, approval and decline. This revision is reviewed with offline mocks only. Announcing a real Seerr issue has not been tested; that live test has been waived. See [the offline review and release plan](REVIEW.md) for coverage and limitations.

It needs Python 3.11 or later and has no other dependencies.

## What you see

- **Requests:** a bold `📥 SOURCE — REQUEST` banner, followed by the labeled title and year, type, 4K, length, genres, rating, seasons or author/narrator/series, requester, synopsis, and a poster or cover when one is safely available. Missing details are left out or replaced with a plain fallback. Approve/Decline buttons appear only on requests.
- **After a tap:** the buttons disappear and the message ends with the outcome, for example `Outcome: Approved (download started)`. Failed edits are retried. If Telegram still cannot update the message, the decision remains stored; tap again later to refresh the outcome without repeating the decision. No extra outcome message is sent.
- **Issues:** the same banner-and-title layout, with a bold `🚨 SEERR — ISSUE REPORTED` alert banner, a labeled type, season/episode when present, and the first comment labeled as the description. Missing media details fall back to a media identifier or issue number; missing type/description use plain fallbacks. Messages end with `Informational only.` and have no buttons. Untrusted text remains escaped, scrubbed and bounded. Existing sent notices are not edited or reannounced just for the new styling; deduplication and held-delivery recovery are unchanged.

On the first run, every request that is already pending and every issue that is already open is announced once. Issues that are already resolved are not announced. An issue that is reopened is not announced again.

## Run the tests

```
python -m unittest discover -s tests -t .
```

Every HTTP call is faked, so the tests need no network, accounts or credentials.

## Settings

All settings come from environment variables. The bot refuses to start if one is missing or invalid.

| Variable | Meaning |
|---|---|
| `BOT_ENABLE_NETWORK` | Must be `1`, otherwise the bot exits without contacting anything |
| `TELEGRAM_BOT_TOKEN` | Token from BotFather |
| `TELEGRAM_USER_ID` | Numeric ID of the only person who may decide |
| `TELEGRAM_CHAT_ID` | Numeric ID of the private chat with that person |
| `SEERR_URL`, `SPOKARR_URL` | Base address without a path, such as `http://seerr:5055` |
| `SEERR_AUTH_MODE` | `local` (default) or `api_key` |
| `SEERR_EMAIL`, `SEERR_PASSWORD` | Dedicated local Seerr user, for `local` |
| `SEERR_API_KEY` | For `api_key` only. This key has full administrator access |
| `SPOKARR_USERNAME`, `SPOKARR_PASSWORD` | Dedicated Audiobookshelf user |
| `BOT_POLL_SECONDS` | How often to check the services, 1 to 3600 (default 30) |
| `BOT_STATE_PATH` | State file inside the project folder (default `data/state.sqlite3`) |

### Accounts to prepare

- **Seerr:** turn on local sign-in and create a user with *Manage Requests* and *View Issues*. Without *Manage Requests*, Seerr may list only that user's own requests.
- **Spokarr:** use an account with `manageRequests`. Without it, Spokarr lists only that user's own requests.
- **Telegram:** send the bot a message first, because bots cannot start a chat. The bot must not have a webhook, and only one copy may run per token.

## How decisions stay safe

- A tap counts only if both the user ID and the private chat ID match.
- Before every decision the bot reads the pending list again.
- Approve and Decline share one claim stored on disk, so only one decision is ever sent per message, even after double taps, replays or a restart.
- Buttons do not expire while a request is still pending.

| What happens | Result |
|---|---|
| The pending list cannot be read | Nothing changes; tap again later |
| The service refuses the bot's account (401 or 403) | Nothing changes; the buttons stay |
| The request was already handled (409, or no longer pending) | The buttons are removed |
| Timeout, server error, 404 or an unexpected reply | **Outcome uncertain.** The bot never retries; check the service yourself |
| The bot stops during a decision | Treated as uncertain after a restart |
| A handled request becomes pending again | One new message with new buttons; the old ones stay dead |

An uncertain request stays locked until the service no longer lists it as pending.

### Delivery and lost acknowledgements

Before sending a notice, the bot commits a separate delivery claim to SQLite. A valid Telegram reply records the message ID. A timeout, server error, malformed reply, or crash during the send becomes **delivery uncertain** and is **not automatically resent**, including after restart. Other notices continue normally. An explicit Telegram rate-limit refusal (429) is safe to retry at a later poll. Other definite refusals are held as **blocked** until reviewed.

A definitive photo refusal (400) is checkpointed before attempting text with the same buttons. After a restart, a checkpointed text fallback stays text. An ambiguous photo send never triggers text fallback: Telegram might already have delivered the photo. Issues use the same delivery protection and remain action-free.

This is **not exactly-once delivery**. Telegram's send methods offer no client idempotency key or way to search outgoing DM history to resolve a lost reply. Holding ambiguous sends avoids automatic duplicates but may omit a notice, including a crash after the claim was stored but before the network call. A human must reconcile those cases. A tap from the authorized user in the authorized chat proves a request notice arrived and automatically confirms its delivery; decision checks still run normally. No age-based expiry is introduced.

### Recover a held delivery locally

Stop the bot first, then run the following against its persistent state file. These commands never read credentials or contact Telegram or either service, and they acquire the same instance lock as the bot. The listing includes only source, kind, request ID, decision status, delivery status and known message ID, without titles or callback tokens.

```
python -m approvalbot.recovery list
python -m approvalbot.recovery confirm --source seerr --kind request --id 123
python -m approvalbot.recovery retry --source seerr --kind request --id 123 --acknowledge-duplicate-risk
```

Use `--state-path data/state.sqlite3` **before** the action if the state location differs from the default. For issues use `--kind issue`; for Spokarr use `--source spokarr` and its request ID. After reviewing the Telegram chat, `confirm` suppresses further sends when the notice is already there. If it is absent, `retry` queues one new attempt on the next successful service poll after restart. It requires explicit acceptance of possible duplicates and retains the same callback token, so duplicate copies share one mutually exclusive decision claim. Neither command unlocks an ambiguous decision; handle that request in the service itself. A confirmed notice is not resent automatically.

On upgrade from the old schema, confirmed notices stay confirmed. Unconfirmed legacy rows are conservatively held as delivery uncertain, since the old schema cannot prove whether an earlier send arrived. Review the recovery listing after upgrading. Back up the stopped database before an upgrade; preserve the database and its WAL together if copying a running instance. Deleting state loses deduplication. Use only one worker and persistent local storage.

## Compatibility

The bot relies on internal APIs that can change with any update. The shapes below come from the tagged public source, and all except the content of Seerr issues were also checked on live servers.

- **Seerr v3.5.2:** `/api/v1/auth/local`, `/api/v1/request`, `/api/v1/issue`, `/api/v1/movie/{id}`, `/api/v1/tv/{id}` and `/api/v1/request/{id}/approve|decline`. Expired sessions answer 403. Seerr's optional CSRF protection is **not supported** and would block sign-in and decisions.
- **Spokarr v0.16.1:** `/api/auth/login`, `/api/requests` and `/api/requests/{id}/approve|decline`. These are undocumented. Approving also searches for a release, so it can take over a minute. The bot waits up to 3 minutes, and other taps wait during that time.
- **Not checked on a real server:** the content of Seerr issues, and replies to a decision that fails.

## Privacy

- Titles, synopses, requester names and issue comments are sent to Telegram and kept in the state file. Protect that file.
- Logs contain only fixed event names, the service name and an HTTP status.
- Links and known secrets are removed from message text.
- Artwork is limited to `image.tmdb.org` and `m.media-amazon.com`. Telegram downloads it; the bot never does.

## Install

The image is `ghcr.io/techfoundrynz/telegram-approvals:latest`. It is built only after the tests pass. Credentials belong in the container's settings, never in this repository.

- **Unraid:** copy `unraid/telegram-approvals.xml` to `/boot/config/plugins/dockerMan/templates-user/` on the flash drive, then choose it under **Docker > Add Container** and fill in the settings.
- **Compose:** copy `compose.example.yaml` and put the values in a private `.env` file next to it.

The container has a read-only file system, no extra privileges and no open ports. Only its data folder is writable.

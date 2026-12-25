# Telegram approvals for Seerr and Spokarr

A small bot that sends each pending Seerr or Spokarr request to one private Telegram chat, with **Approve** and **Decline** buttons. It also announces reported Seerr issues. It never decides anything by itself.

**Status: prototype.** Sign-in, message delivery, and approving and declining real requests have been checked with Seerr 3.5.2, Spokarr 0.16.1 and Telegram, using the published container on Unraid 7.3.2. Announcing a real Seerr issue has not been tested.

It needs Python 3.11 or later and has no other dependencies.

## What you see

- **Requests:** title and year, type, 4K, length, genres, rating, seasons or author/narrator/series, requester, synopsis, and a poster or cover when one is safely available. Missing details are left out or replaced with a plain fallback.
- **After a tap:** the buttons disappear and the message ends with the outcome, for example `Outcome: Approved (download started)`.
- **Issues:** type, season/episode and the first comment. Issue messages have no buttons.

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

If Telegram accepts a message but the confirmation is lost, that message can appear twice. Both copies share the same claim, so this cannot cause a second decision.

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

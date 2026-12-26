# Telegram approvals for Seerr and Spokarr

A small bot that sends each pending Seerr or Spokarr request to one private Telegram chat, with **Approve** and **Decline** buttons. It also announces Seerr issues, with optional explicitly confirmed replies, resolve and reopen actions. It never decides or posts anything by itself.

**Status: prototype.** Prior deployment testing reportedly confirmed sign-in, message delivery, approval and decline. This revision is reviewed with offline mocks only. Announcing a real Seerr issue has not been tested; that live test has been waived. See [the offline review and release plan](REVIEW.md) for coverage and limitations.

It needs Python 3.11 or later and has no other dependencies.

## What you see

- **Requests:** a bold `📥 SOURCE — REQUEST` banner, followed by the labeled title and year, type, 4K, length, genres, rating, seasons or author/narrator/series, requester, synopsis, and a poster or cover when one is safely available. Missing details are left out or replaced with a plain fallback. Approve/Decline buttons appear only on requests.
- **After a tap:** the buttons disappear and the message ends with the outcome, for example `Outcome: Approved (download started)`. Failed edits are retried. If Telegram still cannot update the message, the decision remains stored; tap again later to refresh the outcome without repeating the decision. No extra outcome message is sent.
- **Issues:** the same banner-and-title layout, with a bold `🚨 SEERR — ISSUE REPORTED` banner, explicit issue ID, labeled type, season/episode and first-comment description. Missing details have plain fallbacks. By default these end with `Informational only.` and have no controls. Opting into issue writes adds Reply, Resolve, Reopen and Refresh; every write requires another explicit confirmation. Untrusted text remains escaped, scrubbed and bounded. Existing sent notices are not automatically edited or reannounced; deduplication and held-delivery recovery are unchanged.

On the first run, every request that is already pending and every issue that is already open is announced once. Issues that are already resolved are not announced. An issue that is reopened is not announced again.

## Run the tests

```
python -m unittest discover -s tests -t .
```

Every HTTP call is faked, so the tests need no network, accounts or credentials.

The [CI image audit](ci/README.md) is also tested with synthetic Docker-save archives. Every PR, main-branch push and manual image build uses a closed context from the exact committed revision, then checks the captured image ID, config and all project-added layers. Publishing additionally requires the audited receipt and both existing tags to match that same image. PRs retain the existing non-publishing condition. No third-party scanner is installed; diagnostics use fixed codes without candidate values or paths. Actual Docker/GitHub execution remains unverified locally.

## Settings

All settings come from environment variables. The bot refuses to start if one is missing or invalid.

| Variable | Meaning |
|---|---|
| `BOT_ENABLE_NETWORK` | Must be `1`, otherwise the bot exits without contacting anything |
| `BOT_ENABLE_ISSUE_WRITES` | `0` by default; `1` enables explicitly confirmed Seerr issue actions after permission review |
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

- **Seerr:** turn on local sign-in and use a dedicated user with *Manage Requests* and *View Issues*. Without *Manage Requests*, Seerr may list only that user's own requests. Optional comments/status updates on other users' issues additionally require **Manage Issues**. View Issues alone does not authorize writes. Admin and Manage Users are not required. The bot never grants or changes permissions; leave issue writes disabled until the operator has explicitly authorized and verified the necessary permission.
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

### Optional Seerr issue replies and status updates

Enable `BOT_ENABLE_ISSUE_WRITES=1` only in a later authorized deployment with the dedicated account's required issue permission verified. The checked-in examples keep this feature off. Existing Approve/Decline behavior is independent.

1. Check the issue ID and title shown in the alert. Tap **Reply**. The existing message becomes a draft prompt; no new prompt is sent and no comment is posted.
2. Reply to **that exact Telegram message**, using `/comment <issue-id> <draft-code> <your text>`. The prompt supplies the code. Codes are bound to the issue, owner, private chat and message, so a reply to a different issue is rejected. Comments are limited to 400 characters for a complete, bounded preview. Empty input, control characters and configured secrets are rejected.
3. Review the preview and tap **Send comment**, or **Cancel**. Preview links are hidden; the original typed text, including any links, is sent to Seerr only after confirmation. The bot never downloads links in comments. A successful result shows the issue and new comment ID.
4. **Resolve** and **Reopen** show a separate confirmation with the issue ID and current status. Confirming sends one status POST without a body. A status already matching the target sends nothing. **Refresh** reads the issue without changing it. Selecting a new action cancels an earlier unfinished draft for that issue.

Drafts and confirmations expire after 30 minutes; the underlying issue notice does not expire. Drafts, previews and write outcomes persist across restart. Before staging or sending, the bot re-reads the issue; a changed snapshot invalidates the workflow. Confirmations cannot be moved to another issue/message, and replayed text or confirmation buttons cannot execute a second write. Both numeric user/chat checks apply to every callback and incoming command. Unrelated messages and edited messages do not post comments.

The version-specific behavior was verified offline against the v3.5.2 [issue route source supplied by the operator](https://github.com/seerr-team/seerr/blob/v3.5.2/server/routes/issue.ts) and [status constants supplied by the operator](https://github.com/seerr-team/seerr/blob/v3.5.2/server/constants/issue.ts); no external source or server was fetched in this review:

- `GET /api/v1/issue/{id}` returns the issue and comments. `OPEN=1`, `RESOLVED=2`; unknown statuses fail closed.
- `POST /api/v1/issue/{id}/comment` takes `{"message":"..."}` and returns the saved issue. Confirmation requires exactly one newly assigned matching comment ID in the response. The server appends comments and has no client idempotency key.
- `POST /api/v1/issue/{id}/resolved` and `/open` take no body and return the saved issue. The server permits repeated writes; the bot prevents its own replays.
- Writes require `MANAGE_ISSUES` or `CREATE_ISSUES`; ownership checks restrict users without `MANAGE_ISSUES` to their own issues. Managing others' issues specifically needs `MANAGE_ISSUES`. Status permission refusals may be 401; comment refusals may be 403. Missing issues/errors may be wrapped as 500 rather than 404. A refused write is not automatically retried or reauthenticated; another attempt needs a new explicit workflow after review.

The server has no conditional revision check or per-issue write lock in these handlers. A fresh read plus a local claim catches changes observed before dispatch, but cannot eliminate an external change between that read and the POST. This is a documented concurrency limitation, not a transactional guarantee.

Timeouts, crashes after claiming, server errors, unexpected response shapes and other ambiguous acknowledgements hold the entire issue for manual review. **Never silently retry an uncertain comment or status write**, even if a later read looks unchanged. The write may have completed. Refresh or tapping old controls will not unlock it. This can also hold a write that never reached Seerr; it favors avoiding duplicate comments over automatic completion. Exactly-once comment delivery cannot be promised.

For an existing issue alert with a known stored message ID, reply to that alert with `/issue <issue-id>` to refresh it and attach the opt-in controls, without reannouncing it. A command on a different issue's message is rejected. Legacy records without message IDs can be explicitly bound through the local recovery command below, only after reviewing the issue/message mapping.

### Review an uncertain issue write locally

Stop the worker and back up its current database first. These commands use the same instance lock, read no credentials and make no HTTP calls. The listing contains operation ID, issue ID, action, phase and remote reference, without draft text or tokens.

```
python -m approvalbot.recovery issue-list
python -m approvalbot.recovery issue-record --operation 1 --verified-result applied --acknowledge-review
```

After independently checking Seerr, record `applied` or `not_applied`. This records the operator's review and releases the hold; it **does not retry the old write**, revive its confirmation, or infer success from a later snapshot. If more work is needed, start a new explicit Telegram action. Incorrect manual reconciliation can still lead an operator to submit a duplicate; the bot cannot prove a lost acknowledgement's outcome. Issue-write recovery is separate from notice-delivery retry.

For a legacy issue notice whose ID/message mapping has been independently reviewed, this binds the existing message locally without sending anything or unlocking uncertain writes:

```
python -m approvalbot.recovery issue-bind --id 123 --message-id 456 --acknowledge-review
```

Then, with issue writes explicitly enabled later, reply to that same Telegram alert with `/issue 123`. A message ID already bound to another notice is refused. Put `--state-path data/state.sqlite3` before the command when selecting the state file.

### Delivery and lost acknowledgements

Before sending a notice, the bot commits a separate delivery claim to SQLite. A valid Telegram reply records the message ID. A timeout, server error, malformed reply, or crash during the send becomes **delivery uncertain** and is **not automatically resent**, including after restart. Other notices continue normally. An explicit Telegram rate-limit refusal (429) is safe to retry at a later poll. Other definite refusals are held as **blocked** until reviewed.

A definitive photo refusal (400) is checkpointed before attempting text with the same buttons. After a restart, a checkpointed text fallback stays text. An ambiguous photo send never triggers text fallback: Telegram might already have delivered the photo. Issues use the same delivery protection; enabling issue actions does not reannounce them or reset their delivery state.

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

The bot relies on APIs that can change with any update. Prior deployment observations cover authentication, request delivery and request decisions. Issue-action behavior was checked offline against the supplied tagged source and mocks only; neither real issue content nor these new issue writes were live-tested.

- **Seerr v3.5.2:** `/api/v1/auth/local`, `/api/v1/request`, `/api/v1/issue`, `/api/v1/movie/{id}`, `/api/v1/tv/{id}` and `/api/v1/request/{id}/approve|decline`. Expired sessions answer 403. Seerr's optional CSRF protection is **not supported** and would block sign-in and decisions.
- **Spokarr v0.16.1:** `/api/auth/login`, `/api/requests` and `/api/requests/{id}/approve|decline`. These are undocumented. Approving also searches for a release, so it can take over a minute. The bot waits up to 3 minutes, and other taps wait during that time.
- **Not checked on a real server:** the content of Seerr issues, and replies to a decision that fails.

## Privacy

- Titles, synopses, requester names, issue comments and operator drafts are sent to Telegram or kept in the state file. Protect the database and its backups. Drafts/tokens and confirmed or uncertain operation records are retained to prevent replay; there is no automatic purge.
- Logs contain only fixed event names, the service name and an HTTP status.
- Links and known secrets are removed from message text.
- Artwork is limited to `image.tmdb.org` and `m.media-amazon.com`. Telegram downloads it; the bot never does.

## Install

The image is `ghcr.io/techfoundrynz/telegram-approvals:latest`. It is built only after the tests pass. Credentials belong in the container's settings, never in this repository.

- **Unraid:** copy `unraid/telegram-approvals.xml` to `/boot/config/plugins/dockerMan/templates-user/` on the flash drive, then choose it under **Docker > Add Container** and fill in the settings.
- **Compose:** copy `compose.example.yaml` and put the values in a private `.env` file next to it.

The container has a read-only file system, no extra privileges and no open ports. Only its data folder is writable.

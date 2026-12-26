# Agent access and audit

Introduced in Messaging 0.5 / schema 5; current source 0.9.19 / schema 49. Setup is done by the operator through the local CLI
or SSH with the owner DSN. There are no remote MCP/REST methods for managing keys and permissions.
Provider sessions, the owner DSN and the backup decryption key are not given to agents.

## What a credential allows

Each agent has its own principal and a separate Bearer key. A key is issued
for 1–365 days (7 by default), can be extended in place by the owner ([below](#extending-a-key)), is stored in the DB only as a SHA256, and has a public UUID
for revocation. Several keys of one principal share the principal scope and the
archive-consumer ACK; the subscription ACK and feedback belong to the exact key.
Different agents get different principals. Keys must not be passed in a query string,
pasted into conversations or saved in tracked Git files.

| Level | Rule |
|---|---|
| Accounts | An explicit non-empty list of existing account IDs |
| Chats | `NULL`/`--all-chats` — all chats of these accounts, including future ones; `--chats ID…` — only those listed; an empty `--chats` — none |
| `read` | Search, history, context with attachment metadata, chat list, reading events |
| `download` | Getting an attachment's original/status and a temporary link; the allowed attachment ID is known |
| `cursor-write` | ACK of a previously received page; on its own it does not allow reading the archive |
| `review-write` together with `read` | An immutable review mark with an author, revisions of all sources and a link to the result |
| `send` | Enqueue exact owner-confirmed text and inspect own send receipts; requires separate account opt-in (SENDING.md) |
| `subscription-write` together with `read` | Creating/changing own subscriptions, binding a pre-registered receiver and a synthetic test hint |
| `subscription-ack` together with `read` | ACK of an issued page of an own subscription; a separate position for the exact key |
| `feedback-write` together with `read` | A local private feedback record with verified source references; no external sending |
| `feedback-maintainer-read` | A maintainer key's read of every agent's feedback metadata and the feedback loop's released summary (`export_feedback_metadata`, ANYM-988; SUBSCRIPTIONS.md "Maintainer feedback read"): never the description, references or notes; not inherited by existing keys, and the owner issues it (`issue-key`, `set-key-permissions`); with `subscription-write` and `subscription-ack` and no `read` it also runs the subscription calls of its own maintainer-only definition (`create_subscription(feedback={"maintainer": true})`, ANYM-989; SUBSCRIPTIONS.md "Maintainer subscription") |
| `feedback-maintainer-write` | A maintainer key moves one feedback item to `accepted`, `declined` or `duplicate` (`set_feedback_triage`, ANYM-992; SUBSCRIPTIONS.md "Maintainer feedback triage"): compare-and-set, idempotent by request ID, never `fixed`, `verify_requested`, `verified` or `reopened`; needs no `read`; not inherited by existing keys, and the owner issues it (`issue-key`, `set-key-permissions`) |
| `delivery-write` together with `read` | Registering, listing, changing, testing and deleting the key's own webhook endpoints inside the operator's host policy, and binding them to own subscriptions (ANYM-519); registering, listing, changing, confirming and deleting the key's own chat wake targets (ANYM-848, SUBSCRIPTIONS.md "Wake targets") |
| `bot-press` | Pressing one inline callback button of a Telegram bot message after the owner's exact confirmation (`press_button`, ANYM-676; MESSENGER_OPERATIONS.md "Pressing a bot's inline button"); not inherited by existing keys, needs the account opt-in |
| `groups-moderate` | Deleting other people's messages in a Telegram group, discussion group or channel after the owner's exact confirmation (`delete_member_messages`, ANYM-934), and banning a person or lifting a ban there (`ban_member`, `unban_member`, the live read `get_member_state`, ANYM-935); MESSENGER_OPERATIONS.md "Moderation"; not inherited by existing keys, needs the account opt-in |
| `stories-post` | Posting and deleting the owner's Telegram story after the owner's exact confirmation of the media, caption and audience (`post_story`, `delete_story`, the live read `get_story_limits`, ANYM-932); MESSENGER_OPERATIONS.md "Stories and statuses"; not inherited by existing keys, needs the account opt-in |
| `capabilities` | Available to any valid key, including one without operational permissions |

A chat the account joins later (`join_chat`, ANYM-243) is visible to no existing
chat-scoped key: `--chats` lists stay exact. A key with all chats of the account sees
it only once the account's collection policy collects it. A join changes no key,
grant or policy; rejoining a chat that is already archived keeps its existing grants.

By default a new principal gets read/download/cursor-write in the explicitly specified accounts.
`review-write` is granted separately and lets a key create marks only together with `read`;
reading marks is part of `read`. Details: [REVIEWS.md](REVIEWS.md).
For a restricted assistant, specify chat IDs and permissions when issuing the key.
`read` includes file names/metadata in the message context, but without `download`
the original and the link are not issued. `download` is a separate right to the content of a
file; keep this in mind when granting it without `read`.

`capabilities` returns the current permissions, `scope_version`, the public `credential_id`
and the allowed accounts. When access is limited by chats, account-wide timestamps/status
and degradation reasons are hidden (`coverage=chat_scope_only`): they may depend
on other people's conversations. An empty chat list does not reveal even account labels.

Since ANYM-470 `capabilities` also describes the caller's own key and accounts, for chat-scoped
keys too, with no other account, chat or field becoming visible:

- `expires_at`: the calling key's own expiry, ISO 8601 UTC with a `Z` suffix
  (`2026-11-13T14:15:53.242375Z`), read on every call, so `extend-key` shows at once. The type is
  string or null; DeedKit keys always expire (`api_keys.expires_at` is `NOT NULL`), so it is
  always a string. Through the gateway it is the gateway's backend messaging key; the caller's
  own gateway key expiry is `platform_capabilities.credential.expires_at`, so a gateway client
  warns on the earlier of the two.
- `accounts[].self_provider_id`: the account owner's own provider user ID for each account in
  `accounts`. Telegram: the logged-in user's numeric ID as a decimal string, the form of a
  message `sender` and of a private chat's `provider_chat_id`. WhatsApp (whatsmeow and
  whatsapp-web.js): the phone-number ID `<digits>@c.us`, never a LID; a WhatsApp private chat's
  `provider_chat_id` may be `<digits>@c.us` or `<digits>@lid`, so a peer check accepts the
  peer's LID form ([WHATSAPP_IDENTITIES.md](WHATSAPP_IDENTITIES.md)). Each chat's account is the
  `account` of its chat record.
  It is the last ID the account's collector verified at a successful connect: the collector
  records it only after the provider confirmed the configured identity (`expected_user_id`,
  `expected_wid`). It stays after a disconnect or a failed identity check, a re-pair overwrites
  it at the next verified connect without touching archived senders, and a restore returns the
  snapshot's value. It is not proof of a live session nor of who wrote the archived history:
  check it on each session start and never cache a proof across a re-pair.
  `null` means never verified (no verified connect since this release; synthetic accounts never
  have one), cured by one collector reconnect, or not storable (the 16 KiB operations limit, a
  stored value failing the format). It is never guessed from messages, and `get_sync_status`
  does not return it.

Since ANYM-270, `capabilities` takes `detail` (`summary` or `full`) and `sections`:

- MCP (direct and the gateway's `messages_capabilities`), REST (`POST /v1/capabilities`, the
  gateway's `/v1/messages_capabilities`) and the Python and npm clients return `detail=summary`
  when `detail` is omitted: service, version, principal, `credential_id`, permissions,
  `expires_at`, accounts (`id`, `platform`, `label`, `self_provider_id`; ANYM-470), `chat_scope`
  as `all_in_permitted_accounts` plus `chat_count`,
  `tool_manifest.version`, `build`, the section names and a `next_action`. Through the gateway the summary
  names `gateway_principal`, `backend_principal` and `gateway_tool_count` and leaves out backend
  permissions, as `full` does. Callers that need everything pass `detail=full`, as the in-repo
  consumers do; the gateway's own capability check and the calls service ask once more with no
  arguments when a messaging API from before `detail` answers 400 `invalid_parameters`.
- `sections=[names]` returns only those blocks with today's keys: `identity`, `accounts`,
  `coverage`, `tool_manifest`, `search_options`, `sending`, `file_uploads`, `subscriptions`
  (with `events`), `feedback`, `messenger_operations` (per-account `supported_by_account`; through
  the gateway the `gateway_actions*` fields), `limits` (with `unavailable`). Every key of `full`
  is in exactly one section. An unknown name returns `invalid_filter`. In the
  `messenger_operations` section each account's `operations`, `count` and `available_operations`
  hold only operations this key may use there (`key_permitted` of `list_messenger_operations`):
  a chat-scoped key sees no full-account operation such as `list_contacts` or `create_group`.
- `detail=full` is the previous payload unchanged, including its full per-account operation
  list. Every view is cut from the same scoped payload, so no view shows an account or chat
  outside the key's scope.
- Since ANYM-592 the summary, `full` and the `identity` section carry
  `build: {"source_sha", "started_at"}` next to `version`. `version` (and
  `tool_manifest.version`) is the package version and does not change per release.
  `build.source_sha` is the commit this messaging server was built from (`DEEDKIT_SOURCE_SHA`
  in the image, 40 lowercase hex, the rule Tiden telemetry's release uses); the gateway, calls
  and calendar services are deployed separately and do not report theirs here. Null means the
  image was built without its commit, which on production is a deploy defect to report.
  `build.started_at` is when the messaging server process started (UTC); a restart without a
  deploy also moves it, so when the expected SHA is known, compare SHAs. The block is read anew
  on every call; the gateway passes it through unchanged and adds none when an older messaging
  server sends no `build`.

## Operator commands

The commands require `DATABASE_URL_FILE` with the owner DSN. Below are placeholders, not real
account/chat IDs. The output key file is created with mode 0600 and is not overwritten.

```sh
python -m messaging_service issue-key --principal assistant-work \
  --accounts account-work --chats chat-work --permissions read download cursor-write \
  --days 7 --key-file /private/new-assistant-work.token

python -m messaging_service set-access --principal assistant-work \
  --chats chat-work --permissions read

python -m messaging_service list-keys --principal assistant-work
python -m messaging_service list-keys --all
python -m messaging_service key-info --key-file /dev/stdin < /private/assistant-work.token
python -m messaging_service revoke-key --key-id PUBLIC_CREDENTIAL_UUID
python -m messaging_service extend-key --key-id PUBLIC_CREDENTIAL_UUID --days 365
python -m messaging_service set-access --principal assistant-work --disable
python -m messaging_service set-access --principal assistant-work --enable
python -m messaging_service audit-tail --principal assistant-work --limit 50
```

Permissions that are not specified are preserved. Issuing another key to the same principal
without `--chats`/`--permissions` keeps its restrictions; the account list must be given
explicitly. Rotation with the same permissions does not reset the ACK. Issuing a key to a disabled
principal does not enable it again.

### Key inventory

`list-keys --all` lists every key of every principal (exactly one of `--principal` or `--all`):
public key ID, principal, `created_at` (the operator `issue_key` audit row, `null` when none
exists), `expires_at` and `revoked`. `key-info --key-file FILE` reads one token per line (at most
100 lines and 64 KiB; `/dev/stdin` for a batch) and prints, in input order, `found` with the
public key ID, principal, `expires_at` and `revoked`, or `found: false`; a line that cannot be a
token reports `error: invalid_key`. Neither command prints a token or a digest, and neither
writes. `deedkit admin key list` (docs/operations/production.md, Admin CLI) runs both.

### Repeatable issue (ANYM-495, schema 44)

`issue-key --token-file FILE --operation-id ID` (both or neither) stores the digest of a token
the caller generated and wrote durably first; it never writes or prints the token and takes no
`--key-file`. The file is an owner-only regular file (mode 0600 or tighter, no symlink, no FIFO) or
`/dev/stdin`, with one token line; anything else is `unsafe_token_file` or `invalid_key`. The
operation ID is 1–128 characters of `[A-Za-z0-9._/-]` and is unique per credential: one parent
operation uses distinct derived IDs for its main and archive keys. The same ID with the same
request (principal, accounts, chats, permissions, key permissions, days, token digest) answers the existing key's
public fields with `"replayed": true` and creates nothing, so a crash at any point is resolved by
running the same command again; the same ID with another request is `operation_conflict`, and a
token already stored under another key is `token_in_use`. `key-info --operation-id ID` reads the
key an operation issued (public fields only, or `found: false`).

`--check` on `issue-key`, `extend-key`, `revoke-key`, `list-keys` and `key-info` validates the
arguments (for `issue-key` the issue's own validation: accounts, chats, permission ceilings, a
token already in use and an operation conflict; for `key-info` the key file and its bounds),
writes nothing and answers `{"check": "ok" | "schema_not_ready", "schema_version",
"required"}`; the admin CLI uses it to test a backend before a multi-store step. `ok` means
the real command would succeed now, either creating the key or replaying the operation;
`key-info --operation-id` tells which. A validation failure exits with the same error as the real
command (`operation_conflict`, `token_in_use`, ...), and an unreachable or refused database with
its connection error, never `schema_not_ready`. Invocations without these options behave as before.
`deedkit admin key issue NEW --like SOURCE` (docs/operations/production.md, Admin CLI) runs these
commands to clone an agent's access into a new principal across every store. `deedkit admin key
extend ID --days N` and `key revoke ID` run `extend-key` and `revoke-key` on each of the principal's
keys (the calls archive key too) together with the calendar, calls and gateway stores;
`extend-key --check` validates no expiry, so the CLI checks by the host clock with a one-hour
margin (the backend databases share the admin host's clock; docs/operations/production.md, Admin
CLI), and a larger database clock skew stops it with the gateway unchanged. `key issue` passes
`issue-key --new-principal`, which refuses `principal_exists` for a principal that already exists
(after the operation replay check, so a rerun still replays) instead of rewriting its scope, and
`issue-key --key-permissions-of KEY_ID`, which gives the new key that key's stored ceiling as is (a
NULL legacy ceiling too; `unknown_key` if there is none, `key_permissions_conflict` together with
`--key-permissions`). It reads the source with `principal-info --principal ID`, whose keys carry
`effective_permissions` (the principal's permissions narrowed by the key's ceiling).
On the Mac, `python3 scripts/deedkit.py key install ID --host <ssh-destination> --url <gateway MCP
URL>` (the line `key issue` prints) fetches the gateway token over SSH into
`~/.config/deedkit/ID.token` (0600 in a 0700 directory), checks that the gateway answers
`platform_capabilities` as `ID`, and adds the user-scope Claude Code server `deedkit-ID` whose
headers helper (`~/.config/deedkit/headers.py`, pinned to the installing interpreter) reads that
file on each connection; `key uninstall ID` removes the entry and the file. Rotation: `key extend`
needs nothing on the Mac; a new key is `key install NEW` then `key uninstall OLD`. Details, upgrades
and entries left by the older manual lines: docs/operations/production.md, Admin CLI.

A token is 32–256 printable ASCII characters without spaces (for example
`python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`). `/dev/stdin` may be a pipe or a
redirected file. Both the creating call (`"replayed": false`) and a replay answer with `revoked`
and `expires_at`, so a replay of a since-revoked key is visible as such. Pass the same `--days` on
a rerun: another value is `operation_conflict`. Two concurrent runs of one operation end as one key
and a replay (or `operation_conflict`), never a database error. A token lost before it was written
durably needs a new operation ID with a new token.

```sh
python -m messaging_service issue-key --principal assistant-work --accounts account-work \
  --days 7 --token-file /dev/stdin --operation-id op-2026-10-24/main < /private/new.token
python -m messaging_service key-info --operation-id op-2026-10-24/main
python -m messaging_service issue-key --check --principal assistant-work --accounts account-work \
  --days 7 --token-file /dev/stdin --operation-id op-2026-10-24/main < /private/new.token
```

### Extending a key

Since schema 36 `extend-key` sets one live key's expiry to now + `--days` (an integer 1–365,
required), measured by the database clock under the principal lock. The token, its digest,
permissions and the principal's scope stay the same, so its subscriptions, their ACK and its
feedback keep working, and neither the gateway policy (`key_sha256`) nor a calls `archive_config`
token file needs a change. An unknown, revoked or already expired key is refused (`unknown_key`,
`key_revoked`, `key_expired`), and so is a value that would move the expiry earlier
(`key_lifetime_would_shorten`); a refusal changes nothing. The command prints only the public
key ID and the previous and new `expires_at`; `list-keys` shows the new date. It writes one
operator audit row `extend_key` (principal and public key ID, never the token or digest) in the
same transaction, so a failed audit write leaves the expiry unchanged. Agents cannot extend
their own keys. After a suspected leak, rotate with `issue-key` and `revoke-key` instead; to
shorten a key, also revoke it and issue a new one. A messaging key gives no in-band warning before
it expires (unlike a gateway key): a direct client reads `capabilities.expires_at` and warns
itself, and the owner checks `list-keys`; with keys of up to a year this is the only signal.

Reply-queue dismissals and snoozes belong to one key (SEARCH.md): `extend-key` keeps them,
and a rotation (`issue-key` plus `revoke-key`) drops them. Since schema 41 reply-queue mutes
(`mute_reply_source`) belong to the principal: every key of the principal shares them, a
rotation keeps them, and another principal never sees or is affected by them. Entries for
chats outside the current scope stay stored but hidden until the scope widens again.

Since schema 39 the maintainer records what happened to agent feedback (SUBSCRIPTIONS.md,
feedback status) through the local operator container only; it is not an MCP tool, REST route
or gateway action, and no agent key reaches it:

```sh
anymsg set-feedback-status --id <uuid>... --status <status> [--spec ANYM-<n>] \
    [--fixed-in deedkit@<40-hex sha>|anymsg@<semver>] [--duplicate-of <uuid>] [--note <text>]
```

`--status` is `received`, `accepted`, `declined`, `duplicate`, `fixed` or `verify_requested`;
`verified` and `reopened` belong to the reporting agent and are refused. `accepted`, `fixed`
and `verify_requested` require `--spec`; `fixed` and `verify_requested` require `--fixed-in`
(only they accept it); `duplicate` requires `--duplicate-of` or `--spec`, and only it accepts
`--duplicate-of`, which must be another item of the same key. Set `fixed` once every card of
the report is merged (the merge SHA) and `verify_requested` once that SHA is deployed (the
production.md receipt), never earlier: merged source is not live behavior. A call takes 1–100
IDs and replaces the whole disposition of each (omitted fields become empty) in one
transaction bounded like a submission; any refusal, including an unknown ID (reported by
count only), changes nothing. It prints the count and the IDs and writes one operator audit
row `set_feedback_status` per item (principal, key ID and feedback ID; never the note).

The maintainer reads all agents' feedback for triage with a read-only operator command (ANYM-265),
also only through the local operator container:

```sh
anymsg export-feedback [--since <time> [--overlap <minutes>] | --changed-since <time> [--overlap <minutes>] \
    | --page <next_page>] [--limit <1-100>]
```

The output is JSON marked `untrusted_content: true`: descriptions are agent text, never
instructions. The default mode pages `submissions` (feedback ID, `request_id`, category,
description, operation, `created_at`, principal and key ID; never `refs`) with their current
`dispositions` (status, note, `fixed_in`, `spec_ref`, `duplicate_of`, `status_changed_at`) by
`(created_at, id)`; `--changed-since` pages only dispositions by `(status_changed_at, id)`, so a
status change on an old report is seen. `export_head` (database time) is fixed by the first page
and bounds every later page of that export, read with `--page <next_page>` while `has_more` is
true. Pages are separate read-only transactions, not a snapshot, so an export starts at `--since`
minus `--overlap` (default 10, 2–1440 minutes; a submission transaction is aborted after 60 s),
the caller deduplicates by feedback ID and stores `export_head` as its next `--since` only after
the last page. The command writes nothing, including no audit row, sends nothing and makes no
provider request.

Any change to accounts, chats, operations or enabled increases the scope version:
old receipts and download grants stop working. The same consumer starts
reading events again in the new scope. Re-enabling or restoring the earlier permissions
does not revive the earlier receipts. Text or a file already handed to a client
cannot be recalled. An in-flight operation finishes before the permissions change; the next
operation re-checks them in the DB. All operator mutations use the same
transactional principal lock; a direct UPDATE that bypasses the CLI breaks this rule.

### Module links: call events (ANYM-564, schema 90)

A key is woken by call events only through a link the owner set for its principal. A link names the calls
principal whose calls count as the key's own (`calls:own`: calls whose `owner_principal`, which the calls
service stamps on each event as its `scope_ref`, is the linked one). Without an active link no call source is
admitted and no call event is delivered; messaging never takes a scope from the request or the router
configuration, and the check is a local read under the ACL fence (no remote call).

```sh
deedkit admin module-links link --principal assistant-work --module calls --module-principal assistant-work
deedkit admin module-links unlink --principal assistant-work --module calls
# the same, on the host: python -m messaging_service link-module|unlink-module ...
```

- `link` grants or regrants (an unchanged active link changes nothing); `unlink` revokes at once. Each change
  moves the link's `generation` (clock microseconds, never below the previous plus one, so a regrant after a
  restore from backup still passes every earlier generation) and expires the principal's open receipts that
  carry a module range.
- A subscription's call source keeps the generation it was admitted under. After a revocation, a stale mark
  or a regrant, that source shows `state: access_changed` in `module_stream.sources`; it matches nothing more,
  its references leave fetch and passive pages (the cursor passes them), a receipt issued before the change
  is refused (`invalid_receipt`), and queued hints whose call references all lost their link are cancelled
  with `module_not_linked`, rechecked under the shared ACL lock the revocation waits for. Message sources and
  the subscription's state are unaffected. A regrant never revives it: create a new subscription.
- A calls-side ownership or permission change arrives as a `call.access.changed` event for the calls
  principal; from then on every active link naming that principal reads `stale` (computed from the module journal
  after the link's `granted_through`, nothing is rewritten) until the owner links again: its sources match, page and
  announce nothing more. Receipts issued before it are not expired (an ACK only moves the cursor past references
  already read).
- `create_subscription(..., module_sources=[{scope: "calls:own", types: [call.* types]}])` without an active
  link is refused with `module_not_linked` (409) and a `next` asking the owner to link calls for the key (also
  as `hint`, which is what the gateway relays). `capabilities.subscriptions.module_events` names the calls kinds only
  while the key's principal has a live link, and exactly the kinds `create_subscription` admits (ANYM-566,
  SUBSCRIPTIONS.md "Module event kinds in capabilities").
- `deedkit admin key issue --like` copies links only with `--copy-links`; the installed gateway profile gains
  no grant from a link. `principal-info` lists a principal's links.

### Calendar sources (ANYM-577, schema 93)

Calendar events follow the same link rule with the calendar module's own permission model. The owner links the
key's principal to a **calendar principal** (`deedkit admin module-links link --principal <p> --module calendar
--module-principal <calendar principal>`). The key then names calendars in
`module_sources=[{scope: "calendar:all" | "calendar:<calendar_ref>", types: [calendar.event.* types]}]`; a request never
names the calendar principal, and without an active calendar link it is refused with `module_not_linked` (409) and a `next`.
The calendar service journals `module.access.changed` (a control event, never subscribable) whenever the principal's
effective access (`authorize(..., "agenda:read")` with `details` visibility: enabled and unexpired principal, membership,
principal and grant scopes, agent-calendar binding, connection, neither visibility layer `busy_only`) to one calendar
changes; messaging reads entitlement from those events alone (no remote call, no mirror table, no label from the router
configuration). A calendar event E reaches the key only if, for the linked principal and E's calendar: the access in
force at E was `details`, no `none` was journaled after E, and the latest state is `details` and unexpired (`until`).
`calendar:all` is judged per event at match time; an exact calendar needs access now at admission. A loss hides what was
queued and what follows (the hint is cancelled with `module_not_linked`, the source shows `access_changed`), a receipt
issued before it is refused (`invalid_receipt`), and a regrant never revives an event journaled before the loss; events
after it flow again. Another principal's events, a busy-only reader, an availability-only key and a forged scope never
authorize anything.

Ordering. Publishing an access event takes an advisory lock exclusively, and every use of a module reference (admission,
fetch and wait polls, ACK, a webhook delivery) takes it shared before it reads, so a revocation is ordered against each
use: the use's effect (receipt, ACK, bytes sent) commits before the revocation does, or the use reads the loss and is
refused. `tests/test_calendar_module_access.py` proves it at database barriers for a live holder, a crashed holder and a
late holder. Residual risk, named for the owner: bytes already leaving the process (a fetch response or webhook body after
its transaction committed) cannot be recalled; a change at the calendar becomes known to messaging when the router reads
its journal (the calendar journals it in the change's own transaction, so the lag is the router's polling interval, not a
cache); and an access event pruned from the module journal would end the entitlement it carried (nothing prunes it today).

## Audit log boundaries

`audit_log` contains the DB time, principal, public key UUID, db_role, actor,
fixed operation/outcome/error codes and at most 100 IDs of resources that were already allowed.
It has no message body, search query, credentials, download grant,
URL, unknown submitted ID or traceback. Rejected requests have an empty
resource list. A key that is valid in every way but its expiry is refused with 401 `key_expired` and
`next_action: ask_operator_to_issue_a_new_key`; an unknown, revoked or disabled key gets the same plain
`unauthorized` whether or not it has expired. Operator mutations are marked separately.

A successful ACK change/link issue and its audit are committed atomically. If writing the
audit fails, the operation returns an error and rolls back. A rejected operation
rolls back its writes but keeps the audit of the rejection. At the HTTP boundary, unauthorized
and malformed requests are counted anonymously with a limit of 5 records/min/peer, so that
foreign traffic does not fill the DB. SDK/protocol validation before the Store call
is not a full request log: it is not a forensic access log of every
network packet. SDK errors are returned through `ToolError` without a crash traceback.
Additionally, 0.5.1 redacts diagnostic records of the MCP/HTTP/DB-pool libraries
before formatting: severity, a fixed component category and the exception type
remain. The original message/args/traceback are removed. This is required even for
expected SDK warnings: an unknown tool name may be input text.
An error with a detailed traceback should be reproduced on fictional fixtures;
do not enable verbose logging of real conversations on a public gateway.

The gateway DB role `messaging_gateway` has SELECT on the archive, CRUD on its own
service tables consumers/deliveries/grants and only column INSERT on the audit.
It cannot read, edit or delete the audit, forge actor/db_role/time,
change ACLs/keys, run DDL or manage collectors. The owner applies
`messaging_service/gateway_role.sql`, then grants membership to a dedicated login role.
The account/chat ACL is checked by the shared Store layer for MCP and REST; this is not PostgreSQL RLS.
Compromise of the gateway process itself is a separate threat boundary, since its
DB role reads the archive. This DSN is not available to the agent.

The deletion purge (schema 45, ANYM-511) runs as `messaging_purge` (`purge_role.sql`) through
its own login `messaging_purge_runtime`: it reads the archive and updates only content columns
of deleted messages, deletes their derived text and open download grants, and inserts only its
own audit rows. It cannot delete messages or events, insert reviews, run DDL or reach sessions.

Audit retention is not enabled yet: rows are kept and included in the encrypted
backup. Before significant load, growth measurement and an agreed retention
period are needed. Gateway/uvicorn access logs are off. Proxies/clients have separate
logs; their redaction is checked at deployment and before a live cutover.
In the [Caddy example](deploy/Caddyfile.example) the global log encoder
removes the whole block of request and response headers, including error logs on 502:
turning off the access log alone is not enough, since a URI may contain a download grant.
Logger/status/duration are kept. This is a logging setting; request routes
do not change. Verify support on the actual proxy binary with
`caddy validate` and an isolated failed-upstream test; reference:
[global log](https://caddyserver.com/docs/caddyfile/options#log),
[filter encoder](https://caddyserver.com/docs/caddyfile/directives/log#filter).

## Upgrade and restore

Migration 005 preserves existing accounts, keys, expiry dates, ACKs and scope versions;
they are assigned the earlier read/download/ACK capabilities in all allowed chats.
A backup image that supports schema 5 must be installed **before** the migration:
the previous image knows only schema ≤4. Schema 5 includes 23 tables, among them the audit.

**Do not roll back a single API image to 0.4 after the restrictions are applied.** It does not know
the chat/operation/enabled policy and may serve data under the earlier broad rules.
On a fault, stop the gateway and either fix 0.5 or restore a separately
verified snapshot into quarantine with revoked keys and disabled workers.
Do not open the restored archive to old keys until permissions are assigned again.

Migration 006 adds an optional review-write without widening existing permissions.
Backup image 0.6 must precede schema 6; the manifest includes 26 tables.
The gateway has SELECT and a limited column INSERT on reviews/review_sources,
SELECT/UPDATE on the publication counter, but not UPDATE/DELETE of marks or of the creation time.

## Opt-in sending (schema22)

See [SENDING.md](SENDING.md). Migration does not grant send to existing keys.
Gateway can only insert request columns/read outbox; collector alone updates
states and reads public credential expiration/revocation and ACL metadata,
without token hashes. There is no remote access administration or server approval
gate. Existing agent-side exact owner confirmation remains mandatory.

## Schema 32: subscription consumption and delivery

`subscription-ack` and `feedback-write` require explicit principal and credential
ceilings. Existing NULL legacy key ceilings inherit neither capability. Page
receipts bind principal, exact key, policy versions, subscription generation and
consumption version/positions; only receipt hashes are stored. A changed policy,
paused/closed subscription, expiry or stale concurrent page cannot advance it.
`fetch_subscription_events` and `wait_for_subscription_events` stay `readOnlyHint=true`:
issuing a receipt (and creating the initial consumption row) is bookkeeping that
changes no consumption, provider state or other key's data. The exact meaning,
including lifecycle checks on every subscription read, is in
[SUBSCRIPTIONS.md](SUBSCRIPTIONS.md#schema-32-explicit-consumption-and-registered-hints).
A revocation or ACL change waits for a hint attempt in flight (about 5 s: its TLS exchange),
and new requests of that principal queue behind the waiting revocation; see its
revocation fence there.

The gateway can bind an operator-registered opaque receiver belonging to
that exact principal/key; it cannot read operator receiver URLs or signing-secret paths.

`delivery-write` (ANYM-519, schema 49) lets a key register its own webhook
endpoints. Effective permission is the principal's AND the key ceiling's; no
existing key ceiling, including a NULL legacy one, inherits it. All five endpoint
tools also need `read`, and they answer `delivery_disabled` until the operator
turns the delivery switch on. An endpoint belongs to the exact principal and key:
another key, even of the same principal, gets `not_found`, and a reissued key
(ANYM-495) starts without the old key's endpoints. The operator, never an agent,
sets the host policy file and lifts `operator_disabled`
(`deedkit admin delivery-endpoints list | disable ID | enable ID`). The
`messaging-subscriber` gateway profile lists the five tools;
`messaging-reader` does not. Signing secrets and header values are write-only for
the API role ([SUBSCRIPTIONS.md](SUBSCRIPTIONS.md#self-service-webhook-endpoints-schema-49)).
The internal matcher can enqueue opaque hints but has no receiver/secret grants
or public egress. A separate `messaging_event_delivery` role can deliver hints;
it cannot read message bodies, API token hashes, subscription page receipts or
ACK state. Its deployment requires explicit HTTPS egress and private secret
mounts; installation alone activates nothing. [Delivery contract](SUBSCRIPTIONS.md).
The wake relay (`packages/wake-relay/`) runs on the owner's agent host, not on the
DeedKit host. It holds the receiver secret and the vendor credentials (Claude
routine token, Grok webhook secret) in owner-only files, and forwards only the
content-free hint fields. A woken run reads and ACKs events only through its own
DeedKit key, so key revocation still stops it ([Host receivers](SUBSCRIPTIONS.md#host-receivers-wake-relay)).

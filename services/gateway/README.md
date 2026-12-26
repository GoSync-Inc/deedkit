# DeedKit gateway

A single MCP/REST boundary over independent domain services. This package contains
no collectors, databases, provider credentials, calendar or voice libraries.

The owner supplies a private JSON policy file (`0600`), explicit deployment URLs,
exact profile tool names, principal key hashes, scopes and separately stored backend
keys with pinned hashes. Modules and methods are never discovered by importing code
or automatically exposed when a backend adds a feature. Missing backend capability
contracts fail closed. The calendar backend must provide scoped `permissions`.

```sh
uv sync --locked
uv run deedkit-gateway --policy /private/policy.json --public-url https://agents.example --check
uv run deedkit-gateway --policy /private/policy.json --public-url https://agents.example
```

Default binding is loopback port 13240. Deploy behind an authenticated TLS network
boundary with the exact configured Host; forwarded identity headers are not trusted.
The policy is validated at startup and before every admission. Replace it atomically,
increase `revision`, and keep the same principal/backend key binding when rotating
only a gateway key. Backend URL changes require a restart. Existing subscription
owners are backend credential identities, not gateway session IDs.

Every principal's `expires_at` is enforced at admission: from that instant the key
gets the same `401 unauthorized` as an unknown key. `platform_capabilities.credential`
reports the calling principal's own expiry and never another principal's:
`expires_at` (UTC), whole `expires_in_days` left, `warning_window_days: 7`,
`expiry_warning` (true when fewer than 7 × 24 hours remain) and `next_action`
(`ask_owner_to_extend_gateway_key` in the window, otherwise `none`). In the window
every successful MCP `tools/call` result gets one extra text item, "DeedKit gateway
key expires at <ts> (in N days). Ask the owner to extend it.", and the same fields
under `_meta["deedkit.credential"]`; `structuredContent` and the first text item are
unchanged, so declared output schemas still hold. REST `/v1/{tool}` responses carry
`X-DeedKit-Key-Expires: <expires_at>` in the window, errors after authentication
included; a `401` never does. All of these follow the request's latest authentication,
so a policy replaced mid-request cannot contradict them. `--check` adds `expiring`: the
principals in the window or already expired, as `id`, `expires_at` and `expired`
only. In the window, a principal's first request each UTC day logs one warning per
gateway process; an idle principal logs nothing, so use `--check` for an overview.
These warnings cover only the gateway principal's key. Each backend enforces its own
key expiry and reports none of it to the gateway, so the owner checks the backend
credentials' expiries separately. A messaging backend key is extended in place with
`extend-key` ([ACCESS.md](../../ACCESS.md#extending-a-key)); its token stays the same, so
`key_sha256` and the credential binding in this policy do not change.

To extend a key, the owner writes a new policy file with a later `expires_at` for
that principal, the same `key_sha256` and credential binding, and a higher
`revision`; runs `--check` on it; and replaces the live file atomically (write a
`0600` file beside it, then rename it over the old one). The next request uses
the new date without a restart. Agents cannot extend their own keys.

Containers mount the policy through its directory, never as a single file
(`deploy/compose.gateway.yaml`: `./private/gateway-policy/` read-only at
`/run/deedkit/policy/`, `--policy /run/deedkit/policy/policy.json`). A
single-file bind keeps the inode the container started with, so a rename over
it would never reach the running gateway. The directory is private (no group
or other bits) and readable by the runtime UID 10001; it holds only
`policy.json`, never unrelated secrets or kept backups. A transient private
staging file written there and renamed over `policy.json` is the expected
procedure; the gateway reads only `policy.json`.

`POST /mcp` uses the official SDK transport and lifespan. `GET /mcp` returns 405;
notifications/SSE are disabled. `POST /v1/{selected_tool}` uses the same authorization
and argument schema. There is no generic arbitrary backend executor. Unknown writes
are not retried. Capability discovery intersects profile, local grants and current
backend permissions. An unavailable module leaves platform introspection available.

Arguments that fail a tool's input schema are rejected with 422 `invalid_arguments` on REST and
`isError` on MCP, with the same body: `error`, `next_action: "check_parameters"` and
`field_errors`, a list of at most 20 entries, one per field, in schema order:
`{field, reason, expected?, allowed?}`. `field` is a slash path from the reviewed schema
(`destination_source`, `rows/0/version`), or `$` for the arguments object itself. `reason` is one of
`required`, `unknown_field`, `type`, `enum`, `min_length`, `max_length`, `pattern`, `minimum`,
`maximum`, `min_items`, `max_items`, `unique`, `format`, `blank`, `size`, `expected_message_unknown`. `expected` and `allowed` come
from the schema, never from the submitted value, and an unknown key is named only when it is a short
identifier. No `invalid_arguments` answer is bare (ANYM-984): a non-finite number names its top-level field
(`{"field": "wait_s", "reason": "type", "expected": "number"}`), a body that is not an object or not JSON
names `$` (`type` with `expected: "object"`, or `format`), and the Android service answers the same shape for a
body its models reject (`field_errors` and `next_action`, reasons and hints from its models, never a value),
which the gateway returns unchanged. `retry_after_seconds` is never on `invalid_arguments`: it appears only
where a retry can help (`backend_unavailable`, recordings), because the same bad call is not retried.

Every schema rejection of a tool with properties adds
`tool_fields: {required: [{name, type, values?}], optional: [name]}`: the tool's top-level properties from
the packaged catalog schema (at most 64 names; `values` only for enums of at most 8 values), so a wrong type or
a value outside an enum is as fixable in one step as a missing field, and a caller with an
old tool list can retry at once. An `unknown_field` entry also adds `tool_list_stale: "likely"` and an
`owner_hint` line to relay once (reconnect the DeedKit MCP client); a missing required field alone does not.
When every unknown field is the singular or plural of a field the tool has, the body names it instead
(`use_instead: {"account": "accounts"}`) and the tool list is not called stale.
Nested failures keep the shape above. Calling a tool this key cannot call (nonexistent, outside the profile or
of an undeployed module) returns one identical `not_found_or_forbidden` body with
`next_action: "refresh_tool_list_once"` and a `hint`: if the tool is still absent after a refresh, the key does
not have it.

A call to a tool the key's policy allows, whose module build does not list the tool's operation in its tool
manifest (or reports no manifest), returns `operation_not_in_module_build` with `module`, `operation`,
`module_manifest` (the manifest version or null), `module_build` (the build commit or null) and
`next_action: "refresh_tools_after_release"`; the HTTP status stays 403. A changed build or manifest version is a signal
to read `tools/list` and `platform_capabilities` again, never proof the operation exists. A module whose backend is
down keeps `backend_unavailable`. When the module refuses the principal's own backend key as expired, a call answers
`backend_key_expired` with `module` and `next_action: "ask_operator_to_replace_backend_key"` (the gateway key itself is
valid), and the module's `platform_capabilities.unavailable` entry gives the same `reason` and `next_action`; a revoked
or unknown backend key stays `unauthorized`. A tool hidden for any other reason (a missing action or grant) keeps the bare
denial above. `platform_capabilities` adds `unavailable` (one entry per module: `state` `unavailable` or `outdated`,
`reason`, `module_manifest`, `module_build`, `required_by`), `backend_builds` (each module's `{source_sha, started_at}`,
null for an older module) and `gateway.build`. Everything new concerns only modules in which the key has at least one
tool its policy allows: no other module is queried or described, and a name outside the policy, an unknown name or a
tool of an undeployed module still gets the one identical body with no backend call. Nothing here widens a grant, a
profile, a permission or a scope. Calendar, calls and the gateway report `build` by messaging's rule (the 40-hex
`DEEDKIT_SOURCE_SHA` of the image, else null).

A messaging consumption rejection (for example `invalid_feedback`) relays the backend's `field_errors` only when
the whole list passes `platform_contracts.field_errors.validated` and the tool's reviewed schema: at most 20
entries, one per field; each `field` a declared path of that tool's input schema (or `arguments`); a `reason`
from the vocabulary above; `expected` one of a closed set of hints (types, length and count limits, a few fixed
phrases) or `matching <pattern>` equal to the schema's own pattern; `allowed` at most 50 short values, each one of
the schema's own enum values or declared keys. Any other list, extra key, non-string reason, text that is not
valid UTF-8, or an unlisted error code drops `field_errors` altogether; the other backend detail stays dropped.

**My contact details.** Call `platform_capabilities` with `{}` or `{"module":"messaging"}` and read
`owner_contacts`. Each row names the connector to use as `account`, its `label`, `platform` and the
owner's last verified `self_provider_id`. For WhatsApp, `phone` gives the international number when
it can be derived from the verified ID. A Telegram ID is a user ID. Never treat it as a phone number.
Keep each number with its own account. A missing or null ID means unknown. If Messaging is unavailable,
outside the selected modules or the key lacks `messages_capabilities`, the overview omits this list.
The gateway's `messages_capabilities` also includes the phone on the corresponding `accounts[]` row,
where the connector identifier is `id`. Refresh on each session. No chat search or live profile read
is needed. These details neither prove a live connection nor authorize sending.

`platform_capabilities.tools` and a fresh MCP `tools/list` use the same effective
catalog. Both expose `discovery` metadata (under `_meta["deedkit.discovery"]` for
`tools/list`): selected tool count, a SHA-256 of the effective public schemas,
policy revision, and explicit `notifications_supported: false`. Action-enum changes
also change the hash. A host can cache its registered tools; after an authorized
profile expansion, compare a fresh list with the host registration and reconnect
when they differ. Cached tool visibility never bypasses current call authorization.
This diagnostic does not claim that a particular host has refreshed its registration.

Client discovery: `discovery.catalog` is the first 12 hex digits of `tools_sha256` for the key's own list. The
`platform_capabilities` description in `tools/list` ends with `Catalog: <c>` (the digest is computed without
that sentence). An agent compares the `catalog` in a `platform_capabilities` result with the one in its
cached description; if they differ, its tool list is stale and the owner should reconnect the DeedKit MCP
client. Hosts should also reconnect after a DeedKit release or a profile change. The server `instructions`
say the same.

### Choosing modules (ANYM-271)

An agent that needs only some modules can load fewer tools. Selection only narrows the key's list. It grants
no tool, scope or action.

- **Connection path.** `POST /mcp/modules/<m>[,<m>...]` with `m` from `messaging`, `calendar`, `calls`,
  `recordings`, `agents`, `android` is the same MCP endpoint as `/mcp`. Its `tools/list` and `tools/call` cover `platform_capabilities`,
  `platform_select_modules` (when the profile lists it) and the named modules' tools, intersected with
  everything that limits the key on `/mcp`. Order does not matter (`calendar,messaging` and
  `messaging,calendar` are one path, reported as the sorted form). An unknown or repeated name, an empty list
  or extra segments return 404 `{"error": "unknown_module"}` before any backend is asked. A module the key
  cannot use yields no tools, not an error. Plain `/mcp` is unchanged. Host, Origin, bearer, the 64 KiB body
  limit, the upload-chunk envelope, `GET` 405 and revocation apply to every module path exactly as to `/mcp`.
- **In-session tool.** `platform_select_modules({"modules": [...]})` records a selection for this principal
  and connection path, replacing the previous one. The path's own modules still bound it: on
  `/mcp/modules/messaging`, selecting `["calendar", "messaging"]` keeps messaging only. To widen again, select
  all the modules the key can use. The result has `selection_path`, `effective_modules`, the new `tools_sha256`,
  `takes_effect: "next_tools_list"` and `next_action: "refresh_connection_if_tools_list_differs"`; the server
  does not push a list change (ANYM-248). The selection lives in gateway memory only, one entry per
  principal and path, and is cleared by a policy revision change, a gateway restart or a release handover.
  New tool, so existing profiles do not get it until the owner adds it to a profile.
- **Shared key.** Every connection of one key on the same path shares its in-session selection. Use one key
  per host. A module path is stateless and is the better choice when one key must serve several hosts.
- **Calls outside the selection.** An MCP `tools/call` for a tool whose module is not selected returns
  `isError: true` with `{"error": "module_not_selected", "module": "<m>",
  "next_action": "select_module_or_use_its_connection_path"}`, and no backend is contacted.
- **REST has no selection.** `POST /v1/<tool>` ignores module paths and selections and keeps the full profile
  set. `POST /v1/platform_select_modules` records the selection of plain `/mcp`; it affects MCP only.
- **Summary.** `platform_capabilities` adds `selection_path`, `selected_modules` and `modules_available`: for
  each module with at least one usable tool for the key, `{id, purpose, tool_count, selected, path, health}`.
  The one-line purpose names examples from the key's usable tools, including unselected modules.
  A conversation-only Android profile sees `android_task` when enabled and shared images only when supported.
  Check `tool_paths` for the full list.
  `health` is `{state: "ready"}`, or `{state: "degraded", reason: "operation_not_in_module_build"}` when the module's
  build lacks tools the key may use (the same condition `unavailable` lists as `outdated`); a module whose backend
  is down has no row and stays in `unavailable`. The Android row adds `device` (`attached` when one of the key's
  phones reports the adb state `device`, else `none`) and `session` (`free`, `own` or `other`, folded own > other >
  free over the key's devices; never a principal, session id or serial; an older Android build sends none and the
  word is left out). Both come from the capabilities read the gateway already makes.
  `tools` and `discovery` describe the current path's effective list on MCP and the full list on REST.

Connector setup with a module path: keep the host's existing DeedKit connector settings and authentication and
change only the URL path from `/mcp` to the module path (`<gateway>` is the public gateway URL).

- Claude Desktop / claude.ai: Settings → Connectors → add (or edit) the custom connector with URL
  `https://<gateway>/mcp/modules/messaging`. Reconnect it after a change.
- Claude Code: `claude mcp add --transport http deedkit-messaging https://<gateway>/mcp/modules/messaging
  --header "Authorization: Bearer <key>"`.
- Grok (remote MCP tool): `server_url` `https://<gateway>/mcp/modules/calendar,messaging` or
  `https://<gateway>/mcp/modules/recordings` with the same `Authorization` header as for `/mcp`; a key sees a
  module's tools only when its credentials include that module.

Hosts with deferred tool loading (Claude Code tool search) need this less; hosts that load every tool
(Grok, Cursor, some Desktop setups) gain the most.

### Everyday tools and the `advanced` tier (ANYM-550)

An MCP `tools/list` without `advanced` is the default list. It lists the everyday layer and hides a
low-level tool only while the key also has its everyday twin. The twins are in `tiers.py` (`REPLACED_BY`):

| Low-level tools | Everyday twin |
| --- | --- |
| `calls_get_call_analysis` | `calls_call_result` |

Other low-level methods remain listed while their replacements lack equivalent arguments or result fields. The calendar tools wait for
find-time (ANYM-553). The everyday layer (`EVERYDAY`) is `platform_capabilities`, `messages_search`,
`messages_search_people`, `platform_resolve_target`, `messages_get_messages`, `messages_get_context`,
`messages_get_file_text`, `messages_send`, the four risk-class tools, `messages_get_messenger_operation`,
`calls_call` and `calls_call_result`. Each has a description of at most 80 words that ends with one example
call. The detail moved to the property descriptions of the input schema.

- **Selecting `advanced`.** Add `advanced` to a module path: `/mcp/modules/advanced` (every module),
  `/mcp/modules/messaging,advanced` (in any order; reported sorted as `advanced,messaging`). That path lists
  what `/mcp` listed before this change. `advanced` is no module: `platform_select_modules` does not take it.
  It narrows nothing and widens nothing. The profile, grants, actions, backend scopes and module selection
  limit it exactly as on `/mcp`, so a tool the profile excludes stays excluded on every path.
- **Old tools stay callable.** The tier filters listings only. A key may still call a hidden tool by name on
  any path whose modules include it, and REST (`/v1/<tool>`) has no tier. A `next` may name a hidden tool.
- **Finding a tool.** `platform_capabilities` adds `tool_paths`. Each tool the key may use gets one row,
  `{tool, tier, path}`, where `tier` is `everyday` or `advanced` and `path` is a connection path that lists
  the tool. A hidden tool's row adds `replaced_by`.
- **Transition.** A host that uses `messages_send_message`, `messages_preview_message`,
  `messages_get_send_status` or the low-level call tools has two choices. It can move to the twin, or it can
  change its connector URL to a path with `advanced`. A key without the twin sees no change.

### The `agents` module (ANYM-820)

Six tools in front of the agent runner (`services/agent-runner`, ANYM-819), over HTTP only:
`agents_capabilities`, `agents_list_tasks`, `agents_get_task` and `agents_read_task_log` need `agents:read`;
`agents_start_task` and `agents_stop_task` need `agents:run`. A tool is listed only when it is in the
principal's profile, `deployment.modules` lists `agents`, the principal has an `agents` credential and its
`grants.agents` hold the scope. Each principal's `agents` credential is its own runner key, from which the
runner takes the principal; a policy in which two principals share one runner key is refused. Listing and
admission ask the runner nothing (the runner checks its own key's read and run operations on every call), so
`backend_states.agents` reads `ready` whenever the key file is valid; `agents_capabilities` reads the runner.

- The runner's routes: `POST /v1/tasks`, `GET /v1/tasks?request_id=`, `GET /v1/tasks/{id}`,
  `GET /v1/tasks/{id}/log`, `POST /v1/tasks/{id}/stop`, `GET /v1/capabilities`. Only UUIDs from the
  arguments reach a path. Results keep only the fields `adapters/agents.py` names; no runner text is relayed.
- Another principal's task, an unused `request_id` and a `continue_task_id` that is not the caller's finished
  task with a branch are all `not_found_or_forbidden`.
- Refusals: `runner_busy` (`retry_after_s`), `runner_paused`, `daily_cap_reached` (`next_slot_at`),
  `request_id_conflict`, `engine_not_configured` and `host_check_failed`, each with a `next_action`. A task
  that failed `login_required` or `host_busy` names its own `next_action`.
- A start or stop the runner may have received (the connection broke after the request was written, a timeout,
  or an answer of unknown shape) is `mutation_outcome_unknown` with `outcome: unknown`; a start names
  `next_action: "agents_list_tasks with this request_id"`. The gateway never sends it again. A refused
  connection is `backend_unavailable` with `operation_sent: false`.
- No grants in code or in checked-in files: the enable (ANYM-821) grants the tools only to the owner's
  assistant principals the owner names.

Activation: the build with this module serves (`platform_capabilities.gateway.build` equals its SHA); then a
policy with `agents` in `deployment.modules`, its backend and the named principals' credentials and grants
passes `--check`, gets `revision` + 1 and replaces the live file atomically; then the gateway restarts (a new
backend URL needs a restart). Rollback: first a policy without `agents` (`revision` + 1, restart), then any code
rollback. A build without this module refuses a policy that names `agents` and answers every request
`policy_unavailable`. While the runner is down the other modules keep working and `agents_*` return
`backend_unavailable`.

Module capabilities preserve the backend `principal` and add `backend_principal`
and `gateway_principal`; platform `principal` remains the gateway identity.
Subscription ownership and receipts continue to use the existing backend credential.
A missing backend principal is reported as null rather than inferred from a gateway
label. Safe `backend_tool_manifest` summaries preserve the version, catalog count
and hash, and the reviewed discovery hint without advertising unselected backend
methods or a backend-specific REST URL. Platform introspection returns these as
`backend_tool_manifests` keyed by module.

`gateway_actions` always refers to the `messenger_operations` action group;
`gateway_actions_scope` makes this explicit. Inspect `gateway_tools` for calendar
and calls methods. An empty messenger action list and `owner_decision_write: false`
do not deny a selected calls preparation method. Calls channel, destination, scope
and owned-brief checks remain the backend's authority; these labels grant no access.
`calls_list_briefs` and `calls_list_calls` (`calls:read`) page the backend credential's
own briefs and calls newest first as short summaries; existing profiles do not gain them.
`calls_call` (`calls:dial`; the backend also requires `calls:prepare`) places one call in one tool from a destination
and a goal; `calls_call_result` (`calls:read`) returns that call in one object. Both take
`wait_s` and wait in the calls wait pool.

Backend HTTP failures retain only their numeric `backend_status`, a reviewed
`backend_error` classification (including `query_timeout`), and a UUID-shaped
`request_id` when supplied. Error bodies, exception text and transport details are
not forwarded as diagnostics. MCP and REST return the same safe error. A failure
after a mutation is dispatched still reports `mutation_outcome_unknown` and forbids
automatic retries, even when a backend error classification is available.

For an uncertain `messages_send_message`, use the read-only `next_call` when
available. Its `messages_get_send_status` arguments contain the original send
key. The top-level error `request_id` is for HTTP diagnostics. If the lookup
is unavailable or returns `not_found`, the outcome remains unknown. Do not resend.

Calendar capabilities retain a reviewed `constraints` allowlist (write limitations,
including `occurrence_write`, `all_day_write` and `provider_write`; `recurrence_write`, `future_split` and
`invitations` are listed as false and describe `calendar_plan` only, so it never advertises series-wide,
this-and-following or guest writes; `series_write` lists `calendar_schedule`'s series scopes per provider,
as the calendar service sends them (ANYM-615); accepted time format, freshness, bounded refresh and request limits), while upstream
feature/tool catalogs remain hidden. `gateway_tools` is the selected connection's operation ceiling;
`gateway_actions` describes messenger actions only. Calendar `allowed_event_actions`
also intersects local/backend scopes and requires both selected plan/apply tools.
`write_enabled` alone is not a write grant. `calendar_plan` takes, per action, a timed event (`start`, `end`,
`timezone`), an all-day event (`all_day: true`, date `start`, exclusive date `end`, no `timezone`), or
an `update`/`delete` with the `event_ref` of one occurrence of a series; the backend refuses series-wide
targets and guests with `capability_unverified`, and names a missing timed field in `field_errors`. A `project`
action (`event_ref` of a lesson occurrence, `activity` label) plans linked drives from guardian rules; the gateway
refuses it unless `assignment:read` is in both the local grant and the backend key, the same ceiling as
`guardian_rules` in members, and passes `plan_step_limit` (16) in constraints. An `unproject` action (the lesson's
`calendar_ref` and `event_ref`, or an `operation_id`) plans deleting those drives and follows the same ceiling, as does a `create` with `activity`. Under that
ceiling, and only when the backend declares `features.carry_projections`, the gateway sends
`carry_projections: true` (an agent's own value is dropped), so the backend carries drives with a moved
or cancelled lesson; a plan returned with `link` steps or `projections_skipped` is refused unless the
ceiling holds. Likewise `calendar_agenda` gets `projection_status: true` (drift status of linked drives) only
under that ceiling and when the backend declares `features.projection_status`. Slot requests may add explicitly reviewed
`additional_calendar_refs` to member bindings and return their exact `source_selection`.
Pending refreshes are polled with `refresh=false`; missing or pending coverage is unknown.

`messages_request_file_download` explicitly schedules bounded retrieval of one
existing archive attachment. Select it in the profile and grant `download` locally
and upstream; the backend must advertise `request_file_download` in its manifest.
It does not send messages or mark them read, and returns without waiting for bytes.
Inspect its request/download status and poll `messages_get_attachment` passively.
Repeated requests coalesce; source availability, storage limits and provider backoff
remain in force. Existing profiles do not automatically gain this tool.

Messenger-operation enums also intersect the backend's explicit supported names
for each permitted account. A mixed Telegram/WhatsApp key sees their union; each
preview/execute rechecks the exact account before dispatch. Unsupported operations
are omitted from account catalogs. Missing support names hide live actions rather
than inferring them from a provider name or count.
`messages_capabilities` advertises in `gateway_actions_by_account` (and their union
`gateway_actions`) only actions that are granted, supported and reported in the
backend's per-account `available_operations` (key permitted and account opt-in).
`gateway_actions_excluded_by_account` counts the remaining ceiling actions per
reason (`not_available_for_account`, or `availability_not_reported` for an older
backend) without listing them; `list_messenger_operations` shows per-row reasons.
The operation enum and the per-call ceiling are unchanged by this narrower view;
the backend still enforces account opt-in on every preview and execute. Scoped receipt reads remain
available across provider changes under the existing action permission ceiling.
Upgrade the messaging backend before the gateway when adding this contract.

New file staging is separately selected with `messages_prepare_file_upload`,
`messages_upload_file_chunk` and `messages_get_file_upload`. It requires current
backend manifest support, local and backend `read`, `send`, `upload` grants and
an allowed `send_file` action. The current `send_file` ceiling also requires
`download`, including sends using newly uploaded files; this draft preserves that
existing authorization model. Existing profiles do not gain upload access.
Source bytes are staged for one credential/account/chat; URLs and server paths
are not accepted. Uploading never sends to the messenger or asserts owner approval.
Chunks contain at most 262144 decoded bytes, 349528 base64 characters, and an
exact 360448-byte HTTP/MCP envelope cap. Every other gateway request keeps the
65536-byte cap. A separate upload pool admits 2 active and 4 waiting requests,
with 8 chunks per second per backend credential. Body reads and upstream chunk
transfers each have a 10-second deadline.
Read back the upload's next offset after an uncertain response; writes are not retried.

Subscription consumption and private feedback are separately selected tools.
`messages_fetch_subscription_events` and `messages_wait_for_subscription_events`
return owned pages; only the explicit `messages_ack_subscription_events` with
`subscription-ack` can acknowledge an issued receipt. Delivery configuration and
synthetic receiver probes require `read` plus `subscription-write`; they accept an
opaque operator-registered receiver ID. A hint reaching a receiver does not prove
an agent ran a turn and does not acknowledge any event. Feedback submission requires
`read` plus `feedback-write`, stays private to the exact backend credential and
never publishes an external issue or message. Each new tool also requires an exact
backend manifest entry. Existing profiles gain none of these names automatically.
The `config/profiles/messaging-subscriber.toml` profile (ANYM-518) exposes the
messaging-reader tools plus `messages_create_subscription`,
`messages_update_subscription`, `messages_configure_subscription_delivery` and the
three consumption tools `messages_wait_for_subscription_events`,
`messages_fetch_subscription_events` and `messages_ack_subscription_events`;
messaging-reader is unchanged. The recommended loop is wait, fetch, handle, ACK:
wait up to 25 seconds, fetch a page with its receipt, handle every item, then ACK
that receipt. A crash before the ACK makes the next fetch return the same page.
`messages_capabilities` lists `subscriptions.transports` (`pull`, `long_poll`,
`webhook`) only when this profile exposes every tool of the transport. That filter is
the gateway's, and it ships in the same change (ANYM-518), not with ANYM-528: deploy
the gateway from the same SHA as this backend, never after it, and roll the two back
together. `production.py` deploys both images from one SHA. An older gateway in front
of this backend passes the transport rows through (ANYM-528 empties their `tools`
but keeps the rows); its admission still refuses the hidden tools.

The `config/profiles/messaging-module-events.toml` profile (ANYM-566) is `messaging-subscriber` plus
`calls_capabilities`, `calls_get_call_status`, `calls_get_call_result` and `calls_get_owner_requests`, the reads an agent
makes after a call event wakes it. `messages_create_subscription` takes an optional `module_sources`
(`[{scope, types}]`); its schema names no scope or kind, and the backend refuses it `module_not_linked` unless the owner
linked calls for the key's principal (`deedkit admin module-links link`). The gateway relays that refusal with the owner
step as `hint`. `messages_capabilities` keeps `subscriptions.module_events` (the backend lists it only for a linked key)
only while the caller's tool list holds `messages_create_subscription`. No installed profile lists the new profile's
tools or changes: switching an agent to it is a gateway policy edit, the owner's step.

Long subscription waits and sends with positive `wait_s` use a separate pool with
2 active and 4 waiting requests; ordinary messaging reads retain their own pool.
Both waits are bounded to 25 seconds. Cancellation releases waiting capacity.
When this pool is full, `messages_wait_for_subscription_events` returns
`wait_status: "busy"` with `retry_after_s` and the pool size instead of a bare 503;
the `long_poll` transport in capabilities shows the same `wait_pool`.
`messages_get_updates(start_from="now")` requires `cursor-write` both locally and
upstream, initializes only a new consumer, and cannot reset an existing consumer's
ACK state. The legacy default remains `start_from="beginning"`.

Original files are streamed through bounded, short-lived bearer tickets with separate
connection pools. URLs cannot select another origin or path. A ticket's expiry limits
when a download may start; a started transfer may outlive it. Throughout the transfer
the gateway rechecks current local policy and credential binding, and polls the
backend's existing HEAD download grant check. A denial or unexpected answer ends the
transfer at once; 429, 5xx, timeouts and connection errors end it only after 10
seconds without a confirmation. For a transfer it is serving, the messaging backend
answers that HEAD from the current key, scope and file instead of the grant's
120-second expiry; upgrade it first, or long transfers still end there.
Revocation terminates an active response; a partial file is never converted to a
successful error JSON. The final chunk is withheld until length and SHA-256 match, so
a corrupted original ends short of its Content-Length instead of completing. Clients
should still verify the advertised length and SHA-256. Do not share or log these
bearer URLs. Access logging is disabled.

Deployment profiles in `config/profiles/` select managed or external backends. Run
`python scripts/deedkit.py resolve --profile config/profiles/existing-readers.toml --json`
from the repository root to inspect a plan without starting a process. Resolution is
not a health check or proof that the private policy grants the listed profile tools.

Normal tests use synthetic HTTP doubles and real SDK loopback transport. They do not
read accounts or start provider sessions. Full acceptance also requires real isolated
backend tests, load budgets, server restore evidence and Tiden readback; see
`docs/quality/platform-acceptance.md` at the repository root.

### Android devices

The optional `android` module connects to a USB host through private HTTP.
On a conversation-only profile, give the phone agent goals and clarifications
through `android_task`. Read `action=receipt` with the original request UUID
after an uncertain handoff. Never resend it. If offered, `android_agent`
only fetches updates and acknowledges reading them on this profile.

Use `tools/list` or Compact discovery to check the current task schema.
When the conversation supports pictures, `/mcp/modules/android` accepts one
PNG or JPEG via `image_base64` (256 KiB). For `image_attachment_id` (4 MiB)
use `/mcp/modules/android,messaging` with `messages_get_attachment` and access
to the original. Retrieve each shared `image_id` separately with `action=image`
within one hour. Refresh discovery when switching routes.

For profiles with direct controls, `android_observe` returns a native MCP image
alongside structured UI elements. After a lost `android_execute` response,
use the original request UUID with `android_get_operation` to check the outcome.

The USB service, configuration, limits and deployment order are described in
[the Android service guide](../android/README.md).


## Compact MCP discovery

Connect the existing gateway key to `/mcp/compact` for three tools, subject to the
profile granting them. `platform_capabilities` reports the available sections.
With `module`, its compact overview shows that module's paths and diagnostics; the
gateway tools and discovery fingerprint still describe the connection. Recipes and
an explicitly requested `since` changelog keep their existing authorization rules.
`platform_search_tools` accepts a `module`, search `query`, `limit`, `offset` and
`detail=full` for exact input schemas. `platform_call_tool` takes the discovered
`name` and its `arguments`. Calls use the ordinary dispatcher, including per-tool
grants, schemas, mutation receipts and native Android image blocks.

Known names and schemas can be called directly through `platform_call_tool`.
For an unfamiliar tool, one `detail=full` search supplies the schema needed for
the next call. Reuse it during the session. Capabilities and summary browsing are
optional orientation. An exact canonical name finds only that authorized tool,
while other queries match every whitespace-separated word in names/descriptions.
Follow a result's `{tool, arguments}` next-call hint through the same wrapper as
`{name: tool, arguments}` after checking its schema.

Search filters belong to the request. Independent agents sharing a key can browse
different sections concurrently. The compact path ignores the legacy principal-wide
selection set by `platform_select_modules`. Existing paths retain their selection
behavior. Use the compact path when client software caches its tool inventory.

`platform_capabilities` takes two optional arguments. `module` (a
`modules_available` id) adds `recipes`: that module's common workflows from the
reviewed `recipes.json`, each `{id, title, when, steps: [{tool, note,
arguments?}]}`. Every `modules_available` entry lists its `recipe_ids`. A recipe
with a step outside the key's live `tool_paths` is left out whole. A backend
outage can temporarily hide a recipe. `since` (a revision)
adds `whats_new`, the `changelog.json` entries after it, each cut to the tools
the key's policy allows, even during an outage. Every answer carries `changelog_revision`. A `since` below 0 or
above it is `invalid_arguments` with the current revision. Each changelog entry
pins the digest of `catalog.json`'s tool names and schemas, so a pull request
that changes a name or schema adds its entry with
`python3 scripts/catalog_changelog.py --add --note '...'`; a gateway test fails
otherwise. Description-only edits need no entry.

For example, `platform_capabilities({"module":"android","since":26})` returns
phone workflows and the changes visible to your key since revision 26.
Read `recipes` for instructions and `whats_new` for changes across modules.
Save the returned revision after processing the changes. For keyword alerts,
use `{"module":"messaging"}` and look for `follow_keywords`.

After a profile or release change, compare `discovery.catalog` with the
Catalog suffix of the cached `platform_capabilities` description on the same
connection. Refresh `tools/list` on a mismatch. If the client still presents
old schemas, reconnect it once. A refreshed catalog does not resolve the
outcome of a previous action. Check its original receipt before proceeding.

Forwarding permits only tools already granted to the caller. It cannot forward
itself or change the legacy selection. Large message payloads retain their original
per-tool size limits. An uncertain mutation keeps its original request ID and
recovery instruction.

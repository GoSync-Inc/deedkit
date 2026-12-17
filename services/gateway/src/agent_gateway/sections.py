"""`messages_capabilities` views (ANYM-270): the gateway's own payload as a summary, named sections or in full."""

import re

from .catalog import CATALOG
from .http_clients import WAIT_POOL
from .policy import Denied

# Same section names as the messaging backend; each holds the keys of the gateway payload
# that replace or keep the backend's block. A key in no section appears only in `full`.
SECTIONS = {
    "identity": ("service", "version", "build", "principal", "scope_version", "credential_id", "expires_at",
                 "key_permission_version", "chat_scope", "auth_mode", "gateway_principal",
                 "backend_principal", "gateway_policy_revision"),
    "accounts": ("accounts",),
    "coverage": ("synthetic", "sources", "coverage", "file_policy"),
    "tool_manifest": ("gateway_tools", "backend_tool_manifest"),
    "search_options": ("search_options",),
    "sending": ("sending",),
    "file_uploads": ("file_uploads",),
    "subscriptions": ("subscriptions", "events"),
    "feedback": ("feedback",),
    "messenger_operations": ("gateway_actions", "gateway_actions_scope", "gateway_actions_by_account",
                             "gateway_actions_excluded_by_account", "gateway_actions_basis"),
    "limits": ("limits", "unavailable"),
}

# ANYM-528: any spelling of a messaging call (backend operation or public name) -> its public gateway name.
MESSAGING_CALLS = {spelling: name for name, tool in CATALOG.items() if tool["module"] == "messaging"
                   for spelling in (tool["operation"], name)}
HIDDEN = object()
# Fields whose value is a call: kept only when it is one of the caller's listed tools.
EVENT_CALL_FIELDS = ("fetch", "ack", "wait", "test")


def needs_only_identity_and_manifest(tool, read_only):
    """For these reads without local action grants, even next calls need no account opt-ins."""
    return (read_only and tool["module"] == "messaging" and tool["operation"] in {
        "search", "get_messages", "get_context", "list_chats",
        "get_subscription_events", "wait_for_subscription_events",
    })


async def messaging_capabilities(clients, credential, *, admission=False):
    """Always read fresh. Older backends reject explicit sections or detail and default to full."""
    args = {"sections": ["identity", "tool_manifest"]} if admission else {"detail": "full"}
    try:
        return await clients.call("messaging", "capabilities", credential, args)
    except Denied as error:
        if error.code != "backend_denied" or (getattr(error, "detail", None) or {}).get("error") != "invalid_parameters":
            raise
    return await clients.call("messaging", "capabilities", credential, {})


def named_calls(value, shown):
    """`value` with each string naming a messaging call as its public name; a call `shown` lacks is HIDDEN
    and dropped from the enclosing object or list."""
    if isinstance(value, str):
        name = MESSAGING_CALLS.get(value)
        return value if name is None else name if name in shown else HIDDEN
    if isinstance(value, dict):
        return {k: v for k, item in value.items() if (v := named_calls(item, shown)) is not HIDDEN}
    if isinstance(value, list):
        return [v for item in value if (v := named_calls(item, shown)) is not HIDDEN]
    return value


# ANYM-909: a call of any module by its public name, and a messaging call by its backend operation too. Other
# modules' operation names repeat across modules, so only their public names count.
CALLS = {**{name: name for name in CATALOG}, **MESSAGING_CALLS}


def next_entries(entries, shown):
    """A `next` list keeps each entry that is one whole call `{tool, arguments}` of a tool `shown` lists, named by
    its public name; an unlisted, unknown or malformed entry is dropped whole, never passed on in part."""
    kept = []
    for entry in entries if isinstance(entries, list) else ():
        tool = entry.get("tool") if isinstance(entry, dict) else None
        name = CALLS.get(tool) if isinstance(tool, str) else None
        if name in shown and set(entry) == {"tool", "arguments"} and isinstance(entry["arguments"], dict):
            kept.append({"tool": name, "arguments": entry["arguments"]})
    return kept


def negotiation_calls(result, visible):
    """`messages_list_negotiations` (ANYM-909): each item's `next` and the last page's `changed.next` name only
    calls in the caller's tool list, for any module; an item keeps an empty list when none is left."""
    if not isinstance(result, dict):
        return result
    shown = set(visible)
    items = result.get("items")
    for item in items if isinstance(items, list) else ():
        if isinstance(item, dict) and "next" in item:
            item["next"] = next_entries(item["next"], shown)
    changed = result.get("changed")
    if isinstance(changed, dict) and "next" in changed:
        kept = next_entries([changed["next"]], shown)
        if kept:
            changed["next"] = kept[0]
        else:
            del changed["next"]
    return result


def transports(rows, shown):
    """ANYM-518: a delivery transport is listed only when the caller's tool list has every tool of it;
    long polling also shows the gateway's wait pool."""
    kept = []
    for row in rows if isinstance(rows, list) else ():
        tools = row.get("tools") if isinstance(row, dict) else None
        if (isinstance(tools, list) and tools
                and all(isinstance(t, str) and MESSAGING_CALLS.get(t) in shown for t in tools)):
            kept.append(row | {"wait_pool": WAIT_POOL} if row.get("name") == "long_poll" else row)
    return kept


def module_event_entries(value, shown):
    """ANYM-566: `subscriptions.module_events` after `named_calls`: a module's entry stays only while its `create`
    call is one of the caller's listed tools (the kinds are of no use without it); an entry of another shape and a
    value that is not an object are dropped, never passed on."""
    if not isinstance(value, dict):
        return {}
    return {module: entry for module, entry in value.items()
            if isinstance(entry, dict) and isinstance(entry.get("create"), str) and entry["create"] in shown}


def subscription_blocks(result, visible):
    """The `subscriptions` and `events` blocks name only calls in the caller's tool list (ANYM-528).

    A hidden call is omitted, `subscriptions.ack` becomes false, `wait_max_seconds` leaves with the wait
    call (or an omitted `events.wait`), `delivery_policy` with its tool and a transport with any of its
    tools. A call field naming no listed tool (an unknown operation or a value of another type) is omitted
    too. A block that is not an object is dropped, never passed on.
    """
    shown = set(visible)
    for key in ("subscriptions", "events"):
        if key not in result:
            continue
        if not isinstance(result[key], dict):
            del result[key]
            continue
        block = result[key]
        if key == "subscriptions" and "transports" in block:
            block = {**block, "transports": transports(block["transports"], shown)}
        block = named_calls(block, shown)
        if "messages_wait_for_subscription_events" not in shown:
            block.pop("wait_max_seconds", None)
        if key == "events":
            for field in EVENT_CALL_FIELDS:
                if field in block and not (isinstance(block[field], str) and block[field] in shown):
                    del block[field]
            if "wait" not in block:
                block.pop("wait_max_seconds", None)
        if key == "subscriptions":
            if "ack" in block:
                block["ack"] = block["ack"] is True and "messages_ack_subscription_events" in shown
            policy = block.get("delivery_policy")
            if not isinstance(policy, dict) or not isinstance(policy.get("tool"), str) or policy["tool"] not in shown:
                block.pop("delivery_policy", None)
            if "module_events" in block:
                entries = module_event_entries(block["module_events"], shown)
                if entries:
                    block["module_events"] = entries
                else:
                    del block["module_events"]
        result[key] = block
    return result


def refused(entry, hint=None):
    """invalid_filter with the ANYM-295 field_errors (ANYM-660); names and allowed values are constants, never input."""
    denied = Denied("invalid_filter", 400)
    denied.detail = {"error": "invalid_filter", "field_errors": [entry], "next_action": "check_parameters",
                     **({"hint": hint} if hint else {})}
    return denied


# ANYM-1013: only the phone-number form of the owner's verified WhatsApp ID.
# Keep the provider ID as issued, even when it is outside the E.164 length range.
OWNER_IDS = {"telegram": re.compile(r"[1-9][0-9]{0,19}"), "whatsapp": re.compile(r"[0-9]{5,20}@c\.us")}


def owner_phone(account):
    identity = account.get("self_provider_id")
    if account.get("platform") == "whatsapp" and isinstance(identity, str):
        if match := re.fullmatch(r"([1-9][0-9]{4,14})@c\.us", identity):
            return {"phone": "+" + match[1]}
    return {}


def owner_contacts(caps, visible, selected):
    """Only for the current caller's effective Messaging route, never a catalog or cached value."""
    if "messages_capabilities" not in visible or (selected is not None and "messaging" not in selected):
        return []
    accounts = caps.get("accounts")
    if not isinstance(accounts, list):
        return []
    rows = []
    for a in accounts:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a["id"]:
            continue
        platform, identity = a.get("platform"), a.get("self_provider_id")
        if not isinstance(platform, str) or platform not in OWNER_IDS:
            continue
        if not isinstance(identity, str) or not OWNER_IDS[platform].fullmatch(identity):
            identity = None
        rows.append({"account": a["id"], "platform": platform, "self_provider_id": identity,
                     "label": a.get("label") if isinstance(a.get("label"), str) else None, **owner_phone(a)})
    return rows


def capabilities_view(result, args):
    """`detail=full` is the payload unchanged; `sections` only those blocks; otherwise the summary."""
    if isinstance(result.get("accounts"), list):
        accounts = [dict(a) for a in result["accounts"] if isinstance(a, dict)]
        for account in accounts:
            account.pop("phone", None)
            account.update(owner_phone(account))
        result = {**result, "accounts": accounts}
    sections = args.get("sections")
    if sections is not None:
        if not sections:
            raise refused({"field": "sections", "reason": "min_items"}, "omit sections to get all sections")
        if any(name not in SECTIONS for name in sections):
            raise refused({"field": "sections", "reason": "enum", "allowed": list(SECTIONS)})
        return {key: result[key] for name in SECTIONS if name in sections
                for key in SECTIONS[name] if key in result}
    if args.get("detail", "summary") == "full":
        return result
    scope = result.get("chat_scope") if isinstance(result.get("chat_scope"), dict) else {}
    chats = scope.get("chat_ids")
    accounts = result.get("accounts") if isinstance(result.get("accounts"), list) else []
    # ANYM-592: the backend's `build` (source commit, start time) stays in the default view, unchanged.
    summary = {key: result[key] for key in ("service", "version", "build", "gateway_principal",
                                            "backend_principal", "credential_id", "expires_at") if key in result}
    # ANYM-470: the backend key's expiry and each owner's ID stay in the default view.
    summary.update(
        accounts=[{k: a.get(k) for k in ("id", "platform", "label")}
                  | {k: a[k] for k in ("self_provider_id", "phone") if k in a}
                  for a in accounts if isinstance(a, dict)],
        chat_scope={"all_in_permitted_accounts": scope.get("all_in_permitted_accounts"),
                    "chat_count": len(chats) if isinstance(chats, list) else None},
        gateway_tool_count=len(result.get("gateway_tools") or []),
    )
    manifest = result.get("backend_tool_manifest")
    if isinstance(manifest, dict) and "version" in manifest:
        summary["tool_manifest"] = {"version": manifest["version"]}
    summary.update(detail="summary", sections=list(SECTIONS),
                   next_action="call messages_capabilities again with sections=[names] for those blocks "
                               "or detail=full for everything")
    return summary

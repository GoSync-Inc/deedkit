"""Render a fresh personal install's gateway profile or operator arguments. Reads no private files."""
import argparse
import json
from pathlib import Path

CATALOG = Path(__file__).resolve().parents[1] / "services/gateway/src/agent_gateway/catalog.json"

OWNER = {
    "messaging": [
        "bot-press", "chat-manage", "contacts-manage", "contacts-read", "cursor-write", "delivery-write",
        "download", "feedback-write", "groups-manage", "groups-moderate", "groups-read",
        "message-delete", "message-edit", "message-pin", "message-react", "profile-manage",
        "profile-read", "read", "read-live", "read-state", "review-write", "send", "stories-post",
        "subscription-ack", "subscription-write", "upload",
    ],
    "calendar": [
        "agenda:read", "availability:read", "event:read", "event:create", "event:update", "event:delete",
        "plan:create", "plan:execute", "assignment:read", "assignment:write",
    ],
    "calls": ["calls:prepare", "calls:read", "calls:start", "calls:dial", "calls:stop"],
}
READER = {"messaging": ["read", "download"], "calendar": ["agenda:read", "availability:read"]}

# Explicit account opt-ins. Telegram uses the post_story switch for both story reads too.
BOTH = [
    "add_participant", "approve_join_requests", "archive_chat", "block_contact", "chat_info",
    "check_chat_link", "create_group", "delete_message", "demote_participant", "edit_message",
    "forward_message", "get_contact", "get_invite_link", "get_message_info", "get_profile",
    "get_reactions", "join_chat", "leave_group", "list_blocked", "list_contacts", "list_join_requests",
    "list_participants", "mark_read", "mark_unread", "mute_chat", "pin_message", "promote_participant",
    "reject_join_requests", "remove_participant", "rename_group", "request_chat_history",
    "revoke_invite_link", "send_contact", "send_file", "send_location", "send_poll", "send_reaction",
    "set_group_description", "set_group_info_admins_only", "set_group_messages_admins_only",
    "unarchive_chat", "unblock_contact", "unmute_chat", "unpin_message", "update_profile", "vote_poll",
]
TELEGRAM = [
    "add_contact", "ban_member", "cancel_scheduled", "delete_contact", "delete_member_messages",
    "delete_story", "get_member_state", "inspect_message_buttons", "list_birthdays", "list_scheduled",
    "list_topics", "open_chat_by_username", "post_story", "press_button", "search_messages_live",
    "set_slow_mode", "unban_member",
]
WHATSAPP = [
    "get_pinned_messages", "open_chat_by_phone", "pin_chat", "set_join_approval", "star_message",
    "unpin_chat", "unstar_message",
]
OPERATIONS = {"telegram": BOTH + TELEGRAM, "whatsapp": BOTH + WHATSAPP}


def access(modules, mode):
    if mode not in ("owner", "reader"):
        raise ValueError("unknown access mode")
    owner = mode == "owner"
    scopes = OWNER if owner else READER
    grants = {module: sorted(scopes[module]) for module in modules}
    tools = ["platform_capabilities"]
    for tool in json.loads(CATALOG.read_text()):
        module = tool["module"]
        if module != "gateway" and module not in grants:
            continue
        if not owner and (not tool["annotations"]["readOnlyHint"] or tool.get("action_group")):
            continue
        if set(tool["scopes"]) <= set(grants.get(module, [])):
            tools.append(tool["name"])
    actions = {}
    if owner and "messaging" in grants:
        # Both gateway lists include all published actions. Account opt-ins stay platform-specific.
        actions["messenger_operations"] = sorted(json.loads(CATALOG.with_name("actions.json").read_text()))
    return {"profile": {"tools": tools, "actions": actions}, "grants": grants}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("field", nargs="?", default="profile",
                        choices=["profile", "messaging", "calendar", *OPERATIONS])
    parser.add_argument("--mode", choices=["owner", "reader"], default="owner")
    parser.add_argument("--calendar", action="store_true", help="Include the connected calendar in the profile")
    parser.add_argument("--calls", action="store_true", help="Include a configured calls backend in owner mode")
    args = parser.parse_args()
    if args.calls and args.mode != "owner":
        parser.error("calls require owner mode")
    if args.field in OPERATIONS:
        print(" ".join(OPERATIONS[args.field]) if args.mode == "owner" else "")
    elif args.field in READER:
        scopes = OWNER if args.mode == "owner" else READER
        print(("," if args.field == "calendar" else " ").join(scopes[args.field]))
    else:
        modules = ["messaging"]
        if args.calendar:
            modules.append("calendar")
        if args.calls:
            modules.append("calls")
        print(json.dumps(access(modules, args.mode), indent=2))


if __name__ == "__main__":
    main()

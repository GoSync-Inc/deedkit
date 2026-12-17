"""Bounded, request-scoped tool discovery from the effective catalog."""

from .adapters import android
from .catalog import CATALOG, caller_tool, public, routed

# Words an agent uses for operations whose names do not say it (ANYM-982): the buttons are a bot's inline keyboard.
OPERATION_TERMS = {
    "inspect_message_buttons": "inline keyboard bot keyboard reply_markup buttons",
    "press_button": "inline keyboard bot keyboard reply_markup callback button",
}


# A complete intent is an alias, never a collection of extra words in a tool's description.
INTENTS = {
    "messages_capabilities": (
        "my contacts", "owner contacts", "my phone", "my phone number", "my phone numbers", "my telegram id",
        "my whatsapp number", "my whatsapp numbers", "my whatsapp id", "my account id", "who am i",
        "мои контакты", "мой телефон", "мой номер", "мои номера", "мой номер телефона", "мои телефоны",
        "мой telegram id", "мой id в telegram", "мой id в телеграме", "мой номер whatsapp", "кто я",
    ),
    "messages_search_files": ("поиск по файлам", "найти файл", "поиск по фото", "cari file", "cari berkas"),
    "messages_search": ("найти сообщение", "поиск по сообщениям", "cari pesan"),
    "messages_search_people": ("поиск людей", "найти человека", "cari kontak"),
    "messages_send": ("send message", "отправить сообщение", "kirim pesan"),
    "messages_create_subscription": ("создать подписку", "подписаться на сообщения", "buat langganan"),
    "android_task": ("задача на телефоне", "задача на андроиде", "tugas di ponsel"),
    "recordings_search": ("поиск по записям", "найти запись", "cari rekaman"),
    "calendar_find_time": ("найти свободное время", "cari waktu luang"),
}


def operation_texts(tool, actions):
    """`{operation: searchable text}` for the operations of a routed tool that this key may use, else `{}`."""
    if not tool.get("action_group"):
        return {}
    return {op: f"{op} {op.replace('_', ' ')} {OPERATION_TERMS.get(op, '')}".casefold() for op in routed(tool, actions)}


async def search_catalog(dispatch, key, args, lookup):
    selected = lookup.modules
    if args["module"] is not None:
        lookup.modules = {args["module"]} if selected is None else selected & {args["module"]}
    snapshot, agent, visible, details = await dispatch.discover(key, lookup)
    # Filtering results by module does not narrow the route used by platform_call_tool.
    if args["module"] == "android" and "android_task" in visible and "images" in details["phone_features"]:
        if await android.has_originals(dispatch, snapshot, agent, selected):
            details["phone_features"].add("originals")
        dispatch.readmit(key, "platform_search_tools", snapshot, agent)
    return search_tools(visible, details, args)


def search_tools(visible, details, args):
    names = sorted(name for name in visible if CATALOG[name]["module"] != "gateway")
    modules = {}
    for name in names:
        module = CATALOG[name]["module"]
        modules[module] = modules.get(module, 0) + 1
    query = args["query"].strip().casefold()
    operations = {}
    if query in CATALOG:
        matches = [name for name in names if name == query]
    else:
        words = query.split()
        phrase = " ".join(words)
        priority = {}
        matches = []
        for name in names:
            tool = caller_tool(name, visible, details.get("phone_features"), receipts=details.get("receipts", False))
            text = (name + " " + tool["description"] + " " + tool.get("guidance", "")).casefold()
            # The words must all sit in one operation's text: words of two operations never add up to a match.
            found = [op for op, op_text in operation_texts(tool, details["actions"]).items()
                     if all(word in op_text for word in words)]
            if found:
                operations[name] = found
            _, _, action = name.partition("_")
            if phrase in INTENTS.get(name, ()):
                priority[name] = 0
            elif phrase in (name.replace("_", " "), action.replace("_", " ")):
                priority[name] = 1
            elif words and all(word in name.split("_") for word in words):
                priority[name] = 2
            if name in priority or found or all(word in text for word in words):
                matches.append(name)
        matches.sort(key=lambda name: priority.get(name, 3))
    start, end = args["offset"], args["offset"] + args["limit"]
    rows = []
    for name in matches[start:end]:
        tool = caller_tool(name, visible, details.get("phone_features"), receipts=details.get("receipts", False))
        published = public(tool, details["actions"])
        row = {"name": name, "module": tool["module"], "description": published["description"],
               "read_only": tool.get("annotations", {}).get("readOnlyHint", False)}
        if name in operations:
            row["operations"] = operations[name]
        if args["detail"] == "full":
            row.update(published)
        rows.append(row)
    return {"modules": [{"id": module, "tool_count": count} for module, count in sorted(modules.items())],
            "tools": rows, "total": len(matches), "next_offset": end if end < len(matches) else None,
            "unavailable": details["unavailable_modules"], "selection_scope": "request"}

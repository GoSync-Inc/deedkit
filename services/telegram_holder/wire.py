"""Bounded Telegram TL values crossing the private holder boundary."""

import base64
import struct

from telethon.errors import TypeNotFoundError
from telethon.extensions import BinaryReader


MAX_TL_BYTES = 1024 * 1024
MAX_BASE64_BYTES = ((MAX_TL_BYTES + 2) // 3) * 4


class RequestRefused(RuntimeError):
    """A fixed reason, without provider request or response details."""


def pack(value):
    if isinstance(value, list):
        raw = struct.pack('<II', 0x1CB5C415, len(value)) + b''.join(bytes(item) for item in value)
    elif isinstance(value, bool):
        raw = struct.pack('<I', 0x997275B5 if value else 0xBC799737)
    else:
        raw = bytes(value)
    if not 4 <= len(raw) <= MAX_TL_BYTES:
        raise RequestRefused('telegram_holder_invalid_tl')
    return {'tl': base64.b64encode(raw).decode('ascii')}


def unpack(frame):
    if not isinstance(frame, dict) or set(frame) != {'tl'}:
        raise RequestRefused('telegram_holder_invalid_tl')
    text = frame['tl']
    if not isinstance(text, str) or len(text) > MAX_BASE64_BYTES:
        raise RequestRefused('telegram_holder_invalid_tl')
    try:
        raw = base64.b64decode(text, validate=True)
        if not 4 <= len(raw) <= MAX_TL_BYTES:
            raise ValueError
        with BinaryReader(raw) as reader:
            value = reader.tgread_object()
            if reader.read():
                raise ValueError
    except (ValueError, EOFError, struct.error, TypeNotFoundError, RecursionError):
        raise RequestRefused('telegram_holder_invalid_tl') from None
    return value

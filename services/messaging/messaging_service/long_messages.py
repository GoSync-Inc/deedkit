"""ANYM-1014: keep a plain send one intent even when it takes several provider calls."""
import re
import uuid
import unicodedata

from psycopg.types.json import Jsonb

from .store import APIError

TELEGRAM = 4096
PREMIUM = 8192
WHATSAPP = 65536  # Personal linked-device client, not the business Cloud API.
BREAKS = (re.compile(r'\n\n'), re.compile(r'\n'), re.compile(r'[.!?。！？]\s'), re.compile(r'\s'))


def telegram_limit(c, account):
    # This is the already verified self on this connection. Do not ask a
    # provider for a subscription or trust a caller-supplied premium flag.
    row = c.execute("""SELECT 1 FROM collector_health WHERE account=%s
        AND operations->'telegram_text_limit'='8192'::jsonb
        AND operations#>>'{connection,state}'='connected'""", (account,)).fetchone()
    return PREMIUM if row else TELEGRAM


def fits(platform, text, units, telegram=TELEGRAM):
    return len(text) <= telegram if platform == 'telegram' else units <= WHATSAPP


def _boundary(text, i):
    """Avoid separating CRLF, combining marks, emoji sequences and flag pairs."""
    before, after = text[i - 1], text[i]
    if before == '\r' and after == '\n' or '\u200d' in (before, after):
        return False
    if unicodedata.category(after).startswith('M') or 0x1F3FB <= ord(after) <= 0x1F3FF or 0xE0020 <= ord(after) <= 0xE007F:
        return False
    if 0x1F1E6 <= ord(after) <= 0x1F1FF:
        start = i
        while start and 0x1F1E6 <= ord(text[start - 1]) <= 0x1F1FF:
            start -= 1
        return (i - start) % 2 == 0
    return True


def split(platform, text, telegram=TELEGRAM):
    """Keep every character. Prefer nearby natural breaks as in Telegram Android."""
    start, parts = 0, []
    last = len(text.rstrip()) - 1
    while start < len(text):
        if platform == 'telegram':
            end = min(start + telegram, len(text))
        else:
            end, remaining = start, WHATSAPP
            while end < len(text):
                remaining -= 1 + (ord(text[end]) > 0xffff)
                if remaining < 0:
                    break
                end += 1
        if end < len(text):
            # A final whitespace-only message is invalid. Leave the last
            # non-space cluster with its trailing whitespace.
            end = min(end, last)
            while end > start and not _boundary(text, end):
                end -= 1
            if end <= start:
                raise APIError('message_too_long')
            for pattern in BREAKS:
                hits = [m.end() for m in pattern.finditer(text, max(start, end - 300), end)
                        if _boundary(text, m.end())]
                if hits and text[start:hits[-1]].strip():
                    end = hits[-1]
                    break
        piece = text[start:end]
        if not piece.strip():
            raise APIError('invalid_message_text')
        parts.append(piece)
        start = end
    return parts


def insert(c, p, chat, draft, request_id, request_hash, preview_digest, await_reply):
    from . import await_reply as awaiting
    from .formatting import render_message
    from .outgoing import CHILD_KEY_PREFIX

    group = uuid.uuid4() if 'parts' in draft else None
    policy = draft['render_policy']
    for number, text in enumerate(draft.get('parts', [draft['source_text']]), 1):
        if group:
            artifact = render_message(chat['platform'], text, link_preview=policy['link_preview'],
                                      allow_lossy=policy['allow_lossy'], outgoing=True, telegram=PREMIUM)
        else:
            artifact = stored_artifact(draft)
        key = request_id if number == 1 else f'{CHILD_KEY_PREFIX}part:{group}:{number}'
        row = c.execute("""INSERT INTO outgoing_messages(
            principal,key_id,scope_version,key_permission_version,request_id,request_hash,account,chat,provider_chat,
            body,reply_provider_id,source_text,source_format,render_artifact,render_policy,
            preview_digest,await_reply,await_state,reply_endpoint_id,part_group,part_number)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (p['id'], p['key_id'], p['scope_version'], p['key_permission_version'], key, request_hash,
             draft['account'], draft['chat_id'], chat['provider_chat'], artifact['provider_text'],
             draft['reply_provider_id'] if number == 1 else None, text, draft['format'], Jsonb(artifact),
             Jsonb(policy), preview_digest or None, *awaiting.storage_fields(await_reply),
             group, number if group else None)).fetchone()
        if number == 1:
            first = row
    return first


def stored_artifact(draft):
    keys = ('format', 'source_text', 'rendered_text', 'provider_text', 'entities',
            'provider_payload', 'warnings', 'links', 'utf16_units', 'renderer_version', 'mentions')
    return {key: draft[key] for key in keys if key in draft}


def progress(c, row):
    # Read all outcomes together. Never use the first piece's delivery/read receipt
    # as proof of the entire text. Each send_id remains individually addressable.
    rows = c.execute("""SELECT o.id,o.part_number,o.status,o.error_code,o.finished_at,o.provider_message_id,
        o.expires_at<=clock_timestamp() AS expired,
        (l.epoch IS DISTINCT FROM o.lease_epoch OR l.expires_at<=clock_timestamp()) AS lost
        FROM outgoing_messages o LEFT JOIN collector_leases l ON l.account=o.account
        WHERE o.part_group=%s AND o.principal=%s AND o.account=%s AND o.chat=%s
        ORDER BY o.part_number""", (row['part_group'], row['principal'], row['account'], row['chat'])).fetchall()
    parts = []
    for item in rows:
        state, error = item['status'], item['error_code']
        if state == 'dispatching' and item['lost']:
            state, error = 'unknown', 'sender_interrupted'
        elif state == 'queued' and item['expired']:
            state, error = 'expired', 'send_expired'
        parts.append(dict(send_id=item['id'], status=state, error_code=error,
                          provider_message_id=item['provider_message_id']))
    sent = sum(part['status'] == 'sent' for part in parts)
    current = next((part for part in parts if part['status'] != 'sent'), parts[-1])
    return dict(part_count=len(parts), sent_count=sent, parts=parts, status=current['status'],
                error_code=current['error_code'], finished_at=rows[min(sent, len(rows)-1)]['finished_at'])


def contact_step(c, row):
    from .outgoing import phone_step_id

    request_id = row['request_id']
    if (row.get('part_number') or 1) > 1:
        first = c.execute('''SELECT request_id FROM outgoing_messages WHERE part_group=%s
            AND part_number=1 AND principal=%s AND key_id=%s AND account=%s AND chat=%s''',
            (row['part_group'], row['principal'], row['key_id'], row['account'], row['chat'])).fetchone()
        request_id = first['request_id']
    return phone_step_id(request_id)

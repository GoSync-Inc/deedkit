"""Resolve an archive contact reference under its source account. Never use a card's phone or display name."""
from dataclasses import dataclass
import hashlib
import re

from .envelope import canonical
from .policy import scope_filter
from .store import APIError


@dataclass(frozen=True)
class ContactCard:
    message_id: str


def recipient_fields(recipient):
    if isinstance(recipient, ContactCard):
        return {'contact_message_id': recipient.message_id}
    return {'username': recipient}


def identity(card):
    contacts = card.get('contacts') if isinstance(card, dict) else None
    if isinstance(contacts, list) and card.get('status') in ('parsed', 'truncated') and len(contacts) == 1:
        value = contacts[0].get('telegram_user_id')
        if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,18}', value) and int(value) < 2**63:
            return value
    error = APIError('identity_unresolved', 409)
    error.hint = 'The source card must identify one Telegram user. A name or phone number is insufficient.'
    raise error


def source(c, principal, account, message_id):
    if 'read' not in principal['permissions']:
        raise APIError('forbidden', 403)
    scope, args = scope_filter(principal, 'm')
    row = c.execute('''SELECT m.revision,m.provider_id,ch.provider_chat,
        coalesce(mm.metadata,mr.snapshot->'metadata') AS metadata
        FROM messages m JOIN chats ch ON ch.id=m.chat JOIN accounts a ON a.id=m.account
        LEFT JOIN message_revisions mr ON mr.message=m.id AND mr.revision=m.revision
        LEFT JOIN message_metadata mm ON mm.message=m.id AND mm.revision=m.revision
        WHERE a.platform='telegram' AND m.account=%s AND m.id=%s AND NOT m.deleted
        AND ch.purged_at IS NULL AND ''' + scope, [account, message_id, *args]).fetchone()
    if not row:
        raise APIError('not_found', 404)
    meta = row['metadata'] or {}
    uid = identity(meta.get('contact') if meta.get('message_kind') == 'contact' else None)
    return {'revision': row['revision'], 'message': row['provider_id'], 'chat': row['provider_chat'], 'user': uid}


def binding(context):
    return hashlib.sha256(canonical(context)).hexdigest()


def verified_source(c, principal, account, payload):
    context = source(c, principal, account, payload['parameters']['contact_message_id'])
    if binding(context) != payload['contact_source']:
        raise APIError('operation_target_changed', 409)
    return context

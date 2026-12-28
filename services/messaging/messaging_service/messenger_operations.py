"""Reviewed operation catalog, never an unrestricted provider RPC proxy.

Archive reads retain their existing passive contract. These operations run on the
existing session owner with an independent key grant and account opt-in.
"""
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
import json
import math
import re
import unicodedata

from . import scheduled_manage as _scheduled
from .field_errors import FIELD_NAME, field_error, one_per_field
from .name_variants import normalize

MAX_REGISTERED_FILE_BYTES = 32 * 1024**2
CATALOG_VERSION = 1
PHONE_LIMITATION = ('Native WhatsApp (whatsmeow) accounts only. One number per call: create=false checks it and '
    'writes nothing; create=true after the owner confirms returns the chat_id for send_message. Requires '
    'discover_chats. No hourly DeedKit quota for phone lookups. Sends still need exact owner confirmation.')
# ANYM-643: a first send normally needs a preview and an identity recheck.
USERNAME_LIMITATION = ('Telegram only. One @username per call, a person or a bot (no channel or group): '
    'create=false resolves it at Telegram and writes nothing; create=true after the owner confirms returns the '
    'chat_id. Telegram sets the wait (retry_after). DeedKit has no hourly username quota. '
    'A new preview and send recheck cost two. Sending by chat_id costs none. Requires discover_chats. Sends still need '
    'exact owner confirmation.')
# A phone-shaped chat reference: the not_found hint names open_chat_by_phone from the
# input's shape alone, never from what the archive holds.
PHONE_SHAPED = re.compile(r'\+?[0-9]{5,20}|[0-9]{5,20}@(?:c\.us|s\.whatsapp\.net)')


MESSAGE_FORMATS = ('plain', 'markdown', 'html')
EDIT_DEFAULTS = {'format': 'plain', 'link_preview': False, 'allow_lossy': False}


def _field(kind, *, required=False, default=None, **limits):
    return {'type': kind, 'required': required, 'default': default, **limits}


def _poll_index_max(platform):
    # ANYM-315 (Astra r1 M2): a WhatsApp poll archives up to 12 options (whatsmeow polls.go), a Telegram one 10.
    return 11 if platform == 'whatsapp' else 9


def _spec(permission, target='chat', *, mutation=False, full_account=False,
          platforms=('telegram', 'whatsapp'), fields=None, limitation=''):
    return dict(permission=permission, target=target, mutation=mutation,
        full_account=full_account, platforms=list(platforms), fields=fields or {},
        limitation=limitation)


_page = {'limit': _field('integer', default=50, minimum=1, maximum=100),
         'offset': _field('integer', default=0, minimum=0, maximum=100000)}
_user = {'user_id': _field('contact_id', required=True)}
_title = {'title': _field('string', required=True, maximum=128, nonempty=True)}
_duration = {'seconds': _field('integer', default=86400, minimum=1, maximum=2147483647)}
_enabled = {'enabled': _field('boolean', required=True)}
_users = {'user_ids': _field('contact_ids', required=True)}
SLOW_MODE_SECONDS = [0, 10, 30, 60, 300, 900, 3600]
RIGHTS_RACE = ('Changes only this restriction; on Telegram an administrator edit made between the read and the '
    'write can be overwritten.')
_link = {'link': _field('chat_link', required=True)}
JOIN_LIMITATION = ('Needs a check_chat_link of this link by the same key within 60 minutes showing not_member; '
    'pending_approval is not a join. A joined chat is visible to no chat-scoped key and to full-account keys '
    'only when the collection policy collects it. Leave with leave_group.')
LIVE_SEARCH = 'search_messages_live'
LIVE_SEARCH_LIMITATION = ('Telegram only. Searches Telegram itself: an empty chat_id searches all the owner\'s chats '
    '(full-account key; channels only when chat_types names channel), a chat_id searches that archived chat. One '
    'provider request per call, no automatic paging: pass next_cursor with the same parameters for more. Per account '
    '3 requests at once, then one per 10 s, 100 per UTC day (in memory; a collector restart resets them); over it, '
    'rate_limited with retry_after. Hits in chats the collection policy excludes are dropped. Writes nothing to the '
    'archive.')
HISTORY = 'request_chat_history'
INSPECT_BUTTONS = 'inspect_message_buttons'
PRESS_BUTTON = 'press_button'
INSPECT_BUTTONS_LIMITATION = ('Telegram: one live read of one message\'s inline keyboard, nothing pressed or opened. Returns '
    'edit_date, text_sha256 and rows of buttons with row, column, kind, text, link (url and web_app kinds) and, for callback '
    'buttons, fp: a keyed fingerprint of the callback data that a later press must carry. The callback data and the key '
    'never leave the collector; after a collector restart every fp is stale. Per account 3 requests at once, then one per '
    '10 s, 300 per UTC day (in memory; a collector restart resets them); over it, rate_limited with retry_after.')
TELEGRAM_HISTORY_LIMITATION = ('Telegram: one provider page of this archived chat, 1-100 messages (default 50), at '
    'one anchor: before_message (exclusive; default the oldest archived message, so a repeat goes further back), '
    'around_message (about half before, half after it) or from_time (inclusive) / to_time (exclusive), newest first. '
    'Messages are archived as backfill; the receipt has fetched and stored_new counts. Per account 3 requests at '
    'once, then one per 10 s, 300 per UTC day (in memory; a collector restart resets them); over it, rate_limited '
    'with retry_after.')
TELEGRAM_HISTORY_FIELDS = {
    'count': _field('integer', default=50, minimum=1, maximum=100),
    'before_message': _field('message_id'), 'around_message': _field('message_id'),
    'from_time': _field('timestamp'), 'to_time': _field('timestamp')}
PRESS_BUTTON_LIMITATION = ('Telegram only: one press of one inline callback button of an archived bot message, in the '
    'owner\'s name, after the owner\'s exact confirmation. The button is named by row, column, label and fp (the keyed '
    'fingerprint from inspect_message_buttons of the same message); the collector re-reads the live message and presses '
    'only when its edit time, layout, text and fingerprint still match the preview. Many bots answer by editing or '
    'replying, so a bot-response timeout is a delivered press (submitted, answer_timeout); any other uncertain result is '
    'unknown and is never repeated: a new request needs acknowledge_uncertain naming the earlier operation after the '
    'owner\'s new confirmation. DeedKit cannot know what the bot does, undo it or verify its effect. Payments, '
    'URL, Mini App, login, inline-query and 2FA-protected buttons are not pressed. Per account 3 presses at once, then '
    'one per 5 s, 200 per UTC day (in memory); over it rate_limited with retry_after.')
CONTACTS_QUERY_LIMITATION = ('Telegram: answered from the contact list DeedKit stores and refreshes about every 6 hours (as_of), '
    'never from Telegram; query filters it by display name and username only, no phone number (ё and е are one letter; a Latin spelling finds the Cyrillic name: fedor finds '
    'Федор, fyodor finds Фёдор), and limit/offset page the filtered list. For many names page the full list once without query. '
    'contacts_not_synced: the first read has not finished yet.')
BIRTHDAYS_LIMITATION = ('Telegram: upcoming birthdays of the owner\'s active Telegram contacts only (a private chat with at '
    'least 3 outgoing and 1 incoming message in the last 90 days; no bots, no self chat), from the archive with no '
    'provider request: name, chat_id, day, month, year (null when not shared), date, days_until and age_turning when '
    'the year is known, sorted by date, within days_ahead (0-31, default 14) of today in the owner\'s time zone; '
    'hidden or not yet read birthdays only as the not_shared count. Telegram is read in the background (at most 30 '
    'users per hour), so a new contact may wait. DeedKit adds nothing to any calendar.')
LIVE_CHAT_TYPES = ('private', 'group', 'channel')
LIVE_FILTERS = ('documents', 'photos', 'links', 'voice')
BATCH_LIMITATION = ('One row per ID: applied, refused, unknown or not_attempted; an uncertain ID is never retried.')
# ANYM-934: deleting other people's messages, a destructive live action toward them in the owner's name.
MODERATION = 'delete_member_messages'
MODERATION_MAX = 20
MODERATION_LIMITATION = ('Telegram only: deletes for everyone 1-20 archived messages of other people in this group, '
    'discussion group or channel, after the owner\'s exact confirmation; own messages use delete_message. The owner '
    'must be the creator, an admin with the delete_messages right (supergroup, discussion group, channel) or an admin '
    'of a basic group: else not_admin or missing_admin_right and nothing is deleted. Comments under a channel post are '
    'messages of its discussion group, a chat of its own. One provider request, then one read-back: each message is '
    'deleted, failed or unknown and is never retried; a flood wait before the request was sent is failed with '
    'retry_after_s, after it unknown. The archive copy of each confirmed deletion is purged as well (a content-free '
    'tombstone stays).')
# ANYM-935: banning a person from a supergroup, discussion group or channel, and lifting it; get_member_state is the
# live read of that person's state the ban preview shows.
BAN, UNBAN, MEMBER_STATE = 'ban_member', 'unban_member', 'get_member_state'
BAN_FAMILY = (BAN, UNBAN, MEMBER_STATE)
BAN_MIN_S, BAN_MAX_DAYS = 60, 366
_person = {'user': _field('contact_id', required=True)}
BAN_LIMITATION = ('Telegram only: bans user (an archived sender of this supergroup, discussion group or channel; '
    'members and people who left alike) until a time 1 minute to 366 days ahead or forever, after the owner\'s exact '
    'confirmation; a ban removes the person and keeps them out. With message_ids (1-20 of that person\'s archived '
    'messages here, with expected_revisions) the messages are deleted first, as delete_member_messages, then the ban '
    'is one request. The owner must be the creator or an admin with ban_users (and delete_messages for message_ids): '
    'else not_admin or missing_admin_right. The owner, an admin or the creator is target_protected (demote in the app '
    'first); a basic group or private chat is unsupported_chat_type. A person already banned so is confirmed with '
    'changed false and nothing is written; a timeout is unknown and never retried; a flood wait is rate_limited '
    'with retry_after. A read-back reports the state. A channel\'s ban acts on its subscribers; comments are stopped '
    'in its discussion group, a chat with its own ban list.')
UNBAN_LIMITATION = ('Telegram only: lifts the ban of user in this supergroup, discussion group or channel after the '
    'owner\'s exact confirmation. The person is not added back; they may rejoin by link or search. Rights, refusals, '
    'changed false, unknown and the read-back as ban_member.')
MEMBER_STATE_LIMITATION = ('Telegram only: one live read of user in this supergroup, discussion group or channel: '
    'member, left or banned (with banned_until, null for forever), role and the channel\'s linked discussion group.')
# ANYM-932: a Telegram story is a publication under the owner's name to an audience; each post and each delete waits for
# the owner's exact confirmation. get_story_limits is the live limits read the post_story preview runs; list_own_stories
# is the read that decides an unknown post. Both reads are enabled with post_story's account opt-in.
POST_STORY, DELETE_STORY, OWN_STORIES, STORY_LIMITS = 'post_story', 'delete_story', 'list_own_stories', 'get_story_limits'
STORY_FAMILY = (POST_STORY, DELETE_STORY, OWN_STORIES, STORY_LIMITS)
STORY_AUDIENCES = ('contacts', 'close_friends', 'everyone')
STORY_CAPTION_MAX = 2048  # Telegram Premium's caption limit; the preview applies the account's own (200 without Premium)
STORY_PERIOD_S, STORY_VIDEO_MAX_S = 86400, 60
POST_STORY_LIMITATION = ('Telegram only: publishes one photo or video as a story of the owner for 24 hours, after the '
    'owner\'s exact confirmation of the media, caption and audience (contacts, close_friends or everyone; no default). '
    'Exactly one accessible attachment_id or own upload_id with its SHA-256, as send_file: a photo (JPEG, PNG or WebP, '
    'at most 10 MiB) or a video (at most 60 s by its archived duration, 32 MiB); else media_unsuitable with reason kind, '
    'duration or size before the owner is asked (an upload has no stored duration, so a video comes from an archived '
    'attachment). The preview reads Telegram\'s story limits and the account\'s caption limit: a reached limit is '
    'stories_limit_reached, story_flood_wait (retry_after_s) or premium_required, a longer caption caption_too_long. '
    'Execute checks the limits again; a provider media rejection is media_rejected with provider_code and nothing '
    'is posted. The receipt has story_id and expires_at. A timeout is unknown and never retried: verify with '
    'list_own_stories; until then a new preview of the same media is operation_result_unknown.')
DELETE_STORY_LIMITATION = ('Telegram only: deletes one story this account posted through DeedKit (story_id from a '
    'post_story receipt; else the field error not_posted_here: a story posted from the phone is deleted in the app), '
    'after the owner\'s exact confirmation. A story Telegram no longer has is already_gone with changed false.')
OWN_STORIES_LIMITATION = ('Telegram only: one live read of the owner\'s own active stories (not other people\'s): '
    'story_id, kind, posted_at, expires_at, audience and caption. It decides an unknown post_story.')
STORY_LIMITS_LIMITATION = ('Telegram only: one live read of whether the owner may post a story now and the '
    'account\'s caption limit; the post_story preview runs it.')
OPERATIONS = {
    'chat_info': _spec('read-live'),
    'list_participants': _spec('groups-read', fields=_page),
    'get_reactions': _spec('read-live', 'message'),
    'get_message_info': _spec('read-live', 'message'),
    INSPECT_BUTTONS: _spec('read-live', 'message', platforms=('telegram',), limitation=INSPECT_BUTTONS_LIMITATION),
    PRESS_BUTTON: _spec('bot-press', 'message', mutation=True, platforms=('telegram',), fields={
        'row': _field('integer', required=True, minimum=0, maximum=99),
        'column': _field('integer', required=True, minimum=0, maximum=99),
        'label': _field('string', required=True, maximum=128, nonempty=True),
        'fp': _field('button_fp', required=True),
        'acknowledge_uncertain': _field('operation_id')}, limitation=PRESS_BUTTON_LIMITATION),
    'get_pinned_messages': _spec('read-live', fields=_page, platforms=('whatsapp',)),
    'list_topics': _spec('groups-read', fields=_page, platforms=('telegram',)),
    'get_profile': _spec('profile-read', 'account', full_account=True),
    'list_contacts': _spec('contacts-read', 'account', full_account=True, fields=_page),
    'get_contact': _spec('contacts-read', 'account', full_account=True, fields=_user),
    'list_blocked': _spec('contacts-read', 'account', full_account=True, fields=_page),
    # ANYM-919: read from the archive, no provider request; a chat-scoped key sees its own chats' contacts only.
    'list_birthdays': _spec('contacts-read', 'account', platforms=('telegram',), fields={
        'days_ahead': _field('integer', default=14, minimum=0, maximum=31)}, limitation=BIRTHDAYS_LIMITATION),
    # ANYM-929: DeedKit's scheduled Telegram sends (scheduled_manage.py); chat_id is optional for the list.
    'list_scheduled': _spec('send', platforms=('telegram',), limitation=_scheduled.LIST_LIMITATION),
    'cancel_scheduled': _spec('send', mutation=True, platforms=('telegram',), fields={
        'scheduled_message_id': _field('scheduled_message_id', required=True)}, limitation=_scheduled.CANCEL_LIMITATION),
    'send_file': _spec('send', mutation=True, fields={
        'attachment_id': _field('attachment_id'),
        'upload_id': _field('upload_id'),
        'sha256': _field('sha256', required=True),
        'mode': _field('file_mode', default='document'),
        'caption': _field('string', default='', maximum=1024)},
        limitation='Exactly one accessible attachment_id or own finalized destination-bound upload_id; SHA-256 verified original only, 32 MiB bound.'),
    'forward_message': _spec('send', mutation=True, fields={
        'source_message_id': _field('message_id', required=True),
        'source_revision': _field('integer', required=True, minimum=1, maximum=2147483647)},
        limitation='Both source and destination must be authorized in the same account; provider restrictions apply.'),
    'send_poll': _spec('send', mutation=True, fields={
        'question': _field('string', required=True, maximum=255, nonempty=True),
        'options': _field('poll_options', required=True),
        'multiple': _field('boolean', default=False)}),
    'send_contact': _spec('send', mutation=True, full_account=True),  # Contains contact data.
    'send_location': _spec('send', mutation=True, fields={
        'latitude': _field('number', required=True, minimum=-90, maximum=90),
        'longitude': _field('number', required=True, minimum=-180, maximum=180),
        'description': _field('string', default='', maximum=255)}),
    'edit_message': _spec('message-edit', 'message', mutation=True, fields={
        'text': _field('string', required=True, maximum=4000, nonempty=True),
        # ANYM-755: a send's format options; no stored default, so a plain edit's parameters stay as they were.
        'format': _field('message_format'),
        'link_preview': _field('boolean'),
        'allow_lossy': _field('boolean')},
        limitation=('Own outgoing message at the exact archive revision; format (plain by default, markdown or html), '
                    'link_preview and allow_lossy render as a send (markdown or html source up to 16000 UTF-16 '
                    'units inside a 16000-byte request, rendered text up to 4000); markdown, html, link_preview and '
                    'allow_lossy are Telegram only.')),
    'delete_message': _spec('message-delete', 'message', mutation=True,
        limitation='Own outgoing message only; global revoke must not fall back to local deletion.'),
    'send_reaction': _spec('message-react', 'message', mutation=True, fields={
        'emoji': _field('string', required=True, maximum=64)},
        limitation='Empty emoji removes the reaction; no paid or custom-emoji transactions.'),
    # ANYM-315: WhatsApp votes on the native adapter only; the empty selection retracts the owner's vote.
    'vote_poll': _spec('message-react', 'message', mutation=True,
        fields={'option_indices': _field('poll_indices', required=True)}),
    'pin_message': _spec('message-pin', 'message', mutation=True, fields=_duration),
    'unpin_message': _spec('message-pin', 'message', mutation=True),
    'mark_read': _spec('read-state', 'message', mutation=True,
        limitation='Telegram read boundary is the target message; WhatsApp marks the whole chat read.'),
    'mark_unread': _spec('read-state', mutation=True),
    'archive_chat': _spec('chat-manage', mutation=True),
    'unarchive_chat': _spec('chat-manage', mutation=True),
    'mute_chat': _spec('chat-manage', mutation=True, fields=_duration),
    'unmute_chat': _spec('chat-manage', mutation=True),
    'pin_chat': _spec('chat-manage', mutation=True, platforms=('whatsapp',)),
    'unpin_chat': _spec('chat-manage', mutation=True, platforms=('whatsapp',)),
    'star_message': _spec('chat-manage', 'message', mutation=True, platforms=('whatsapp',)),
    'unstar_message': _spec('chat-manage', 'message', mutation=True, platforms=('whatsapp',)),
    'create_group': _spec('groups-manage', 'account', mutation=True, full_account=True,
        fields={**_title, 'user_ids': _field('contact_ids', required=True)}),
    'rename_group': _spec('groups-manage', mutation=True, fields=_title),
    'set_group_description': _spec('groups-manage', mutation=True,
        fields={'description': _field('string', required=True, maximum=255)}),
    'add_participant': _spec('groups-manage', mutation=True, fields=_user),
    'remove_participant': _spec('groups-manage', mutation=True, fields=_user),
    'promote_participant': _spec('groups-manage', mutation=True, fields=_user,
        limitation='Conservative administrator rights only; Telegram basic-group promotion is unsupported.'),
    'demote_participant': _spec('groups-manage', mutation=True, fields=_user),
    'leave_group': _spec('groups-manage', mutation=True),
    'get_invite_link': _spec('groups-manage', mutation=True,
        limitation='Sensitive invitation link; WhatsApp may create/export a link. Telegram reads existing invite only.'),
    'revoke_invite_link': _spec('groups-manage', mutation=True),
    'set_group_messages_admins_only': _spec('groups-manage', mutation=True, fields=_enabled, limitation=RIGHTS_RACE),
    'set_group_info_admins_only': _spec('groups-manage', mutation=True, fields=_enabled, limitation=RIGHTS_RACE),
    'set_slow_mode': _spec('groups-manage', mutation=True, platforms=('telegram',),
        fields={'seconds': _field('slow_mode_seconds', required=True)}, limitation='Supergroups only; 0 turns slow mode off.'),
    'set_join_approval': _spec('groups-manage', mutation=True, platforms=('whatsapp',), fields=_enabled),
    'list_join_requests': _spec('groups-read', fields={'limit': _field('integer', default=50, minimum=1, maximum=100)},
        limitation='First page of pending requests; names and notes are untrusted requester text.'),
    'approve_join_requests': _spec('groups-manage', mutation=True, fields=_users, limitation=BATCH_LIMITATION),
    'reject_join_requests': _spec('groups-manage', mutation=True, fields=_users, limitation=BATCH_LIMITATION),
    MODERATION: _spec('groups-moderate', mutation=True, platforms=('telegram',), fields={
        'message_ids': _field('message_ids', required=True),
        'expected_revisions': _field('revisions', required=True)}, limitation=MODERATION_LIMITATION),
    BAN: _spec('groups-moderate', mutation=True, platforms=('telegram',), fields={**_person,
        'until': _field('ban_until'), 'forever': _field('boolean'),
        'message_ids': _field('message_ids'), 'expected_revisions': _field('revisions')}, limitation=BAN_LIMITATION),
    UNBAN: _spec('groups-moderate', mutation=True, platforms=('telegram',), fields=_person, limitation=UNBAN_LIMITATION),
    MEMBER_STATE: _spec('groups-moderate', platforms=('telegram',), fields=_person, limitation=MEMBER_STATE_LIMITATION),
    POST_STORY: _spec('stories-post', 'account', mutation=True, full_account=True, platforms=('telegram',), fields={
        'attachment_id': _field('attachment_id'), 'upload_id': _field('upload_id'),
        'sha256': _field('sha256', required=True),
        'caption': _field('string', default='', maximum=STORY_CAPTION_MAX),
        'audience': _field('story_audience', required=True)}, limitation=POST_STORY_LIMITATION),
    DELETE_STORY: _spec('stories-post', 'account', mutation=True, full_account=True, platforms=('telegram',), fields={
        'story_id': _field('integer', required=True, minimum=1, maximum=2147483647)}, limitation=DELETE_STORY_LIMITATION),
    OWN_STORIES: _spec('read-live', 'account', full_account=True, platforms=('telegram',), limitation=OWN_STORIES_LIMITATION),
    STORY_LIMITS: _spec('stories-post', 'account', full_account=True, platforms=('telegram',),
                        limitation=STORY_LIMITS_LIMITATION),
    'check_chat_link': _spec('groups-read', 'account', full_account=True, fields=_link,
        limitation='Passive live read of an invite or public link; no member list, inviter or description.'),
    'join_chat': _spec('groups-manage', 'account', mutation=True, full_account=True, fields=_link,
        limitation=JOIN_LIMITATION),
    'add_contact': _spec('contacts-manage', 'account', mutation=True, full_account=True,
        fields={
            'phone': _field('phone', required=True),
            'first_name': _field('string', required=True, maximum=64, nonempty=True),
            'last_name': _field('string', default='', maximum=64)}),
    'delete_contact': _spec('contacts-manage', 'account', mutation=True, full_account=True,
        fields=_user, limitation='WhatsApp address-book deletion requires a phone-number ID, not a LID.'),
    'block_contact': _spec('contacts-manage', 'account', mutation=True, full_account=True, fields=_user),
    'unblock_contact': _spec('contacts-manage', 'account', mutation=True, full_account=True, fields=_user),
    'update_profile': _spec('profile-manage', 'account', mutation=True, full_account=True),
    HISTORY: _spec('read-live', mutation=True, platforms=('whatsapp', 'telegram'),
        fields={'count':_field('integer',default=50,minimum=1,maximum=50)},
        limitation='Native only: explicit phone history request, at most 50 messages and one per account per minute; partial history is not guaranteed.'),
    LIVE_SEARCH: _spec('read-live', platforms=('telegram',), fields={
        'query': _field('string', required=True, maximum=256, nonempty=True),
        'chat_types': _field('chat_types'), 'filter': _field('search_filter'),
        'from_time': _field('timestamp'), 'to_time': _field('timestamp'),
        'limit': _field('integer', default=20, minimum=1, maximum=50),
        'cursor': _field('search_cursor')}, limitation=LIVE_SEARCH_LIMITATION),
    'get_labels': _spec('contacts-read', 'account', full_account=True,
        platforms=('whatsapp',), limitation='Business feature; availability depends on the account.'),
    'set_chat_labels': _spec('chat-manage', mutation=True, platforms=('whatsapp',),
        fields={'label_ids': _field('label_ids', required=True)},
        limitation='Business feature; availability depends on the account.'),
    'open_chat_by_phone': _spec('send', 'account', full_account=True, platforms=('whatsapp',), fields={
        'phone': _field('phone_number', required=True),
        'create': _field('boolean', default=False)},
        limitation=PHONE_LIMITATION),
    'open_chat_by_username': _spec('send', 'account', full_account=True, platforms=('telegram',), fields={
        'username': _field('telegram_username', required=True),
        'create': _field('boolean', default=False)},
        limitation=USERNAME_LIMITATION),
}
# ANYM-549: the gateway's risk-class tools (catalog.json `messages_<tool>`, `routes_actions`). One MCP annotation
# set holds per tool, so a tool never mixes a read with an external effect; open_chat_by_phone and
# open_chat_by_username are local writes (a lookup and an archived chat), the only non-mutations of an effect tool.
OPERATION_TOOLS = {
    'change_message': ('edit_message', 'delete_message', 'send_reaction', 'vote_poll', 'pin_message',
                       'unpin_message', 'star_message', 'unstar_message', PRESS_BUTTON),
    'manage_chat': ('open_chat_by_phone', 'open_chat_by_username', 'archive_chat', 'unarchive_chat', 'mute_chat', 'unmute_chat',
                    'pin_chat', 'unpin_chat', 'mark_read', 'mark_unread', 'set_chat_labels', 'create_group',
                    'rename_group', 'set_group_description', 'add_participant', 'remove_participant',
                    'promote_participant', 'demote_participant', 'leave_group', 'get_invite_link',
                    'revoke_invite_link', 'set_group_messages_admins_only', 'set_group_info_admins_only',
                    'set_slow_mode', 'set_join_approval', 'approve_join_requests', 'reject_join_requests', 'join_chat',
                    MODERATION, BAN, UNBAN),
    'change_contacts': ('add_contact', 'delete_contact', 'block_contact', 'unblock_contact'),
    'read_contacts': ('list_contacts', 'get_contact', 'list_blocked', 'get_labels', 'list_birthdays'),
}
LOCAL_WRITE_OPERATIONS = frozenset(('open_chat_by_phone', 'open_chat_by_username'))
_SEND = 'a send: the send layer (send_message, ANYM-546) owns sends'
_LIVE_READ = 'a live chat read; no risk-class tool of this story reads chats (ANYM-550 picks the default layer)'
# Reached only through execute_messenger_operation, each with its reason.
ADVANCED_ONLY = {
    'send_file': _SEND, 'forward_message': _SEND, 'send_poll': _SEND, 'send_contact': _SEND,
    'send_location': _SEND, 'list_scheduled': _scheduled.REASON, 'cancel_scheduled': _scheduled.REASON,
    'chat_info': _LIVE_READ, 'list_participants': _LIVE_READ, 'get_reactions': _LIVE_READ,
    'get_message_info': _LIVE_READ, 'get_pinned_messages': _LIVE_READ, 'list_topics': _LIVE_READ,
    'list_join_requests': _LIVE_READ, 'check_chat_link': _LIVE_READ,
    LIVE_SEARCH: 'messages_search with live (ANYM-478) is its everyday route',
    HISTORY: 'an archive backfill request, not a chat or contact change',
    INSPECT_BUTTONS: 'a live read of one message\'s keyboard for a later press (ANYM-681); no risk-class tool reads chats',
    'get_profile': 'the owner\'s own account profile, not a contact',
    MEMBER_STATE: 'a live read of one person\'s membership and ban state, which the ban preview runs (ANYM-935)',
    'update_profile': 'changes the owner\'s own profile seen by every contact; kept advanced',
    POST_STORY: 'a publication under the owner\'s name to an audience, not a chat change; kept advanced (ANYM-932)',
    DELETE_STORY: 'removes a story the owner published; kept advanced beside post_story (ANYM-932)',
    OWN_STORIES: 'a live read of the owner\'s own stories, the verify of an unknown post_story (ANYM-932)',
    STORY_LIMITS: 'the live limits read the post_story preview runs (ANYM-932)',
}
# ANYM-932: the story reads need no opt-in of their own: post_story's account opt-in enables them.
OPT_IN_AS = {OWN_STORIES: POST_STORY, STORY_LIMITS: POST_STORY}


def operation_spec(name, platform=None):
    if not isinstance(name, str) or name not in OPERATIONS:
        raise ValueError('unsupported_operation')
    spec = deepcopy(OPERATIONS[name])
    if name == HISTORY and platform == 'telegram':
        # ANYM-477: Telegram answers at once and changes nothing at the provider; WhatsApp asks the phone.
        spec.update(mutation=False, limitation=TELEGRAM_HISTORY_LIMITATION)
    if name == 'list_contacts' and platform == 'telegram':
        spec.update(limitation=CONTACTS_QUERY_LIMITATION)
    return spec


# Address book and label operations need a verified provider-side equivalent.
# A local name update/empty cache is not a successful remote operation.
NATIVE_UNSUPPORTED=frozenset(('add_contact','delete_contact','get_labels','set_chat_labels'))
# ANYM-242: native adapter only on WhatsApp; the browser fallback never substitutes another action.
GROUP_ADMIN_OPERATIONS=('set_group_messages_admins_only','set_group_info_admins_only','set_slow_mode',
    'set_join_approval','list_join_requests','approve_join_requests','reject_join_requests')
# ANYM-243: likewise native only; the browser fallback never joins through another path.
CHAT_LINK_OPERATIONS=('check_chat_link','join_chat')
# ANYM-315: likewise native only; whatsapp-web.js has no vote.
NATIVE_ONLY_OPERATIONS=GROUP_ADMIN_OPERATIONS+CHAT_LINK_OPERATIONS+('vote_poll',)


def _supported(platform, name, spec, provider=None):
    if platform not in spec['platforms']:return False
    if platform!='whatsapp':return True
    if provider=='whatsmeow':return name not in NATIVE_UNSUPPORTED
    return name not in ('delete_message','request_chat_history','open_chat_by_phone')+NATIVE_ONLY_OPERATIONS


def _fields(platform, name, spec):
    if platform == 'telegram' and name == HISTORY:
        return TELEGRAM_HISTORY_FIELDS
    if platform == 'telegram' and name == 'pin_message':
        return {}  # Telegram pins have no expiry parameter.
    if name == 'send_contact':
        return ({'contact_ids': _field('contact_ids', required=True)} if platform == 'whatsapp' else
            {'phone': _field('phone', required=True),
             'first_name': _field('string', required=True, maximum=64, nonempty=True),
             'last_name': _field('string', default='', maximum=64)})
    if platform == 'telegram' and name == 'list_contacts':
        return {**spec['fields'], 'query': _field('string', maximum=64, nonempty=True)}
    if platform == 'telegram' and name == 'send_file':
        # ANYM-927: true sends without a notification sound. ANYM-464: Telegram holds the file until schedule_at.
        return {**spec['fields'], 'silent': _field('boolean'), 'schedule_at': _field('schedule_time')}
    if name == 'update_profile':
        names = ('name', 'status') if platform == 'whatsapp' else ('first_name', 'last_name', 'bio')
        return {n: _field('string', maximum=64 if n in ('name', 'first_name', 'last_name') else 139,
                         nonempty=n in ('name', 'first_name')) for n in names}
    return spec['fields']


def platform_parameters(platform):
    """The field names each operation of the platform's catalog accepts, as the manifest publishes them."""
    return {name: set(_fields(platform, name, spec)) for name, spec in OPERATIONS.items() if platform in spec['platforms']}


def _schema(platform, fields):
    # Published metadata only; validation and persisted parameters never read it.
    schema = deepcopy(fields)
    for descriptor in schema.values():
        text = parameter_format(platform, descriptor['type'])
        if text: descriptor['format'] = text
    return schema


def operation_manifest(platform, *, provider=None):
    """The catalog's rows for one provider. Each call gets its own rows; the values inside them are shared, read only."""
    return [dict(row) for row in _manifest(platform, provider)]


@lru_cache(maxsize=8)
def _manifest(platform, provider):
    # Built once: the gateway asks for every account's manifest before each call, and copying the catalog was most of it.
    if platform not in ('telegram', 'whatsapp'):
        raise ValueError('unsupported_platform')
    rows = []
    for name in sorted(OPERATIONS):
        spec = operation_spec(name, platform)
        row = {k: deepcopy(v) for k, v in spec.items() if k not in ('fields', 'platforms')}
        row.update(operation=name, supported=_supported(platform, name, spec, provider),
                   parameters_schema=_schema(platform, _fields(platform, name, spec)))
        if platform=='whatsapp' and provider=='whatsmeow' and name in NATIVE_UNSUPPORTED:
            row['limitation']='Not implemented by the native adapter; never substituted with a local cache mutation.'
        elif platform=='whatsapp' and provider=='whatsmeow' and name in ('get_reactions','get_message_info','get_pinned_messages'):
            row['limitation']='Observed local evidence only; missing history and baseline are explicitly unknown.'
        elif platform=='whatsapp' and provider=='whatsmeow' and name=='delete_message':
            row['limitation']='Own outgoing message only; explicit global revoke, never local-delete fallback.'
        elif platform=='whatsapp' and provider=='whatsmeow' and name=='send_file':
            row['limitation']='Archived attachment or own destination-bound uploaded SHA-256 original only; 32 MiB bound. Sticker requires existing WebP. Audio/voice/sticker captions are unsupported; no implicit conversion.'
        elif platform=='whatsapp' and provider=='whatsmeow' and name=='forward_message':
            row['limitation']='Authorized retained ordinary content only; control, view-once and poll replay are unsupported.'
        elif platform=='whatsapp' and provider!='whatsmeow' and name in NATIVE_ONLY_OPERATIONS and platform in spec['platforms']:
            row['limitation']='Unsupported here: native WhatsApp (whatsmeow) accounts only.'
        elif name == 'open_chat_by_phone' and not row['supported']:
            row['limitation'] = 'Unsupported here: native WhatsApp (whatsmeow) accounts only.'
        elif name == 'open_chat_by_username' and not row['supported']:
            row['limitation'] = 'Unsupported here: Telegram accounts only.'
        elif platform == 'whatsapp' and name == 'delete_message':
            row['limitation'] = 'Unsupported: upstream global revoke can silently fallback to local deletion.'
        elif platform == 'whatsapp' and name == MODERATION:
            row['limitation'] = 'Unsupported: no WhatsApp moderation (moderation_unsupported); Telegram accounts only.'
        elif platform == 'whatsapp' and name in BAN_FAMILY:
            row['limitation'] = 'Unsupported: no WhatsApp ban (ban_unsupported); remove_participant is the WhatsApp action.'
        elif platform not in spec['platforms']:
            row['limitation'] = 'No implemented adapter for this provider-specific operation.'
        rows.append(row)
    return rows


class ParameterError(ValueError):
    """invalid_operation_parameters with bounded field_errors; never input values."""
    def __init__(self, *errors, code='invalid_operation_parameters', hint=None):
        super().__init__(code)
        self.field_errors = one_per_field(errors)  # One entry per field path, so fallback paths never crowd out others.
        if hint: self.hint = hint


_SEPARATORS = re.compile(r'[\s\-\u2010-\u2015\u2212.()]')


def phone_digits(value):
    """Digits of an international number, or None and the reviewed hint of the problem."""
    if not isinstance(value, str) or len(value) > 64: return None, None
    text = _SEPARATORS.sub('', value)
    if text.startswith('+'): text, international = text[1:], True
    elif text.startswith('00'): text, international = text[2:], True
    else: international = False
    if not re.fullmatch(r'[0-9]+', text, re.ASCII): return None, None
    if text.startswith('0'): return None, None if international else 'country_code_required'
    return (text, None) if 7 <= len(text) <= 15 else (None, None)


def chat_link_key(platform, value):
    """The normalized link key (Telegram +CODE or lowercase @name; WhatsApp CODE), or None. No URL is fetched."""
    if not isinstance(value, str) or len(value) > 128: return None
    if platform == 'telegram':
        code = re.fullmatch(r'https://t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]{8,64})', value, re.ASCII)
        if code: return '+' + code.group(1)
        name = re.fullmatch(r'(?:https://t\.me/|@)([A-Za-z][A-Za-z0-9_]{4,31})', value, re.ASCII)
        return '@' + name.group(1).lower() if name else None
    code = re.fullmatch(r'(?:https://chat\.whatsapp\.com/)?([A-Za-z0-9]{8,64})', value, re.ASCII)
    return code.group(1) if code else None


def telegram_username(value):
    """The lowercase Telegram username of @name, name or https://t.me/name (4-32 letters, digits or _, starting
    with a letter), or None. No URL is fetched."""
    if not isinstance(value, str) or len(value) > 64: return None
    name = re.fullmatch(r'(?:https://t\.me/|@)?([A-Za-z][A-Za-z0-9_]{3,31})', value, re.ASCII)
    return name.group(1).lower() if name else None


def _modes(platform):
    return ['document', 'photo', 'video', 'audio', 'voice'] + (['video_note'] if platform == 'telegram' else ['sticker'])


def parameter_format(platform, kind):
    """Reviewed format text for identifier and structured parameter types."""
    if kind == 'contact_id':
        return ('Telegram user ID as a decimal string of a positive 64-bit integer (1-19 digits, no leading zero), '
                'such as sender_id from search_people; '
                'not person_*, @username or a phone number' if platform == 'telegram' else
                'WhatsApp user JID digits@c.us or digits@lid, such as sender_id from search_people; '
                'not person_* or a bare phone number')
    return {'contact_ids': '1-20 unique items, each a ' + parameter_format(platform, 'contact_id'),
        'message_ids': ('1-20 unique archive message IDs (msg_ plus 32 lowercase hex characters) of other people\'s '
            'messages in this chat, from get_messages or search; own messages use delete_message'),
        'revisions': ('one integer of at least 1 per message_ids item, in the same order: that message\'s current '
            'archive revision, from get_messages or search'),
        'message_id': 'archive message ID msg_ plus 32 lowercase hex characters, from get_messages or search',
        'attachment_id': 'archive attachment ID att_ plus 32 lowercase hex characters, from message attachments or search_files',
        'upload_id': 'own upload ID up_ plus 32 lowercase hex characters, from prepare_file_upload',
        'sha256': '64 lowercase hex characters: the SHA-256 of the exact original',
        'phone': 'international number of 5-20 digits, the first 1-9, with an optional leading +, no spaces or punctuation',
        'phone_number': 'international number with its country code, such as +49 151 1234-5678 or 0049 (151) 12345678; '
            'spaces, dashes, dots and parentheses are ignored; 7-15 digits, no national trunk 0',
        'telegram_username': ('Telegram username of a person or a bot: @NAME, NAME or https://t.me/NAME (NAME 4-32 letters, '
            'digits or _, starting with a letter); not a channel or group'),
        'file_mode': 'one of ' + ', '.join(_modes(platform)),
        'message_format': 'one of plain, markdown, html, as send_message; markdown and html on Telegram only',
        'chat_link': ('https://t.me/+CODE, https://t.me/joinchat/CODE (CODE 8-64 letters, digits, _ or -), '
            'https://t.me/NAME or @NAME (NAME 5-32 letters, digits or _, starting with a letter); '
            'no query string or fragment' if platform == 'telegram' else
            'https://chat.whatsapp.com/CODE or bare CODE (8-64 letters or digits); no query string or fragment; '
            'WhatsApp channel links are not yet supported'),
        'slow_mode_seconds': 'one of ' + ', '.join(map(str, SLOW_MODE_SECONDS)) + ' seconds; 0 turns slow mode off',
        'poll_options': '2-10 unique non-blank strings of at most 100 UTF-16 code units',
        'poll_indices': 'up to 20 unique integers from 0 to %d (zero-based option positions)' % _poll_index_max(platform),
        'button_fp': '32 lowercase hex characters: the fp of this button from inspect_message_buttons of the same message',
        'operation_id': 'operation ID op_ plus 32 lowercase hex characters, from the earlier press receipt',
        'chat_types': '1-3 unique items of ' + ', '.join(LIVE_CHAT_TYPES),
        'search_filter': 'one of ' + ', '.join(LIVE_FILTERS),
        'timestamp': 'ISO 8601 date and time with a UTC offset, such as 2026-10-22T08:00:00Z; from_time is inclusive, '
            'to_time exclusive',
        'ban_until': ('RFC 3339 date and time with a UTC offset, such as 2026-10-22T08:00:00Z, 1 minute to 366 days '
            'ahead; exactly one of until or forever: true'),
        'schedule_time': 'RFC 3339 date and time with an offset, such as 2026-11-12T09:00:00+03:00, 60 s to 365 days '
            'ahead; Telegram holds the file in the owner\'s Scheduled messages until then',
        'story_audience': ('one of ' + ', '.join(STORY_AUDIENCES) + ': who can see the story; no default, the owner '
            'confirms it'),
        'scheduled_message_id': _scheduled.ID_FORMAT,
        'search_cursor': 'next_cursor of an earlier search_messages_live with the same account, chat_id and parameters',
        'label_ids': 'up to 20 unique label IDs of 1-64 letters, digits, _ or -, from get_labels'}.get(kind)


def _contact_query_problem(value):
    """ANYM-673: 1-64 characters after trim, no control character (tab, newline and C1 included), not only an @."""
    def fail(reason, expected): return [field_error('query', reason, expected)]
    if not isinstance(value, str): return fail('type', 'string')
    try: value.encode('utf-8')
    except UnicodeError: return fail('format', 'valid Unicode text')
    if any(unicodedata.category(c) == 'Cc' for c in value):
        return fail('pattern', 'no control characters')
    text = value.strip()
    if not normalize(text): return fail('blank', 'non-blank text')
    if len(text) > 64: return fail('max_length', 'at most 64 characters after trimming')
    return None


def _problem(platform, descriptor, value, field):
    """First failing check for one parameter as a field error, or None when valid."""
    kind = descriptor['type']
    def fail(reason, expected=None, allowed=None, path=field):
        return [field_error(path, reason, expected, allowed)]
    if kind == 'string':
        if not isinstance(value, str): return fail('type', 'string')
        try: size = len(value.encode('utf-16-le')) // 2
        except UnicodeError: return fail('format', 'valid Unicode text')
        if size > descriptor['maximum']:
            return fail('max_length', 'at most %d UTF-16 code units; most emoji count as 2' % descriptor['maximum'])
        if any(ord(c) < 32 and c not in '\n\r\t' or ord(c) == 127 for c in value):
            return fail('pattern', 'no control characters except newline, carriage return and tab')
        if descriptor.get('nonempty') and not value.strip(): return fail('blank', 'non-blank text')
        return None
    if kind in ('integer', 'number'):
        if kind == 'integer' and type(value) is not int: return fail('type', 'integer')
        # An int is always finite; math.isfinite would overflow on a huge one.
        if kind == 'number' and (type(value) not in (int, float) or type(value) is float and not math.isfinite(value)):
            return fail('type', 'finite number')
        if value < descriptor['minimum']: return fail('minimum', 'at least %s' % descriptor['minimum'])
        if value > descriptor['maximum']: return fail('maximum', 'at most %s' % descriptor['maximum'])
        return None
    if kind == 'boolean':
        return None if type(value) is bool else fail('type', 'boolean')
    if kind == 'phone_number':
        if not isinstance(value, str): return fail('type', 'string')
        return None if phone_digits(value)[0] else fail('format', parameter_format(platform, kind))
    if kind == 'telegram_username':
        if not isinstance(value, str): return fail('type', 'string')
        return None if telegram_username(value) else fail('format', parameter_format(platform, kind))
    if kind == 'chat_link':
        if not isinstance(value, str): return fail('type', 'string')
        if chat_link_key(platform, value): return None
        if platform == 'whatsapp' and re.match(r'https://(www\.)?whatsapp\.com/channel/', value):
            return fail('format', 'WhatsApp channel links are not yet supported; ' + parameter_format(platform, kind))
        return fail('format', parameter_format(platform, kind))
    if kind == 'slow_mode_seconds':
        if type(value) is not int: return fail('type', 'integer')
        return None if value in SLOW_MODE_SECONDS else fail('enum', allowed=SLOW_MODE_SECONDS)
    if kind == 'file_mode':
        if not isinstance(value, str): return fail('type', 'string')
        return None if value in _modes(platform) else fail('enum', allowed=_modes(platform))
    if kind == 'message_format':
        if not isinstance(value, str): return fail('type', 'string')
        return None if value in MESSAGE_FORMATS else fail('enum', allowed=list(MESSAGE_FORMATS))
    pattern = {'upload_id': r'up_[a-f0-9]{32}', 'attachment_id': r'att_[a-f0-9]{32}', 'message_id': r'msg_[a-f0-9]{32}',
        'sha256': r'[a-f0-9]{64}', 'phone': r'\+?[1-9][0-9]{4,19}', 'button_fp': r'[a-f0-9]{32}',
        'operation_id': r'op_[a-f0-9]{32}', 'scheduled_message_id': _scheduled.SCHEDULED_ID.pattern,
        'contact_id': r'[1-9][0-9]{0,18}' if platform == 'telegram' else r'[0-9]{1,30}@(c\.us|lid)'}.get(kind)
    if pattern:
        if not isinstance(value, str): return fail('type', 'string')
        if not re.fullmatch(pattern, value) or kind == 'contact_id' and platform == 'telegram' and int(value) >= 2**63 or (
                kind == 'scheduled_message_id' and int(value) > 2**31 - 1):
            return fail('format', parameter_format(platform, kind))
        return None
    if kind in ('contact_ids', 'poll_options', 'poll_indices', 'label_ids', 'message_ids', 'revisions'):
        if not isinstance(value, list): return fail('type', 'array')
        maximum = 10 if kind == 'poll_options' else 20
        if len(value) > maximum: return fail('max_items', 'at most %d items' % maximum)
        minimum = 2 if kind == 'poll_options' else 1 if kind in ('contact_ids', 'message_ids', 'revisions') else 0
        if len(value) < minimum: return fail('min_items', 'at least %d item%s' % (minimum, 's' * (minimum > 1)))
        item = {'poll_options': _field('string', maximum=100, nonempty=True), 'contact_ids': _field('contact_id'),
                'poll_indices': _field('integer', minimum=0, maximum=_poll_index_max(platform)), 'label_ids': _field('label_id'),
                'message_ids': _field('message_id'), 'revisions': _field('integer', minimum=1, maximum=2147483647)}[kind]
        errors = [e for i, x in enumerate(value) for e in (_problem(platform, item, x, '%s/%d' % (field, i)) or ())]
        if errors: return errors
        if kind == 'revisions': return None  # one per message: equal revisions are expected
        repeated = next((i for i, x in enumerate(value) if x in value[:i]), None)
        # ANYM-934: a repeated message ID is named by its position, so the agent drops exactly that item.
        if repeated is not None and kind == 'message_ids':
            return fail('unique', 'no duplicate items', path='%s/%d' % (field, repeated))
        return None if repeated is None else fail('unique', 'no duplicate items')
    if kind == 'chat_types':
        if not isinstance(value, list): return fail('type', 'array')
        if not 1 <= len(value) <= 3: return fail('min_items' if not value else 'max_items', parameter_format(platform, kind))
        if any(item not in LIVE_CHAT_TYPES for item in value): return fail('enum', allowed=list(LIVE_CHAT_TYPES))
        return None if len(set(value)) == len(value) else fail('unique', 'no duplicate items')
    if kind == 'story_audience':
        if not isinstance(value, str): return fail('type', 'string')
        return None if value in STORY_AUDIENCES else fail('enum', allowed=list(STORY_AUDIENCES))
    if kind == 'search_filter':
        if not isinstance(value, str): return fail('type', 'string')
        return None if value in LIVE_FILTERS else fail('enum', allowed=list(LIVE_FILTERS))
    if kind == 'schedule_time':  # ANYM-464: the format here; the range only for a new operation (commands.enqueue).
        from .scheduled_send import parse
        if not isinstance(value, str): return fail('type', 'string')
        try: parse(value)
        except Exception: return fail('format', parameter_format(platform, kind))
        return None
    if kind in ('timestamp', 'ban_until'):
        if not isinstance(value, str): return fail('type', 'string')
        return None if timestamp(value) else fail('format', parameter_format(platform, kind))
    if kind == 'search_cursor':
        if not isinstance(value, str): return fail('type', 'string')
        return None if re.fullmatch(r'[A-Za-z0-9_-]{8,512}', value) else fail('format', parameter_format(platform, kind))
    if kind == 'label_id':
        if not isinstance(value, str): return fail('type', 'string')
        return None if re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', value) else fail('format', parameter_format(platform, 'label_ids'))
    return fail('type')


def _schedule_time(value):
    from .scheduled_send import normalized
    return normalized(value)


def timestamp(value):
    """Normalized UTC text of an ISO 8601 time with an offset, or None."""
    if not isinstance(value, str) or len(value) > 40: return None
    try: parsed = datetime.fromisoformat(value.replace('Z', '+00:00') if value.endswith('Z') else value)
    except ValueError: return None
    if parsed.tzinfo is None or not 2000 <= parsed.year <= 2100: return None
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def ban_window(until, now=None):
    """None when a ban end lies 1 minute to 366 days after now, else 'minimum' or 'maximum'."""
    left = (datetime.fromisoformat(until.replace('Z', '+00:00')) - (now or datetime.now(timezone.utc))).total_seconds()
    return 'minimum' if left < BAN_MIN_S else 'maximum' if left > BAN_MAX_DAYS * 86400 else None


def _check_ban(output):
    """ANYM-935: exactly one of until or forever: true; message_ids and expected_revisions together, one each."""
    if output.get('forever') is False:
        raise ParameterError(field_error('forever', 'enum', 'true, or until instead', [True]))
    if ('until' in output) == ('forever' in output):
        raise ParameterError(field_error('forever' if 'until' in output else 'until',
                                         'unique' if 'until' in output else 'required', 'exactly one of until or forever: true'))
    if 'until' in output and (reason := ban_window(output['until'])):
        raise ParameterError(field_error('until', reason, parameter_format('telegram', 'ban_until')))
    if ('message_ids' in output) != ('expected_revisions' in output):
        missing = 'expected_revisions' if 'message_ids' in output else 'message_ids'
        raise ParameterError(field_error(missing, 'required', parameter_format('telegram',
                                         'revisions' if missing == 'expected_revisions' else 'message_ids')))
    if 'message_ids' in output and len(output['expected_revisions']) != len(output['message_ids']):
        short = len(output['expected_revisions']) < len(output['message_ids'])
        raise ParameterError(field_error('expected_revisions', 'min_items' if short else 'max_items',
                                         'one revision per message_ids item'))


def live_cursor_binding(account, chat_id, parameters):
    """The account, operation, chat and every other normalized field a live-search cursor was issued for.

    The collector keeps it next to the cursor's position, so a caller cannot rewrite it."""
    fields = {k: v for k, v in parameters.items() if k != 'cursor'}
    return json.dumps([account, LIVE_SEARCH, chat_id or '', fields], sort_keys=True, ensure_ascii=False)


def validate_operation(platform, operation, parameters, *, provider=None, card_recipient=False):
    spec = operation_spec(operation, platform)
    # ANYM-934: WhatsApp has no moderation of other people's messages here; named, not a generic unsupported.
    if operation == MODERATION and platform != 'telegram': raise ValueError('moderation_unsupported')
    if operation in BAN_FAMILY and platform != 'telegram': raise ValueError('ban_unsupported')  # ANYM-935
    if not _supported(platform, operation, spec, provider): raise ValueError('unsupported_operation')
    if parameters is None: parameters = {}
    if not isinstance(parameters, dict): raise ParameterError(field_error('parameters', 'type', 'object'))
    from .silent_send import operation_parameters
    fields, parameters = _fields(platform, operation, spec), operation_parameters(operation, parameters)
    if operation == 'send_file' and 'schedule_at' not in fields and 'schedule_at' in parameters:
        # ANYM-464: WhatsApp has no scheduled send; named, never an unknown field. Nothing is queued.
        raise ParameterError(field_error('schedule_at', 'enum', 'omitted: WhatsApp has no scheduled send', [None]),
                             code='schedule_unsupported')
    if operation == 'send_file' and 'silent' not in fields and 'silent' in parameters:
        # ANYM-927: WhatsApp has no send without a notification sound; named, never an unknown field.
        raise ParameterError(field_error('silent', 'enum', 'false: WhatsApp has no silent send', [False]),
                             code='silent_unsupported')
    if card_recipient and operation == 'open_chat_by_username' and 'contact_message_id' in parameters:
        if 'username' in parameters:
            raise ParameterError(field_error('username', 'format', 'exactly one of username and contact_message_id'))
        fields = {'contact_message_id': _field('message_id', required=True), 'create': fields['create']}
    output, errors = {}, []
    try:
        for name, descriptor in fields.items():
            if name not in parameters:
                if descriptor['required']:
                    errors.append(field_error(name, 'required', parameter_format(platform, descriptor['type'])))
                    continue
                if descriptor['default'] is None: continue
                value = deepcopy(descriptor['default'])
            else: value = parameters[name]
            if (operation, name) == ('edit_message', 'text') and parameters.get('format') in ('markdown', 'html'):
                # ANYM-755: markup source has the send path's allowance; the renderer bounds the rendered text.
                from .formatting import MAX_SOURCE_UNITS
                descriptor = {**descriptor, 'maximum': MAX_SOURCE_UNITS}
            problem = _contact_query_problem(value) if (operation, name) == ('list_contacts', 'query') else _problem(platform, descriptor, value, name)
            if problem: errors.extend(problem)
            else: output[name] = (value.strip() if (operation, name) == ('list_contacts', 'query') else phone_digits(value)[0] if descriptor['type'] == 'phone_number' else
                chat_link_key(platform, value) if descriptor['type'] == 'chat_link' else
                telegram_username(value) if descriptor['type'] == 'telegram_username' else
                timestamp(value) if descriptor['type'] in ('timestamp', 'ban_until') else
                _schedule_time(value) if descriptor['type'] == 'schedule_time' else value)
        # Only a bounded identifier name is returned; the submitted value never is.
        allowed = 'only ' + ', '.join(fields) if fields else 'no parameters'
        for name in parameters:
            if name not in fields:
                errors.append(field_error(name if FIELD_NAME.fullmatch(str(name)) else 'parameters', 'unknown_field', allowed))
    except (UnicodeError, TypeError, OverflowError):
        raise ParameterError(field_error('parameters', 'type', 'JSON object of documented parameters')) from None
    if errors and operation == 'open_chat_by_phone' and any(e['field'] == 'phone' for e in errors):
        raise ParameterError(*errors, code='invalid_phone', hint=phone_digits(parameters.get('phone'))[1])
    if errors and operation == 'open_chat_by_username' and any(e['field'] == 'username' for e in errors):
        raise ParameterError(*errors, code='invalid_username')
    if errors: raise ParameterError(*errors)
    if operation == 'edit_message':
        # ANYM-755: a default given explicitly is the plain edit of before, with the same stored parameters.
        for name, default in EDIT_DEFAULTS.items():
            if output.get(name, default) == default and type(output.get(name, default)) is type(default):
                output.pop(name, None)
    if operation == BAN: _check_ban(output)
    if operation == MODERATION and len(output['expected_revisions']) != len(output['message_ids']):
        short = len(output['expected_revisions']) < len(output['message_ids'])
        raise ParameterError(field_error('expected_revisions', 'min_items' if short else 'max_items',
                                         'one revision per message_ids item'))
    if operation == 'update_profile' and not output:
        raise ParameterError(field_error('parameters', 'required', 'at least one of ' + ', '.join(fields)))
    if operation in ('send_file', POST_STORY) and (('attachment_id' in output)+('upload_id' in output)!=1):
        raise ParameterError(field_error('upload_id' if 'upload_id' in output else 'attachment_id',
            'unique' if 'upload_id' in output else 'required', 'exactly one of attachment_id or upload_id'))
    if operation == LIVE_SEARCH and 'from_time' in output and 'to_time' in output and (
            datetime.fromisoformat(output['from_time']) >= datetime.fromisoformat(output['to_time'])):
        raise ParameterError(field_error('to_time', 'minimum', 'later than from_time'))
    if operation == HISTORY and platform == 'telegram':
        anchors = [k for k in ('before_message', 'around_message') if k in output]
        anchors += ['from_time'] if 'from_time' in output or 'to_time' in output else []
        if len(anchors) > 1:
            raise ParameterError(field_error(anchors[1], 'unique',
                'at most one of before_message, around_message or from_time/to_time'))
        if 'from_time' in output and 'to_time' in output and (
                datetime.fromisoformat(output['from_time']) >= datetime.fromisoformat(output['to_time'])):
            raise ParameterError(field_error('to_time', 'minimum', 'later than from_time'))
    return output

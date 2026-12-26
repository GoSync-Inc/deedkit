"""Limits on first messages to new WhatsApp people, so an agent cannot start a mass mailing by accident (SENDING.md).

First messages the owner sends from the phone count too: WhatsApp sees one account.
"""
import os
import re

from .conversation import visible_sql
from .store import APIError

SETTING='MESSAGING_NEW_CHAT_LIMITS'
UNITS={'m':60,'h':3600,'d':86400}
DAY=86400  # The longest window; FIRST_CONTACTS reads no older contact.
# Operations that put a message into the target chat. Text and menu answers pass outgoing.admit instead.
MESSAGE_OPERATIONS=('send_file','forward_message','send_poll','send_contact','send_location')

# How each person's conversation began: one row per person, by the verified phone number that joins their phone and
# LID chats (a conflicting pair joins nothing, WHATSAPP_IDENTITIES.md). `target` marks the person being written to.
# The archive is read one first message per chat, a deleted one included; at the same second the incoming one is
# first. A send takes its turn when its attempt began, so a quick answer cannot hide it, and holds its place from its
# end, or from now while it is on its way; a refused, cancelled or expired one leaves no trace.
FIRST_CONTACTS=f"""WITH links AS MATERIALIZED (
    SELECT lid,pn FROM (SELECT lid,pn,count(*) OVER (PARTITION BY lid) AS pns,count(*) OVER (PARTITION BY pn) AS lids
        FROM (SELECT DISTINCT lid,pn FROM whatsapp_identity_observations WHERE account=%(account)s) pairs) counted
    WHERE pns=1 AND lids=1
), people AS MATERIALIZED (
    SELECT c.id,coalesce(l.pn,x.jid) AS person FROM chats c
    CROSS JOIN LATERAL (SELECT regexp_replace(c.provider_chat,':[0-9]+@','@') AS jid) x
    LEFT JOIN links l ON l.lid=x.jid
    WHERE c.account=%(account)s AND c.provider_chat!~'@(g[.]us|newsletter|broadcast)$'
), sends AS (
    SELECT chat,status,started_at,finished_at,expires_at FROM outgoing_messages
    WHERE account=%(account)s AND coalesce(finished_at,statement_timestamp())>statement_timestamp()-interval '1 day'
    UNION ALL
    SELECT chat,status,started_at,finished_at,expires_at FROM messenger_commands
    WHERE account=%(account)s AND coalesce(finished_at,statement_timestamp())>statement_timestamp()-interval '1 day'
        AND operation=ANY(%(operations)s)
), evidence AS (
    SELECT p.person,f.direction,f.sent_at AS began,f.sent_at AS at FROM people p CROSS JOIN LATERAL (
        SELECT m.direction,m.sent_at FROM messages m LEFT JOIN message_metadata md ON md.message=m.id
        WHERE m.account=%(account)s AND m.chat=p.id AND {visible_sql()}
        ORDER BY m.sent_at,m.direction='outgoing' LIMIT 1) f
    UNION ALL
    SELECT p.person,'outgoing',coalesce(s.started_at,s.finished_at,statement_timestamp()),
        coalesce(s.finished_at,statement_timestamp())
    FROM sends s JOIN people p ON p.id=s.chat
    WHERE s.status IN ('dispatching','unknown','sent','succeeded') OR s.status='queued' AND s.expires_at>statement_timestamp()
), firsts AS (
    SELECT DISTINCT ON (person) person,direction,at FROM evidence ORDER BY person,began,direction='outgoing'
), target AS (SELECT person FROM people WHERE id=%(chat)s)
SELECT f.person=t.person AS target,f.direction,extract(epoch FROM statement_timestamp()-f.at)::float8 AS age
FROM firsts f CROSS JOIN target t
WHERE f.person=t.person OR f.direction='outgoing' AND f.at>statement_timestamp()-interval '1 day'
ORDER BY age"""


def configured():
    """The limits as (people, seconds) pairs; a malformed value is refused, never ignored."""
    value=os.environ.get(SETTING,'').strip()
    if not value:return ()
    limits=[]
    for part in value.split(','):
        match=re.fullmatch(r'([1-9][0-9]{0,3})/([1-9][0-9]{0,3})([mhd])',part.strip())
        seconds=int(match[2])*UNITS[match[3]] if match else 0
        if not match or seconds>DAY:raise ValueError('invalid_new_chat_limits')
        limits.append((int(match[1]),seconds))
    if len(limits)>8:raise ValueError('invalid_new_chat_limits')
    return tuple(limits)


def advertised():
    """The capabilities.limits entry; absent without a limit."""
    limits=configured()
    return {'whatsapp_new_people':[{'people':people,'seconds':seconds} for people,seconds in limits]} if limits else {}


def check(c,p,account,chat_id,platform):
    """Refuse a first message that would pass a limit; call it in the transaction that queues the send."""
    limits=configured()
    if not limits or platform!='whatsapp':return
    # Text and files queue under different locks; this one makes them share the count.
    c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('new-chats:'+account,))
    contacts=c.execute(FIRST_CONTACTS,{'account':account,'chat':chat_id,'operations':list(MESSAGE_OPERATIONS)}).fetchall()
    if any(row['target'] for row in contacts):return  # Someone already in contact; a group returns no rows at all.
    waits=[]
    for people,seconds in limits:
        ages=[row['age'] for row in contacts if row['age']<seconds]
        # A chat-scoped key learns the window only, not when the owner wrote to somebody outside its scope.
        if len(ages)>=people:waits.append(seconds if p['chat_ids'] is not None else seconds-ages[people-1])
    if not waits:return
    error=APIError('rate_limited',429)
    setattr(error,'resets_in_seconds',int(max(waits))+1)
    setattr(error,'hint','new_chat_limit: too many first messages to new WhatsApp people; replies in existing chats still '
        'work. Nothing was queued. Wait, or ask the owner; do not use another chat or tool to get around it.')
    raise error

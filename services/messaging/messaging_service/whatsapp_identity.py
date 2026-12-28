"""Account-local, provider-cache namespace observations; names are never proof."""
import re

from .envelope import utc,stable_id
from .policy import scope_filter

PROVENANCE='webjs_contact_cache_v1'
PROVENANCES=frozenset((PROVENANCE,'whatsmeow_message_alt_v1','whatsmeow_lid_store_v1'))


def personal_id(value):
    match=re.fullmatch(r'([0-9]{1,20})(?::[0-9]{1,5})?@(c\.us|lid)',value) if isinstance(value,str) else None
    return match[1]+'@'+match[2] if match else None


def observations(value,envelope):
    if not isinstance(value,list) or len(value)>2:raise ValueError('invalid_identity_observations')
    result=[]
    for item in value:
        if not isinstance(item,dict) or set(item)!={'identity_id','pn','lid','provenance','observed_at'}:
            raise ValueError('invalid_identity_observation')
        identity=personal_id(item['identity_id'])
        if envelope['platform']!='whatsapp' or item['identity_id'] not in (envelope['sender'],envelope['chat']):
            raise ValueError('identity_source_mismatch')
        if (not isinstance(item['pn'],str) or not isinstance(item['lid'],str) or
            personal_id(item['pn'])!=item['pn'] or not item['pn'].endswith('@c.us') or
            personal_id(item['lid'])!=item['lid'] or not item['lid'].endswith('@lid') or
            identity not in (item['pn'],item['lid']) or item['provenance'] not in PROVENANCES):
            raise ValueError('invalid_identity_observation')
        result.append({**item,'observed_at':utc(item['observed_at'])})
    return result


# The pair, then four range probes for another LID of the PN or another PN of the LID (index
# whatsapp_identity_pn/_lid): each stops at its first row, however often the pair itself repeats.
SAME_SENDER_SQL='''SELECT EXISTS(SELECT 1 FROM whatsapp_identity_observations
            WHERE account=%(account)s AND pn=%(pn)s AND lid=%(lid)s AND provenance=ANY(%(provenances)s)) AS linked,
        EXISTS(SELECT 1 FROM whatsapp_identity_observations WHERE account=%(account)s AND pn=%(pn)s AND lid<%(lid)s)
        OR EXISTS(SELECT 1 FROM whatsapp_identity_observations WHERE account=%(account)s AND pn=%(pn)s AND lid>%(lid)s)
        OR EXISTS(SELECT 1 FROM whatsapp_identity_observations WHERE account=%(account)s AND lid=%(lid)s AND pn<%(pn)s)
        OR EXISTS(SELECT 1 FROM whatsapp_identity_observations WHERE account=%(account)s AND lid=%(lid)s AND pn>%(pn)s)
        AS fenced'''


def store(c,account,mid,item):
    c.execute('''INSERT INTO whatsapp_identity_observations(account,source_message,identity_id,
        pn,lid,provenance,first_observed_at,observed_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(account,source_message,identity_id,pn,lid,provenance) DO UPDATE
        SET first_observed_at=least(whatsapp_identity_observations.first_observed_at,excluded.first_observed_at),
            observed_at=greatest(whatsapp_identity_observations.observed_at,excluded.observed_at)''',
        (account,mid,item['identity_id'],item['pn'],item['lid'],item['provenance'],item['observed_at'],item['observed_at']))


def fence(c,account,mid,captured):
    """Store each captured observation that links a PN or LID to another identity than the account
    already recorded, against message `mid`, so the account-wide ambiguity fence keeps it whatever the
    message's outcome (a conflict, a duplicate receipt, an alias re-read whose message keeps the
    retained sender). Only a contradiction is stored: it makes both pairs ambiguous, so it is never a
    usable link; a first pair waits for `record` as before. Called under ingest's account lock."""
    for item in captured or ():
        row=c.execute(SAME_SENDER_SQL,{'account':account,'pn':item['pn'],'lid':item['lid'],
            'provenances':sorted(PROVENANCES)}).fetchone()
        if row['fenced']:store(c,account,mid,item)


def same_sender(c,account,retained,candidate):
    """True when `retained` and `candidate` are one WhatsApp sender in its phone-number and LID forms:
    this account recorded the pair from an approved provenance, and no observation anywhere in the
    account (deleted sources included: the fence of visible_cte and resolve_alias, and what `fence`
    stored from captures) links either side to another. Account-local, network-free; each probe is
    one index range (`<`/`>` on the last key column), never a scan of a pair's repeats."""
    forms={personal_id(retained),personal_id(candidate)}
    pn=next((f for f in forms if f and f.endswith('@c.us')),None);lid=next((f for f in forms if f and f.endswith('@lid')),None)
    if len(forms)!=2 or not pn or not lid:return False
    row=c.execute(SAME_SENDER_SQL,{'account':account,'pn':pn,'lid':lid,'provenances':sorted(PROVENANCES)}).fetchone()
    return bool(row['linked'] and not row['fenced'])


def record(archive,envelope,values,lease):
    if not values:return
    with archive.store.pool.connection() as c:
        # Ingest reads these observations under the account lock (archive.ingest, same_sender):
        # a mapping commits before or after that read, never between its check and its outcome.
        c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('archive:'+envelope['account'],))
        archive.fence(c,envelope['account'],lease)
        mid=stable_id('msg',envelope['account'],envelope['chat'],envelope['provider_id'])
        # The independently committed message may have changed since this capture.
        row=c.execute('SELECT m.account,m.sender,m.deleted,ch.provider_chat FROM messages m '
            'JOIN chats ch ON ch.id=m.chat WHERE m.id=%s',(mid,)).fetchone()
        if not row or row['deleted'] or row['account']!=envelope['account']:return
        # A provider tombstone not yet applied to the row removes it too (archive.ingest's predicate).
        if c.execute('''SELECT 1 FROM provider_tombstones t WHERE t.account=%s AND t.provider_id=%s
                AND (t.provider_chat=%s OR (t.provider_chat='' AND EXISTS(SELECT 1 FROM collector_chats cc
                    WHERE cc.account=t.account AND cc.provider_chat=%s AND cc.peer_kind IN ('user','chat'))))''',
                (envelope['account'],envelope['provider_id'],envelope['chat'],envelope['chat'])).fetchone():return
        if envelope['sender'] and any(v['identity_id']==row['sender'] for v in values):
            # Verified namespace data can provide a directory entry even when the
            # provider has no display name. Do not replace a name observation.
            c.execute('''INSERT INTO sender_profiles(id,account,chat,sender,source_message,source_sent_at)
                SELECT %s,m.account,m.chat,m.sender,m.id,m.sent_at FROM messages m WHERE m.id=%s
                ON CONFLICT(account,chat,sender) DO NOTHING''',
                (stable_id('person',envelope['account'],stable_id('chat',envelope['account'],envelope['chat']),row['sender']),mid))
        for item in values:
            if item['identity_id'] in (row['sender'],row['provider_chat']):store(c,envelope['account'],mid,item)


def visible_cte(p,people=''):
    """Source message authorizes exposure. Conflicts anywhere in account block links.

    A deleted/restricted source cannot supply a phone number. A conflicting historic
    observation remains a safety fence; it is never replaced by the last writer.
    `people`: a CTE of sender profiles, to read only their links. An array, not a join: the planner cannot turn it
    into a comparison of every link with every profile.
    """
    where,args=scope_filter(p,'m')
    if people:where+=' AND messenger_whatsapp_personal_id(wi.identity_id)=ANY(ARRAY(SELECT DISTINCT messenger_whatsapp_personal_id(sender) FROM '+people+'))'
    # Reduce the authorized history once, before joining profiles. The same
    # sender can have thousands of observations across hundreds of groups.
    return '''latest_identity AS MATERIALIZED (
        SELECT DISTINCT ON (wi.account,m.chat,normalized_id)
          wi.account,m.chat,messenger_whatsapp_personal_id(wi.identity_id) AS normalized_id,
          wi.observed_at,wi.source_message,wi.pn,wi.lid,wi.provenance
        FROM whatsapp_identity_observations wi JOIN messages m ON m.id=wi.source_message
        JOIN chats ic ON ic.id=m.chat JOIN accounts ia ON ia.id=m.account
        WHERE wi.account=m.account AND ia.platform='whatsapp' AND NOT m.deleted
          AND (wi.identity_id=m.sender OR wi.identity_id=ic.provider_chat) AND '''+where+'''
        ORDER BY wi.account,m.chat,normalized_id,wi.observed_at DESC,wi.source_message,wi.pn,wi.lid
    ), numbered AS (
        SELECT latest_identity.*,row_number() OVER (PARTITION BY account,pn,lid) AS occurrence
        FROM latest_identity
    ), checked_identity AS MATERIALIZED (
        -- Check each pair once and share its verdict without a many-to-many scan
        -- of two materialized sets when the planner estimates only one identity.
        SELECT pair.*,bool_and(NOT EXISTS(SELECT 1 FROM whatsapp_identity_observations other
            WHERE other.account=pair.account AND
              ((other.pn=pair.pn AND other.lid<>pair.lid) OR (other.lid=pair.lid AND other.pn<>pair.pn))))
          FILTER (WHERE occurrence=1) OVER (PARTITION BY pair.account,pair.pn,pair.lid) AS verified
        FROM numbered pair
    )''',args


def people_join():
    return ''' LEFT JOIN (
        SELECT v.account,v.chat,v.normalized_id,jsonb_build_object('state',CASE WHEN v.verified THEN 'verified' ELSE 'conflict' END,
          'confidence','provider_cache_observation','historical_identity_verified',false,
          'pn',CASE WHEN v.verified THEN v.pn END,'lid',CASE WHEN v.verified THEN v.lid END,
          'provenance',v.provenance,'observed_at',v.observed_at,'source_message',v.source_message) AS metadata,
          CASE WHEN v.verified THEN lower(v.pn || ' ' || v.lid) ELSE '' END AS search_text
        FROM checked_identity v
        ) identity ON identity.account=sp.account AND identity.chat=sp.chat
          AND identity.normalized_id=messenger_whatsapp_personal_id(sp.sender) '''


def resolve_alias(c,p,account,provider_chat_id):
    """Return one visible original chat; never derive/replace an opaque message ID."""
    identity=personal_id(provider_chat_id)
    if not identity or account not in p['accounts']:return None
    source_where,source_args=scope_filter(p,'m')
    where,chat_args=scope_filter(p,'c',chat_column='id')
    # A common owner pair can have thousands of source observations across
    # groups. Deduplicate exact account/identity candidates before proving one
    # visible source and checking account-wide conflicts. Materialize normalized
    # target chats once, rather than per chat × evidence join combination.
    rows=c.execute('''WITH candidate_pairs AS MATERIALIZED (
        SELECT DISTINCT pn,lid FROM whatsapp_identity_observations
        WHERE account=%s AND (pn=%s OR lid=%s)
        ), verified_pairs AS MATERIALIZED (
        SELECT pair.pn,pair.lid FROM candidate_pairs pair
        WHERE NOT EXISTS(SELECT 1 FROM whatsapp_identity_observations other
            WHERE other.account=%s AND other.pn=pair.pn AND other.lid<>pair.lid)
          AND NOT EXISTS(SELECT 1 FROM whatsapp_identity_observations other
            WHERE other.account=%s AND other.lid=pair.lid AND other.pn<>pair.pn)
          AND EXISTS(SELECT 1 FROM whatsapp_identity_observations wi
            JOIN messages m ON m.id=wi.source_message
            JOIN chats ic ON ic.id=m.chat JOIN accounts ia ON ia.id=m.account
            WHERE wi.account=%s AND wi.pn=pair.pn AND wi.lid=pair.lid
              AND wi.account=m.account AND ia.platform='whatsapp' AND NOT m.deleted
              AND (wi.identity_id=m.sender OR wi.identity_id=ic.provider_chat) AND '''+source_where+''')
        ), visible_chats AS MATERIALIZED (
        SELECT c.id,c.account,c.title,c.provider_chat,a.platform,
            messenger_whatsapp_personal_id(c.provider_chat) AS normalized_id
        FROM chats c JOIN accounts a ON a.id=c.account
        WHERE c.account=%s AND a.platform='whatsapp' AND '''+where+''')
        SELECT DISTINCT c.id,c.account,c.title,c.provider_chat,c.platform
        FROM visible_chats c JOIN verified_pairs pair ON c.normalized_id IN (pair.pn,pair.lid)
        ORDER BY c.id LIMIT 2''',
        [account,identity,identity,account,account,account,*source_args,account,*chat_args]).fetchall()
    if len(rows)>1:
        from .store import APIError
        raise APIError('ambiguous_reference',409)
    return rows[0] if rows else None


def chat_links(c,p,accounts=None,*,lid_chats=None,chats=None,paired_only=False,profiled=False):
    """Verified visible PN links of the caller's private LID chats (ANYM-278).

    The same evidence as resolve_alias: no conflicting observation anywhere in the
    account and one visible, undeleted source. `pn_chat` is the peer's private
    phone-number chat when the caller can read it; stored IDs are never changed.
    `paired_only` keeps links with a readable PN chat; `lid_chats` limits the LID
    chats (a page), so the per-link source proof runs only where it is used.
    `chats` keeps the links touching those chats on either side (a page's
    candidates, ANYM-878): observations are read by their LID and PN only.
    Chats match by normalized ID (a device suffix is not another peer); two stored
    chats with one normalized ID are ambiguous and pair nothing; each still has its
    phone link. `profiled` keeps
    only evidence `search_people` shows: the observed identity is a visible sender
    profile of the source chat (people_join), so a recipient-only observation or a
    deleted profile source names no phone.
    """
    chat_where,chat_args=scope_filter(p,'c',chat_column='id')
    source_where,source_args=scope_filter(p,'m')
    profile=(" AND EXISTS(SELECT 1 FROM sender_profiles sp JOIN messages m ON m.id=sp.source_message"
        " WHERE sp.account=wi.account AND sp.chat=ic.id AND NOT m.deleted AND m.account=sp.account"
        " AND m.chat=sp.chat AND m.sender=sp.sender AND "+source_where+
        " AND messenger_whatsapp_personal_id(sp.sender)=messenger_whatsapp_personal_id(wi.identity_id))" if profiled else '')
    extra=' AND c.account=ANY(%s)' if accounts is not None else ''
    page=' AND l.id=ANY(%s)' if lid_chats is not None else ''
    lid_side=('''SELECT DISTINCT l.id AS lid_chat,l.account,wi.pn,wi.lid,l.single FROM private_chats l
        JOIN whatsapp_identity_observations wi ON wi.account=l.account AND wi.lid=l.normalized_id
        WHERE right(l.normalized_id,4)='@lid\''''+(' AND l.id=ANY(%s)' if chats is not None else page))
    # A page's PN chat reaches its LID chat through the PN index; no other identity is read.
    pn_side=''' UNION SELECT l.id,l.account,wi.pn,wi.lid,l.single FROM private_chats pc
        JOIN whatsapp_identity_observations wi ON wi.account=pc.account AND wi.pn=pc.normalized_id
        JOIN private_chats l ON l.account=wi.account AND l.normalized_id=wi.lid
        WHERE pc.id=ANY(%s) AND right(pc.normalized_id,5)='@c.us\'''' if chats is not None else ''
    # The PN chat is found by one sort over both sides, not a join: the planner expects one row from these
    # sets and compared every pair (1.4 s for 2,000 chats).
    return c.execute('''WITH private_chats AS MATERIALIZED (
        SELECT id,account,normalized_id,count(*) OVER (PARTITION BY account,normalized_id)=1 AS single FROM (
        SELECT c.id,c.account,messenger_whatsapp_personal_id(c.provider_chat) AS normalized_id
        FROM chats c JOIN accounts a ON a.id=c.account
        WHERE a.platform='whatsapp' AND c.chat_type='private' AND (right(c.provider_chat,4)='@lid' OR
            right(c.provider_chat,5)='@c.us') AND '''+chat_where+extra+''') private
        ), candidate AS MATERIALIZED ('''+lid_side+pn_side+'''
        ), paired AS MATERIALIZED (
        SELECT lid_chat,account,pn,lid,CASE WHEN single THEN own_chat END AS pn_chat FROM (
            SELECT *,max(chat) OVER (PARTITION BY account,pn) AS own_chat FROM (
                SELECT lid_chat,account,pn,lid,single,NULL AS chat FROM candidate
                UNION ALL SELECT NULL,account,normalized_id,NULL,NULL,id FROM private_chats
                WHERE single AND normalized_id IS NOT NULL) side) both_sides WHERE lid_chat IS NOT NULL
        ), verified AS MATERIALIZED (
        SELECT pair.* FROM paired pair
        WHERE NOT EXISTS(SELECT 1 FROM whatsapp_identity_observations other
            WHERE other.account=pair.account AND other.pn=pair.pn AND other.lid<>pair.lid)
          AND NOT EXISTS(SELECT 1 FROM whatsapp_identity_observations other
            WHERE other.account=pair.account AND other.lid=pair.lid AND other.pn<>pair.pn)'''+(
            ' AND pair.pn_chat IS NOT NULL' if paired_only else '')+'''
        ), sourced AS MATERIALIZED (
        SELECT v.*,(SELECT wi.provenance FROM whatsapp_identity_observations wi
            JOIN messages m ON m.id=wi.source_message JOIN chats ic ON ic.id=m.chat
            WHERE wi.account=v.account AND wi.pn=v.pn AND wi.lid=v.lid AND m.account=wi.account AND NOT m.deleted
              AND (wi.identity_id=m.sender OR wi.identity_id=ic.provider_chat) AND '''+source_where+profile+'''
            ORDER BY wi.observed_at DESC,wi.source_message LIMIT 1) AS provenance
        FROM verified v)
        SELECT lid_chat,lid,pn,provenance,pn_chat FROM sourced
        WHERE provenance IS NOT NULL ORDER BY lid_chat''',
        [*chat_args,*([accounts] if accounts is not None else []),
         *([chats,chats] if chats is not None else [lid_chats] if lid_chats is not None else []),
         *source_args,*(source_args if profiled else [])]).fetchall()

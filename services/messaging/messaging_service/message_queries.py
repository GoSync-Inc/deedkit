"""Scoped message queries and presentation, separate from authentication/ACK."""
from __future__ import annotations

import re

from .chat_queries import CHAT_TYPES, title_sql  # noqa: F401  (CHAT_TYPES stays importable from here)
from .chat_titles import retitle
from .field_errors import cursor_refusal, date_range_refusal
from .policy import scope_filter, targets
from .sender_names import resolve
from .search_query import (compile_query, coverage, cursor_binding, decode_cursor,
    encode_cursor, filter_values, fingerprint, output_options, position_date, position_text, shape_messages, valid_text)


JOINS = '''JOIN chats ch ON ch.id=m.chat AND ch.account=m.account
    LEFT JOIN sender_profiles sp ON sp.account=m.account AND sp.chat=m.chat AND sp.sender=m.sender
      AND EXISTS(SELECT 1 FROM messages source WHERE source.id=sp.source_message
        AND source.account=m.account AND source.chat=m.chat AND source.sender=m.sender AND NOT source.deleted)
    LEFT JOIN message_revisions mr ON mr.message=m.id AND mr.revision=m.revision
    LEFT JOIN message_metadata mm ON mm.message=m.id AND mm.revision=m.revision'''
# A forwarded message stored before origin capture reports not_captured, never a guess.
FORWARD = '''CASE WHEN coalesce(mm.metadata,mr.snapshot->'metadata')->'forwarded'='true'::jsonb
      THEN CASE WHEN jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'forward_origin')='object'
        THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'forward_origin'
        ELSE '{"kind":"not_captured"}'::jsonb END END AS forward_origin,
    CASE WHEN coalesce(mm.metadata,mr.snapshot->'metadata')->'forwarded'='true'::jsonb
      THEN 'forwarded_by_sender'::text END AS authorship'''
META = '''nullif(sp.display_name,'') AS sender_name,nullif(sp.username,'') AS username,
    '''+title_sql('ch')+''' AS chat_title,ch.chat_type,ch.provider_chat AS provider_chat_id,m.provider_id,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'reply_to_provider_id' AS reply_to_provider_id,
    CASE WHEN jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'forwarded')='boolean'
      THEN (coalesce(mm.metadata,mr.snapshot->'metadata')->>'forwarded')::boolean END AS forwarded,
    '''+FORWARD+''',
    CASE WHEN jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'mentions_owner')='boolean'
      THEN (coalesce(mm.metadata,mr.snapshot->'metadata')->>'mentions_owner')::boolean END AS mentions_owner,
    CASE WHEN jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'reply_to_owner')='boolean'
      THEN (coalesce(mm.metadata,mr.snapshot->'metadata')->>'reply_to_owner')::boolean END AS reply_to_owner,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'media_kind' AS media_kind,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'sender_identity_basis' AS sender_identity_basis,
    coalesce(mm.metadata,mr.snapshot->'metadata')->'is_service'='true'::jsonb AS is_service,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind' AS message_kind,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='call'
        AND coalesce(mm.metadata,mr.snapshot->'metadata')->'call'->>'outcome' IN ('answered','rejected','missed','unknown')
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'call'->>'outcome' END AS call_outcome,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'provider_message_type' AS provider_message_type,
    coalesce(mm.metadata,mr.snapshot->'metadata')->>'timestamp_resolution' AS timestamp_resolution,
    CASE WHEN jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'media_duration_seconds')='number'
      THEN (coalesce(mm.metadata,mr.snapshot->'metadata')->>'media_duration_seconds')::double precision END AS media_duration_seconds,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='contact'
        AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'contact')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'contact' END AS contact,
    CASE WHEN NOT m.deleted AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'buttons')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'buttons' END AS buttons,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='poll'
        AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'poll')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'poll' END AS poll,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='location'
        AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'location')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'location' END AS location,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='event'
        AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'event')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'event' END AS event,
    CASE WHEN NOT m.deleted AND coalesce(mm.metadata,mr.snapshot->'metadata')->>'message_kind'='event'
        AND jsonb_typeof(coalesce(mm.metadata,mr.snapshot->'metadata')->'event_responses')='object'
      THEN coalesce(mm.metadata,mr.snapshot->'metadata')->'event_responses' END AS event_responses,
    (SELECT platform FROM accounts WHERE id=m.account) AS platform,
    (SELECT observed_at FROM message_revisions WHERE message=m.id AND revision=1) AS first_observed_at,
    'archive_revision_observation'::text AS first_observed_at_basis'''
BASE = 'm.id,m.account,m.chat,m.sender,m.body,m.sent_at,m.revision,m.direction'
def contact_match(plan):
    """ANYM-529: a shared contact matches by name under the query mode, or by phone digits: equal or a
    suffix of at least 6 digits. Takes three parameters, each contact_digits(query)."""
    names=plan.text_predicate("coalesce(ct->>'name','')||' '||coalesce(ct->>'vcard_name','')")
    return '''EXISTS(SELECT 1 FROM jsonb_array_elements(x.metadata->'contact'->'contacts') ct
    WHERE '''+names+''' OR (%s::text[] IS NOT NULL AND EXISTS(SELECT 1 FROM jsonb_array_elements(ct->'phones') ph
        WHERE regexp_replace(ph->>'number','[^0-9]','','g') LIKE ANY(%s::text[]) OR ph->>'whatsapp_id' LIKE ANY(%s::text[]))))'''


def contact_digits(query):
    """Suffix patterns of a phone-like query: its digits as typed, and also without leading zeros
    (00 prefix, local trunk 0). Only candidates of at least 6 digits; None when none is left."""
    if not re.fullmatch(r'[0-9+()\-.\s]+',query):return None
    digits=re.sub(r'[^0-9]','',query)
    return ['%'+d for d in dict.fromkeys((digits,digits.lstrip('0'))) if len(d)>=6] or None

# ANYM-273: forwarded copies group only by the provider-stated origin, never by text alone. Keys:
# p = origin chat and message ID, u = origin sender, second and text hash (one sender can post two
# messages in one second). Platform, not account: one message
# received by two owner accounts of one platform is one group.
# Times compare as UTC text to the second (envelope.utc stores them so); no cast can fail.
COPIES_LISTED = 20
FORWARD_KEY = '''CASE WHEN md.v->'forwarded'='true'::jsonb AND jsonb_typeof(md.v->'forward_origin')='object'
      AND md.v->'forward_origin'->>'kind' IN ('user','chat','channel','newsletter') THEN
      CASE WHEN nullif(md.v->'forward_origin'->>'chat_id','') IS NOT NULL AND nullif(md.v->'forward_origin'->>'provider_message_id','') IS NOT NULL
        THEN a.platform||'|p|'||(md.v->'forward_origin'->>'chat_id')||'|'||(md.v->'forward_origin'->>'provider_message_id')
      WHEN md.v->'forward_origin'->>'kind'='user' AND nullif(md.v->'forward_origin'->>'sender_id','') IS NOT NULL
          AND length(md.v->'forward_origin'->>'sent_at')>=19
        THEN a.platform||'|u|'||(md.v->'forward_origin'->>'sender_id')||'|'||left(md.v->'forward_origin'->>'sent_at',19)||'|'||md5(m.body)
      END END'''


def collapse_ctes(position):
    """Groups over every match before the cursor cut, so a page never repeats or skips a group.

    One row per group shows the archived original (the earliest one per key) or else the earliest
    copy. The group sits, and its cursor anchors, where its first member in the page order sits
    (position), so a fresh forward of an old original is not pushed back by the original's date.
    Members are matches only, so they already passed the caller's scope and the search filters.
    """
    # Use the matched revision, including restored records. Only forwards of a
    # known origin can form groups. Keep unrelated hits out of the windows.
    # A match that already read its metadata says whether it is a forward (NULL: not read), so the
    # metadata of tens of thousands of ordinary matches is not looked up a second time.
    return ['''forwarded AS MATERIALIZED (
          SELECT x.*,coalesce(mm.metadata,(SELECT snapshot->'metadata' FROM message_revisions
            WHERE message=x.id AND revision=x.revision)) AS v
          FROM matches x LEFT JOIN message_metadata mm ON mm.message=x.id AND mm.revision=x.revision
          WHERE x.forwarded IS NOT FALSE AND coalesce(mm.metadata,(SELECT snapshot->'metadata' FROM message_revisions
            WHERE message=x.id AND revision=x.revision))->'forwarded'='true'::jsonb)''',
        '''copies AS MATERIALIZED (SELECT md.id,md.sent_at,md.revision,md.source_order,md.score,
            m.chat AS member_chat,m.sender AS member_sender,'''+FORWARD_KEY+''' AS gkey FROM forwarded md
          JOIN messages m ON m.id=md.id JOIN accounts a ON a.id=m.account)''',
        '''forward_keys AS MATERIALIZED (SELECT DISTINCT gkey FROM copies WHERE gkey IS NOT NULL)''',
        '''originals AS MATERIALIZED (SELECT x.id,x.sent_at,x.revision,x.source_order,x.score,m.chat AS member_chat,m.sender AS member_sender,
          CASE WHEN a.platform||'|p|'||ch.provider_chat||'|'||m.provider_id IN (SELECT gkey FROM forward_keys)
              THEN a.platform||'|p|'||ch.provider_chat||'|'||m.provider_id
            WHEN m.sender<>'' AND EXISTS (SELECT FROM forward_keys WHERE split_part(gkey,'|',2)='u')
              THEN a.platform||'|u|'||m.sender||'|'||to_char(m.sent_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')||'|'||md5(m.body)
          END AS gkey FROM matches x JOIN messages m ON m.id=x.id
          JOIN chats ch ON ch.id=m.chat AND ch.account=m.account JOIN accounts a ON a.id=m.account
          WHERE EXISTS (SELECT FROM forward_keys) AND x.id NOT IN (SELECT id FROM copies))''',
        '''members AS MATERIALIZED (SELECT *,true AS is_forward FROM copies WHERE gkey IS NOT NULL
          UNION ALL (SELECT DISTINCT ON (gkey) *,false FROM originals
          WHERE gkey IN (SELECT gkey FROM forward_keys) ORDER BY gkey,sent_at,id))''',
        '''grouped AS MATERIALIZED (SELECT *,row_number() OVER (PARTITION BY gkey ORDER BY is_forward,sent_at,id) AS grank,
          row_number() OVER (PARTITION BY gkey ORDER BY '''+position+''') AS prank,
          first_value(id) OVER (PARTITION BY gkey ORDER BY is_forward,sent_at,id) AS shown,
          count(*) OVER (PARTITION BY gkey) AS group_size,max(sent_at) OVER (PARTITION BY gkey) AS latest_at FROM members)''',
        '''results AS NOT MATERIALIZED (SELECT id,sent_at,revision,source_order,score,gkey,
          shown,group_size AS copies_total,latest_at AS latest_copy_at FROM grouped WHERE prank=1
          UNION ALL SELECT id,sent_at,revision,source_order,score,NULL::text,NULL::text,NULL::bigint,NULL::timestamptz
          FROM matches x WHERE x.id NOT IN (SELECT id FROM members))''']


LISTED_CTE=('''listed AS MATERIALIZED (SELECT gkey,array_agg(id ORDER BY grank) AS copy_ids,
          array_agg(member_chat ORDER BY grank) AS copy_chats,array_agg(member_sender ORDER BY grank) AS copy_senders,
          array_agg(sent_at ORDER BY grank) AS copy_times FROM grouped
          WHERE grank BETWEEN 2 AND '''+str(COPIES_LISTED+1)+''' AND gkey IN (SELECT gkey FROM page WHERE copies_total>1) GROUP BY gkey)''')


def attach_copies(items):
    """Shown rows gain copies_total, latest_copy_at and up to COPIES_LISTED other members, earliest first."""
    for item in items:
        item.pop('gkey',None);total=item.pop('copies_total',None);latest=item.pop('latest_copy_at',None)
        listed=[item.pop(k,None) for k in ('copy_ids','copy_chats','copy_senders','copy_times')]
        if listed[0] and total and total>1:
            item['copies_total']=total;item['latest_copy_at']=latest
            item['copies']=[{'chat':chat,'message_id':mid,'sender':sender,'sent_at':at} for mid,chat,sender,at in zip(*listed)]
    return items


def forward_presence(rows):
    # Only a forwarded message carries an origin and the authorship marker, in every detail level.
    for row in rows:
        for key in ('forward_origin','authorship','call_outcome'):
            if row.get(key) is None:row.pop(key,None)
    return rows


def hint_forward_origin(c, rows):
    """The reply-queue hint states the origin of its forwarded message (rows already authorized).

    The origin is read for the hint's own revision, so a concurrent edit never relabels a shown snippet.
    """
    hints=[(r['awaiting_reply_message_id'],r['awaiting_reply_revision']) for r in rows
        if r.get('awaiting_reply_message_id') and r.get('awaiting_reply_revision') is not None]
    found={(r['id'],r['revision']):r for r in c.execute('SELECT h.id,h.revision,'+FORWARD+
        ' FROM unnest(%s::text[],%s::integer[]) AS h(id,revision) '
        'JOIN message_revisions mr ON mr.message=h.id AND mr.revision=h.revision '
        'LEFT JOIN message_metadata mm ON mm.message=h.id AND mm.revision=h.revision',
        ([h[0] for h in hints],[h[1] for h in hints]))} if hints else {}
    for row in rows:
        origin=found.get((row.get('awaiting_reply_message_id'),row.get('awaiting_reply_revision'))) or {}
        if origin.get('forward_origin'):
            row['awaiting_reply_forward_origin']=origin['forward_origin']
            row['awaiting_reply_authorship']=origin['authorship']
    return rows


REPLY_SNIPPET_CHARS = 80


def native_reply_matches(row,hit):
    """Both the stanza and participant can contain underscores. Never split at the first one."""
    ref=str(row['reply_to_provider_id'])
    if not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,256}',ref):
        return False
    native=hit['provider_id'].partition('_')[2]
    expected=row['provider_chat_id']+'_'+ref
    if native==expected:
        return True
    suffix=native[len(expected)+1:]
    if '@' in hit['sender']:
        return suffix==hit['sender'] and bool(re.fullmatch(r'[a-zA-Z0-9_.:-]{1,140}@(c\.us|lid)',suffix))
    # Older archives may only have a bare sender. Accept a simple serialized JID.
    return bool(re.fullmatch(r'[a-zA-Z0-9.:-]{1,140}@(c\.us|lid)',suffix))


def reply_context(c, p, rows):
    """Rows that answer an archived message gain reply_to: {message_id, snippet, sender_name}.

    The target is looked up inside the replying message's own account and chat and the caller's
    scope. A missing, ambiguous, deleted or unreadable target adds nothing.
    The snippet is untrusted message text, cut to REPLY_SNIPPET_CHARS.
    """
    asking=[r for r in rows if r.get('reply_to_provider_id') and r.get('account') and r.get('chat')]
    if not asking:
        return rows
    where,scope=scope_filter(p,'m')
    # WhatsApp stores a native reference as true|false_<chat>_<stanza>[_<participant>].
    # Strip only a proven participant suffix. An inconsistent one still competes for
    # the reference, but native_reply_matches will never return it as the parent.
    native="""(m.provider_id=r.ref OR (right(r.pchat,5)='@g.us'
        AND starts_with(m.provider_id,r.ref||'_')
        AND CASE WHEN position('@' in m.sender)>0 AND right(m.provider_id,length(m.sender)+1)='_'||m.sender
            THEN m.provider_id=r.ref||'_'||m.sender
            ELSE position('@' in substr(m.provider_id,length(r.ref)+2))>0 END))"""
    found={}
    deleted_exact=set()
    for exact in (True,False):
        todo=[(i,r) for i,r in enumerate(asking) if i not in found and i not in deleted_exact
            and (exact or r.get('platform')=='whatsapp' and r.get('provider_chat_id'))]
        if not todo:
            continue
        refs=[(i,r['account'],r['chat'],prefix+str(r['reply_to_provider_id']),r.get('provider_chat_id') or '')
              for i,r in todo for prefix in ([''] if exact else
                  [side+r['provider_chat_id']+'_' for side in ('true_','false_')])]
        # A short stanza can identify several participants. Count before filtering deleted
        # targets so that a deletion cannot redirect a quote to another participant.
        for hit in c.execute('''WITH targets AS (
            SELECT r.idx,min(m.id) AS id
            FROM unnest(%s::integer[],%s::text[],%s::text[],%s::text[],%s::text[]) AS r(idx,account,chat,ref,pchat)
            JOIN messages m ON m.account=r.account AND m.chat=r.chat AND '''+where+'''
              AND '''+('m.provider_id=r.ref' if exact else native)+'''
            GROUP BY r.idx HAVING count(*)=1)
            SELECT t.idx,m.id,m.account,m.chat,m.provider_id,m.sender,left(m.body,400) AS body,nullif(sp.display_name,'') AS sender_name
            FROM targets t LEFT JOIN messages m ON m.id=t.id AND NOT m.deleted
            LEFT JOIN sender_profiles sp ON sp.account=m.account AND sp.chat=m.chat AND sp.sender=m.sender
              AND EXISTS(SELECT 1 FROM messages source WHERE source.id=sp.source_message
                AND source.account=m.account AND source.chat=m.chat AND source.sender=m.sender AND NOT source.deleted)''',
                [*map(list,zip(*refs)),*scope]).fetchall():
            # A tombstone blocks fallback but contributes no text or sender metadata.
            if hit['id'] is None:
                if exact:
                    deleted_exact.add(hit['idx'])
                continue
            if not exact and not native_reply_matches(asking[hit['idx']],hit):
                continue
            found[hit['idx']]=hit
    if found:
        resolve(c,p,list(found.values()))
    for index,hit in found.items():
        reply={'message_id':hit['id'],'snippet':' '.join((hit['body'] or '').split())[:REPLY_SNIPPET_CHARS]}
        if hit.get('sender_name'):
            reply['sender_name']=hit['sender_name'][:64]
        asking[index]['reply_to']=reply
    return rows


def chat_titles(c, items, *, cap=64, p=None):
    """Each item that names an authorized account and chat gains chat_title (at most cap characters)."""
    pairs=sorted({(i['account'],i['chat']) for i in items if i.get('account') and i.get('chat')})
    if not pairs:
        return items
    titles={(r['account'],r['id']):r['title'] for r in c.execute(
        'SELECT ch.account,ch.id,'+title_sql('ch')+' AS title FROM unnest(%s::text[],%s::text[]) AS k(account,chat) '
        'JOIN chats ch ON ch.account=k.account AND ch.id=k.chat',([a for a,_ in pairs],[x for _,x in pairs]))}
    for item in items:
        title=titles.get((item.get('account'),item.get('chat')))
        if title:
            item['chat_title']=title[:cap]
    if p is not None:
        retitle(c,p,items,cap=cap)
    return items


def enrich(c, rows, p, *, titles=None, order_key=None, with_body=False, media=False, groups=None):
    """Rows were individually authorized; metadata comes from the same chat.

    A missing sender name falls back only to names the caller can read (sender_names).
    groups: rows split into results that are decorated each as its own call (result_evidence.decorate).
    """
    if not rows:
        return rows
    metadata=c.execute('SELECT m.id,m.account,m.chat,m.sender,'+META+' FROM messages m '+JOINS+' WHERE m.id=ANY(%s)',
        ([r['id'] for r in rows],)).fetchall()
    resolve(c,p,forward_presence(metadata))
    reply_context(c,p,metadata)
    retitle(c,p,metadata,titles=titles)
    by_id={r['id']:r for r in metadata}
    for row in rows:
        row.update(by_id.get(row['id'],{}))
    from .polls import attach
    attach(c,rows)
    from .result_evidence import decorate
    decorate(c,[r for r in rows if 'revision' in r],order_key=order_key,with_body=with_body,media=media,
        groups=None if groups is None else [[r for r in part if 'revision' in r] for part in groups])
    return rows


def filters(p, *, account='',chat='',sender='',accounts=None,chats=None,senders=None,
            from_time='',to_time='',direction='',exclude_channels=False,chat_types=None,include_channels=None):
    """include_channels=None (internal reads) applies no chat type default; False is
    the public search default: channels excluded unless chat or chats names a chat."""
    from .store import APIError,date_bound
    if (not isinstance(direction,str) or direction not in ('','incoming','outgoing') or type(exclude_channels) is not bool
            or include_channels is not None and type(include_channels) is not bool):
        raise APIError('invalid_filter')
    types=filter_values(chat_types)
    if types is not None and any(t not in CHAT_TYPES for t in types):raise APIError('invalid_filter')
    if include_channels and (exclude_channels or types is not None and 'channel' not in types):raise APIError('invalid_filter')
    if (types is None and include_channels is False and not chat and chats is None) or exclude_channels:
        types=[t for t in (CHAT_TYPES if types is None else types) if t!='channel']
    lower,upper=date_bound(from_time),date_bound(to_time)
    if lower and upper and lower>=upper:
        raise date_range_refusal()
    scope,args=scope_filter(p,'m'); clauses=[scope,'NOT m.deleted']
    normalized={'direction':direction,'from_time':lower,'to_time':upper}
    if include_channels:normalized['include_channels']=True
    if types is not None:
        normalized['chat_types']=sorted(types)
        if set(types)!=set(CHAT_TYPES):
            # The bare column keeps chats.chat_type statistics. coalesce() got a fixed 0.5% guess per type, so the
            # planner walked every message of the (supposedly few) chats instead of the text indexes (ANYM-272, ANYM-501).
            clauses.append("EXISTS(SELECT 1 FROM chats ch WHERE ch.id=m.chat AND ch.account=m.account AND (ch.chat_type=ANY(%s)"+
                (' OR ch.chat_type IS NULL' if 'unknown' in types else '')+'))')
            args.append(sorted(types))
    for column,value in [('account',account),('chat',chat),('sender',sender)]:
        valid_text(value)
        normalized[column]=value
        if value: clauses.append('m.'+column+'=%s');args.append(value)
    for column,values in [('account',accounts),('chat',chats),('sender',senders)]:
        values=filter_values(values);normalized[column+'s']=values
        if values is not None:
            clauses.append('m.'+column+'=ANY(%s)');args.append(values)
    if direction:clauses.append('m.direction=%s');args.append(direction)
    for bound,op in [(lower,'>='),(upper,'<')]:
        if bound:clauses.append('m.sent_at'+op+'%s');args.append(bound)
    return clauses,args,normalized


# The row's current metadata, or its snapshot's for synthetic and restored records (conversation.metadata_sql).
KIND_METADATA=("coalesce((SELECT k.metadata FROM message_metadata k WHERE k.message=m.id AND k.revision=m.revision),"
    "(SELECT r.snapshot->'metadata' FROM message_revisions r WHERE r.message=m.id AND r.revision=m.revision),'{}'::jsonb)")


def kind_filter(clauses, args, message_kinds=None, call_outcome=''):
    """ANYM-923: message_kinds keeps rows of the listed kinds; call_outcome keeps calls with that outcome (alone it
    implies the call kind; other listed kinds are unaffected). Returns the sorted kinds the cursor binds, or None."""
    from .store import APIError
    from .conversation import KINDS
    from .envelope import CALL_OUTCOMES
    if message_kinds is not None and (not isinstance(message_kinds,list) or not message_kinds
            or not all(isinstance(k,str) and k in KINDS for k in message_kinds)):
        raise APIError('invalid_filter')
    call_outcome='' if call_outcome is None else call_outcome  # the tool's and REST's unset value
    if not isinstance(call_outcome,str) or call_outcome not in ('',*CALL_OUTCOMES):raise APIError('invalid_filter')
    if call_outcome and message_kinds is not None and 'call' not in message_kinds:raise APIError('invalid_filter')
    if message_kinds is None and not call_outcome:return None
    kinds=sorted(set(message_kinds or ['call']))
    outcome=" AND (x.md->>'message_kind'<>'call' OR x.md->'call'->>'outcome'=%s)" if call_outcome else ''
    clauses.append('EXISTS(SELECT 1 FROM (SELECT '+KIND_METADATA+" AS md) x WHERE x.md->>'message_kind'=ANY(%s)"+outcome+')')
    args.extend([kinds,call_outcome] if call_outcome else [kinds])
    return kinds


def named_chats(c, p, chat='', chats=None):
    """Every explicitly named chat that is unknown or outside the key's scope is one not_found.

    The code and text are the same for both, so the answer never says whether the chat exists.
    chats=[] names nothing and matches nothing. Malformed values keep invalid_filter.
    """
    from .store import APIError
    for parameter,names in (('chat',[valid_text(chat)] if chat else []),('chats',filter_values(chats) or [])):
        if not names:
            continue
        where,args=scope_filter(p,'c',chat_column='id')
        known={r['id'] for r in c.execute('SELECT c.id FROM chats c WHERE c.id=ANY(%s) AND '+where,[names,*args])}
        if any(name not in known for name in names):
            failure=APIError('not_found',404);failure.fields=[parameter]
            raise failure


def search(store,c,p,query='',account='',chat='',sender='',from_time='',to_time='',after='',limit=20,
           *,accounts=None,chats=None,senders=None,query_mode='all',order='asc',before='',direction='',
           search_language='auto',fuzzy=False,compact=False,body_chars=None,include_coverage=True,view='archive',include_system=False,
           exclude_channels=False,chat_types=None,include_channels=None,collapse_forwards=True,person='',body_format='',include_media_text=True,
           message_kinds=None,call_outcome=''):
    from .store import APIError,bounded,serial
    from .formatting_readback import option
    body_format=option(body_format)
    import re
    import psycopg.errors
    from . import message_media_search as media_text
    from .conversation import cap_display_text,metadata_sql,options,numeric_order_sql,visible_sql,decorate_messages,presentation
    options(view,include_system)
    conversation=view=='conversation'
    bounded(limit)
    cap=output_options(compact,body_chars,include_coverage)
    plan=compile_query(query,query_mode,search_language)
    if (order not in ('asc','desc','relevance') or type(fuzzy) is not bool or type(collapse_forwards) is not bool
            or type(include_media_text) is not bool):
        raise APIError('invalid_filter')
    valid_text(after,4096);valid_text(before,4096)
    if after and before or before and order=='relevance':raise APIError('invalid_filter')
    if fuzzy and (query_mode!='all' or not re.fullmatch(r'\w{3,64}',query,flags=re.UNICODE)):
        raise APIError('invalid_fuzzy_query')
    # A common word over a large archive costs the plan past jit_optimize_above_cost: about 4.6 s of LLVM
    # compilation under the pool's 5 s statement_timeout, for a query that runs in well under a second (as list_chats; ANYM-501).
    c.execute('SET LOCAL jit=off')
    clauses,args,normalized=filters(p,account=account,chat=chat,sender=sender,accounts=accounts,
        chats=chats,senders=senders,from_time=from_time,to_time=to_time,direction=direction,exclude_channels=exclude_channels,
        chat_types=chat_types,include_channels=include_channels)
    kinds=kind_filter(clauses,args,message_kinds,call_outcome)
    # ANYM-283: an owner-made person narrows to the exact (account,sender) pairs this key can read.
    members=digest=None
    if person!='':
        from .person_links import member_clause,visible_members
        person,members,digest=visible_members(c,p,person)
        clause,values=member_clause('m','account','sender',members);clauses.append(clause);args.extend(values)
    # An explicit type filter binds the cursor; the default exclusion keeps bare ID cursors.
    typed=exclude_channels or chat_types is not None or include_channels is True
    # ANYM-273: an explicit flat view binds its cursor, so a page cannot continue in the other view.
    flat=bool(plan.query) and not collapse_forwards
    # ANYM-665: the media arm is on by default; only the body-only view binds, so earlier cursors stay valid.
    media=media_text.applies(plan,include_media_text)
    body_only=bool(plan.query) and not include_media_text
    def run(sql,values):
        # A media search that runs out of time names the cheaper call (include_media_text=false).
        try:return c.execute(sql,values)
        except psycopg.errors.QueryCanceled as error:
            raise (media_text.timeout(error) if media else error)
    binding=cursor_binding(p,'messages',{**normalized,'query':query,'query_mode':query_mode,
        'language':search_language,'order':order,'fuzzy':fuzzy,
        # Only the non-default exact view binds, so cursors issued before ANYM-273 stay valid.
        **({'collapse_forwards':False} if flat else {}),
        **({'include_media_text':False} if body_only else {}),
        **({'person':person} if members is not None else {}),
        **({'message_kinds':kinds,'call_outcome':call_outcome or ''} if kinds is not None else {}),
        **({'view':view,'include_system':include_system,'conversation_version':1} if conversation else {})})
    extra_join=' LEFT JOIN message_metadata cmd ON cmd.message=m.id AND cmd.revision=m.revision' if conversation else ''
    if conversation and plan.query:
        # One lookup per match (OFFSET 0 keeps it one): for a common word the planner otherwise reads the metadata of the
        # whole archive and spills that join to disk. A list without words does need all of it and keeps the plain join.
        extra_join=' LEFT JOIN LATERAL (SELECT metadata FROM message_metadata WHERE message=m.id AND revision=m.revision OFFSET 0) cmd ON true'
    if conversation and not include_system:clauses.append(visible_sql('m','cmd'))
    fuzzy_used=False;contact_from=None;contact_args=[]
    digits=None;media_params=[]
    order_sql=numeric_order_sql('m') if conversation else '0::bigint'
    forward_sql="coalesce("+metadata_sql('m','cmd')+"->'forwarded'='true'::jsonb,false)" if conversation else 'NULL::boolean'
    if plan.query:
        # ANYM-529: a shared contact matches by its name or phone digits, under the same scope clauses.
        digits=contact_digits(query)
        contact_from='message_metadata x JOIN messages m ON m.id=x.message AND m.revision=x.revision '+extra_join+\
            " CROSS JOIN search_query q WHERE x.metadata ? 'contact' AND NOT m.deleted AND "+' AND '.join(clauses)+' AND '+contact_match(plan)
        contact_args=[*args,digits,digits,digits]
    if fuzzy:
        has_primary=c.execute('WITH '+plan.cte+' SELECT 1 FROM messages m '+extra_join+' CROSS JOIN search_query q WHERE '+
            ' AND '.join(clauses)+' AND '+plan.predicate('m')+' LIMIT 1',[*plan.params,*args]).fetchone()
        # A contact hit is a primary match too: it keeps the exact view.
        if not has_primary and contact_from:
            has_primary=c.execute('WITH '+plan.cte+' SELECT 1 FROM '+contact_from+' LIMIT 1',[*plan.params,*contact_args]).fetchone()
        # ANYM-665: a media hit is a primary hit too; the fuzzy fallback never scans media text.
        if not has_primary and media:
            media_sql,media_params=media_text.ctes(plan)
            has_primary=run('WITH '+','.join([plan.cte,*media_sql])+' SELECT 1 FROM ('+
                media_text.arm(order_sql,clauses,extra_join,False,forward_sql)+') u LIMIT 1',[*plan.params,*media_params,*args]).fetchone()
            media_params=[]
        fuzzy_used=not bool(has_primary)
    score=plan.rank('m','m.body');match_type=plan.match_type('m')
    if fuzzy_used:
        # Fixed threshold, server-side candidate cap and statement timeout.
        # No silent union of approximate and exact results.
        c.execute("SELECT set_config('pg_trgm.word_similarity_threshold','0.6',true)")
        condition='lower(m.body) %%> lower(q.literal)'
        score='round((word_similarity(lower(q.literal),lower(m.body))*1000000)::numeric)::bigint'
        match_type="'trigram_fallback'::text"
    else:
        condition=plan.predicate('m')
    # In date order only the returned page and its cursor need scores. Mark a
    # body/contact hit above a media-only hit (zero). Score the positioning
    # member, which can be a different message from the displayed original.
    page_score='page.score'
    if plan.query and order!='relevance' and not fuzzy_used and plan.mode!='exact':
        score='1::bigint'
        page_score=('CASE WHEN page.score=0 THEN 0 ELSE (SELECT '+plan.rank('ranked','ranked.body')+
            ' FROM messages ranked WHERE ranked.id=page.id) END AS score')
    head='SELECT m.id,m.sent_at,m.revision,'+(numeric_order_sql('m') if conversation else '0::bigint')+' AS source_order,'+score+' AS score,'+forward_sql+' AS forwarded FROM '
    base_sql=head+'messages m '+extra_join+' CROSS JOIN search_query q WHERE '+\
        ' AND '.join(clauses)+' AND '+condition
    ctes=[plan.cte];match_args=args;source='matches';page_args=[]
    if fuzzy_used:
        ctes.append('matches AS MATERIALIZED ('+base_sql+' ORDER BY score DESC,m.sent_at DESC,m.id DESC LIMIT 200)')
    elif plan.query:
        contact_sql=head+contact_from
        match_args=[*args,*contact_args]
        if plan.mode!='exact':match_type='coalesce('+match_type+",'contact'::text)"
        # Separate selective indexed matching from the chronological LIMIT.
        # Otherwise the planner may prefer walking the date index, expecting
        # early hits; a rare or absent query then traverses the entire archive.
        if media:
            # One row per message, its best score: a body hit outranks the same message's media hit.
            media_sql,media_params=media_text.ctes(plan,order=='relevance')
            ctes.extend(media_sql)
            match_args=[*match_args,*args]
            ctes.append('matches AS MATERIALIZED (SELECT DISTINCT ON (id) * FROM ('+base_sql+' UNION ALL '+contact_sql+
                ' UNION ALL '+media_text.arm(order_sql,clauses,extra_join,order=='relevance',forward_sql)+') u ORDER BY id,score DESC)')
        else:ctes.append('matches AS MATERIALIZED ('+base_sql+' UNION '+contact_sql+')')
    else:
        ctes.append('matches AS NOT MATERIALIZED ('+base_sql+')')
    cursor_clause='';cursor_args=[]
    snapshot=None
    snapshot_ctes=list(ctes)
    if chat and not plan.query:
        # The scope lists every account of the key, so message_chat_date (account,chat,sent_at,id) gave no date order and the
        # last page of a quiet chat walked the whole archive by date. Naming the chat's one account lets that index serve
        # the page. Not in `matches`: there the second condition halves the row estimate of the fingerprint's join.
        source='chat_page';page_args=[*args,chat]
        ctes.append('chat_page AS NOT MATERIALIZED ('+base_sql+' AND m.account=(SELECT account FROM chats WHERE id=%s))')
    # ANYM-273: a query search returns forwarded copies once; a chat listing keeps every copy.
    collapsing=bool(plan.query) and collapse_forwards
    if collapsing:ctes.extend(collapse_ctes('score DESC,sent_at DESC,id DESC' if order=='relevance' else
        ','.join(column+' '+order.upper() for column in ('sent_at',*(('source_order',) if conversation else ()),'id'))))
    def read_snapshot():
        value=c.execute('WITH '+','.join(snapshot_ctes)+''' SELECT count(*) AS n,
            coalesce(sum(hashtextextended(id||'|'||sent_at::text||'|'||revision::text||'|'||source_order::text,0)::numeric),0)::text AS checksum
            FROM matches''',[*plan.params,*media_params,*match_args]).fetchone()
        return fingerprint(value)
    if after or before:
        cursor=after or before
        if cursor.startswith('q1.'):
            position=decode_cursor(cursor,binding)
            # A visible membership change is cursor_changed; a hidden one leaves the digest alone.
            if members is not None and position.pop('members',None)!=digest:raise APIError('cursor_changed',409)
            if set(position)!=({'id','at','score','revision','fuzzy','source_order','snapshot'} if conversation else {'id','at','score','revision','fuzzy'}):
                raise cursor_refusal()
            mid=position_text(position['id'])
            at=position_date(position['at'])
            if (at is None or type(position['score']) is not int or not 0<=position['score']<=1000000
                    or type(position['revision']) is not int or type(position['fuzzy']) is not bool
                    or position['fuzzy']!=fuzzy_used):
                raise cursor_refusal()
            anchor=store.message(c,p,mid)
            if conversation:
                if type(position['source_order']) is not int or not isinstance(position['snapshot'],str):raise cursor_refusal()
                snapshot=read_snapshot()
                if snapshot!=position['snapshot']:raise APIError('cursor_changed',409)
            if anchor['revision']!=position['revision'] or anchor['sent_at']!=at:
                raise APIError('cursor_changed',409)
            if order=='relevance':
                cursor_clause='WHERE (score,sent_at,id)<(%s,%s,%s)'
                cursor_args=[position['score'],at,mid]
            else:
                if conversation:
                    cursor_clause='WHERE (sent_at,source_order,id)'+('<' if before or order=='desc' else '>')+'(%s,%s,%s)'
                    cursor_args=[at,position['source_order'],mid]
                else:
                    cursor_clause='WHERE (sent_at,id)'+('<' if before or order=='desc' else '>')+'(%s,%s)'
                    cursor_args=[at,mid]
        else:
            if order=='relevance' or conversation or typed or flat or body_only or members is not None:raise cursor_refusal()
            anchor=store.message(c,p,cursor)
            cursor_clause='WHERE (sent_at,id)'+('<' if before or order=='desc' else '>')+'(%s,%s)'
            cursor_args=[anchor['sent_at'],anchor['id']]
    sort='score DESC,sent_at DESC,id DESC' if order=='relevance' else ('sent_at '+order.upper()+(',source_order '+order.upper() if conversation else '')+',id '+order.upper())
    if conversation:
        # Aggregate and page share one statement snapshot. A late backfill
        # cannot slip between reading this page and creating its continuation.
        ctes.append("view_snapshot AS MATERIALIZED (SELECT count(*) AS n,coalesce(sum(hashtextextended(id||'|'||sent_at::text||'|'||revision::text||'|'||source_order::text,0)::numeric),0)::text AS checksum FROM matches)")
    ctes.append('page AS MATERIALIZED (SELECT * FROM '+('results' if collapsing else source)+' '+cursor_clause+' ORDER BY '+sort+' LIMIT %s)')
    if collapsing:ctes.append(LISTED_CTE)
    final_sort='page.score DESC,m.sent_at DESC,m.id DESC' if order=='relevance' else ('m.sent_at '+order.upper()+(',page.source_order '+order.upper() if conversation else '')+',m.id '+order.upper())
    if collapsing:final_sort=re.sub(r'\bm\.','page.',final_sort)
    snippet='left('+plan.snippet('m.body')+',800)'
    projection=BASE if cap is None else BASE.replace('m.body','left(m.body,'+str(cap)+') AS body,length(m.body)>'+str(cap)+' AS body_truncated')
    # ANYM-665: what each shown row matched is read in the page statement itself (body, contact and media candidates).
    flag_sql='';flag_args=[]
    if plan.query:
        flag_sql=',('+plan.predicate('m')+') AS hit_body,EXISTS(SELECT 1 FROM message_metadata x WHERE x.message=m.id AND x.revision=m.revision'+\
            " AND x.metadata ? 'contact' AND "+contact_match(plan)+') AS hit_contact'+\
            (',EXISTS(SELECT 1 FROM media_text t WHERE t.message=m.id AND t.source_revision=m.revision) AS hit_media' if media and not fuzzy_used else '')
        flag_args=[digits,digits,digits]
    rows=run('WITH '+','.join(ctes)+' SELECT '+projection+','+META+','+page_score+','+match_type+
        ' AS match_type,'+snippet+' AS snippet,page.source_order'+flag_sql+(',page.gkey,page.copies_total,page.latest_copy_at,page.id AS position_id,page.sent_at AS position_at,page.revision AS position_revision,listed.copy_ids,listed.copy_chats,listed.copy_senders,listed.copy_times' if collapsing else '')+(',view_snapshot.n AS snapshot_count,view_snapshot.checksum AS snapshot_checksum' if conversation else '')+' FROM page JOIN messages m ON m.id='+('coalesce(page.shown,page.id) ' if collapsing else 'page.id ')+JOINS+(' LEFT JOIN listed ON listed.gkey=page.gkey' if collapsing else '')+
        ' CROSS JOIN search_query q'+(' CROSS JOIN view_snapshot' if conversation else '')+' ORDER BY '+final_sort,[*plan.params,*media_params,*match_args,*page_args,*cursor_args,limit+1,*flag_args]).fetchall()
    if conversation and rows:
        current_snapshot=fingerprint({'n':rows[0]['snapshot_count'],'checksum':rows[0]['snapshot_checksum']})
        if snapshot is not None and snapshot!=current_snapshot:raise APIError('cursor_changed',409)
        snapshot=current_snapshot
    # The flags are read before the rows are shaped; the internal columns leave with the other internals below.
    flags={r['id']:(r['hit_body'],r['hit_contact'],r.get('hit_media',False)) for r in rows[:limit]} if plan.query else {}
    items=reply_context(c,p,resolve(c,p,forward_presence(rows[:limit])))
    from .polls import attach
    attach(c,items)
    if collapsing:attach_copies(items)
    retitle(c,p,items)
    next_cursor=None
    extra={'members':digest} if members is not None else {}
    if len(rows)>limit:
        last=items[-1]
        # A group's cursor anchors on the member that holds its place in this order (ANYM-273).
        if collapsing:last={**last,'id':last['position_id'],'sent_at':last['position_at'],'revision':last['position_revision']}
        if conversation:
            snapshot=snapshot or read_snapshot()
            next_cursor=encode_cursor(binding,{'id':last['id'],'at':last['sent_at'],'score':last['score'],
                'revision':last['revision'],'fuzzy':fuzzy_used,'source_order':last['source_order'],'snapshot':snapshot,**extra})
        else:next_cursor=encode_cursor(binding,{'id':last['id'],'at':last['sent_at'],'score':last['score'],
            'revision':last['revision'],'fuzzy':fuzzy_used,**extra}) if order=='relevance' or fuzzy or typed or flat or body_only or members is not None else last['id']
    shape_messages(items,compact=False if conversation else compact)
    from .result_evidence import decorate
    from .chat_evidence import query_evidence
    decorate(c,items,with_body=bool(body_format))
    low_hits=media_text.annotate(c,plan,items,flags,fuzzy_used=fuzzy_used) if plan.query else 0
    if conversation:
        decorate_messages(c,p,items,include_system=include_system)
        # Explicit caps bound source excerpts and the added readable field;
        # message IDs retain access to the complete captured provider body.
        for item in items:cap_display_text(item,cap)
    if body_format:
        from .formatting_readback import attach
        attach(items)
    for item in items:
        for internal in ('source_order','snapshot_count','snapshot_checksum','position_id','position_at','position_revision','hit_body','hit_contact','hit_media'):item.pop(internal,None)
    targets(p,[i for r in items for i in [r['id'],*(x['message_id'] for x in r.get('copies',()))]])
    evidence=query_evidence(c,p,normalized,items,paged=bool(after or before),include=include_coverage)
    # ANYM-665: an empty answer says which media text is not searchable yet, under every filter of this search.
    media_hint = media_text.hint(plan, include_media_text)
    if media and not items and not (after or before):
        media_text.pending_evidence(c,clauses,args,extra_join,evidence)
        media_hint = ('Searched ready text in overlapping 32,000-character passages. Terms must match within a passage. '
                      'Try search_files for filenames and image descriptions, or search for fewer words.')
    return serial({'items':items,'next_cursor':next_cursor,
        'result_evidence':evidence,
        **({'conversation_view':presentation(items,order=order,include_system=include_system)} if conversation else {}),
        'search':{'language':search_language,'query_mode':query_mode,'order':order,'fuzzy_used':fuzzy_used,
            'fuzzy_candidate_limit':200 if fuzzy_used else None,'collapse_forwards':collapsing,
            **({'media_text_applied':media,
                **({'media_low_quality_hits':low_hits} if media else {}),
                **({'media_text_hint':media_hint} if media_hint else {})}
               if plan.query else {})},**coverage(store,c,p,include_coverage)})


def history_snapshot(c,p,chat,*,include_system=False):
    """Fingerprint the authorized conversation that supplies context boundaries."""
    from .conversation import visible_sql,numeric_order_sql
    clauses,args,_=filters(p,chat=chat)
    if not include_system:clauses.append(visible_sql('m','cmd'))
    base='SELECT m.id,m.sent_at,m.revision,'+numeric_order_sql('m')+" AS source_order FROM messages m LEFT JOIN message_metadata cmd ON cmd.message=m.id AND cmd.revision=m.revision WHERE "+' AND '.join(clauses)
    value=c.execute('WITH matches AS ('+base+""" ) SELECT count(*) AS n,
        coalesce(sum(hashtextextended(id||'|'||sent_at::text||'|'||revision::text||'|'||source_order::text,0)::numeric),0)::text AS checksum FROM matches""",args).fetchone()
    return fingerprint(value)


def history_cursor(c,p,row,*,order='asc',include_system=False,snapshot=None):
    """Bind navigation to the checked context snapshot, not a later read."""
    from .conversation import sort_key
    _,_,normalized=filters(p,chat=row['chat'])
    if snapshot is None:snapshot=history_snapshot(c,p,row['chat'],include_system=include_system)
    binding=cursor_binding(p,'messages',{**normalized,'query':'','query_mode':'all','language':'auto',
        'order':order,'fuzzy':False,'view':'conversation','include_system':include_system,'conversation_version':1})
    return encode_cursor(binding,{'id':row['id'],'at':row['sent_at'],'revision':row['revision'],
        'score':0,'fuzzy':False,'source_order':sort_key(row)[1],'snapshot':snapshot})

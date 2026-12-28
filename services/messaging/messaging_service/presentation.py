"""Bounded agent summaries; full evidence remains available by explicit opt-in."""
import re

MESSAGE_FIELDS = ('id','message','account','chat','sender','sent_at','revision','direction',
    'provider_message_id','kind','call_outcome','origin','historical','is_backfill','event_sequence','sender_name','sender_name_basis','username',
    'sender_name_observed_on','sender_name_unavailable','chat_title','chat_type','reply_to_provider_id','reply_to','mentions_owner','reply_to_owner','forwarded','media_kind','body_truncated',
    'sender_identity_basis','agent_send','delivery_receipt','formatting','body_rendered','body_rendered_unavailable','matched_in','media_matches')
CONVERSATION_FIELDS = ('body','kind','is_service','display_text','position','order_basis',
    'order_status','timestamp_resolution','first_observed_at','first_observed_basis',
    'ingested_at','ordering_warning','conversation_view_version','provider_message_type',
    'media_duration_seconds','provider_id','timestamp_precision','first_observed_at_basis',
    'ordering','display_text_truncated')
FILE_FIELDS = ('attachment_id','id','message_id','account','chat','revision','sha256','mime',
    'bytes','display_name','download_status','extraction_status','extraction_quality','enrichment_status',
    'truncated','error_code','title','document_type','snippet','match_type',
    'matched_content','media_class','match_sources','matched_in','matched_in_unverified','content_searched','message_context','excerpt_source','transcript_ready','text_excerpt','processing_profile','error_detail','attempts','next_due','media')


TRANSCRIPT_BODY_CHARS = 2000
LEAN_FILE_FIELDS = ('id','display_name','mime','bytes','download_status','extraction_status','extraction_quality','error_code','transcript_ready','text_excerpt','media')


def options(method, arguments):
    arguments=dict(arguments)
    # capabilities keeps its own detail (summary|full) for the store (ANYM-270).
    if method=='capabilities':return arguments,'full'
    # ANYM-826: subscription pages project in the store (the page and its receipt stay one read).
    if method in ('get_subscription_events','fetch_subscription_events','wait_for_subscription_events'):
        return arguments,'full'
    detail=arguments.pop('detail','compact')
    # Explicit legacy options remain valid; otherwise compact is the default.
    if 'compact' in arguments:
        if arguments['compact'] is None:arguments['compact']=detail=='compact'
        else:detail='compact' if arguments['compact'] else 'full'
    if detail=='transcript':
        if arguments.get('body_format'):
            from .store import APIError
            raise APIError('invalid_parameters')
        # The numbered transcript exists only in the conversation view.
        if arguments.get('view')!='conversation':
            from .store import APIError
            raise APIError('transcript_requires_conversation_view')
        if 'body_chars' in arguments and arguments['body_chars'] is None:
            arguments['body_chars']=TRANSCRIPT_BODY_CHARS
    if 'include_coverage' in arguments and arguments['include_coverage'] is None:
        arguments['include_coverage']=detail=='full'
    # ANYM-667: a compact page keeps page and sheet spans only; the store caps what it keeps, so it must know.
    if method=='get_file_text' and detail=='compact':arguments['compact_spans']=True
    return arguments,detail


def file_summary(row):
    result={k:row[k] for k in FILE_FIELDS if k in row and row[k] is not None}
    if row.get('excerpt'):result['snippet']=row['excerpt']
    for key in ('display_name','title','snippet'):
        if key in result:
            value=result[key]
            match=value.find('[[') if key=='snippet' else -1
            start=max(0,match-40) if match>=160 else 0
            result[key]=value[start:start+160]
    return result


def forward_fields(row, *, brief=False):
    """A forwarded message's sender is the forwarder; the origin names the stated author.

    Queue rows and chat heads (brief) keep the kind and the name; message rows keep every stated field.
    """
    if row.get('forwarded') is not True or not row.get('forward_origin'):return {}
    origin={k:v for k,v in row['forward_origin'].items() if not brief or k in ('kind','sender_name')}
    for key in ('sender_name','post_author'):
        # Control characters would serialize as six-character escapes; names are display text only.
        if key in origin:origin[key]=re.sub(r'[\x00-\x1f]','\ufffd',origin[key][:64])
    return {'forward_origin':origin,'authorship':row.get('authorship') or 'forwarded_by_sender'}


def forward_copies(row):
    # ANYM-273: a search row that stands for forwarded copies names the other readable ones.
    return {k:row[k] for k in ('copies_total','latest_copy_at','copies') if row.get(k)}


def keyboard_summary(row):
    """ANYM-658: compact reads carry buttons_count and the text and kind of the first 8 buttons, never a link."""
    buttons=row.get('buttons')
    if isinstance(buttons,dict):
        from .message_buttons import compact
        return compact(buttons)
    if isinstance(buttons,list) and buttons:return {'buttons':buttons,'buttons_count':row.get('buttons_count',len(buttons))}
    return {}


def message_summary(row):
    result={k:row[k] for k in MESSAGE_FIELDS if k in row and row[k] is not None}
    result.update(keyboard_summary(row))
    if row.get('conversation_view_version')==1:
        result.update({k:row[k] for k in CONVERSATION_FIELDS if k in row})
    if 'formatting' in result:
        from .incoming_formatting import summary
        result['formatting']=summary(result['formatting'])
    for key,maximum in [('sender_name',64),('username',64),('chat_title',72)]:
        if key in result:result[key]=result[key][:maximum]
    result.update(forward_fields(row));result.update(forward_copies(row))
    snippet=row.get('snippet') or row.get('body') or ''
    files=row.get('attachments') or []
    if not snippet and (files or row.get('media_kind')):
        snippet='['+(row.get('media_kind') or 'attachment')+']'
        if files:snippet+=' '+(files[0].get('display_name') or files[0].get('filename') or '')
        # ANYM-664: a row whose display_text got its file's words is not only a label.
        if not row.get('display_text_media'):result['display_text_is_media_label']=True
    match=snippet.find('[[')
    start=max(0,match-32) if match>=96 else 0
    result['snippet']=snippet[start:start+96]
    if not result.get('body_truncated'):result.pop('body_truncated',None)
    evidence=row.get('evidence') or {}
    # Never silently remove the reasons that make a result uncertain.
    result['integrity']={'provider_currentness_verified':False,
        **{k:evidence[k] for k in ('active_conflicts','conflict','revision_changed_during_read') if evidence.get(k)}}
    if files:
        result['attachments']=[file_summary(f) for f in files[:2]]
        result['attachment_count']=len(files)
        if len(files)>2:result['attachments_truncated']=True
    return result


def _fallback_basis(row, key='sender_name_basis'):
    # Compact rows state the basis only when the name is not this chat's own observation.
    return row.get(key) if row.get(key) not in (None,'message') else None


def lean_file(row):
    return {k:row[k] for k in LEAN_FILE_FIELDS if row.get(k) is not None}


def lean_message(row, *, search=False, files=True):
    """One readable text; order and integrity details only when they qualify it."""
    result={k:row[k] for k in ('id','account','chat','sender','sender_name','sent_at','direction','kind','call_outcome','revision')
        if row.get(k) is not None}
    if result.get('call_outcome') and row.get('is_service'):result['is_service']=True
    if 'sender_name' not in result and row.get('username'):result['username']=row['username']
    if (result.get('sender_name') or result.get('username')) and _fallback_basis(row):result['sender_name_basis']=row['sender_name_basis']
    # ANYM-831: only a get_context anchor carries these (sender_names.anchor).
    for key in ('sender_name_observed_on','sender_name_unavailable'):
        if row.get(key):result[key]=row[key]
    for key,maximum in [('sender_name',64),('username',64)]:
        if key in result:result[key]=result[key][:maximum]
    if search:
        for key in ('chat_title','chat_type'):
            if row.get(key):result[key]=row[key][:72]
        if row.get('match_type') not in (None,'history'):result['match_type']=row['match_type']
        # ANYM-665: where a query matched, and the photo, PDF or voice note when it was one.
        for key in ('matched_in','media_matches'):
            if row.get(key) is not None:result[key]=row[key]
    text=row.get('display_text') or ''
    result['display_text']=text
    if row.get('display_text_truncated') or row.get('body_truncated'):result['truncated']=True
    snippet=row.get('snippet') or ''
    # A search excerpt is kept only when it locates a match in a long text.
    # The quoted file text is never a reason (ANYM-664).
    from .conversation import displayed_quote
    quote=displayed_quote(row)
    if search and len(text)-(len(quote)+1 if quote else 0)>200 and snippet and not text.startswith(snippet):
        match=snippet.find('[[')
        start=max(0,match-48) if match>=120 else 0
        result['snippet']=snippet[start:start+160]
    for flag in ('mentions_owner','reply_to_owner','forwarded'):
        if row.get(flag) is True:result[flag]=True
    result.update(forward_fields(row));result.update(forward_copies(row))
    if row.get('reply_to_provider_id'):result['reply_to_provider_id']=row['reply_to_provider_id']
    if row.get('reply_to'):result['reply_to']=row['reply_to']
    result.update(keyboard_summary(row))
    if row.get('agent_send'):
        result['agent_send']={k:row['agent_send'][k] for k in ('send_id','basis') if k in row['agent_send']}
    receipt=row.get('delivery_receipt') or {}
    if receipt.get('state') not in (None,'unknown'):
        result['delivery']={'state':receipt['state'],
            'recipient_delivery_confirmed':receipt.get('recipient_delivery_confirmed') is True}
    if row.get('order_status')=='ambiguous':result['order_status']='ambiguous'
    for key in ('body_rendered','body_rendered_unavailable'):
        if row.get(key) is not None:result[key]=row[key]
    evidence=row.get('evidence') or {}
    problems={k:evidence[k] for k in ('active_conflicts','conflict','revision_changed_during_read') if evidence.get(k)}
    if problems:result['integrity']=problems
    attachments=row.get('attachments') or []
    if files and attachments:
        result['attachments']=[lean_file(f) for f in attachments[:4]]
        if len(attachments)>4:result['attachment_count']=len(attachments)
    return result


def lean_view(view):
    """ANYM-667: the untrusted-content flag, the contract and order, and warnings when there are any."""
    result={k:view[k] for k in ('contract_version','order','content_is_untrusted') if k in view}
    if view.get('warnings'):result['warnings']=view['warnings']
    return result


EVIDENCE_SUMMARY=('empty_reason','requested_range_traversed','active_conflicts_in_range','next_action','empty_fields',
    'media_text_pending','media_text_unavailable','history_hint')
EVIDENCE_LIVE=('live','live_wait','suggested_call','archive_reread')
EVIDENCE_CONSTANTS=('basis','full_history_verified','message_index')


def lean_evidence(evidence, include_coverage):
    """ANYM-667: the ANYM-53 summary and the live keys; include_coverage=true keeps the counts and per-chat statuses."""
    if include_coverage:return {k:v for k,v in evidence.items() if k not in EVIDENCE_CONSTANTS}
    return {k:evidence[k] for k in (*EVIDENCE_SUMMARY,*EVIDENCE_LIVE) if k in evidence}


def lean_conversation(state, *, shown=(), place=True):
    """Heuristic chat-head state without repeating message bodies already shown."""
    if not state:return state
    result={'last_turn':state['last_turn'],'suggested_action':state['suggested_action'],
        'basis':state['basis']['code'],'head_freshness':state['head_freshness']}
    if state.get('provider_head_verified_at'):result['provider_head_verified_at']=state['provider_head_verified_at']
    for key in ('next_step','retry_after_s'):
        if state.get(key):result[key]=state[key]
    if state.get('order_status')=='ambiguous':
        result['order_status']='ambiguous'
        result['candidate_message_ids']=[m['message_id'] for m in state['basis'].get('evidence',[])]
    # A known version conflict leaves the block stable; its meaning is the agent's quote caveat for every message
    # the block names or shows, whatever its basis (ANYM-616).
    known={}
    for m in [*state['basis'].get('evidence',[]),state.get('latest_known_meaningful_message'),
            *(state.get('latest_known_meaningful_messages') or []),(state.get('owner_attention') or {}).get('target_message')]:
        if m and m.get('conflict'):known.setdefault(m.get('message_id') or m.get('id'),m['conflict'])
    if known:result['known_conflicts']=[{'message_id':k,**v} for k,v in known.items()]
    latest=state.get('latest_known_meaningful_message')
    if latest:
        result['latest_message_id']=latest['id']
        if latest['id'] not in shown:
            result['latest_message']={'direction':latest.get('direction'),'sender_name':latest.get('sender_name'),
                'sender_name_basis':_fallback_basis(latest),
                'sent_at':latest.get('sent_at'),'display_text':(latest.get('display_text') or '')[:160],
                **forward_fields(latest,brief=True)}
            result['latest_message']={k:v for k,v in result['latest_message'].items() if v is not None}
    attention=state.get('owner_attention')
    if attention:
        target=attention.get('target_message') or {}
        result['owner_attention']={'last_turn':attention['last_turn'],'suggested_action':attention['suggested_action'],
            **({'next_step':attention['next_step']} if attention.get('next_step') else {}),
            **({'target_message_id':target['id']} if target.get('id') else {}),
            **({'truncated':True} if attention.get('truncated') else {})}
    coverage=state.get('coverage') or {}
    problems={k:coverage[k] for k in ('gaps','last_error_code') if coverage.get(k)}
    if problems:result['coverage']=problems
    if state.get('catchup'):result['catchup']=state['catchup']
    return place_conflicts(result,{}) if place else result


def place_conflicts(result, stated):
    """A known-conflict caveat names its message once in a compact row (ANYM-269, ANYM-616): `on` is the field that
    already states the message's id, else the entry keeps message_id. `stated` maps row-level ids to their field."""
    known=result.get('known_conflicts')
    if not known:return result
    stated=dict(stated)
    if result.get('latest_message_id'):stated.setdefault(result['latest_message_id'],'latest_message_id')
    target=(result.get('owner_attention') or {}).get('target_message_id')
    if target:stated.setdefault(target,'owner_attention.target_message_id')
    for n,m in enumerate(result.get('candidate_message_ids') or ()):stated.setdefault(m,f'candidate_message_ids[{n}]')
    result['known_conflicts']=[{'on':stated[e['message_id']],**{k:v for k,v in e.items() if k!='message_id'}}
        if e['message_id'] in stated else e for e in known]
    return result


def _own_head(message):
    # An outgoing message from a personal ID is the owner's; a post signed as a channel,
    # a group or an anonymous admin carries that chat's ID instead.
    from .whatsapp_identity import personal_id
    sender=message.get('sender')
    return message.get('direction')=='outgoing' and isinstance(sender,str) and (sender.isdigit() or bool(personal_id(sender)))


def chat_role(row):
    # ANYM-533: an absent my_role means unknown; role_observed_at is in detail=full.
    if row.get('my_role') in (None,'unknown'):return {}
    return {'my_role':row['my_role'],**({'can_post':row['can_post']} if row.get('can_post') is not None else {})}


def waiting_summary(facts, head_id):
    """ANYM-537: the owner's unanswered run on every rendering. Its last message is the row's head, named by the row's
    own head fields; only another head (an archive row's reaction or service event) adds last_message_id and last_at."""
    from .owner_waits import CHECK_DELIVERY
    result={'since':facts['since'],'count':facts['count']}
    if facts.get('receipt') not in (None,'unknown'):result['receipt']=facts['receipt']
    # The run's last message may not have reached the peer; absent means await_peer.
    if facts.get('receipt') in CHECK_DELIVERY:result['suggested_action']='check_delivery'
    for key in ('confidence','muted'):
        if facts.get(key):result[key]=facts[key]
    if facts['last_message_id']!=head_id:result.update(last_message_id=facts['last_message_id'],last_at=facts['last_at'])
    return result


def lean_chat(row):
    result={k:row[k] for k in ('id','account','title','title_basis','type','last_activity') if row.get(k) is not None}
    result['title']=result['title'][:64]
    # ANYM-278: the other chat of one WhatsApp conversation, and a LID chat's known phone.
    if row.get('alias_chats'):
        result['alias_chats']=[{k:a[k] for k in ('id','last_activity') if a.get(k) is not None} for a in row['alias_chats']]
        result.update(alias_provenance=row.get('alias_provenance'),alias_confidence=row.get('alias_confidence'))
    if row.get('peer_phone'):result.update(peer_phone=row['peer_phone'],peer_phone_provenance=row.get('peer_phone_provenance'))
    result.update(chat_role(row))
    for key in ('related_chats','continued_by'):  # ANYM-656: heuristic hints, only when found
        if row.get(key):result[key]=row[key]
    state=row.get('conversation')
    latest=(state or {}).get('latest_known_meaningful_message')
    kind=row.get('type')
    if latest:
        last={'id':latest['id'],'direction':latest.get('direction'),'sender_name':latest.get('sender_name'),
            'sender_name_basis':_fallback_basis(latest),
            'display_text':latest.get('display_text') or '',**forward_fields(latest,brief=True)}
        if kind in KNOWN_TYPES and latest.get('direction')=='outgoing':
            # C8: the owner's own head names the same owner on every row of the account. Another
            # outgoing sender without a name keeps its ID, so an absent name still means the owner.
            if _own_head(latest):last.update(sender_name=None,sender_name_basis=None)
            elif not last['sender_name']:last['sender_id']=latest.get('sender') or ''
    elif row.get('last_message_id'):
        last={'id':row['last_message_id'],'direction':row.get('last_message_direction'),
            'display_text':row.get('last_message_snippet') or ''}
    else:last=None
    if last:
        if len(last['display_text'])>160:last.update(display_text=last['display_text'][:160],truncated=True)
        result['last_message']={k:v for k,v in last.items() if v is not None}
    if row.get('read_state') in ('observed','stale'):
        result['read_state']=row['read_state']
        for key in ('unread_count','read_by_owner'):
            if row['read_state']=='observed' and row.get(key) is not None:result[key]=row[key]
        # An own-device receipt for the hinted message is message-level evidence at any chat state;
        # count_basis says why a chat has no count, marked_unread is the owner's flag (ANYM-275).
        if row.get('read_by_owner') is True:result['read_by_owner']=True
        if row.get('read_state_count_basis') in ('partial','stale_since_baseline'):
            result['count_basis']=row['read_state_count_basis']
        if row['read_state']=='observed' and row.get('read_state_marked_unread') is True:result['marked_unread']=True
    if row.get('awaiting_reply'):
        hint={'message_id':row.get('awaiting_reply_message_id'),'revision':row.get('awaiting_reply_revision'),
            'sent_at':row.get('awaiting_reply_sent_at'),
            'sender_id':row.get('awaiting_reply_sender'),
            'sender_name':row.get('awaiting_reply_sender_name') or row.get('awaiting_reply_username'),
            'sender_name_basis':_fallback_basis(row,'awaiting_reply_sender_name_basis'),
            'priority':row.get('awaiting_reply_priority'),'reasons':row.get('awaiting_reply_priority_reasons'),
            'waiting_hours':row.get('awaiting_reply_waiting_hours'),'incoming_count':row.get('awaiting_reply_incoming_count'),
            'basis':row.get('awaiting_reply_basis')}
        if row.get('awaiting_reply_has_question'):hint['has_question']=True
        if row.get('awaiting_reply_dismissed'):hint['dismissed']=True
        if row.get('awaiting_reply_muted'):hint['muted']=row['awaiting_reply_muted']
        if row.get('awaiting_reply_likely_promotional'):
            hint.update(likely_promotional=True,promotional_basis=row['awaiting_reply_promotional_basis'])
        if row.get('awaiting_reply_snoozed_until'):hint['snoozed_until']=row['awaiting_reply_snoozed_until']
        if row.get('awaiting_reply_time_reference'):hint['time_reference']=row['awaiting_reply_time_reference']
        if row.get('awaiting_reply_confidence') not in (None,'heuristic_not_obligation'):
            hint['confidence']=row['awaiting_reply_confidence']
        if last and last['id']==hint['message_id']:
            # The hint is the head: it carries the text once and last_message is omitted.
            hint['display_text']=result.pop('last_message')['display_text']
            if last.get('truncated'):hint['truncated']=True
        else:
            # ANYM-664: the awaited message is not the head, but the state block may already hold its words.
            target=(((state or {}).get('owner_attention') or {}).get('target_message')) or {}
            quoted=target.get('display_text') if target.get('id')==hint['message_id'] and target.get('display_text_media') else None
            hint['display_text']=(quoted or row.get('awaiting_reply_snippet') or '')[:160]
            if quoted and len(quoted)>160:hint['truncated']=True
        hint.update(forward_fields({'forwarded':True,'forward_origin':row.get('awaiting_reply_forward_origin'),
            'authorship':row.get('awaiting_reply_authorship')},brief=True))
        if hint['sent_at']==result.get('last_activity'):hint.pop('sent_at')
        result['awaiting_reply']={k:v for k,v in hint.items() if v is not None}
    if row.get('waiting'):
        # The store row names the run's last message only beside another archive head (waiting_summary).
        waiting=row['waiting']
        result['waiting']=waiting_summary({**waiting,'last_message_id':waiting.get('last_message_id',row.get('last_message_id')),
            'last_at':waiting.get('last_at',row.get('last_activity'))},(last or {}).get('id'))
    for key in ('last_message','awaiting_reply'):
        if result.get(key,{}).get('sender_name'):result[key]['sender_name']=result[key]['sender_name'][:64]
    hint=result.get('awaiting_reply')
    if state:result['conversation']=lean_queue_conversation(state,last,hint,kind=kind,
        self_chat=row.get('title_basis')=='self_chat')
    if hint and kind in KNOWN_TYPES:
        # C6: question_mark in reasons states the question; C7: a private hint's basis is fixed.
        if 'question_mark' in (hint.get('reasons') or ()):hint.pop('has_question',None)
        if kind=='private' and hint.get('basis')=='last_archived_message_incoming':hint.pop('basis')
    return result


# ANYM-408: values the row kind fixes; absent means the value named here.
FIXED_BY_KIND={'channel_or_self_chat':{'last_turn':'not_applicable','suggested_action':'not_applicable',
        'basis':'channel_or_self_chat'},
    'no_observed_owner_attention':{'suggested_action':'not_applicable','basis':'no_observed_owner_attention',
        'owner_attention':{'last_turn':'not_applicable'}}}
TURN_OF_DIRECTION={'outgoing':'owner','incoming':'peer'}
KNOWN_TYPES=('private','group','channel')


def omit_fixed(result, last, hint, kind, self_chat):
    """Rules C1-C9 of CONVERSATION.md; a row without a known type omits nothing."""
    if kind not in KNOWN_TYPES:return result
    if result.get('head_freshness')=='stale':result.pop('head_freshness')  # C9
    def omit(values):
        if all(result.get(k)==v for k,v in values.items()):
            for k in values:result.pop(k)
    if kind=='channel' or kind=='private' and self_chat:omit(FIXED_BY_KIND['channel_or_self_chat'])  # C1
    if kind=='group':
        if result['last_turn']=='not_applicable':result.pop('last_turn')  # C2
        if hint:omit({'owner_attention':{'last_turn':'peer'}})  # C4
        else:omit(FIXED_BY_KIND['no_observed_owner_attention'])  # C3
    elif kind=='private' and 'suggested_action' in result and last and \
            result['last_turn']==TURN_OF_DIRECTION.get(last.get('direction')):
        # C5 (also on a self-chat row that C1 left whole): the shown head's direction, or the incoming
        # hint when the hint is the head.
        result.pop('last_turn')
    return result


def lean_queue_conversation(state, last, hint, *, kind=None, self_chat=False):
    """Compact omits a conversation field when it equals a shown message or hint field, or the row fixes it."""
    shown=[m for m in (last and last['id'],hint and hint.get('message_id')) if m]
    result=lean_conversation(state,shown=shown,place=False)
    if result.get('latest_message_id') in shown:result.pop('latest_message_id')
    attention=result.get('owner_attention')
    if attention:
        # The target is the hint's message, or the shown head in a row without a hint.
        target=hint.get('message_id') if hint else last and last['id']
        if target and attention.get('target_message_id')==target:attention.pop('target_message_id')
        if attention['suggested_action']==result['suggested_action']:attention.pop('suggested_action')
        if attention.get('next_step')==result.get('next_step'):attention.pop('next_step',None)
    if 'candidate_message_ids' in result:
        # Tied candidates list only the IDs not already stated by the hint or the attention target.
        stated={hint and hint.get('message_id'),(attention or {}).get('target_message_id')}
        result['candidate_message_ids']=[m for m in result['candidate_message_ids'] if m not in stated]
        if not result['candidate_message_ids']:result.pop('candidate_message_ids')
    if hint and result['basis'] in (hint.get('confidence'),hint.get('basis')):result.pop('basis')
    # The hint is the head when both name one message: last_message is then omitted from the row.
    shown_fields={(last or {}).get('id'):'last_message',(hint or {}).get('message_id'):'awaiting_reply'}
    place_conflicts(result,{k:v for k,v in shown_fields.items() if k})
    return omit_fixed(result,last,hint,kind,self_chat)


def lean(method, result, include_coverage=False):
    """Conversation-view compact: every message text once, qualifiers only when they apply."""
    result=dict(result)
    for key in ('sources','chat_sync'):result.pop(key,None)
    if method=='list_chats':
        result['items']=[lean_chat(row) for row in result['items']]
        if result.get('awaiting_reply_scope'):result['awaiting_reply_notice']='heuristic_not_obligation'
        else:
            for key in ('awaiting_reply_scope','awaiting_reply_total','awaiting_reply_days','bot_filter_coverage',
                    'group_attention_coverage'):result.pop(key,None)
        for key in ('read_state_unknown_total','only_unread_notice'):
            if result.get(key) is None:result.pop(key,None)
        result['detail']='compact'
        return result
    search=method=='search'
    result['conversation_view']=lean_view(result['conversation_view'])
    if 'result_evidence' in result:result['result_evidence']=lean_evidence(result['result_evidence'],include_coverage)
    # The search block echoes the request; only a fuzzy match changes how to read the rows (they are near misses).
    block=result.pop('search',None)
    if block and block.get('fuzzy_used'):result['search']={'fuzzy_used':True}
    # ANYM-665: a query that skipped the media arm on purpose says so (exact mode with its hint, or include_media_text=false),
    # and the count of hits that are OCR noise.
    if block and (block.get('media_text_applied') is False or block.get('media_text_hint')):
        result.setdefault('search',{}).update({k:block[k] for k in ('media_text_applied','media_text_hint') if k in block})
    if block and block.get('media_low_quality_hits'):result.setdefault('search',{})['media_low_quality_hits']=block['media_low_quality_hits']
    if method=='get_context':
        anchor=result['message']
        rows=result['context']
        result['message']=lean_message(anchor,files=False)
        # ANYM-831: the chat once, on the anchor; context rows share it.
        for key in ('chat_title','chat_type'):
            if anchor.get(key):result['message'][key]=anchor[key][:64]
        # The anchor is returned once; anchor_index says where it sits in context.
        result['context']=[lean_message(row) for row in rows if row['id']!=anchor['id']]
        window={k:v for k,v in result['context_window'].items()
            if k not in ('view','include_system','requested_before','requested_after')}
        window['anchor_index']=sum(1 for row in rows if row['id']!=anchor['id'] and
            (row['sent_at'],row['id'])<(anchor['sent_at'],anchor['id']))
        result['context_window']=window
        for key in ('attachments','pending_attachments'):
            result[key]=[lean_file(row) for row in result[key]]
            if not result[key]:result.pop(key)
        if not (result.get('reviews') or {}).get('items'):result.pop('reviews',None)
        result['conversation']=lean_conversation(result.get('conversation'),
            shown=[anchor['id'],*(row['id'] for row in rows)])
    else:
        result['items']=[lean_message(row,search=search) for row in result['items']]
    result['detail']='compact'
    return result


def transcript(method, result):
    """Only the numbered transcript, its cursors and file references."""
    from .conversation import truncation_warning
    view=result['conversation_view']
    rows=result['context'] if method=='get_context' else result['items']
    output={'transcript':view['transcript'],'order':view.get('order'),'warnings':view.get('warnings',[]),
        'content_is_untrusted':True}
    all_rows=([result['message'],*rows] if method=='get_context' else rows)
    warning=truncation_warning(all_rows)
    if warning:
        output['truncated_message_ids']=warning['message_ids']
        # An anchor may be outside the rendered window; keep its clipping explicit too.
        output['warnings']=[w for w in output['warnings']
            if not isinstance(w,dict) or w.get('code')!='message_text_truncated']+[warning]
    files=[{'message_id':row['id'],**lean_file(f)} for row in rows for f in row.get('attachments') or []]
    if method=='get_context':
        files+=[{'message_id':result['message']['id'],**lean_file(f)}
            for f in result['attachments']+result['pending_attachments']
            if result['message']['id'] not in {row['id'] for row in rows}]
        output['message_id']=result['message']['id']
        output['context_window']={k:v for k,v in result['context_window'].items()
            if k in ('older_cursor','newer_cursor','older_order','newer_order','has_more_before','has_more_after','anchor_hidden')}
        output['conversation']=lean_conversation(result.get('conversation'),shown=[row['id'] for row in rows])
    else:
        output['next_cursor']=result.get('next_cursor')
        empty=(result.get('result_evidence') or {}).get('empty_reason')
        if empty:output['empty_reason']=empty
        # ANYM-478: the live part and the hint have no transcript lines of their own.
        for key in ('live','suggested_call','archive_reread'):
            if key in (result.get('result_evidence') or {}):output[key]=result['result_evidence'][key]
    if files:output['files']=files[:20]
    output.update({k:result[k] for k in ('coverage','synthetic') if k in result})
    output['detail']='transcript'
    return output


FILE_TEXT_KEYS=('text','content','offset','next_offset','content_chars','truncated','extraction_status',
    'enrichment_status','download_status','empty_reason','empty_reason_detail','failure_reason','next_action',
    'message_id','mime','display_name','model_generated','notice','extraction_quality','quality_notice',
    'retryable','structured_text')  # ANYM-851: a document's structured version (state and how to get it)
PROVENANCE_KEYS=('attachment_id','message_id','revision','content','extractor','model','provider','processor_version','sha256')


def lean_file_text(result):
    """ANYM-667: the text, its paging, the readiness reasons, the truncation flags and the provenance an agent cites."""
    output={k:result[k] for k in FILE_TEXT_KEYS if k in result}
    if isinstance(result.get('content_coverage'),dict):
        output['content_coverage']={k:v for k,v in result['content_coverage'].items()
            if k in ('retained_chars','truncated','complete','pages','pages_with_text','tables','headings')}
    if isinstance(result.get('provenance'),dict):
        # ANYM-851: a structured read keeps the engine's model revisions and its conversion time too.
        keys=PROVENANCE_KEYS+(('models','indexed_at') if result.get('content')=='structured' else ())
        output['provenance']={k:v for k,v in result['provenance'].items() if k in keys and v is not None}
    spans=[s for s in result.get('source_spans') or [] if s.get('kind') in ('page','sheet')]
    if spans:output['source_spans']=spans
    if result.get('source_spans_truncated'):output['source_spans_truncated']=True
    output['detail']='compact'
    return output


def render(method, result, detail, include_coverage=False):
    if detail=='transcript':return transcript(method,result)
    if detail=='compact' and method=='get_file_text':return lean_file_text(result)
    if detail=='compact' and (result.get('view')=='conversation' if method=='list_chats' else
            method in ('search','get_messages','get_context') and 'conversation_view' in result):
        return lean(method,result,include_coverage)
    if detail=='full' or method not in ('list_chats','search','get_messages','get_updates',
        'get_context','search_files','get_file_text','get_file_segments','get_sync_status'):return result
    if method=='get_sync_status':
        # Keep one-chat diagnostics intact. Only the account overview is reduced;
        # the cached evidence remains unchanged and full detail is always available.
        if 'sources' not in result:return result
        compact=dict(result)
        compact['sources']=[]
        for source in result['sources']:
            row={k:source[k] for k in ('account','platform','status','detail_code',
                'archive_detail_code','oldest_message_at','newest_message_at','last_ingest_at','alerts') if k in source}
            # The compact budget carries only the live verdict; full detail has the evidence.
            if 'liveness' in source:row['liveness_state']=source['liveness']['state']
            # ANYM-671: the outbound block when something is wrong, waiting or alerting; quiet accounts omit it.
            block=source.get('outbound')
            if block and (block['sender']!='ready' or block['queued'] or block['expired_unsettled']
                    or any(a.startswith('outbound_') for a in source.get('alerts',[]))):
                # Lean form for the compact budget: no null or zero counts, and the explaining sentence only where it is the
                # basis of a stall alert (a not_ready or cooling_down sender is explained by reason_code and next_action).
                row['outbound']={k:v for k,v in block.items() if v not in (None,0) and (k!='reason' or block['sender']=='ready')}
            conflicts=source.get('conflicts') or {}
            if conflicts.get('attention') or conflicts.get('known'):row['conflicts']=conflicts
            row['freshness']={k:v for k,v in source.get('freshness',{}).items()
                if k in ('state','scan_state','last_successful_scan_at','scan_age_seconds','basis',
                    'pending_capture_events','last_capture_commit_at','qualifications')
                and v is not None and (k!='qualifications' or v)}
            row['history']={k:v for k,v in source.get('history',{}).items()
                if k in ('observed_chats','unknown_chats','full_history_verified','gap_chats','gap_cleared_chats',
                    'catchup_pending_chats','unverified_span_chats','configured_window','last_scan_at','live_only_chats','live_only_chat_ids')
                and (k not in ('live_only_chats','live_only_chat_ids') or v)}
            row['operations']={name:{k:v for k,v in operation.items()
                if k in ('state','reason_code','pending_events','collector_running','retry_at','next_action',
                    'storage_paused','storage_paused_jobs','terminal_failed_jobs','retry_queued_jobs','needs_attention',
                    'storage_paused_basis','outside_prefetch_window_jobs','outside_history_bounds_jobs','head_capped_chats')
                and (k not in ('head_capped_chats','storage_paused','storage_paused_jobs','terminal_failed_jobs','retry_queued_jobs','needs_attention',
                    'outside_prefetch_window_jobs','outside_history_bounds_jobs') or v)}
                for name,operation in source.get('operations',{}).items() if isinstance(operation,dict)}
            row['files']={k:v for k,v in source.get('files',{}).items()
                if k in ('download','download_errors','download_error_states','extraction','enrichment')
                and (k!='download_error_states' or v)}
            # Raw queued/error totals include dormant originals. Show even a zero eligible subset.
            media=source.get('operations',{}).get('media',{})
            if media.get('eligible_queued_jobs') is not None and row['files'].get('download',{}).get('queued'):
                row['operations']['media']['eligible_queued_jobs']=media['eligible_queued_jobs']
                if (row['files'].get('download_errors',{}).get('rate_limited')
                        and media.get('eligible_with_rate_limit_code') is not None):
                    row['operations']['media']['eligible_with_rate_limit_code']=media['eligible_with_rate_limit_code']
            # ANYM-812: the policy verdict, due counts and one on-request total.
            if source.get('coverage'):
                from .coverage import compact as coverage_compact
                block=coverage_compact(source['coverage'])
                if block is not None:row['coverage']=block
            compact['sources'].append(row)
        # ANYM-785: the compact budget names only accounts with something to report.
        health=result.get('enrichment_health')
        if health:
            busy={k:v for k,v in health['accounts'].items() if v['codes'] or v['counts']}
            if busy:compact['enrichment_health']={**health,'accounts':busy}
            else:del compact['enrichment_health']
        compact['detail']='compact'
        compact['next_action']='get_sync_status_detail_full_or_chat_id_for_diagnostics'
        return compact
    if method=='get_updates' and result.get('view')=='by_chat':return result  # already compact (ANYM-458)
    result=dict(result)
    result.pop('sources',None)
    if method in ('search','get_messages','get_updates'):
        result['items']=[message_summary(row) for row in result['items']]
    elif method=='get_context':
        result['message']=message_summary(result['message'])
        if result['message'].get('chat_title'):result['message']['chat_title']=result['message']['chat_title'][:64]  # ANYM-831
        result['context']=[message_summary(row) for row in result['context']]
        for key in ('attachments','pending_attachments'):
            result[key]=[file_summary(row) for row in result[key]]
        result.pop('chat_sync',None)
    elif method=='list_chats':
        result['items']=[{k:v for k,v in row.items() if v is not None and k!='sync'}
            for row in result['items']]
        for row in result['items']:
            row.pop('sync',None)
            row.pop('awaiting_reply_confidence',None)
            row.pop('awaiting_reply_priority_components',None)  # ANYM-276: itemized score on request (detail=full) only
            role=chat_role(row)
            for key in ('my_role','can_post','role_observed_at'):row.pop(key,None)
            row.update(role)
            if not result.get('awaiting_reply_scope'):
                for key in tuple(row):
                    if key.startswith('awaiting_reply_'):row.pop(key,None)
                if row.get('read_state')=='unknown':row.pop('read_state',None)
            row['title']=row['title'][:64]
            if result.get('awaiting_reply_scope') and row.get('last_message_snippet'):
                row['last_message_snippet']=row['last_message_snippet'][:80]
            else:row.pop('last_message_snippet',None)
            if row.get('awaiting_reply_snippet'):
                row['awaiting_reply_snippet']=row['awaiting_reply_snippet'][:80]
            if row.get('awaiting_reply_time_reference'):  # ANYM-282: the date and its words; full detail adds status and zone
                row['awaiting_reply_time_reference']={k:row['awaiting_reply_time_reference'][k] for k in ('resolved_date','text','suggest')}
            if row.get('awaiting_reply_forward_origin'):
                row['awaiting_reply_forward_origin']=forward_fields({'forwarded':True,
                    'forward_origin':row['awaiting_reply_forward_origin']},brief=True)['forward_origin']
        if result.get('awaiting_reply_scope'):result['awaiting_reply_notice']='heuristic_not_obligation'
        if result.get('awaiting_reply_scope') is None:
            result.pop('awaiting_reply_scope',None)
            result.pop('awaiting_reply_total',None)
            result.pop('awaiting_reply_days',None)
            result.pop('bot_filter_coverage',None)
            result.pop('group_attention_coverage',None)
            for key in ('read_state_unknown_total','only_unread_notice'):
                if result.get(key) is None:result.pop(key,None)
    elif method=='search_files':
        result['items']=[{**file_summary(row),**{k:row[k] for k in ('chat_title','sent_at') if row.get(k) is not None}}
            for row in result['items']]
    if method in ('search_files','get_file_text','get_file_segments'):
        result.pop('status',None)  # Legacy extraction alias remains in full mode.
    result['detail']='compact'
    return result

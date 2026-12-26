"""Safe error classification; no SQL, payloads, filenames or credentials."""
from uuid import uuid4

from psycopg import OperationalError
from psycopg.errors import QueryCanceled, TransactionTimeout
from psycopg_pool import PoolTimeout


def classified(error):
    if isinstance(error,(QueryCanceled,TransactionTimeout)):return 'query_timeout'
    if isinstance(error,PoolTimeout):return 'service_busy'
    if isinstance(error,OperationalError):return 'service_unavailable'
    return getattr(error,'code','temporarily_unavailable')


EXPECTED={'invalid_utc_date':'ISO 8601 date-time with an offset, for example 2026-10-15T09:00:00Z',
    'invalid_limit':'integer from 1 to 100; get_context limit and counts from 0/1 to 50',
    'transcript_requires_conversation_view':'view=conversation (the MCP default; REST and SDKs default to view=archive)'}


def payload(error,operation='',request_id=None):
    code=classified(error)
    # chat_guard_unavailable (ANYM-736) queued nothing, so repeating the same call is safe.
    retry=code in ('query_timeout','service_busy','service_unavailable','temporarily_unavailable','chat_guard_unavailable')
    info={'error':code,'request_id':request_id or uuid4().hex,'retryable':retry}
    if hasattr(error,'fields'):info['fields']=error.fields
    if hasattr(error,'field_errors'):info['field_errors']=error.field_errors
    for name in ('hint','resets_in_seconds'):  # Reviewed constants and counters, never input values.
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-676: a refused press names the archived label and the unsupported kind, reviewed bot-supplied text.
    for name in ('archived_label','kind'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-531: the caller's own account and normalized number, and archive IDs the key may read.
    # ANYM-532: the normalized number the caller sent and the phone lookup's operation_id.
    for name in ('next_call','found_on_other_account','account','phone','operation_id'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-519: reviewed counters, states, steps and a header NAME, never a header value or secret.
    for name in ('retry_after_s','next_step','state','header','reason'):  # ANYM-935: target_protected names its reason
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-934: a delete_member_messages target of another chat names that chat's archive ID and type (a chat the
    # key may read), so a channel's comment points the agent to its discussion group.
    if hasattr(error,'other_chats'):info['other_chats']=error.other_chats
    # ANYM-520: a refused resume's test: its error code and HTTP status, never a response body, and the
    # endpoint version a new resume names.
    for name in ('test_error','http_status','version'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-545: rulebook v1 (AGENT_API.md) next, candidates and more; archive IDs and labels the key may read.
    for name in ('next','candidates','more'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-546: preview_stale's changed fields, fresh preview and its new confirm_token (the caller's own send).
    for name in ('changed','preview','confirm_token'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-736: a refused guarded send; counts and archive IDs the key may read, never message text or names.
    for name in ('newer_count','newer_count_capped','newer_outgoing_count','first_newer_message_id','newest_message_id'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-748: a refused duplicate names the caller's own earlier request_id and its status, never text or send_id.
    for name in ('earlier_request_id','earlier_status'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-464: a refused duplicate scheduled send names Telegram's scheduled-list ID; an ID, never text.
    if hasattr(error,'scheduled_message_id'):info['scheduled_message_id']=error.scheduled_message_id
    # ANYM-928: a refused mention names its item index and the text's UTF-16 length, never the text.
    for name in ('index','text_utf16_length'):
        if hasattr(error,name):info[name]=getattr(error,name)
    # ANYM-848: a refused wake target names the caller's own targets (IDs, labels, threads, states, versions), the
    # operator's disable reason and the limit; never another key's ID.
    for name in ('disabled_reason','wake_target','wake_targets'):
        if hasattr(error,name):info[name]=getattr(error,name)
    if code=='wake_target_limit' and hasattr(error,'max'):info['max']=error.max
    # ANYM-795: a refused prepare's scope, count and cap; only these codes, these names are common attributes.
    # ANYM-183: a refused subscription create or resume names the key's active count and its cap.
    if code in ('upload_limit','subscription_limit'):
        for name in ('limit','active','max'):
            if hasattr(error,name):info[name]=getattr(error,name)
    if retry:info['retry_after_seconds']=2
    if code in EXPECTED:info['expected']=EXPECTED[code]
    if operation in ('search','search_files'):info['results_state']='not_returned_due_to_error'
    # Narrowing helps a slow or busy query, not a rejected parameter.
    if operation in ('search','search_files') and retry:
        # ANYM-665: a media search that timed out names the cheaper call first.
        info['next_action']=getattr(error,'next_action','narrow_account_chat_or_date_filters')
        info['fallback']='get_messages_for_known_chat_then_get_context' if operation=='search' else 'get_file_text_for_known_attachment_then_get_context'
    elif hasattr(error,'next_action'):info['next_action']=error.next_action
    elif code in ('not_found','forbidden'):
        info['next_action']='check_reference_and_permitted_scope'
    elif code=='key_expired':info['next_action']='ask_operator_to_issue_a_new_key'  # an expired key cannot be extended
    elif code=='cursor_changed':info['next_action']='restart_query_without_cursor'
    elif code=='subscription_conflict':
        info['next_action']='get_subscription_then_retry_with_current_version'
    elif code in ('subscription_access_changed','subscription_closed'):
        info['next_action']='create_new_subscription_after_checking_scope'
    elif code=='subscription_limit':
        info['next_action']='ask_operator_to_review_subscription_budget'
    else:info['next_action']='retry_after_delay' if retry else 'check_parameters'
    return info

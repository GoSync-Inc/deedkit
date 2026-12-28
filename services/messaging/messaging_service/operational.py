"""Bounded operational diagnostics; never provider payloads or credentials."""
from datetime import datetime, timezone
import re
from .error_codes import CODES
from .status_details import describe

TERMINAL = {
    'whatsapp_logged_out':'relink_in_owner_terminal',
    'whatsapp_pairing_required':'relink_in_owner_terminal',
    'provider_auth_failed':'relink_in_owner_terminal',
    'whatsapp_identity_mismatch':'check_configured_account_identity',
    'telegram_pairing_required':'relink_in_owner_terminal',
    'telegram_identity_mismatch':'check_configured_account_identity',
}
# The code lists live in error_codes.json (parity with the Go and JS copies: tests/test_error_code_parity.py).
CONNECTION_ERRORS = set(CODES['connection_errors'])
MEDIA_ERRORS = set(CODES['media_errors'])
# Why a queued original is not automatic work of the current run (ANYM-284).
INELIGIBLE = ('outside_prefetch_window','outside_history_bounds','history_bound_unknown','collection_excluded',
    'group_chat_on_request','channel_on_request')  # the last two: ANYM-805
LOCAL_STORAGE_ERRORS = {'storage_unavailable','media_storage_unavailable'}
RECOVERY_STATES = ('queued','running','recovered','provider_unavailable','still_failing','refused')
# The fixed causes of a fail-closed live capture write (ANYM-352).
CAPTURE_STOP_DETAILS = {'spool_full','disk_reserve','spool_io_error','capture_error'}
# Which bound a capture_overload stop tripped (ANYM-291); status and supervisor line only, not telemetry.
OVERLOAD_STOP_DETAILS = {'waiters_limit','slot_wait_timeout'}
# How the WhatsApp adapter child ended when it recorded no failure code (a bare provider_disconnected):
# exit status 0, 1, 2 (whatsmeow: Go's unrecovered panic or fatal error; webjs: status 2 only), another
# status, SIGKILL (OOM or forced) or another signal.
CHILD_EXIT_DETAILS = {'exit_clean','exit_error','exit_panic','exit_other','exit_killed','exit_signal'}
# Fixed codes each collector prints to its supervisor when it stops.
SUPERVISOR_STOP_CODES = {component:frozenset(codes) for component,codes in CODES['supervisor_stop_codes'].items()}
PHASE_STATES = {
    'connection':{'connecting','connected','retry_wait','blocked','stopped'},
    'live_capture':{'starting','receiving','backlogged','paused','stopped'},
    'history':{'scanning','waiting','error','stopped'},
}
PHASE_REASONS = CONNECTION_ERRORS | {'provider_ready','capture_ready','capture_draining','capture_quarantined',
    'collector_shutdown','history_scan','history_scan_finished','provider_temporarily_unavailable',
    'collector_starting','operator_resumed'}
# Stop codes a collector's telemetry event may carry (ANYM-292): never exception text.
# Qualified codes come only from a fixed detail: Telegram's capture detail, WhatsApp's child exit.
TELEMETRY_STOP_CODES = {component:frozenset(codes|CONNECTION_ERRORS) for component,codes in SUPERVISOR_STOP_CODES.items()}
TELEMETRY_STOP_CODES['telegram'] |= {'durable_capture_failed.'+detail for detail in CAPTURE_STOP_DETAILS}
TELEMETRY_STOP_CODES['whatsapp'] |= {'provider_disconnected.'+detail for detail in CHILD_EXIT_DETAILS}


def collector_stop(exc, component):
    """Supervisor code, fixed capture detail and telemetry code of a collector stop; never raises."""
    # Exception strings from providers can contain private requests; only an exact
    # built-in str equal to a fixed code passes (a str subclass could fake equality).
    try:text=str(exc)
    except Exception:text=''
    if type(text) is not str:text=''
    code=text if text in SUPERVISOR_STOP_CODES[component] else 'collector_failed'
    detail=None
    if component=='telegram' and text in ('durable_capture_failed','capture_overload'):
        try:detail=getattr(exc,'detail',None)
        except Exception:detail=None
        allowed=CAPTURE_STOP_DETAILS if text=='durable_capture_failed' else OVERLOAD_STOP_DETAILS
        if type(detail) is not str or detail not in allowed:detail=None
    elif component in ('telegram','whatsapp') and text=='provider_disconnected':
        try:detail=getattr(exc,'detail',None)
        except Exception:detail=None
        allowed=CHILD_EXIT_DETAILS if component=='whatsapp' else ('holder_restart','session_window')
        if type(detail) is not str or detail not in allowed:detail=None
    # A qualified code comes only from the fixed detail, never from exception text.
    # A Telegram socket closing in a planned window is still the same disconnect signal.
    event=(text+'.'+detail if detail and (text=='durable_capture_failed' or component=='whatsapp') else
        text if text in SUPERVISOR_STOP_CODES[component] or text in CONNECTION_ERRORS else 'collector_failed')
    return code,detail,event


# The account owner's own provider ID as its collector verified it at connect: Telegram's
# get_me() user ID, WhatsApp's expected_wid phone-number form (never a LID).
SELF_PROVIDER_ID = {'telegram':re.compile(r'[1-9][0-9]{0,19}'),'whatsapp':re.compile(r'[0-9]{5,20}@c\.us')}


def identity_safe(column):
    """SQL for `column` (a collector_health.operations) with `identity` kept only in its written
    shape, so the driver never decodes another stored value there (ANYM-470)."""
    i=column+"->'identity'"
    return (f"CASE WHEN NOT ({column} ? 'identity') THEN {column} "
        f"WHEN jsonb_typeof({i})='object' AND jsonb_typeof({i}->'self_provider_id')='string' "
        f"AND coalesce(jsonb_typeof({i}->'verified_at'),'string')='string' "
        f"THEN ({column}-'identity')||jsonb_build_object('identity',jsonb_strip_nulls(jsonb_build_object("
        f"'self_provider_id',{i}->'self_provider_id','verified_at',{i}->'verified_at'))) "
        f"ELSE {column}-'identity' END")


def self_provider_id(platform, value):
    """The value when it has its platform's exact form, else None."""
    pattern=SELF_PROVIDER_ID.get(platform)
    return value if type(value) is str and pattern is not None and pattern.fullmatch(value) else None


def operations(row, history, files, now=None, *, eligibility=None):
    now=now or datetime.now(timezone.utc)
    phases=dict(row.get('operations') or {})
    # The owner's verified ID is returned only by capabilities (ANYM-470).
    phases.pop('identity',None)
    contact=phases.pop('contact_book',None)
    if contact and datetime.fromisoformat(contact['retry_at'])>now:
        phases['contact_book']={**contact,'state':'retry_wait','reason_code':'rate_limited'}
    lease=row.get('collector_lease_until')
    running=lease is not None and lease>now
    # Losing the reader lease invalidates its observation, but says nothing
    # about whether the separate holder still has a provider connection.
    holder=phases.get('holder')
    if not running and isinstance(holder,dict) and holder.get('state')=='attached':
        phases['holder']={**holder,'reported_state':'attached','state':'unconfirmed'}
    for key in ('connection','live_capture'):
        phase=dict(phases.get(key) or {'state':'unknown','reason_code':'not_checked',
            'changed_at':None,'observed_at':None,'next_action':'check_collector_health'})
        phase['collector_running']=running
        phase['detail']=describe(phase['reason_code'])
        # Retain the actual failure and retry/action evidence even when stopped.
        if not running and phase['state'] not in ('blocked','retry_wait','unknown'):
            phase['reported_state']=phase['state'];phase['state']='not_running'
        phases[key]=phase
    gaps=history.get('gap_chats',0)
    phase=dict(phases.get('history') or {})
    phase.update(state='partial_with_gaps' if gaps else
        'partial_with_errors' if row.get('detail_code') in ('configured_chat_unavailable',
            'whatsapp_chat_unavailable','provider_temporarily_unavailable','discovery_provider_error') else
        'traversing' if history.get('catchup_pending_chats') or
            history.get('configured_window',{}).get('in_progress') or
            history.get('unbounded_history',{}).get('in_progress') else 'partial',
        full_history_verified=False, collector_running=running)
    phases['history']=phase
    counts=files['download'];errors=files.get('download_errors',{})
    error_states=files.get('download_error_states',{})
    ineligible={}
    if eligibility is not None:
        # Pending work is what the current run can download by itself: an unexpired
        # request or the published window (ANYM-284). Other queued jobs keep their
        # recorded code in `errors` but are reported by why they wait instead.
        eligible=eligibility['queued'].get('eligible',{})
        error_states={code:{state:n for state,n in {**error_states.get(code,{}),'queued':eligible.get(code,0)}.items() if n}
            for code in set(error_states)|{code for code in eligible if code is not None}}
        error_states={code:states for code,states in error_states.items() if states}
        ineligible={reason:sum(eligibility['queued'].get(reason,{}).values())
            for reason in INELIGIBLE}
    diagnostics=[]
    # ANYM-815: failed WhatsApp jobs whose message was older than the media retention when queued read as likely
    # expired; the recorded code stays in `errors` and as `recorded_code`, the counts and needs_attention unchanged.
    expired=files.get('download_likely_expired',{})
    for code in sorted(errors if eligibility is None else error_states):
        states=error_states.get(code)
        if states:
            for state,number in sorted(states.items()):
                old=min(number,expired.get(code,0)) if state=='failed' else 0
                if old:diagnostics.append({'reason_code':'provider_media_likely_expired','count':old,'job_state':state,
                    'recorded_code':code,**describe('provider_media_likely_expired',job_state=state)})
                if number-old:diagnostics.append({'reason_code':code,'count':number-old,'job_state':state,
                    **describe(code,job_state=state)})
        else:diagnostics.append({'reason_code':code,'count':errors[code],**describe(code)})
    diagnostics.extend({'reason_code':reason,'count':number,'job_state':'queued',**describe(reason)}
        for reason,number in ineligible.items() if number)
    fallback=errors if eligibility is None else {}
    storage_paused=error_states.get('paused_storage',{}).get('queued',fallback.get('paused_storage',0))
    storage_unavailable=error_states.get('storage_unavailable',{}).get('queued',fallback.get('storage_unavailable',0))
    retry_queued=sum(states.get('queued',0) for code,states in error_states.items()
        if code not in ('paused_storage','storage_unavailable','retry_exhausted'))
    eligible_queued=sum(eligibility['queued'].get('eligible',{}).values()) if eligibility is not None else None
    phases['media']={'state':'processing' if counts['leased'] else
        'storage_unavailable' if storage_unavailable else
        'paused_storage' if (storage_paused if eligibility is not None else errors.get('paused_storage')) else
        'needs_attention' if counts['failed'] else
        'queued' if (eligible_queued if eligibility is not None else counts['queued']) else 'idle',
        'counts':counts,'errors':errors,'diagnostics':diagnostics,'independent_of_connection':True,
        'storage_paused_jobs':storage_paused,'storage_paused':bool(storage_paused),
        'storage_paused_basis':'unknown' if eligibility is None else 'eligible_jobs',
        'prefetch_window_days':eligibility['prefetch_days'] if eligibility is not None else None,
        'eligible_queued_jobs':eligible_queued,
        'eligible_with_rate_limit_code':eligible.get('rate_limited',0) if eligibility is not None else None,
        **{reason+'_jobs':ineligible.get(reason) for reason in INELIGIBLE},
        'storage_unavailable_jobs':storage_unavailable,
        'terminal_failed_jobs':counts['failed'],'needs_attention':bool(counts['failed']),
        'retry_queued_jobs':retry_queued,
        # ANYM-816: the operator recovery of failed originals, by state (media_recovery.STATES).
        # None: this database or role cannot read them (status of a schema-67 database), not zero.
        'recovery':files.get('download_recovery')}
    return phases


LIVE_CONFIRM_SECONDS=60
RECENT_LIVE_EVENT_SECONDS=300


def _time(value):
    if isinstance(value,datetime):return value
    try:return datetime.fromisoformat(value) if isinstance(value,str) else None
    except ValueError:return None


def liveness(phases, now=None):
    """Live-session health, independent of new messages and of history coverage."""
    now=now or datetime.now(timezone.utc)
    connection=phases.get('connection') or {}
    capture=phases.get('live_capture') or {}
    # The drain loop refreshes live_capture about every 15 seconds and runs only
    # while the provider session is open; a disconnect ends the collector run.
    confirmed=_time(capture.get('observed_at')) if capture.get('state') in ('receiving','backlogged') else None
    age=round(max(0,(now-confirmed).total_seconds()),1) if confirmed else None
    last=capture.get('last_commit') or {}
    event=_time(last.get('committed_by'))
    pending=capture.get('pending_events')
    if connection.get('collector_running') is not True:state='collector_not_running'
    elif connection.get('state')=='blocked':state='blocked'
    elif connection.get('state')!='connected':state='not_connected'
    elif age is None or age>LIVE_CONFIRM_SECONDS:state='unconfirmed'
    elif pending:state='capture_backlogged'
    elif event and (now-event).total_seconds()<=RECENT_LIVE_EVENT_SECONDS:state='receiving'
    else:state='idle_connected'
    return {'state':state,'connected':state in ('receiving','idle_connected','capture_backlogged'),
        'quiet_but_healthy':state=='idle_connected',
        'session_confirmed_at':confirmed.isoformat() if confirmed else None,'confirmation_age_seconds':age,
        'confirm_window_seconds':LIVE_CONFIRM_SECONDS,
        'last_live_event_at':event.isoformat() if event else None,'last_live_event_origin':last.get('origin'),
        'pending_live_events':pending,'basis':'collector_drain_refresh_while_provider_session_open',
        'notice':'Independent of new messages, history gaps and catch-up. Confirms an open provider session, '
            'not that every provider callback was delivered.'}

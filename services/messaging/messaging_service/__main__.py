"""Operator CLI: administration remains local/SSH-only, not an MCP tool."""
import argparse
import json
import os
from pathlib import Path
import stat
import sys

from .store import Store, caller_token, name_sessions, operation_name, revocable_token
from .policy import PERMISSIONS, UNSET, key_id, principal_id
from .messenger_operations import OPERATIONS

KEY_INFO_BYTES=64*1024
TOKEN_BYTES=4096


def read_token(path):
    # ANYM-495: the caller's token from an owner-only regular file, or stdin; never printed.
    if str(path)=='/dev/stdin':raw=sys.stdin.buffer.read(TOKEN_BYTES+1)
    else:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode&0o077:raise ValueError('unsafe_token_file')
            raw=os.read(fd,TOKEN_BYTES+1)
        finally:os.close(fd)
    lines=raw.decode(errors='replace').splitlines() if len(raw)<=TOKEN_BYTES else []
    if len(lines)!=1:raise ValueError('invalid_key')
    return caller_token(lines[0].strip())


def migrate_expand(args, parser):
    # ANYM-596: one bounded connection and no application pool; the answer is the last JSON line, a fixed error code
    # and exit 1 on refusal. PostgreSQL's message is never printed: psycopg's own logger is off in this process.
    # A committed --plan prints {"transaction_ms": N} on the line before it (the rehearsal's time; a reader of the
    # last line alone, an older deploy tool, ignores it).
    import logging
    from . import store
    if args.status not in (None,'ledger') or not (args.status or args.plan): parser.error('migrate-expand requires --plan or --status')
    logging.getLogger('psycopg').disabled=True
    timing={}
    try:
        dsn=Path(os.environ['DATABASE_URL_FILE']).read_text().strip()
        name=os.environ.get('PGAPPNAME') or None
        if args.status: result=store.expand_status(dsn,name)
        else:
            try: plan=json.loads(args.plan.read_text())
            except (OSError,ValueError): raise store.ExpandError('plan_invalid') from None
            result=store.migrate_expand(dsn,plan if isinstance(plan,dict) else {},application_name=name,timing=timing)
    except store.ExpandError as error: result=error.code
    except Exception: result='failed'
    if isinstance(result,dict) and 'transaction_ms' in timing: print(json.dumps({'transaction_ms':timing['transaction_ms']}))
    print(json.dumps(result if isinstance(result,dict) else {'error':result}))
    return 0 if isinstance(result,dict) else 1

def main():
    from .telemetry import configure
    parser=argparse.ArgumentParser()
    parser.add_argument('command',choices=['serve','init','migrate','issue-key','revoke-key',
        'replay','snapshot','verify-restore','quarantine-restore','register-account',
        'set-access','list-keys','audit-tail','set-sending','set-key-permissions',
        'set-messenger-operations','extend-key','set-feedback-status','export-feedback','record-feedback-projection','get-feedback-projection',
        'release-retention-hold',
        'set-subscription-retention','link-person','unlink-person','delete-person','list-people','set-person-channel','key-info',
        'principal-info','delivery-endpoints-list','disable-delivery-endpoint','enable-delivery-endpoint',
        'reload-delivery-policy','set-delivery-features','migrate-expand','set-module-cursor','abandon-module-gap',
        'module-router-status','set-dynamic-subscriptions','set-source-filters',
        'set-source-exclusions','wake-targets-list','disable-wake-target','enable-wake-target','sync-latency',
        'session-claim-list','session-claim-release','link-module','unlink-module',
        'android-wake-binding-info','android-wake-binding-enroll','android-wake-binding-change'])
    parser.add_argument('--principal')
    parser.add_argument('--accounts',nargs='+')
    parser.add_argument('--key-file',type=Path)
    parser.add_argument('--key-id',help='Public credential UUID; never the token or its hash')
    parser.add_argument('--device',help='android-wake-binding-info: the exact device ID of that principal and key')
    parser.add_argument('--token-file',type=Path,help='issue-key: an existing owner-only file (or /dev/stdin) with the caller\'s token')
    parser.add_argument('--operation-id',help='issue-key, key-info: 1-128 of [A-Za-z0-9._/-]; the same request again replays')
    parser.add_argument('--check',action='store_true',
        help='issue-key, extend-key, revoke-key, list-keys, key-info, principal-info: validate and report the schema, write nothing; '
        'android-wake-binding-enroll/change: validate and propose in a read-only transaction')
    parser.add_argument('--all',action='store_true',dest='all_keys',help='list-keys: every key of every principal; enable-wake-target: every operator-disabled target (with --principal, its own)')
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--chats',nargs='*',default=UNSET)
    group.add_argument('--all-chats',action='store_true')
    parser.add_argument('--permissions',nargs='*',default=UNSET,choices=sorted(PERMISSIONS))
    parser.add_argument('--key-permissions',nargs='*',default=UNSET,choices=sorted(PERMISSIONS),
        help='issue-key: independently narrow this key within the principal permission ceiling')
    parser.add_argument('--operations',nargs='*',default=UNSET,choices=sorted(OPERATIONS),
        help='set-messenger-operations: explicit account opt-in; an empty list disables all')
    state=parser.add_mutually_exclusive_group()
    state.add_argument('--enable',action='store_true')
    state.add_argument('--disable',action='store_true')
    parser.add_argument('--limit',type=int,default=50)
    parser.add_argument('--window-h',type=int,choices=(1,24,72,168),default=24,
        help='sync-latency: the percentile window in hours (ANYM-865)')
    parser.add_argument('--key-permissions-of',metavar='KEY_ID',
        help='issue-key: the new key gets this key\'s stored ceiling as is, NULL included (ANYM-496)')
    parser.add_argument('--new-principal',action='store_true',
        help='issue-key: refuse principal_exists instead of rewriting an existing principal (ANYM-496)')
    parser.add_argument('--days',type=int,help='issue-key: 1-365 (default 7); extend-key: required, 1-365')
    parser.add_argument('--input',type=Path)
    parser.add_argument('--file',type=Path,help='record-feedback-projection: a JSON file, or /dev/stdin, with {"projections": [...]} (ANYM-988)')
    parser.add_argument('--spool',type=Path)
    parser.add_argument('--snapshot-dir',type=Path)
    parser.add_argument('--dump-command',help='Operator-only JSON argv; never a shell string')
    parser.add_argument('--recovery-config',type=Path,help='Private operator JSON: quiesced sessions/settings/spools')
    parser.add_argument('--account')
    parser.add_argument('--generation',type=int,help='session-claim-release: the generation the operator read')
    parser.add_argument('--holder-id',help='session-claim-release: the holder_id the operator read')
    parser.add_argument('--host-id',help='session-claim-release: the host_id the operator read')
    parser.add_argument('--platform',choices=['telegram','whatsapp'])
    parser.add_argument('--label')
    parser.add_argument('--include-chats',nargs='*',default=[])
    parser.add_argument('--exclude-chats',nargs='*',default=[])
    parser.add_argument('--discover-chats',action='store_true')
    parser.add_argument('--synthetic',action='store_true')
    parser.add_argument('--id',nargs='+',dest='feedback_ids',
        help='set-feedback-status: 1-100 feedback UUIDs; disable-/enable-delivery-endpoint: one endpoint UUID; '
        'disable-/enable-wake-target: one wake target UUID')
    parser.add_argument('--status',nargs='?',const='ledger',
        help='set-feedback-status: received, accepted, declined, duplicate, fixed or verify_requested; migrate-expand: alone, read the ledger only')
    parser.add_argument('--plan',type=Path,help='migrate-expand: JSON {base, target, roles: {file: {bytes, sha256}}}')
    parser.add_argument('--fixed-in',help='set-feedback-status: deedkit@<40-hex SHA> or anymsg@<semver>')
    parser.add_argument('--spec',help='set-feedback-status: ANYM-<n>')
    parser.add_argument('--duplicate-of',help='set-feedback-status: a feedback UUID of the same key')
    parser.add_argument('--note',help='set-feedback-status: at most 280 characters, no control characters')
    parser.add_argument('--unchanged-since',help='set-feedback-status: ISO 8601 time with an offset; change nothing if any item changed after it')
    parser.add_argument('--not-after',help='set-feedback-status: ISO 8601 time with an offset; change nothing once the database clock is past it')
    parser.add_argument('--since',help='export-feedback: ISO 8601 time with an offset; submissions created since then')
    parser.add_argument('--changed-since',help='export-feedback: ISO 8601 time with an offset; dispositions changed since then')
    parser.add_argument('--page',help='export-feedback: next_page of the same export')
    parser.add_argument('--overlap',type=int,help='export-feedback: minutes before --since/--changed-since, 2-1440 (default 10)')
    parser.add_argument('--subscription-ids',nargs='+',help='release-retention-hold: subscription UUIDs')
    parser.add_argument('--all-subscriptions',action='store_true',help='release-retention-hold: every held subscription')
    parser.add_argument('--sender',help='link-person/unlink-person: exact provider sender ID (sender_id from search_people)')
    parser.add_argument('--module',help='link-module/unlink-module: calls (ANYM-564)')
    parser.add_argument('--module-principal',help='link-module: the calls principal whose calls wake this principal')
    parser.add_argument('--person',help='link-person: add to this person UUID (default: a new person); delete-person, list-people')
    parser.add_argument('--purpose',choices=['message','call'],help='set-person-channel: the purpose of the preference')
    parser.add_argument('--clear',action='store_true',help='set-person-channel: clear the preference instead of --account')
    parser.add_argument('--source',help='set-module-cursor, abandon-module-gap: deedkit:calls, deedkit:calendar or deedkit:recordings')
    parser.add_argument('--after',type=int,help='set-module-cursor: the exclusive module seq to read after; abandon-module-gap: the gap\'s after_seq')
    parser.add_argument('--gap-kind',choices=['quarantine','retention_gap'],help='abandon-module-gap: the open gap\'s kind')
    args=parser.parse_args()
    if args.command=='migrate-expand': return migrate_expand(args,parser)
    if args.command == 'serve':
        # ANYM-842: the API's sessions carry its name; the HTTP plan's generation API runs with DEEDKIT_RELEASE_ID.
        name_sessions('http-api' if os.environ.get('DEEDKIT_RELEASE_ID') else 'api')
        configure('gateway')
    dsn=Path(os.environ['DATABASE_URL_FILE']).read_text().strip()
    public_url=os.environ.get('PROBE_PUBLIC_URL','http://127.0.0.1:18940')
    store=Store(dsn,Path(os.environ.get('PROBE_FILES','./probe-files')),public_url)
    try:
        if args.command=='init':
            store.migrate(); store.seed()
            print(json.dumps({'initialized':True,'synthetic':True}))
        elif args.command=='migrate':
            store.migrate()
            with store.pool.connection() as c:
                version=int(c.execute("SELECT value FROM probe_metadata WHERE name='schema_version'").fetchone()['value'])
            print(json.dumps({'schema_version':version}))
        elif args.command=='register-account':
            if not args.account or not args.platform or not args.label:
                parser.error('register-account requires --account, --platform and --label')
            from .archive import Archive
            Archive(store).register(args.account,args.platform,args.label,synthetic=args.synthetic,
                include_chats=args.include_chats,exclude_chats=args.exclude_chats,discover=args.discover_chats)
            print(json.dumps({'registered':True,'account':args.account,'provider_connected':False}))
        elif args.command=='set-sending':
            if not args.account or not (args.enable or args.disable):
                parser.error('set-sending requires --account and --enable or --disable')
            from .archive import Archive
            Archive(store).set_sending(args.account,args.enable)
            print(json.dumps({'account':args.account,'send_enabled':args.enable}))
        elif args.command=='set-messenger-operations':
            if not args.account or args.operations is UNSET:
                parser.error('set-messenger-operations requires --account and explicit --operations')
            store.set_messenger_operations(args.account,args.operations)
            print(json.dumps({'account':args.account,'operations_enabled':args.operations}))
        elif args.command=='replay':
            if not args.input or not args.spool: parser.error('replay requires --input and --spool')
            from .archive import Archive
            from .spool import DurableSpool
            from .envelope import MAX_ENVELOPE
            queue=DurableSpool(args.spool); archive=Archive(store); queued=0
            with args.input.open('rb') as source:
                while line:=source.readline(MAX_ENVELOPE+2):
                    if len(line)>MAX_ENVELOPE+1: raise ValueError('envelope_too_large')
                    queue.put(json.loads(line)); queued+=1
                    queue.drain(archive.ingest,limit=100)
            drained=queue.drain(archive.ingest)
            print(json.dumps({'queued':queued,'final_drain':drained}))
        elif args.command in ('snapshot','verify-restore','quarantine-restore'):
            from .backup import create_snapshot,verify_snapshot,quarantine_restore
            if args.command=='quarantine-restore':
                quarantine_restore(store); print(json.dumps({'collectors_disabled':True,'api_keys_revoked':True}))
            else:
                if not args.snapshot_dir: parser.error('requires --snapshot-dir')
                if args.command=='snapshot':
                    if not args.dump_command: parser.error('snapshot requires --dump-command')
                    recovery=None
                    if args.recovery_config:
                        from .telegram_collector import private_json
                        recovery=private_json(args.recovery_config)
                    result=create_snapshot(store,args.snapshot_dir,json.loads(args.dump_command),recovery)
                else: result=verify_snapshot(store,args.snapshot_dir)
                print(json.dumps(result))
        elif args.command=='issue-key':
            if not args.principal or not args.accounts or bool(args.key_file)==bool(args.token_file):
                parser.error('issue-key requires --principal, --accounts and exactly one of --key-file or --token-file')
            if bool(args.token_file)!=bool(args.operation_id):parser.error('--token-file and --operation-id go together')
            days=7 if args.days is None else args.days
            options=dict(chats=None if args.all_chats else args.chats,permissions=args.permissions,
                         key_permissions=args.key_permissions,new_principal=args.new_principal,
                         key_permissions_of=args.key_permissions_of)
            if args.check:
                # The issue's own validation (accounts, chats, permission ceilings, operation replay), no write.
                principal_id(args.principal)
                if not 1<=days<=365:raise ValueError('invalid_key_lifetime')
                if args.token_file:operation_name(args.operation_id)
                token=read_token(args.token_file) if args.token_file else None
                if args.key_file and (args.key_file.exists() or args.key_file.is_symlink()):raise ValueError('key_file_exists')
                result=store.check_schema()
                if result['check']=='ok' or not args.token_file:
                    store.issue_key(args.principal,args.accounts,days,**options,token=token,
                                    operation_id=args.operation_id,check=True)
                print(json.dumps(result))
            elif args.token_file:
                # ANYM-495: the caller wrote the token durably first; only its digest is stored, nothing is written.
                print(json.dumps(store.issue_key(args.principal,args.accounts,days,**options,
                    token=read_token(args.token_file),operation_id=args.operation_id)))
            else:
                # Reserve the output first; never silently replace a user's active credential.
                fd=os.open(args.key_file,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                with os.fdopen(fd,'w') as out:
                    out.write(store.issue_key(args.principal,args.accounts,days,**options)+'\n')
                print(json.dumps({'issued':True,'principal':args.principal,'key_file':str(args.key_file)}))
        elif args.command=='revoke-key':
            if bool(args.key_file)==bool(args.key_id):parser.error('revoke-key requires exactly one of --key-file or --key-id')
            if args.check:
                if args.key_id:key_id(args.key_id)
                else:revocable_token(args.key_file.read_text().strip())
                print(json.dumps(store.check_schema()))
            else:
                count=store.revoke(args.key_file.read_text().strip() if args.key_file else None,credential_id=args.key_id)
                print(json.dumps({'revoked':count}))
        elif args.command=='extend-key':
            if not args.key_id or args.key_file or args.days is None:
                parser.error('extend-key requires --key-id and --days, never --key-file')
            if args.check:
                key_id(args.key_id)
                if not 1<=args.days<=365:raise ValueError('invalid_key_lifetime')
                print(json.dumps(store.check_schema()))
            else:print(json.dumps(store.extend_key(args.key_id,args.days)))
        elif args.command in ('link-person','unlink-person'):
            # ANYM-283: owner-made links only; an agent key has no path to these.
            if not args.account or not args.sender:
                parser.error(args.command+' requires --account and --sender')
            print(json.dumps(store.link_person(args.account,args.sender,args.person) if args.command=='link-person'
                else store.unlink_person(args.account,args.sender)))
        elif args.command in ('link-module','unlink-module'):
            # ANYM-564: the owner's step; an agent key has no path to links (calls:own).
            if not args.principal or not args.module or (args.command=='link-module')!=bool(args.module_principal):
                parser.error(args.command+' requires --principal and --module (link-module also --module-principal)')
            print(json.dumps(store.link_module(args.principal,args.module,args.module_principal)
                if args.command=='link-module' else store.unlink_module(args.principal,args.module)))
        elif args.command=='delete-person':
            if not args.person: parser.error('delete-person requires --person')
            print(json.dumps(store.delete_person(args.person)))
        elif args.command=='set-person-channel':
            # ANYM-548: the owner's preferred channel per purpose; like the links, no agent path.
            if not args.person or not args.purpose or bool(args.account)==args.clear:
                parser.error('set-person-channel requires --person, --purpose and either --account or --clear')
            print(json.dumps(store.set_person_channel(args.person,args.purpose,None if args.clear else args.account)))
        elif args.command=='list-people':
            print(json.dumps(store.list_people(args.person)))
        elif args.command=='set-feedback-status':
            if not args.feedback_ids or not args.status:
                parser.error('set-feedback-status requires --id and --status')
            print(json.dumps(store.set_feedback_status(args.feedback_ids,args.status,fixed_in=args.fixed_in,
                spec_ref=args.spec,duplicate_of=args.duplicate_of,note=args.note,
                **{name:value for name,value in (('unchanged_since',args.unchanged_since),('not_after',args.not_after)) if value})))
        elif args.command=='record-feedback-projection':
            # ANYM-988: the controller records the reader's decisions and released briefs; counts only on stdout.
            if not args.file: parser.error('record-feedback-projection requires --file')
            try: document=json.loads(args.file.read_bytes()[:1<<20])
            except (OSError,ValueError): raise ValueError('invalid_projection_file') from None
            print(json.dumps(store.record_feedback_projection(document)))
        elif args.command=='get-feedback-projection':
            if not args.feedback_ids or len(args.feedback_ids)!=1: parser.error('get-feedback-projection requires one --id')
            print(json.dumps(store.get_feedback_projection(args.feedback_ids[0])))
        elif args.command=='export-feedback':
            print(json.dumps(store.export_feedback(since=args.since,changed_since=args.changed_since,page=args.page,
                overlap=args.overlap,limit=args.limit)))
        elif args.command=='release-retention-hold':
            if bool(args.subscription_ids)==args.all_subscriptions:
                parser.error('release-retention-hold requires exactly one of --subscription-ids or --all-subscriptions')
            print(json.dumps(store.release_retention_hold(args.subscription_ids)))
        elif args.command=='set-subscription-retention':
            if not (args.enable or args.disable):
                parser.error('set-subscription-retention requires --enable or --disable')
            print(json.dumps(store.set_subscription_retention(args.enable, verify_components=True)))
        elif args.command=='set-access':
            if not args.principal:parser.error('set-access requires --principal')
            result=store.set_access(args.principal,accounts=args.accounts if args.accounts is not None else UNSET,
                chats=None if args.all_chats else args.chats,permissions=args.permissions,
                enabled=True if args.enable else (False if args.disable else UNSET))
            print(json.dumps(result))
        elif args.command=='set-key-permissions':
            if not args.key_id or args.permissions is UNSET:
                parser.error('set-key-permissions requires --key-id and explicit --permissions')
            print(json.dumps(store.set_key_permissions(args.key_id,args.permissions)))
        elif args.command=='list-keys':
            if bool(args.principal)==args.all_keys:parser.error('list-keys requires exactly one of --principal or --all')
            if args.check:
                if args.principal:principal_id(args.principal)
                print(json.dumps(store.check_schema()))
            else:print(json.dumps(store.list_all_keys() if args.all_keys else store.list_keys(args.principal)))
        elif args.command=='key-info':
            # ANYM-494: one token per line (a key file, or a batch on stdin); public fields only, never a digest.
            if bool(args.key_file)==bool(args.operation_id) or args.key_id:
                parser.error('key-info requires exactly one of --key-file or --operation-id')
            if args.operation_id:operation_name(args.operation_id)
            else:
                with args.key_file.open('rb') as source:raw=source.read(KEY_INFO_BYTES+1)
                if len(raw)>KEY_INFO_BYTES:raise ValueError('key_file_too_large')
                tokens=raw.decode().splitlines()
                if not 1<=len(tokens)<=100:raise ValueError('invalid_key_count')
            if args.check:print(json.dumps(store.check_schema()))
            elif args.operation_id:print(json.dumps({'keys':store.key_operation_info(args.operation_id)}))
            else:print(json.dumps({'keys':store.key_info(tokens)}))
        elif args.command=='principal-info':
            # ANYM-496: read only; the scope a clone copies (accounts, chats, permissions, each key's permissions).
            if not args.principal:parser.error('principal-info requires --principal')
            principal_id(args.principal)
            print(json.dumps(store.check_schema() if args.check else store.principal_info(args.principal)))
        elif args.command=='delivery-endpoints-list':
            # ANYM-519: metadata and fingerprints only; never a secret or header value.
            print(json.dumps(store.list_delivery_endpoints_admin(args.principal)))
        elif args.command=='set-delivery-features':
            # ANYM-534: --enable refuses unless the API, matcher and dispatcher heartbeats agree on this version;
            # --disable is the rollback: it cancels queued endpoint hints and tests under the fence.
            if not (args.enable or args.disable):
                parser.error('set-delivery-features requires --enable or --disable')
            result=store.set_delivery_features(args.enable,verify_components=True)
            print(json.dumps(result))
            if 'error' in result:raise SystemExit(1)
        elif args.command=='set-dynamic-subscriptions':
            # ANYM-522: --enable refuses unless the API, matcher and dispatcher heartbeats agree on this version;
            # --disable is the rollback: dynamic definitions become access_changed, their queued hints are cancelled.
            if not (args.enable or args.disable):
                parser.error('set-dynamic-subscriptions requires --enable or --disable')
            result=store.set_dynamic_subscriptions(args.enable,verify_components=True)
            print(json.dumps(result))
            if 'error' in result:raise SystemExit(1)
        elif args.command=='set-source-filters':
            # ANYM-825: the same checks for sources.chat_types; --disable moves those definitions to access_changed.
            if not (args.enable or args.disable):
                parser.error('set-source-filters requires --enable or --disable')
            result=store.set_source_filters(args.enable,verify_components=True)
            print(json.dumps(result))
            if 'error' in result:raise SystemExit(1)
        elif args.command=='set-source-exclusions':
            # ANYM-830: the same checks for sources.exclude_chats; --disable moves those definitions to access_changed.
            if not (args.enable or args.disable):
                parser.error('set-source-exclusions requires --enable or --disable')
            result=store.set_source_exclusions(args.enable,verify_components=True)
            print(json.dumps(result))
            if 'error' in result:raise SystemExit(1)
        elif args.command=='reload-delivery-policy':
            # ANYM-519: a host policy change counts as made when this returns (exclusive delivery fence).
            print(json.dumps(store.reload_delivery_policy()))
        elif args.command in ('disable-delivery-endpoint','enable-delivery-endpoint'):
            if not args.feedback_ids or len(args.feedback_ids)!=1:parser.error(args.command+' requires one --id')
            print(json.dumps(store.set_delivery_endpoint_operator_state(args.feedback_ids[0],
                args.command=='enable-delivery-endpoint')))
        elif args.command=='wake-targets-list':
            # ANYM-848: every agent's wake targets with counts by state; whether a code came back, never the code.
            print(json.dumps(store.list_wake_targets_admin(args.principal)))
        elif args.command=='enable-wake-target' and args.all_keys:
            # ANYM-848: the step after a restore, which disables every target.
            if args.feedback_ids:parser.error('enable-wake-target takes --id or --all, not both')
            print(json.dumps(store.enable_all_wake_targets(args.principal)))
        elif args.command in ('disable-wake-target','enable-wake-target'):
            if not args.feedback_ids or len(args.feedback_ids)!=1:parser.error(args.command+' requires one --id')
            print(json.dumps(store.set_wake_target_operator_state(args.feedback_ids[0],
                args.command=='enable-wake-target')))
        elif args.command=='session-claim-list':
            # ANYM-914: every claim row (IDs and times only) and the restored accounts that have no row; read-only.
            from . import session_claim as claims
            with store.pool.connection() as c:
                names=[args.account] if args.account else [r['account'] for r in c.execute('SELECT account FROM session_claims ORDER BY account')]
                view=lambda r:{k:(v.isoformat() if hasattr(v,'isoformat') else v) for k,v in r.items()}
                items=[view(r) for r in (c.execute(claims.ROW_SQL,(n,)).fetchone() for n in names) if r]
                held=[r['account'] for r in c.execute("SELECT account FROM source_status WHERE status='restored_disabled' ORDER BY account")]
                lone=[a for a in held if a not in {i['account'] for i in items} and (not args.account or a==args.account)
                      and c.execute(claims.ROW_SQL,(a,)).fetchone() is None]
            print(json.dumps({'items':items,'restored_without_claim':lone}))
        elif args.command=='session-claim-release':
            # ANYM-914: compare-and-set on the generation, holder_id and host_id the operator read; no row: a restored account only.
            from . import session_claim as claims
            if not args.account:parser.error('session-claim-release requires --account')
            with store.pool.connection() as c:
                if args.generation is None and not args.holder_id and not args.host_id:
                    done=c.execute(claims.RESTORED_SQL,(args.account,)).fetchone() is not None and \
                        c.execute(claims.ADMIN_RESTORE_SQL,(args.account,)).rowcount==1
                elif args.generation is None or not args.holder_id or not args.host_id:
                    parser.error('session-claim-release takes --generation, --holder-id and --host-id together')
                else:
                    done=c.execute(claims.ADMIN_RELEASE_SQL,(args.account,args.generation,args.holder_id,args.host_id)).rowcount==1
            print(json.dumps({'account':args.account,'released':done}))
        elif args.command=='sync-latency':
            # ANYM-865: every account and subscription, read-only; the same rows get_sync_status(include_latency) returns.
            from .stage_latency import read,table
            with store.pool.connection() as c:
                accounts=[r['id'] for r in c.execute('SELECT id FROM accounts ORDER BY id')]
                print(table(read(c,{'accounts':accounts,'chat_ids':None},args.window_h)))
        elif args.command in ('set-module-cursor','abandon-module-gap','module-router-status'):
            # ANYM-575: owner steps for the module router; recorded in its cursor and gap rows.
            from . import event_router
            if args.command!='module-router-status' and (not args.source or args.after is None):
                parser.error(args.command+' requires --source and --after')
            if args.command=='abandon-module-gap' and not args.gap_kind:parser.error('abandon-module-gap requires --gap-kind')
            with store.pool.connection() as c:
                if args.command=='set-module-cursor':result=event_router.set_cursor(c,args.source,args.after)
                elif args.command=='abandon-module-gap':result=event_router.abandon_gap(c,args.source,args.gap_kind,args.after)
                else:result=event_router.status(c)
            print(json.dumps(result))
        elif args.command in ('android-wake-binding-info','android-wake-binding-enroll','android-wake-binding-change'):
            # ANYM-997: exact binding inspection, enrollment and verified transitions.
            from . import android_wake_admin
            info=args.command=='android-wake-binding-info'
            if bool(args.file)==info or (info and (args.check or not (args.principal and args.key_id and args.device))) or (
                    not info and (args.principal or args.key_id or args.device)):
                parser.error('info takes exactly --principal, --key-id and --device; enroll/change only --file (and --check)')
            result=android_wake_admin.command(store,args.command,principal=args.principal,credential=args.key_id,
                device=args.device,path=args.file,check=args.check)
            print(json.dumps(result))
            if 'error' in result:raise SystemExit(1)
        elif args.command=='audit-tail':
            print(json.dumps(store.audit_tail(args.principal or '',args.limit)))
        else:
            import uvicorn
            from . import new_chat_limits
            from .app import create_app
            new_chat_limits.configured()  # A malformed limit stops the start instead of every send.
            hosts=os.environ.get('PROBE_ALLOWED_HOSTS','127.0.0.1:18940,localhost:18940').split(',')
            uvicorn.run(create_app(store,hosts),host=os.environ.get('PROBE_BIND','127.0.0.1'),
                        port=int(os.environ.get('PROBE_PORT','18940')),access_log=False,
                        proxy_headers=False,log_level='warning',limit_concurrency=32)
    finally: store.close()


if __name__=='__main__': sys.exit(main())

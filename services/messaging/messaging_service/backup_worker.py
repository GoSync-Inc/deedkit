"""One isolated operator container: capture, completion signal, encrypt, receipt.

Only the public age recipient is mounted. No SSH key, Docker socket or decryption
identity enters this container. Host orchestration owns stop/start and delivery.
"""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import errno
import os
from pathlib import Path
import signal
import tempfile
import stat
import time
import re
import shutil

from psycopg.conninfo import conninfo_to_dict

from .backup import create_snapshot,verify_bundle,validate_reference_fence
from .backup_crypto import encrypt_snapshot,encrypt_snapshot_stream,snapshot_stream_bound
from .spool import fsync_dir
from .store import Store
from .telegram_collector import private_json


def write_json(path,data):
    path=Path(path)
    fd,name=tempfile.mkstemp(prefix='.status-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as out:
            out.write(json.dumps(data,separators=(',',':'))+'\n');out.flush();os.fsync(out.fileno())
        os.replace(name,path);fsync_dir(path.parent)
    finally:Path(name).unlink(missing_ok=True)


def dump_credentials(dsn,directory):
    values=conninfo_to_dict(dsn)
    if set(values)-{'host','port','user','password','dbname','sslmode','connect_timeout'}:
        raise ValueError('unsupported_dump_connection')
    values.setdefault('port','5432')
    if not all(isinstance(values.get(k),str) and values[k] and '\n' not in values[k] and '\r' not in values[k]
               for k in ('host','port','user','password','dbname')):
        raise ValueError('invalid_dump_connection')
    if ',' in values['host'] or not values['port'].isdigit():raise ValueError('invalid_dump_connection')
    def escaped(value):return value.replace('\\','\\\\').replace(':','\\:')
    password_file=Path(directory)/'pgpass'
    fd=os.open(password_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as out:
        out.write(':'.join(escaped(values[k]) for k in ['host','port','dbname','user','password'])+'\n')
    # SQL connection options are passed in a non-secret libpq conninfo argument;
    # password exists only in a 0600 file on the container tmpfs.
    from psycopg.conninfo import make_conninfo
    public={k:v for k,v in values.items() if k!='password'}
    return ['pg_dump','--dbname='+make_conninfo(**public)],password_file


def release_delivered_fence(store,work,backup_id):
    """Only the host's matched, durable receiver receipt ends capture ownership."""
    from .backup_receiver import BACKUP_ID
    if not isinstance(backup_id,str) or not BACKUP_ID.fullmatch(backup_id):raise ValueError('invalid_backup_id')
    work=Path(work)
    receipt=private_json(work/'delivery.json')
    streaming=(work/'stream.json').exists()
    metadata=private_json(work/('stream.json' if streaming else 'result.json'))
    if (metadata.get('id')!=backup_id or metadata.get('backup_fence')!=backup_id or
        receipt.get('id')!=backup_id or receipt.get('status')!='stored' or
        type(receipt.get('bytes')) is not int or receipt['bytes']<1 or
        not isinstance(receipt.get('sha256'),str) or not re.fullmatch('[a-f0-9]{64}',receipt['sha256'])):
        raise ValueError('invalid_backup_receipt')
    if streaming:
        if (receipt.get('v')!=2 or metadata.get('v')!=2 or
            receipt.get('snapshot_sha256')!=metadata.get('snapshot_sha256') or
            not isinstance(metadata.get('snapshot_sha256'),str) or
            not re.fullmatch('[a-f0-9]{64}',metadata['snapshot_sha256']) or
            type(metadata.get('max_bytes')) is not int or receipt['bytes']>metadata['max_bytes']):
            raise ValueError('invalid_backup_receipt')
        if not (work/'result.json').exists():
            if receipt.get('duplicate') is not True:raise ValueError('invalid_backup_receipt')
        else:
            result=private_json(work/'result.json')
            if (result.get('id')!=backup_id or result.get('status')!='encrypted' or
                result.get('snapshot_sha256')!=metadata['snapshot_sha256'] or
                any(receipt.get(k)!=result.get(k) for k in ('v','bytes','sha256'))):
                raise ValueError('invalid_backup_receipt')
    elif (metadata.get('v')!=1 or metadata.get('status')!='encrypted' or
          any(receipt.get(k)!=metadata.get(k) for k in ('v','bytes','sha256'))):
        raise ValueError('invalid_backup_receipt')
    from .file_lifecycle import end_backup_fence
    with store.pool.connection() as c:end_backup_fence(c,backup_id)
    result={'id':backup_id,'backup_fence':backup_id,'status':'fence_released'}
    write_json(work/'fence-released.json',result)
    return result


def abandon_unpublished_fence(store,work,backup_id):
    """The host's deliberate abandonment of a stopped capture that published nothing.

    Ends only this job's fence and reads nothing else; a repeat reports the same
    result. Absent means the capture stopped before its fence committed: the
    lifecycle lock waits out a begin that was still in flight.
    """
    from .backup_receiver import BACKUP_ID
    if not isinstance(backup_id,str) or not BACKUP_ID.fullmatch(backup_id):raise ValueError('invalid_backup_id')
    from .file_lifecycle import end_backup_fence,lifecycle_lock
    row=None
    with store.pool.connection() as c:
        if int(c.execute("SELECT value FROM probe_metadata WHERE name='schema_version'").fetchone()['value'])>=33:
            lifecycle_lock(c)
            row=c.execute('SELECT ended_at FROM attachment_backup_fences WHERE id=%s',(backup_id,)).fetchone()
            if row is not None and row['ended_at'] is None:end_backup_fence(c,backup_id)
    result={'id':backup_id,'backup_fence':backup_id,'status':'fence_absent' if row is None else 'fence_released'}
    write_json(Path(work)/'fence-abandoned.json',result)
    return result


def run_calendar(config):
    """Family calendar profile (ANYM-605): staged capture of database, vault and profile files, then age."""
    from .backup_calendar import CalendarCaptureRefused,create_calendar_snapshot
    from .backup_receiver import BACKUP_ID
    from .recovery_state import read_manifest
    required={'profile','id','dsn_file','vault_directory','profile_directory','recipient_file','work_directory'}
    if set(config)!=required or config['profile']!='calendar':raise ValueError('invalid_backup_worker_config')
    if not isinstance(config['id'],str) or not BACKUP_ID.fullmatch(config['id']):raise ValueError('invalid_backup_id')
    work=Path(config['work_directory'])
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode&0o077:raise ValueError('private_work_directory_required')
    dsn=Path(config['dsn_file']).read_text().strip()
    with tempfile.TemporaryDirectory(prefix='pg-') as secrets_dir:
        command,password_file=dump_credentials(dsn,secrets_dir)
        previous=os.environ.get('PGPASSFILE');os.environ['PGPASSFILE']=str(password_file)
        try:
            snapshot=create_calendar_snapshot(dsn,work/'snapshot',command,vault_directory=Path(config['vault_directory']),
                                              profile_directory=Path(config['profile_directory']))
        except CalendarCaptureRefused as exc:
            # The subject (a connection id or file name) stays in the private work directory.
            write_json(work/'refused.json',{'id':config['id'],'status':'refused','code':exc.code,'subject':exc.subject})
            raise
        finally:
            if previous is None:os.environ.pop('PGPASSFILE',None)
            else:os.environ['PGPASSFILE']=previous
    write_json(work/'captured.json',{'id':config['id'],'status':'capture_complete'})
    manifest=read_manifest(work/'snapshot')
    # The R2 receiver's v2 header and the verifier's proof name the bundle by its manifest's hash (ANYM-607).
    with (work/'snapshot/manifest.json').open('rb') as f:snapshot_sha=hashlib.file_digest(f,'sha256').hexdigest()
    output=work/'bundle.tar.age'
    try:encrypt_snapshot(work/'snapshot',output,Path(config['recipient_file']).read_text().strip())
    finally:
        # The plaintext staging holds the vault key and database passwords; a retry captures anew.
        shutil.rmtree(work/'snapshot')
    with output.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
    result={'v':1,'id':config['id'],'profile':'calendar','status':'encrypted','bytes':output.stat().st_size,
            'sha256':digest,'snapshot_sha256':snapshot_sha,'snapshot':snapshot,'created_at':datetime.now(timezone.utc).isoformat(),
            'captured_at':manifest['captured_at']}
    write_json(work/'result.json',result)
    print(json.dumps({'status':'encrypted','id':config['id'],'profile':'calendar','bytes':result['bytes']}),flush=True)
    return result


class time_limit:
    """Raise RecordingsRefused(code) when the block runs past `seconds` (SIGALRM, this thread; None: no limit).

    Any error the interrupted code raises on its way out is replaced by the code: the limit is the cause.
    `refused` is the refusal class to raise, when it is not RecordingsRefused.
    """
    def __init__(self,seconds,code,refused=None):self.seconds,self.code,self.fired,self.previous,self.refused=seconds,code,False,None,refused
    def __enter__(self):
        if self.seconds is None:return self
        def fire(*_):self.fired=True;raise TimeoutError(self.code)
        self.previous=signal.signal(signal.SIGALRM,fire);signal.setitimer(signal.ITIMER_REAL,self.seconds)
        return self
    def __exit__(self,kind,error,trace):
        if self.seconds is None:return False
        signal.setitimer(signal.ITIMER_REAL,0);signal.signal(signal.SIGALRM,self.previous)
        if self.fired:
            from .backup_recordings import RecordingsRefused
            raise (self.refused or RecordingsRefused)(self.code) from None
        return False


def run_recordings(config):
    """Recordings archive profile (ANYM-714): one staged SQLite snapshot, checked and encrypted in place. No network."""
    from .backup_recordings import RecordingsRefused,create_recordings_snapshot
    from .backup_receiver import BACKUP_ID
    from .recovery_state import read_manifest
    required={'profile','id','snapshot_directory','recipient_file','work_directory'}
    optional={'integrity_timeout_seconds','encrypt_timeout_seconds','expected_bytes','expected_sha256'}
    if set(config)-optional!=required or config['profile']!='recordings':raise ValueError('invalid_backup_worker_config')
    for key in ('integrity_timeout_seconds','encrypt_timeout_seconds'):
        if key in config and (type(config[key]) is not int or not 1<=config[key]<=7200):raise ValueError('invalid_backup_worker_config')
    expected=None
    if ('expected_bytes' in config)!=('expected_sha256' in config):raise ValueError('invalid_backup_worker_config')
    if 'expected_bytes' in config:
        if (type(config['expected_bytes']) is not int or config['expected_bytes']<1 or
            not isinstance(config['expected_sha256'],str) or not re.fullmatch('[a-f0-9]{64}',config['expected_sha256'])):
            raise ValueError('invalid_backup_worker_config')
        expected={'bytes':config['expected_bytes'],'sha256':config['expected_sha256']}
    if not isinstance(config['id'],str) or not BACKUP_ID.fullmatch(config['id']):raise ValueError('invalid_backup_id')
    work=Path(config['work_directory'])
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode&0o077:raise ValueError('private_work_directory_required')
    staged=Path(config['snapshot_directory'])/'archive.sqlite'
    directory=work/'snapshot'
    # `snapshot` holds only manifest.json (identity facts, no speech); the archive itself is streamed from its private
    # read-only staging into the encryption, so no plaintext copy of it exists outside staging. The directory goes
    # on every exit, the whole lifetime of the capture.
    try:
        snapshot=create_recordings_snapshot(staged,directory,copy_state=False,expected=expected,
                                            integrity_seconds=config.get('integrity_timeout_seconds'))
        write_json(work/'captured.json',{'id':config['id'],'status':'capture_complete'})
        manifest=read_manifest(directory)
        with (directory/'manifest.json').open('rb') as f:snapshot_sha=hashlib.file_digest(f,'sha256').hexdigest()
        output=work/'bundle.tar.age'
        try:
            with time_limit(config.get('encrypt_timeout_seconds'),'recordings_encrypt_timeout'):
                encrypt_snapshot(directory,output,Path(config['recipient_file']).read_text().strip(),recordings_state=staged)
        except OSError as exc:
            if exc.errno!=errno.ENOSPC:raise
            raise RecordingsRefused('recordings_no_space') from None
    except RecordingsRefused as exc:
        # A fixed code only: no path, no archive content. No bundle exists and none is started (a partial age
        # file of a refused encryption goes with the job directory).
        write_json(work/'refused.json',{'id':config['id'],'status':'refused','code':exc.code})
        output=work/'bundle.tar.age'
        if output.exists() and not (work/'result.json').exists():output.unlink()
        raise
    finally:
        if directory.exists():shutil.rmtree(directory)
    with output.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
    result={'v':1,'id':config['id'],'profile':'recordings','status':'encrypted','bytes':output.stat().st_size,
            'sha256':digest,'snapshot_sha256':snapshot_sha,'snapshot':snapshot,'created_at':datetime.now(timezone.utc).isoformat(),
            'captured_at':manifest['captured_at']}
    write_json(work/'result.json',result)
    print(json.dumps({'status':'encrypted','id':config['id'],'profile':'recordings','bytes':result['bytes']}),flush=True)
    return result


def run_calls(config):
    """Calls state profile (ANYM-778): one staged sanitized SQLite snapshot, checked and encrypted in place. No network."""
    from .backup_calls import CallsRefused,STATE_FILE,create_calls_snapshot
    from .backup_receiver import BACKUP_ID
    required={'profile','id','snapshot_directory','recipient_file','work_directory','captured_at','integrity_timeout_seconds',
              'encrypt_timeout_seconds','expected_bytes','expected_sha256'}
    if set(config)!=required or config['profile']!='calls':raise ValueError('invalid_backup_worker_config')
    for key in ('integrity_timeout_seconds','encrypt_timeout_seconds'):
        if type(config[key]) is not int or not 1<=config[key]<=7200:raise ValueError('invalid_backup_worker_config')
    if (type(config['expected_bytes']) is not int or config['expected_bytes']<1 or
        not isinstance(config['expected_sha256'],str) or not re.fullmatch('[a-f0-9]{64}',config['expected_sha256']) or
        not isinstance(config['captured_at'],str)):raise ValueError('invalid_backup_worker_config')
    if not isinstance(config['id'],str) or not BACKUP_ID.fullmatch(config['id']):raise ValueError('invalid_backup_id')
    work=Path(config['work_directory'])
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode&0o077:raise ValueError('private_work_directory_required')
    staged=Path(config['snapshot_directory'])/STATE_FILE
    directory=work/'snapshot';output=work/'bundle.tar.age'
    # `snapshot` holds only manifest.json (table names, counts and digests, no row): the database is streamed from its
    # private read-only staging into the encryption. The directory goes on every exit.
    try:
        snapshot=create_calls_snapshot(staged,directory,captured_at=config['captured_at'],copy_state=False,
                                       expected={'bytes':config['expected_bytes'],'sha256':config['expected_sha256']},
                                       integrity_seconds=config['integrity_timeout_seconds'])
        write_json(work/'captured.json',{'id':config['id'],'status':'capture_complete'})
        with (directory/'manifest.json').open('rb') as f:snapshot_sha=hashlib.file_digest(f,'sha256').hexdigest()
        try:
            with time_limit(config['encrypt_timeout_seconds'],'calls_encrypt_timeout',CallsRefused):
                encrypt_snapshot(directory,output,Path(config['recipient_file']).read_text().strip(),calls_state=staged)
        except OSError as exc:
            if exc.errno!=errno.ENOSPC:raise
            raise CallsRefused('calls_no_space') from None
    except CallsRefused as exc:
        write_json(work/'refused.json',{'id':config['id'],'status':'refused','code':exc.code})
        if output.exists():output.unlink()
        raise
    finally:
        if directory.exists():shutil.rmtree(directory)
    with output.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
    result={'v':1,'id':config['id'],'profile':'calls','status':'encrypted','bytes':output.stat().st_size,
            'sha256':digest,'snapshot_sha256':snapshot_sha,'snapshot':snapshot,'created_at':datetime.now(timezone.utc).isoformat(),
            'captured_at':config['captured_at']}
    write_json(work/'result.json',result)
    print(json.dumps({'status':'encrypted','id':config['id'],'profile':'calls','bytes':result['bytes']}),flush=True)
    return result


def record_capture_error(work, job, error):
    """Best effort private note for the host before it abandons the failed cut."""
    import sqlite3
    import subprocess
    import psycopg
    from .backup_profiles import CAPTURE_DETAILS
    from .online_recovery import Unstable

    if isinstance(error, Unstable):
        detail = error.detail
    elif isinstance(error, sqlite3.Error):
        detail = 'online_sqlite_error'
    elif isinstance(error, psycopg.Error):
        detail = 'online_postgres_error'
    elif isinstance(error, subprocess.TimeoutExpired):
        detail = 'pg_dump_timeout'
    elif isinstance(error, OSError) and error.errno == errno.ENOSPC:
        detail = 'online_disk_full'
    elif isinstance(error, (RuntimeError, ValueError)) and len(error.args) == 1:
        detail = error.args[0]
    else:
        return
    if isinstance(detail, str) and detail in CAPTURE_DETAILS:
        try:
            write_json(work / 'capture-error.json', {'id': job, 'detail': detail})
        except OSError:
            pass  # Reporting must not replace the original failure.


def run(config):
    if config.get('profile')=='recordings':return run_recordings(config)
    if config.get('profile')=='calls':return run_calls(config)
    if 'profile' in config:return run_calendar(config)
    if config.get('action') in ('release_fence','abandon_fence'):
        if set(config)!={'action','id','dsn_file','work_directory'}:raise ValueError('invalid_backup_worker_config')
        work=Path(config['work_directory'])
        if work.is_symlink() or not work.is_dir() or work.stat().st_mode&0o077:
            raise ValueError('private_work_directory_required')
        store=Store(Path(config['dsn_file']).read_text().strip(),work,'http://backup.invalid')
        try:
            if config['action']=='abandon_fence':return abandon_unpublished_fence(store,work,config['id'])
            return release_delivered_fence(store,work,config['id'])
        finally:store.close()
    required={'id','dsn_file','files_directory','recovery_config_file','recipient_file','work_directory'}
    if set(config)-{'mode','dump_timeout_seconds','online_sqlite'}!=required or config.get('mode','staged_v1') not in ('staged_v1','stream_v2'):
        raise ValueError('invalid_backup_worker_config')
    if 'online_sqlite' in config and (config['online_sqlite'] is not True or config.get('mode')!='stream_v2'):
        raise ValueError('invalid_backup_worker_config')
    # An older runner writes no dump timeout: pg_dump keeps its former 600 s.
    timeout=config.get('dump_timeout_seconds',600)
    if type(timeout) is not int or not 60<=timeout<=7200:raise ValueError('invalid_backup_worker_config')
    from .backup_receiver import BACKUP_ID
    if not BACKUP_ID.fullmatch(config['id']):raise ValueError('invalid_backup_id')
    work=Path(config['work_directory'])
    if work.is_symlink() or not work.is_dir() or work.stat().st_mode&0o077:raise ValueError('private_work_directory_required')
    dsn=Path(config['dsn_file']).read_text().strip()
    recovery=private_json(config['recovery_config_file'])
    store=Store(dsn,Path(config['files_directory']),'http://backup.invalid')
    try:
        streaming=config.get('mode')=='stream_v2'
        captured=lambda:write_json(work/'captured.json',{'id':config['id'],'status':'capture_complete'})
        if streaming and (work/'snapshot').exists():
            from .recovery_state import read_manifest
            validate_reference_fence(store,read_manifest(work/'snapshot'),config['id'])
            manifest=verify_bundle(work/'snapshot',blob_root=store.files)
            snapshot={'status':'snapshot_created','tables':len(manifest['tables']),'blobs':len(manifest['blobs']),
                      'blob_bytes':sum(row['bytes'] for row in manifest['blobs'])}
            captured()
        else:
            with tempfile.TemporaryDirectory(prefix='pg-') as secrets_dir:
                command,password_file=dump_credentials(dsn,secrets_dir)
                previous=os.environ.get('PGPASSFILE');os.environ['PGPASSFILE']=str(password_file)
                try:
                    snapshot=create_snapshot(store,work/'snapshot',command,recovery,captured_callback=captured,
                                             reference_blobs=streaming,backup_fence=config['id'],
                                             **({'online_sqlite':True} if config.get('online_sqlite') else {}),
                                             **({'dump_timeout':timeout} if 'dump_timeout_seconds' in config else {}))
                except Exception as exc:
                    if config.get('online_sqlite'):
                        record_capture_error(work,config['id'],exc)
                    raise
                finally:
                    if previous is None:os.environ.pop('PGPASSFILE',None)
                    else:os.environ['PGPASSFILE']=previous
        from .recovery_state import read_manifest
        manifest=read_manifest(work/'snapshot')
        fence={'backup_fence':manifest['backup_fence']} if manifest.get('backup_fence') is not None else {}
        if streaming:
            with (work/'snapshot/manifest.json').open('rb') as f:
                snapshot_sha=hashlib.file_digest(f,'sha256').hexdigest()
            fifo=work/'ciphertext.fifo';os.mkfifo(fifo,0o600)
            metadata={'v':2,'id':config['id'],'snapshot_sha256':snapshot_sha,
                      'max_bytes':snapshot_stream_bound(work/'snapshot',store.files),
                      'captured_at':manifest['captured_at'],**fence}
            write_json(work/'stream.json',metadata)
            # Host owns SSH and receives admission before starting the encoder.
            # A lost final receipt can short-circuit encryption on a retry.
            while not (work/'stream-start.json').exists():time.sleep(.1)
            control=private_json(work/'stream-start.json')
            if control=={'action':'skip'}:return {'status':'already_delivered','id':config['id']}
            if control!={'action':'start'}:raise ValueError('invalid_backup_stream_control')
            if not stat.S_ISFIFO(fifo.lstat().st_mode):raise ValueError('invalid_backup_stream')
            with fifo.open('wb',buffering=0) as out:
                encrypted=encrypt_snapshot_stream(work/'snapshot',out,Path(config['recipient_file']).read_text().strip(),
                                                  blob_root=store.files,expected_manifest_sha256=snapshot_sha)
            result={'v':2,'id':config['id'],'status':'encrypted',**encrypted,'snapshot':snapshot,
                    'snapshot_sha256':snapshot_sha,'created_at':datetime.now(timezone.utc).isoformat(),
                    'captured_at':metadata['captured_at'],**fence}
            write_json(work/'result.json',result)
            return result
        output=work/'bundle.tar.age'
        encrypt_snapshot(work/'snapshot',output,Path(config['recipient_file']).read_text().strip(),
                         consume_staged_blobs=True)
        with output.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
        result={'v':1,'id':config['id'],'status':'encrypted','bytes':output.stat().st_size,'sha256':digest,
                'snapshot':snapshot,'created_at':datetime.now(timezone.utc).isoformat(),
                'captured_at':manifest['captured_at'],**fence}
        write_json(work/'result.json',result)
        print(json.dumps({'status':'encrypted','id':config['id'],'bytes':result['bytes']}),flush=True)
        return result
    finally:store.close()


def main():
    from .store import name_sessions
    name_sessions('backup')  # ANYM-842: this service's sessions carry its name
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,required=True)
    args=parser.parse_args();os.umask(0o077)
    from .backup_calendar import CalendarCaptureRefused
    from .backup_calls import CallsRefused
    from .backup_recordings import RecordingsRefused
    try:run(private_json(args.config))
    except (CalendarCaptureRefused,RecordingsRefused,CallsRefused) as exc:
        print(json.dumps({'status':'refused','code':exc.code}),flush=True)
        raise SystemExit(1) from None
    except Exception:
        print('{"status":"error","code":"backup_worker_failed"}',flush=True)
        raise SystemExit(1) from None


if __name__=='__main__':main()

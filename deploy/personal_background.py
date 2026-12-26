#!/usr/bin/env python3
"""Background work of a PERSONAL DeedKit install (docs/personal-install.md, "What runs by itself").

Run as root from any directory; safe to repeat, every finished step is skipped. personal-update.sh runs it daily, so an
older install gets the same setup by itself: text and OCR of files, speech to text on this server, subscriptions, and
a disk that is kept from filling (local_retention.py). No cloud, no external archive, no backup server.

  personal_background.py            set up and start what is missing
  personal_background.py --roles    only re-apply the role SQL of every role this database has (the updater's step)
  personal_background.py --status   accounts, keys, disk, files, services and the last update; changes nothing

DEEDKIT_BACKGROUND=off in private/personal-update.env keeps the updater from running it. A service the owner set up by hand (its DSN or
its enrichment config already exists) keeps the owner's file.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import urllib.request

HERE = Path(__file__).resolve().parent
PRIVATE = HERE/'private'
SQL = HERE.parent/'services/messaging/messaging_service'
APP_UID = 10001
OVERLAY = 'compose.background.yaml'
# service -> (its role template, the role, its private DSN file, the login this script creates)
SERVICES = {
    'file-lifecycle': ('file_lifecycle_role.sql', 'messaging_file_lifecycle', 'file-lifecycle.dsn', 'deedkit_file_lifecycle'),
    'subscriptions': ('subscription_role.sql', 'messaging_subscriptions', 'subscriptions.dsn', 'deedkit_subscriptions'),
    'indexer': ('indexer_role.sql', 'messaging_indexer', 'indexer.dsn', 'deedkit_indexer'),
    'enricher-local': ('enrichment_role.sql', 'messaging_enricher', 'enrichment-local.dsn', 'deedkit_enricher'),
}
PROFILES = {'file-lifecycle': 'file-lifecycle', 'enricher-local': 'enrichment-local'}
# Images and models of the two processing services; below this the disk is freed first and the next run continues.
BUILD_FREE_BYTES = 6*1024**3
AUTO = {'media_prefetch_days': 'auto', 'media_disk_reserve_bytes': 'auto', 'media_live_disk_reserve_bytes': 'auto'}
KEY_DAYS, KEY_RENEW_DAYS = 90, 30


class Problem(Exception):
    """A plain sentence for the owner."""


def compose(*args, text=None, check=True):
    done = subprocess.run(['docker', 'compose', *args], cwd=HERE, input=text if text is not None else '',
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and done.returncode:
        raise Problem(f"docker compose {args[0]} failed: {done.stderr.strip()[-400:]}")
    return done.stdout if check else done


def sql(text):
    # The statements travel on stdin: a password is never a process argument.
    done = compose('exec', '-T', 'db', 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-qtA', '-U', 'probe_owner', '-d', 'messaging_probe',
        text=text, check=False)
    if done.returncode:
        raise Problem('the database refused a setup statement: '+done.stderr.strip()[-300:])
    return done.stdout.split()


def write_private(path, text):
    """0600, owned by the service user, complete or absent."""
    draft = path.with_name(path.name+'.new')
    draft.unlink(missing_ok=True)
    with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
        out.write(text)
    os.chown(draft, APP_UID, APP_UID)
    draft.replace(path)


def private_directory(name):
    path = PRIVATE/name
    path.mkdir(mode=0o700, exist_ok=True)
    # Docker creates a missing bind mount as root 0755, which the services then refuse.
    os.chown(path, APP_UID, APP_UID)
    path.chmod(0o700)
    return path


def apply_roles(needed=()):
    """Grants a migration added reach a role only when its template runs again."""
    present = set(sql('SELECT rolname FROM pg_roles;'))
    for template in [*sorted(SQL.glob('*_role.sql')), HERE/'file_understanding_role.sql']:
        text = template.read_text()
        # Every template grants to exactly one role; most also create it (negotiation_role.sql leaves that to its migration).
        role = re.search(r'\bTO ([a-z_]+);', text)[1]
        if role in present or template.name in needed:
            sql(text)


def login(service):
    _, role, filename, user = SERVICES[service]
    path = PRIVATE/filename
    if path.exists():
        return
    word = secrets.token_urlsafe(32)
    sql(f"""DO $$ BEGIN
 IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{user}') THEN
  CREATE ROLE {user} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 END IF;
END $$;
GRANT {role} TO {user};
ALTER ROLE {user} PASSWORD '{word}';""")
    write_private(path, f'postgresql://{user}:{word}@db:5432/messaging_probe\n')


def settings():
    path = HERE/'.env'
    lines = path.read_text().splitlines() if path.exists() else []
    values = dict(line.split('=', 1) for line in lines if '=' in line and not line.lstrip().startswith('#'))
    return path, lines, values


def enable(services):
    """Add the overlay and the profiles of `services` to .env; every other line stays as it is."""
    path, lines, values = settings()
    files = values.get('COMPOSE_FILE', '').split(':')
    if OVERLAY not in files:
        files.append(OVERLAY)
    profiles = [p for p in values.get('COMPOSE_PROFILES', '').split(',') if p]
    profiles += [PROFILES[s] for s in services if s in PROFILES and PROFILES[s] not in profiles]
    # One server: after a crash a collector may take its own session claim back (COLLECTORS.md).
    wanted = {'COMPOSE_FILE': ':'.join(files), 'COMPOSE_PROFILES': ','.join(profiles),
        'ANYMSG_SESSION_SINGLE_HOST': values.get('ANYMSG_SESSION_SINGLE_HOST', '1')}
    if all(values.get(key) == value for key, value in wanted.items()):
        return
    kept = [line for line in lines if line.split('=', 1)[0] not in wanted]
    draft = path.with_name('.env.new')
    draft.write_text('\n'.join([*kept, *(f'{key}={value}' for key, value in wanted.items())])+'\n')
    shutil.copymode(path, draft)
    draft.replace(path)


def adopt_disk_limits(running):
    """Once per collector config: depth and reserves follow the disk. The owner's file is kept as *.before-background."""
    changed = []
    for service in running:
        path = PRIVATE/f'{service}.json'
        before = path.with_name(path.name+'.before-background')
        if before.exists() or not path.exists():
            continue
        config = json.loads(path.read_text())
        if 'account' not in config:
            continue
        # Only a collector of this release reads "auto"; an older image would stop on it.
        probe = compose('exec', '-T', service, 'python', '-c', 'from messaging_service.media_policy import resolve_auto', check=False)
        if probe.returncode:
            continue
        write_private(before, path.read_text())
        new = {**config, **AUTO}
        new.pop('media_live_max_bytes', None)
        if config.get('media_backfill') is False:
            new['media_backfill'] = True
        write_private(path, json.dumps(new, indent=2)+'\n')
        changed.append(service)
    return changed


def models(target):
    for name, model in json.loads((HERE/'speech-models.json').read_text()).items():
        directory = target/model.get('directory', name)
        directory.mkdir(mode=0o755, exist_ok=True)
        os.chown(directory, APP_UID, APP_UID)
        for filename, digest in model['files'].items():
            path = directory/filename
            if path.exists():  # complete by construction: only a verified download gets this name
                continue
            draft = directory/(filename+'.part')
            checksum = hashlib.sha256()
            url = f"https://huggingface.co/{model['repo']}/resolve/{model['revision']}/{filename}"
            try:
                with urllib.request.urlopen(url, timeout=60) as source, draft.open('wb') as out:
                    while chunk := source.read(1024**2):
                        checksum.update(chunk)
                        out.write(chunk)
            except OSError as error:
                raise Problem(f'speech model download failed ({error}); the next run tries again') from None
            if checksum.hexdigest() != digest:
                draft.unlink()
                raise Problem(f'speech model file {filename} is not the pinned one; nothing was installed')
            os.chown(draft, APP_UID, APP_UID)
            draft.replace(path)


def speech_config(accounts):
    """True when the config changed. The owner's own enrichment config is never rewritten."""
    path = PRIVATE/'enrichment-local.json'
    config = {'enabled': True, 'accounts': accounts, 'max_jobs_per_day': 10000, 'profiles': {'audio': {
        'provider': 'faster_whisper', 'model': '/models/whisper', 'russian_model': '/models/gigaam',
        'max_audio_seconds': 3600, 'timeout_seconds': 3600, 'max_input_bytes': 100*1024**2, 'memory_limit_mb': 4096}}}
    if path.exists():
        current = json.loads(path.read_text())
        if 'russian_model' not in current.get('profiles', {}).get('audio', {}) or set(accounts) <= set(current['accounts']):
            return False
        config = {**current, 'accounts': sorted({*accounts, *current['accounts']})}
    write_private(path, json.dumps(config, indent=2)+'\n')
    return True


def own_speech(files):
    """The owner already runs a speech or enrichment worker of another kind."""
    return 'compose.enrichment.yaml' in files or any((PRIVATE/name).exists() for name in ('enrichment.json', 'enrichment-mini.json'))


def renew_keys():
    """The gateway's key to the archive stays on this server; its 90 days start again before they end."""
    path = PRIVATE/'issued-keys/gateway-messaging.token'
    if not path.exists():
        return
    digest = hashlib.sha256(path.read_text().strip().encode()).hexdigest()
    for key in sql(f"""SELECT id FROM api_keys WHERE digest='{digest}' AND NOT revoked AND expires_at>now()
            AND expires_at<now()+interval '{KEY_RENEW_DAYS} days';"""):
        compose('-f', 'compose.yaml', '-f', 'compose.operator.yaml', 'run', '--rm', '-T', '--no-deps', 'operator',
            'extend-key', '--key-id', key, '--days', str(KEY_DAYS))


def setup():
    _, _, values = settings()
    files = values.get('COMPOSE_FILE', '').split(':')
    if 'compose.personal.yaml' not in files:
        raise Problem('COMPOSE_FILE in deploy/.env does not name compose.personal.yaml; see docs/personal-install.md, step 2')
    if not compose('ps', '-q', '--status', 'running', 'db').strip():
        raise Problem('the database is not running')
    for name in ('processing-locks', 'session-locks', 'enrichment-models'):
        private_directory(name)
    renew_keys()

    # 1. What frees the disk and what matches subscriptions run from the image the API already uses.
    first = ['file-lifecycle', 'subscriptions']
    # All four at once: a DSN file missing at `docker compose up` would be created by Docker as a directory.
    apply_roles({SERVICES[s][0] for s in SERVICES})
    for service in SERVICES:
        login(service)
    enable(first)
    for service in first:  # the cleanup first, and alone: nothing else may keep it from starting
        compose('up', '-d', '--build', service)
    running = compose('ps', '--services', '--status', 'running').split()
    changed = adopt_disk_limits([s for s in running if s == 'telegram' or s.startswith('whatsapp')])
    if changed:
        compose('restart', *changed)
    done = [*first, *(f'{s} disk limits' for s in changed)]

    # 2. Text and speech need new images and models.
    missing = [s for s in ('indexer', 'enricher-local') if s not in running]
    free = shutil.disk_usage(HERE).free
    if missing and free < BUILD_FREE_BYTES:
        return f'started {", ".join(done)}; {free//1024**3} GiB free, file processing starts once {BUILD_FREE_BYTES//1024**3} GiB are free'
    compose('up', '-d', '--build', 'indexer')
    done.append('indexer')
    accounts = sql('SELECT a.id FROM accounts a JOIN account_policies p ON p.account=a.id WHERE p.enabled AND NOT a.synthetic ORDER BY a.id;')
    if own_speech(files):
        return f'running {", ".join(done)}; speech stays with your own enrichment worker'
    if not accounts:
        return f'running {", ".join(done)}; speech starts once a messenger account is registered'
    models(PRIVATE/'enrichment-models')
    changed = speech_config(accounts)
    enable([*first, 'enricher-local'])
    compose('up', '-d', '--build', 'enricher-local')
    if changed and 'enricher-local' in running:
        compose('restart', 'enricher-local')
    return f'running {", ".join([*done, "enricher-local"])}'


def ago(seconds):
    if seconds is None:
        return 'never'
    for size, name in ((86400, 'day'), (3600, 'hour'), (60, 'minute')):
        if seconds >= size:
            return f'{int(seconds//size)} {name}(s) ago'
    return 'just now'


def connections():
    """One line per messenger account, then the access keys that ended or end soon."""
    lines = []
    # sql() splits its output on whitespace: join the document again before reading it.
    accounts, keys = (json.loads(' '.join(sql(f"SELECT coalesce(json_agg(x),'[]') FROM ({query}) x;"))) for query in (
        """SELECT a.id, h.status, h.detail_code AS reason, coalesce(l.expires_at>now(),false) AS live,
            coalesce(c.waiting_since IS NOT NULL AND c.released_at IS NULL,false) AS waiting,
            extract(epoch FROM now()-s.last_ingest_at) AS quiet
            FROM accounts a JOIN account_policies p ON p.account=a.id LEFT JOIN collector_health h ON h.account=a.id
            LEFT JOIN collector_leases l ON l.account=a.id LEFT JOIN session_claims c ON c.account=a.id
            LEFT JOIN source_status s ON s.account=a.id WHERE p.enabled AND NOT a.synthetic ORDER BY a.id""",
        f"""SELECT principal, id, floor(extract(epoch FROM expires_at-now())/86400) AS days FROM api_keys
            WHERE NOT revoked AND expires_at BETWEEN now()-interval '{KEY_RENEW_DAYS} days' AND now()+interval '{KEY_RENEW_DAYS} days'
            ORDER BY expires_at"""))
    for account in accounts:
        if account['live'] and account['status'] == 'receiving':
            state = 'receiving'
        elif account['waiting']:
            state = 'NOT RECEIVING: the session is still claimed by another server or an earlier start of this one (COLLECTORS.md, Single host)'
        elif account['status'] == 'receiving':  # the last word of a collector whose lease has run out
            state = 'NOT RECEIVING: its collector is not running'
        else:
            state = f"NOT RECEIVING ({account['reason'] or 'never started'})"
        lines.append(f"{account['id']}: {state}; last new data {ago(account['quiet'])}")
    for key in keys:
        if key['days'] < 0:
            lines.append(f"Access key of {key['principal']} HAS ENDED; if it is still used, issue a new one (ACCESS.md)")
        else:
            lines.append(f"Access key of {key['principal']} ends in {key['days']} day(s); renew it with operator extend-key --key-id {key['id']} --days {KEY_DAYS}")
    return lines


def last_update():
    path = Path(os.environ.get('DEEDKIT_UPDATE_LOG', '/var/log/deedkit-update.log'))
    try:
        return [f'Last update: {path.read_text().splitlines()[-1]}']
    except (OSError, IndexError):
        return ['Last update: no record; see docs/personal-install.md, section 8']


def status():
    running = compose('ps', '--services', '--status', 'running').split()
    def gib(value): return f'{value/1024**3:.1f} GiB'
    services = [f'{service}: '+('running' if service in running else 'NOT RUNNING') for service in SERVICES]
    if 'file-lifecycle' not in running:
        usage = shutil.disk_usage(HERE)
        return '\n'.join([*connections(), f'Disk: {gib(usage.free)} free of {gib(usage.total)}; the cleanup is not running', *services, *last_update()])
    report = json.loads(compose('exec', '-T', 'file-lifecycle', 'python', '-m', 'messaging_service.file_lifecycle', '--dsn-file',
        '/run/secrets/database_url', '--local-only', '--status'))
    disk, files = report['disk'], report['originals']
    lines = [f"Disk: {gib(disk['free'])} free of {gib(disk['total'])}; originals are cleared below {gib(disk['target_free'])}"]
    for state, label in (('resident', 'on this server'), ('evicted', 'cleared from the disk')):
        if state in files:
            lines.append(f"Files {label}: {files[state]['files']} ({gib(files[state]['bytes'])})")
    for kind, label in (('speech', 'Speech'), ('text', 'Documents and pictures')):
        work = report['work'].get(kind)
        if work:
            days = f", about {max(1, round(work['waiting']/work['ready_last_day']))} day(s) at this pace" if work['waiting'] and work['ready_last_day'] else ''
            lines.append(f"{label}: {work['ready']} ready, {work['waiting']} waiting, {work['ready_last_day']} in the last day{days}")
    return '\n'.join([*connections(), *lines, *services, *last_update()])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--roles', action='store_true')
    mode.add_argument('--status', action='store_true')
    args = parser.parse_args()
    try:
        if args.roles:
            apply_roles()
        elif args.status:
            print(status())
        else:
            print(setup())
    except Problem as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""The background setup of a personal install and the updater that runs it; no Docker, network or provider."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT/'deploy'
GIB = 1024**3


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """A personal install whose Compose calls and SQL are recorded instead of run."""
    spec = importlib.util.spec_from_file_location('personal_background', DEPLOY/'personal_background.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    private = tmp_path/'private'
    private.mkdir()
    (tmp_path/'.env').write_text('PROBE_PUBLIC_URL=http://127.0.0.1:18940\nCOMPOSE_FILE=compose.yaml:compose.personal.yaml:compose.collectors.yaml\n'
        'COMPOSE_PROFILES=collectors\n')
    (private/'telegram.json').write_text(json.dumps({'account': 'telegram-primary', 'media_prefetch_days': 1, 'media_backfill': False,
        'media_live_max_bytes': 2097152, 'disk_reserve_bytes': GIB}))
    calls, statements, running = [], [], {'db', 'api', 'telegram'}

    def compose(*args, text=None, check=True):
        calls.append(args)
        if args[0] == 'up':
            running.update(a for a in args if not a.startswith('-') and a != 'up')
        out = '\n'.join(sorted(running)) if '--services' in args else 'container' if args[0] == 'ps' else ''
        return out if check else SimpleNamespace(returncode=0, stdout=out, stderr='')

    def sql(text):
        statements.append(text)
        if 'pg_roles;' in text: return ['messaging_gateway', 'messaging_event_delivery']
        if 'FROM accounts' in text: return ['telegram-primary']
        return []
    for name, value in {'HERE': tmp_path, 'PRIVATE': private, 'compose': compose, 'sql': sql, 'models': lambda target: calls.append(('models',))}.items():
        monkeypatch.setattr(module, name, value)
    shutil.copy(DEPLOY/'file_understanding_role.sql', tmp_path)
    monkeypatch.setattr(module.os, 'chown', lambda *_: None)
    monkeypatch.setattr(module.shutil, 'disk_usage', lambda _: SimpleNamespace(total=75*GIB, free=40*GIB, used=35*GIB))
    return SimpleNamespace(module=module, home=tmp_path, private=private, calls=calls, statements=statements, running=running)


# spec: ANYM-1016
def test_setup_prepares_everything_once_and_a_second_run_changes_nothing(server):
    report = server.module.setup()
    assert report.startswith('running ') and 'enricher-local' in report
    env = (server.home/'.env').read_text()
    assert 'COMPOSE_FILE=compose.yaml:compose.personal.yaml:compose.collectors.yaml:compose.background.yaml\n' in env
    assert 'COMPOSE_PROFILES=collectors,file-lifecycle,enrichment-local\n' in env and 'PROBE_PUBLIC_URL=' in env
    assert 'ANYMSG_SESSION_SINGLE_HOST=1\n' in env
    for name in ('file-lifecycle.dsn', 'subscriptions.dsn', 'indexer.dsn', 'enrichment-local.dsn', 'enrichment-local.json'):
        assert (server.private/name).stat().st_mode & 0o777 == 0o600
    started = [c for c in server.calls if c[0] == 'up']
    # The disk is relieved before anything new is built.
    assert started[:2] == [('up', '-d', '--build', 'file-lifecycle'), ('up', '-d', '--build', 'subscriptions')] and started[-1][-1] == 'enricher-local'
    # A password reaches PostgreSQL on stdin and its private file only.
    password = (server.private/'indexer.dsn').read_text().split(':')[2].split('@')[0]
    assert password not in str(server.calls) and password not in report

    before = {p.name: p.read_bytes() for p in [server.home/'.env', *server.private.iterdir()] if p.is_file()}
    server.calls.clear()
    server.module.setup()
    assert before == {p.name: p.read_bytes() for p in [server.home/'.env', *server.private.iterdir()] if p.is_file()}
    assert not [c for c in server.calls if c[0] == 'restart']


# spec: ANYM-1016
def test_collector_limits_follow_the_disk_once_and_the_owners_file_is_kept(server):
    original = (server.private/'telegram.json').read_text()
    server.module.setup()
    config = json.loads((server.private/'telegram.json').read_text())
    assert (config['media_prefetch_days'], config['media_disk_reserve_bytes'], config['media_live_disk_reserve_bytes']) == ('auto',)*3
    assert config['media_backfill'] is True and 'media_live_max_bytes' not in config and config['disk_reserve_bytes'] == GIB
    assert (server.private/'telegram.json.before-background').read_text() == original
    assert ('restart', 'telegram') in server.calls
    # A limit the owner sets afterwards is theirs.
    (server.private/'telegram.json').write_text(json.dumps({**config, 'media_prefetch_days': 2}))
    server.module.setup()
    assert json.loads((server.private/'telegram.json').read_text())['media_prefetch_days'] == 2


# spec: ANYM-1016
def test_what_the_owner_set_up_by_hand_stays(server):
    (server.private/'indexer.dsn').write_text('owner dsn')
    (server.private/'enrichment.json').write_text('{}')
    report = server.module.setup()
    assert (server.private/'indexer.dsn').read_text() == 'owner dsn'
    assert 'your own enrichment worker' in report and not (server.private/'enrichment-local.json').exists()
    assert ('models',) not in server.calls and 'enricher-local' not in server.running


# spec: ANYM-1016
def test_a_nearly_full_disk_is_freed_before_images_and_models_arrive(server, monkeypatch):
    monkeypatch.setattr(server.module.shutil, 'disk_usage', lambda _: SimpleNamespace(total=75*GIB, free=4*GIB, used=71*GIB))
    assert 'once 6 GiB are free' in server.module.setup()
    assert 'file-lifecycle' in server.running and 'indexer' not in server.running and ('models',) not in server.calls


# spec: ANYM-1016
def test_role_sql_is_reapplied_for_every_role_the_database_has(server):
    server.module.apply_roles()
    applied = [s for s in server.statements if 'GRANT' in s]
    names = {re.search(r'\bTO ([a-z_]+);', s)[1] for s in applied}
    assert names == {'messaging_gateway', 'messaging_event_delivery'}
    # Every template names the role it is for, so none is silently left behind.
    for template in server.module.SQL.glob('*_role.sql'):
        assert len(set(re.findall(r'\bTO ([a-z_]+);', template.read_text()))) == 1, template.name


# spec: ANYM-1016
def test_status_names_a_silent_account_an_ending_key_and_the_last_update(server, database, tmp_path, monkeypatch):
    # One transaction, rolled back: the test database is shared.
    with database.pool.connection() as c, c.transaction(force_rollback=True):
        for account in ('status-held', 'status-new', 'status-silent', 'status-working'):
            c.execute("INSERT INTO accounts(id,platform,label,synthetic) VALUES(%s,'telegram','x',false)", (account,))
            c.execute('INSERT INTO account_policies(account,enabled) VALUES(%s,true) ON CONFLICT(account) DO UPDATE SET enabled=true', (account,))
        for account in ('status-held', 'status-silent', 'status-working'):
            c.execute("""INSERT INTO collector_health(account,status,detail_code) VALUES(%s,'receiving','provider_ready')
                ON CONFLICT(account) DO UPDATE SET status=excluded.status,detail_code=excluded.detail_code""", (account,))
            # A label that still says "receiving" proves nothing once the collector's lease has run out.
            c.execute("INSERT INTO collector_leases(account,owner,epoch,expires_at) VALUES(%s,'o',1,now()+%s*interval '1 minute')",
                (account, 1 if account == 'status-working' else -1))
            c.execute("""INSERT INTO source_status(account,last_ingest_at) VALUES(%s,now()-interval '49 hours')
                ON CONFLICT(account) DO UPDATE SET last_ingest_at=excluded.last_ingest_at""", (account,))
        c.execute("""INSERT INTO session_claims(account,host_id,boot_id,lock_ref,holder_id,holder_kind,generation,claimed_at,seen_at,waiting_host_id,waiting_since)
            VALUES('status-held',%s,'boot','1:2',%s,'collector',1,now(),now(),%s,now())""", ('a'*32, 'b'*32, 'a'*32))
        c.execute("INSERT INTO principals(id,accounts) VALUES('status-reader','{}')")
        for digest, days, revoked in (('soon', 5.5, False), ('ended', -2.5, False), ('later', 60, False), ('gone', 3, True)):
            c.execute("INSERT INTO api_keys(digest,principal,expires_at,revoked) VALUES(%s,'status-reader',now()+%s*interval '1 day',%s)",
                ('status-'+digest, days, revoked))
        monkeypatch.setattr(server.module, 'sql',
            lambda text: json.dumps(next(iter(c.execute(text.rstrip(';')).fetchone().values()))).split())
        held, new, silent, working, ended, soon = [line for line in server.module.connections() if 'status-' in line]
    assert held.startswith('status-held: NOT RECEIVING: the session is still claimed by')
    assert new == 'status-new: NOT RECEIVING (never started); last new data never'
    assert silent == 'status-silent: NOT RECEIVING: its collector is not running; last new data 2 day(s) ago'
    assert working == 'status-working: receiving; last new data 2 day(s) ago'
    assert 'HAS ENDED' in ended and 'ends in 5 day(s)' in soon and 'extend-key --key-id ' in soon
    assert 'extend-key' not in ended  # an ended key cannot be extended, only replaced
    monkeypatch.setattr(server.module, 'connections', lambda: ['accounts'])
    assert 'the cleanup is not running' in server.module.status() and 'file-lifecycle: NOT RUNNING' in server.module.status()
    log = tmp_path/'update.log'
    monkeypatch.setenv('DEEDKIT_UPDATE_LOG', str(log))
    assert 'no record' in server.module.last_update()[0]
    log.write_text('old\nresult=ok updated\n')
    assert server.module.last_update() == ['Last update: result=ok updated']


# spec: ANYM-1016
def test_a_model_file_that_is_not_the_pinned_one_is_not_installed(server, tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('fresh', DEPLOY/'personal_background.py')
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(fresh, 'HERE', tmp_path)
    monkeypatch.setattr(fresh.os, 'chown', lambda *_: None)
    good = b'synthetic weights'
    (tmp_path/'speech-models.json').write_text(json.dumps({'whisper': {'repo': 'synthetic/model', 'revision': 'r1',
        'files': {'model.bin': hashlib.sha256(good).hexdigest()}}}))
    target = tmp_path/'models'
    target.mkdir()
    source = tmp_path/'served'
    monkeypatch.setattr(fresh.urllib.request, 'urlopen', lambda url, timeout: source.open('rb'))
    source.write_bytes(b'tampered')
    with pytest.raises(fresh.Problem, match='not the pinned one'):
        fresh.models(target)
    assert not (target/'whisper/model.bin').exists()
    source.write_bytes(good)
    fresh.models(target)
    assert (target/'whisper/model.bin').read_bytes() == good


# spec: ANYM-1016
def test_the_pinned_models_are_complete():
    pinned = json.loads((DEPLOY/'speech-models.json').read_text())
    assert {'whisper', 'gigaam'} <= set(pinned)
    for model in pinned.values():
        assert re.fullmatch('[0-9a-f]{40}', model['revision']) and model['files']
        assert all(re.fullmatch('[0-9a-f]{64}', digest) for digest in model['files'].values())


# spec: ANYM-1016
def test_the_overlay_reuses_the_maintained_services_and_opens_nothing():
    services = yaml.safe_load((DEPLOY/'compose.background.yaml').read_text())['services']
    for name, service in services.items():
        maintained = yaml.safe_load((DEPLOY/service['extends']['file']).read_text())['services'][name]
        assert not maintained.get('ports') and not {'ports', 'networks', 'volumes', 'user', 'cap_add'} & set(service)
    assert '--local-only' in services['file-lifecycle']['command']


# spec: ANYM-1016
def test_the_update_guide_for_agents_names_every_answer_of_the_updater():
    script, guide = (DEPLOY/'personal-update.sh').read_text(), (ROOT/'docs/personal-update.md').read_text()
    for words in ('another update is running', 'checkout has local changes', 'cannot read the GitHub CI status', 'git fetch failed',
            'image build failed', 'migrate failed', 'not healthy after', 'background FAILED: ', 'failed on an earlier run',
            'a service of an unfinished update does not start', 'needs more than ', 'no newer origin/main commit with green CI', 'unfinished'):
        assert words in script and words in guide, words


@pytest.fixture()
def updater(tmp_path):
    """The real updater in a small repository, with Docker replaced by a healthy stub."""
    repo = tmp_path/'repo'
    (repo/'deploy').mkdir(parents=True)
    shutil.copy(DEPLOY/'personal-update.sh', repo/'deploy')
    (repo/'deploy/personal_background.py').write_text('import os, sys\nprint("args", *sys.argv[1:])\nprint(os.environ["STUB_SAYS"])\nsys.exit(int(os.environ["STUB_EXIT"]))\n')
    git = lambda *args: subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@localhost', *args], check=True, capture_output=True)
    git('init', '-q')
    git('add', '-A')
    git('commit', '-q', '-m', 'synthetic')
    git('tag', 'v0.0.1')
    git('remote', 'add', 'origin', str(repo))
    stub = tmp_path/'bin'
    stub.mkdir()
    (stub/'docker').write_text('#!/bin/sh\necho "$*" >> "$HOME/docker-calls"\ncase "$*" in\n'
        '  *pg_dump*) head -c "${STUB_DUMP_BYTES:-64}" /dev/zero;;\n  *"pg_restore --list"*) cat > /dev/null;;\n'
        '  *"operator migrate"*) exit "${STUB_MIGRATE:-0}";;\n'
        '  *gateway*|*calendar*) ;;\n  "compose ps -aq"*) echo c1;;\n  "compose ps --services"*) printf "${STUB_SERVICES:-}";;\n  "compose up"*) exit "${STUB_UP:-0}";;\n  inspect*) echo "running healthy";;\nesac\n')
    (stub/'docker').chmod(0o755)
    (stub/'df').write_text('#!/bin/sh\n[ -n "${STUB_FREE_MB:-}" ] || exec /bin/df "$@"\necho header\necho "disk 200000 0 $STUB_FREE_MB"\n')
    (stub/'df').chmod(0o755)

    def run(says, code, **settings):
        done = subprocess.run(['bash', str(repo/'deploy/personal-update.sh')], text=True, capture_output=True, timeout=60, env={
            'PATH': f"{stub}:{os.environ['PATH']}", 'HOME': str(tmp_path), 'DEEDKIT_TRACK': 'tag', 'DEEDKIT_DUMP_DIR': str(tmp_path/'dumps'),
            'DEEDKIT_UPDATE_LOG': str(tmp_path/'update.log'), 'STUB_SAYS': says, 'STUB_EXIT': str(code), **settings})
        return done.returncode, (tmp_path/'update.log').read_text().splitlines()[-1]
    run.git = git
    return run


def newer_version(updater):
    updater.git('commit', '-q', '--allow-empty', '-m', 'newer')
    updater.git('tag', 'v0.0.2')
    updater.git('checkout', '-q', 'v0.0.1')


# spec: ANYM-1016
def test_the_dump_before_a_failed_migration_survives_later_attempts(updater, tmp_path):
    newer_version(updater)
    kept, failed = tmp_path/'dumps/messaging/unfinished', tmp_path/'dumps/failed-sha'
    names = []
    for size in ('64', '65'):
        assert 'migrate failed' in updater('', 0, STUB_MIGRATE='1', STUB_DUMP_BYTES=size, DEEDKIT_DUMP_KEEP='1')[1]
        names.append([(p.name, p.stat().st_size) for p in kept.glob('*.dump')])
        failed.unlink()
    assert names[0] == names[1] and names[0][0][1] == 64
    assert 'result=ok' in updater('', 0, DEEDKIT_DUMP_KEEP='1')[1]
    assert not kept.exists() and len(list((tmp_path/'dumps/messaging/pinned').glob('*.dump'))) == 1


# spec: ANYM-1016
def test_a_service_lost_while_containers_were_replaced_is_started_by_the_next_run(updater, tmp_path):
    newer_version(updater)
    calls = tmp_path/'docker-calls'
    assert 'docker compose up failed' in updater('', 0, STUB_SERVICES='db\\napi\\n', STUB_UP='1')[1]
    # Only the database is left: a healthy database alone is not a finished update.
    status, line = updater('', 0, STUB_SERVICES='db\\n', STUB_UP='1')
    assert status == 1 and 'a service of an unfinished update does not start' in line
    calls.unlink()
    status, line = updater('', 0, STUB_SERVICES='db\\n')
    assert status == 0 and 'result=uptodate' in line and 'compose up -d api db' in calls.read_text()
    calls.unlink()
    updater('', 0, STUB_SERVICES='db\\n')
    assert 'compose up' not in calls.read_text()


# spec: ANYM-1016
def test_a_first_dump_of_unknown_size_stops_before_it_fills_the_disk(updater, tmp_path):
    newer_version(updater)
    abandoned = tmp_path/'dumps/messaging/old.dump.partial'
    abandoned.parent.mkdir(parents=True)
    abandoned.write_text('synthetic')
    status, line = updater('running file-lifecycle', 0, STUB_FREE_MB='2050', STUB_DUMP_BYTES=str(3*1024**2))
    assert status == 1 and 'needs more than 2 MB; nothing changed; background: running file-lifecycle' in line
    assert not list(abandoned.parent.rglob('*.partial')) and not list(abandoned.parent.rglob('*.dump'))


# spec: ANYM-1016
@pytest.mark.parametrize('newer', [False, True])
def test_a_full_disk_is_freed_even_when_the_update_itself_has_no_room(updater, tmp_path, newer):
    dumps = tmp_path/'dumps/messaging'
    (dumps/'pinned').mkdir(parents=True)
    for number, path in enumerate([dumps/'pinned/a.dump', dumps/'a.dump', dumps/'b.dump', dumps/'c.dump']):
        path.write_text('synthetic')
        os.utime(path, (number, number))
    if newer:
        newer_version(updater)
    status, line = updater('running file-lifecycle', 0, DEEDKIT_DUMP_KEEP='1', DEEDKIT_MIN_FREE_MB='999999999')
    assert (status, 'result=failed' in line, 'less than 1000000000 MB free' in line) == ((1, True, True) if newer else (0, False, False))
    assert line.endswith('background: running file-lifecycle')
    assert sorted(str(p.relative_to(dumps)) for p in dumps.rglob('*.dump')) == ['c.dump', 'pinned/a.dump']
    assert 'image prune --force --filter label=com.docker.compose.project=' in (tmp_path/'docker-calls').read_text()


# spec: ANYM-1016
@pytest.mark.parametrize('says,code,words', [('running indexer', 0, 'background: running indexer'), ('the database is not running', 1, 'background FAILED: the database')])
def test_the_updater_does_background_work_without_a_new_version_and_survives_its_failure(updater, says, code, words):
    status, line = updater(says, code)
    assert status == 0 and 'result=uptodate' in line and words in line


# spec: ANYM-1016
def test_a_checkout_older_than_background_work_gets_a_plain_answer(updater, tmp_path):
    git = lambda *args: subprocess.run(['git', '-C', str(tmp_path/'repo'), '-c', 'user.name=t', '-c', 'user.email=t@localhost', *args], check=True, capture_output=True)
    git('rm', '-q', 'deploy/personal_background.py')
    git('commit', '-q', '-m', 'older')
    git('tag', '-f', 'v0.0.1')
    status, line = updater('', 0)
    assert status == 0 and line.endswith('already at the newest tag')


# spec: ANYM-1016
def test_background_work_turned_off_still_reapplies_roles(updater):
    status, line = updater('', 0, DEEDKIT_BACKGROUND='off')
    assert status == 0 and line.endswith('background: args --roles')

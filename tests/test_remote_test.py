"""scripts/remote-test.sh: DeedKit suites on the Mac mini as _deedkitci (owner D41/D42/D46).

The mini is this machine: fakes of ssh, sudo, docker, uv, go, npm, node, df, sysctl, vm_stat and the PostgreSQL
binaries stand in for it, and the shipped shim runs with only its user and home replaced. rsync, git, tar,
python3 and bash are real, so the copy, the secret filter, the traps and the accounting are the script's own.
"""
import fcntl
import getpass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'remote-test.sh'
SHIM = ROOT / 'deploy' / 'mac-mini' / 'deedkit-remote-test'
SUDOERS = ROOT / 'deploy' / 'mac-mini' / 'sudoers-deedkit-remote-test'
WORKER = 'infra_remote_test'
RSYNC = shutil.which('rsync')

pytestmark = pytest.mark.skipif(not RSYNC or not Path('/bin/bash').exists(),
                                reason='remote-test.sh needs /bin/bash and rsync')

BURN = 'python3 -c "import time; t = time.process_time()\nwhile time.process_time() - t < 0.3: pass"'
FAKES = {
    # Every ssh runs its command here, in the owner's home, with the caller's stdin. FAKE_SSH_DROP makes the
    # --run session end with 255 on SIGTERM while the run itself goes on, as a lost connection does.
    'ssh': '''#!/usr/bin/env bash
echo "ssh $*" >> "$FAKE_LOG"
[ "${FAKE_SSH_DOWN:-0}" = 1 ] && exit 255
case "$*" in *"${FAKE_SSH_FAIL:-no such command}"*) exit 255 ;; esac
# FAKE_SSH_STALL: the channel stays up and the far end never reads or writes.
case "$*" in *"${FAKE_SSH_STALL:-no such command}"*) echo "stalled pid=$$ at=$(date +%s)" >> "$FAKE_LOG"; exec sleep 300 ;; esac
while [ $# -gt 0 ]; do case "$1" in -[ol]) shift 2 ;; -[ntq]) shift ;; *) break ;; esac; done  # GNU rsync: -l user
shift
cd "$FAKE_OWNER_HOME" || exit 255
export HOME="$FAKE_OWNER_HOME"
case "${FAKE_SSH_DROP:-0}:$*" in
  1:*--run*) set -m; bash -c "$*" <&0 & echo "ssh-session pid=$$" >> "$FAKE_LOG"; trap 'exit 255' TERM; wait $! ;;
  *) exec bash -c "$*" ;;
esac
''',
    'sudo': '''#!/usr/bin/env bash
echo "sudo $*" >> "$FAKE_LOG"
[ "${FAKE_NO_SERVICE:-0}" = 1 ] && { echo "sudo: unknown user _deedkitci" >&2; exit 1; }
while [ $# -gt 0 ]; do case "$1" in -n) shift ;; -u) shift 2 ;; *) break ;; esac; done
exec "$@"
''',
    # FAKE_DOCKER_PS_FILE: containers that can start or stop while a run waits.
    'docker': '''#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
[ "$1" = ps ] && printf "%s" "${FAKE_DOCKER_PS:-}" && cat "${FAKE_DOCKER_PS_FILE:-/nonexistent}" 2>/dev/null
exit 0
''',
    'uv': f'''#!/usr/bin/env bash
[ "${{FAKE_UV_IGNORE_TERM:-0}}" = 0 ] || trap '' TERM
dsn=""; mode=""
if [ -n "${{PROBE_TEST_DSN_FILE:-}}" ]; then dsn="$(cat "$PROBE_TEST_DSN_FILE")"; mode="$(ls -l "$PROBE_TEST_DSN_FILE" | cut -c1-10)"; fi
echo "uv $* | cwd=${{PWD##*/}} dsn=$dsn dsnmode=$mode shard=${{DEEDKIT_TEST_SHARD:-}} fcs=${{FCS_TEST_DSN:-}} container=${{ANYMSG_TEST_POSTGRES_CONTAINER:-}} lane=${{DEEDKIT_LOCAL_LANE:-}}${{DEEDKIT_TEST_HOSTS:-}}${{DEEDKIT_LOCAL_ROOT:-}} pid=$$" >> "$FAKE_LOG"
[ "$1" = run ] || exit 0
for arg in "$@"; do case "$arg" in --junitxml=*)
  [ -z "${{FAKE_JUNIT:-}}" ] || printf '%s' "$FAKE_JUNIT" > "${{arg#--junitxml=}}"
  [ "${{FAKE_JUNIT_FIFO:-0}}" = 0 ] || mkfifo "$(dirname "${{arg#--junitxml=}}")/junit-stalled.xml" ;; esac; done
if [ "${{FAKE_UV_ORPHAN:-0}}" = 1 ]; then sleep 300 >/dev/null 2>&1 & echo "orphan pid=$!" >> "$FAKE_LOG"; fi
echo "FAKE SUITE OUTPUT ${{DEEDKIT_TEST_SHARD:-}}"
{BURN}
[ "${{FAKE_UV_SLEEP:-0}}" = 0 ] || sleep "$FAKE_UV_SLEEP"
exit "${{FAKE_UV_EXIT:-0}}"
''',
    'go': '#!/usr/bin/env bash\necho "go $* | cwd=${PWD##*/} gomaxprocs=${GOMAXPROCS:-}" >> "$FAKE_LOG"\n',
    'npm': '#!/usr/bin/env bash\necho "npm $* | cwd=${PWD##*/}" >> "$FAKE_LOG"\n',
    'node': '#!/usr/bin/env bash\necho "node $*" >> "$FAKE_LOG"\n',
    'df': '''#!/usr/bin/env bash
echo "Filesystem 1024-blocks Used Available Capacity Mounted"
echo "/dev/fake 999999999 1 $((${FAKE_FREE_GB:-100} * 1048576)) 1% /"
''',
    'sysctl': '#!/usr/bin/env bash\necho "{ ${FAKE_LOAD:-1.00} 1.00 1.00 }"\n',
    'vm_stat': '''#!/usr/bin/env bash
echo "Mach Virtual Memory Statistics: (page size of 1048576 bytes)"
echo "Pages free:                               $((${FAKE_FREE_MEM_GB:-16} * 1024))."
echo "Pages inactive:                                0."
echo "Pages speculative:                             0."
''',
}
# Only on the runner's PATH: a copy and a cluster setup that can be made slow, to kill the runner during them.
RUNNER_FAKES = {
    'rsync': f'#!/usr/bin/env bash\necho "runner-rsync pid=$$" >> "$FAKE_LOG"\n'
             f'[ "${{FAKE_RSYNC_SLEEP:-0}}" = 0 ] || sleep "$FAKE_RSYNC_SLEEP"\nexec {RSYNC} "$@"\n',
    # A start-time lookup (how the runner records a step) waits while the file FAKE_PS_HOLD exists.
    'ps': '''#!/usr/bin/env bash
case "$*" in *lstart=*)
  if [ -n "${FAKE_PS_HOLD:-}" ] && [ -e "$FAKE_PS_HOLD" ]; then
    echo "ps-hold pid=$$" >> "$FAKE_LOG"
    while [ -e "$FAKE_PS_HOLD" ]; do sleep 0.05; done
  fi ;;
esac
exec /bin/ps "$@"
''',
}
PG_FAKES = {
    'initdb': '''#!/usr/bin/env bash
echo "initdb $* pid=$$" >> "$FAKE_LOG"
[ "${FAKE_INITDB_SLEEP:-0}" = 0 ] || sleep "$FAKE_INITDB_SLEEP"
while [ $# -gt 0 ]; do [ "$1" = -D ] && mkdir -p "$2"; shift; done
''',
    # A Unix socket path past macOS's 104 bytes (`<dir>/.s.PGSQL.<port>`) fails startup, as it does there.
    'postgres': f'''#!/usr/bin/env bash
echo "postgres $* pid=$$" >> "$FAKE_LOG"
case " $* " in *" -k "*) k="${{*##* -k }}"; k="${{k%% *}}"
  [ "${{#k}}" -le 88 ] || {{ echo "postgres: socket path too long" >> "$FAKE_LOG"; exit 1; }} ;; esac
echo $$ > "$2/postmaster.pid"
trap '{BURN}; echo "postgres stopped by QUIT pid=$$" >> "$FAKE_LOG"; exit 0' QUIT
touch "$FAKE_LOG.ready.$(printf '%s\\n' "$*" | sed -n 's/.* -p \\([0-9][0-9]*\\) .*/\\1/p')"
while :; do sleep 0.1; done
''',
    # Ready once that server has started (and so recorded itself), as the real one.
    'pg_isready': '''#!/usr/bin/env bash
while [ $# -gt 0 ]; do [ "$1" = -p ] && port="$2"; shift; done
[ -e "$FAKE_LOG.ready.${port:-}" ]
''',
    # FAKE_ARM_PS_HOLD: the next start-time lookup after the database exists (the suite step's record) waits.
    'createdb': '''#!/usr/bin/env bash
echo "createdb $*" >> "$FAKE_LOG"
[ "${FAKE_ARM_PS_HOLD:-0}" = 0 ] || touch "$FAKE_PS_HOLD"
''',
}
# The local lane's docker (OrbStack): a container is a file in FAKE_DOCKER_STATE while it runs; FAKE_DOCKER_DOWN=1 is a
# stopped daemon. `run` logs whether the password came through the environment, never its value.
LOCAL_DOCKER = '''#!/usr/bin/env bash
# While the file FAKE_DOCKER_STATE.down exists, docker becomes unreachable mid-run: every lookup and kill fails.
case "$1" in ps|kill) [ ! -e "$FAKE_DOCKER_STATE.down" ] || exit 1 ;; esac
case "$1" in
  info) [ "${FAKE_DOCKER_DOWN:-0}" = 0 ]; exit ;;
  run) name=""; prev=""; for arg in "$@"; do [ "$prev" = --name ] && name="$arg"; prev="$arg"; done
    echo "docker $* pwenv=${POSTGRES_PASSWORD:+set}" >> "$FAKE_LOG"
    touch "$FAKE_DOCKER_STATE/$name"; echo "id-$name" ;;
  exec) [ -e "$FAKE_DOCKER_STATE/$2" ] ;;
  port) echo "127.0.0.1:55432" ;;
  kill) echo "docker $*" >> "$FAKE_LOG"; rm -f "$FAKE_DOCKER_STATE/${!#}" ;;
  ps) case "$*" in *"name=^"*) name="${*##*name=^}"; name="${name%%\\$*}"; [ ! -e "$FAKE_DOCKER_STATE/$name" ] || echo "id-$name" ;;
    *) printf "%s" "${FAKE_DOCKER_PS:-}" ;; esac ;;
esac
exit 0
'''
CAPS = 'WAIT_SECONDS=0\nPOLL_SECONDS=1\nSTOP_SECONDS=3\n'
# On the runner's PATH: a slot holder that stalls (FAKE_HOLDER=busy says so and never exits, silent never writes its
# note, held takes the slot, lets Between start and ignores the TERM that would free it); every other python3 is real.
STALLED_HOLDER = f'''#!/usr/bin/env bash
case "${{2:-}}" in *fcntl*)
  echo "holder pid=$$ at=$(date +%s)" >> "$FAKE_LOG"
  case "$FAKE_HOLDER" in
    busy) echo busy ;;
    held) trap '' TERM; echo 'between-ci-1-test ' > "$FAKE_DOCKER_PS_FILE"; echo held ;;
  esac
  exec sleep 300 ;;
esac
exec {shutil.which('python3')} "$@"
'''
# On the laptop's PATH: an rsync that stops reading and honours no timeout of its own.
STALLED_RSYNC = '''#!/usr/bin/env bash
echo "stalled pid=$$ at=$(date +%s) $*" >> "$FAKE_LOG"
exec sleep 300
'''
# On the laptop's PATH: what openrsync does when its I/O timeout fires and its ssh then ends.
OPENRSYNC_TIMEOUT = '''#!/usr/bin/env bash
echo "stalled pid=$$ at=$(date +%s) $*" >> "$FAKE_LOG"
echo "rsync($$): error: poll: timeout" >&2
exit 1
'''


def write(path, text, mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


@pytest.fixture
def mini(tmp_path):
    for folder, fakes in (('bin', FAKES), ('rbin', RUNNER_FAKES), ('pgbin', PG_FAKES)):
        for name, text in fakes.items():
            write(tmp_path / folder / name, text)
    for name in ('owner', 'service', 'shared/stage'):
        (tmp_path / name).mkdir(parents=True)
    write(tmp_path / 'shared' / 'caps.conf', CAPS, 0o644)
    # The shipped shim, with this machine's user and a temporary home in place of _deedkitci's.
    shim = SHIM.read_text().replace('/Users/_deedkitci', str(tmp_path / 'service'))
    write(tmp_path / 'shim', shim.replace('_deedkitci', getpass.getuser()))
    log = tmp_path / 'log'
    log.touch()
    env = dict(os.environ, PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}", FAKE_LOG=str(log),
               FAKE_OWNER_HOME=str(tmp_path / 'owner'), DEEDKIT_REMOTE_HOST='mini',
               DEEDKIT_REMOTE_SHIM=str(tmp_path / 'shim'), DEEDKIT_REMOTE_SHARED=str(tmp_path / 'shared'),
               DEEDKIT_REMOTE_STAGE=str(tmp_path / 'stage'),
               DEEDKIT_RUNNER_PATH_DIRS=f"{tmp_path / 'bin'} {tmp_path / 'rbin'}",
               DEEDKIT_PG_BIN=str(tmp_path / 'pgbin'), DEEDKIT_REMOTE_WORKER=WORKER)
    for name in ('DEEDKIT_CI_ROOT', 'PROBE_TEST_DSN_FILE', 'FCS_TEST_DSN', 'DEEDKIT_TEST_SHARD', 'DEEDKIT_LOCAL_LANE',
                 'DEEDKIT_LOCAL_ROOT', 'DEEDKIT_TEST_HOSTS', 'ANYMSG_TEST_POSTGRES_CONTAINER'):
        env.pop(name, None)
    return tmp_path, env


@pytest.fixture
def local(mini):
    """The laptop's own lane (host `local`): the same fakes, but no ssh or sudo should run, and docker holds the databases."""
    home, env = mini
    write(home / 'dbin' / 'docker', LOCAL_DOCKER)
    (home / 'containers').mkdir()
    write(home / 'local' / 'shared' / 'caps.conf', CAPS, 0o644)
    env = dict(env, DEEDKIT_REMOTE_HOST='local', DEEDKIT_LOCAL_ROOT=str(home / 'local'),
               FAKE_DOCKER_STATE=str(home / 'containers'), PATH=f"{home / 'dbin'}:{env['PATH']}",
               DEEDKIT_RUNNER_PATH_DIRS=f"{env['DEEDKIT_RUNNER_PATH_DIRS']} {home / 'dbin'}")
    return home, env


def git(tree, *args):
    subprocess.run(['git', '-C', str(tree), '-c', 'user.name=t', '-c', 'user.email=t@invalid',
                    '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True)


@pytest.fixture
def worktree(tmp_path):
    tree = tmp_path / 'worktrees' / 'infra' / 'remote-test'
    files = {'app.py': 'print(1)\n', 'tests/test_app.py': 'def test_app(): pass\n',
             'services/gateway/tests/test_credential_expiry.py': 'def test_expiry(): pass\n',
             'services/calendar/pyproject.toml': '', 'services/calls/pyproject.toml': '',
             'services/calls/frontend/package.json': '{}\n', 'whatsapp/tests/a.test.mjs': '',
             'whatsapp/whatsmeow/go.mod': 'module x\n', 'packages/npm/package.json': '{}\n',
             'scripts/python_shards.py': '', 'gone.py': 'deleted below\n', '.gitignore': 'ignored.log\ndist/\n',
             'scripts/build.py': 'from pathlib import Path\nPath("dist").mkdir(exist_ok=True)\n'
                                 'Path("dist/anymsg-0.0.0.whl").write_text("synthetic")\n',
             # Secret-shaped files that are tracked anyway.
             'deploy/.env.example': 'A=1\n', 'deploy/telegram-credentials.example.json': '{}\n',
             'keys/server.pem': 'synthetic\n', 'config/api_token.json': '{}\n', 'x/auth.json': '{}\n'}
    for name, text in files.items():
        write(tree / name, text, 0o644)
    subprocess.run(['git', '-c', 'init.defaultBranch=main', 'init', '-q', str(tree)], check=True)
    git(tree, 'add', '-A')
    git(tree, 'commit', '-qm', 'synthetic')
    (tree / 'gone.py').unlink()
    # Untracked, not ignored: the working diff, and secrets a worker might leave lying around.
    untracked = {'new_module.py': 'x = 1\n', '.env': 'K=synthetic\n', 'local.env': 'K=1\n', 'id_ed25519': 'k\n',
                 '.tiden/session.json': '{}\n', '.venv/lib/site.py': '', 'node_modules/a/index.js': '',
                 'creds/credentials': 'k\n', 'tls.key': 'k\n', '.netrc': 'k\n', '.npmrc': 'k\n',
                 'test.dsn': 'postgresql://x\n', 'telegram.session': 'k\n', 'ignored.log': 'x\n',
                 'whatsapp/session.sqlite': 'k\n', 'secrets/token.txt': 'k\n',
                 'credentials/google.json': '{}\n', '.AWS/sso/cache/entry.json': '{}\n',
                 'whatsapp/session.sqlite-wal': 'k\n', 'data/store.db-journal': 'k\n', 'Secrets/notes.txt': 'k\n',
                 'TOKENS/github': 'k\n', 'state/.ENV': 'K=1\n', 'safe\nname/session.sqlite': 'k\n',
                 'credential.py/credential.py': 'k\n', 'client.p8': 'k\n', 'tls.der': 'k\n', '.envbackup': 'K=1\n',
                 'certs/ca.crt': 'k\n'}
    for name, text in untracked.items():
        write(tree / name, text, 0o644)
    # An ordinary file only its owner may read: _deedkitci, another user, must still read its staged copy.
    write(tree / 'private_notes.txt', 'synthetic\n', 0o600)
    return tree


SENT = {'app.py', 'tests/test_app.py', 'services/gateway/tests/test_credential_expiry.py',
        'services/calendar/pyproject.toml', 'services/calls/pyproject.toml', 'services/calls/frontend/package.json',
        'whatsapp/tests/a.test.mjs', 'whatsapp/whatsmeow/go.mod', 'packages/npm/package.json',
        'scripts/python_shards.py', 'scripts/build.py', '.gitignore', 'new_module.py', 'private_notes.txt'}


# Every process a test starts leads a session of its own, and a reaper outside them kills what is left of those
# sessions once the test ends: passed, failed, timed out, or pytest itself killed (the reaper's stdin then
# closes). Orphans keep their session, so a run whose test failed mid-run cannot outlive it (10-29: such runs
# kept their runner, fake PostgreSQL loops and slot holders on the laptop for hours). Zombies are left to their
# parent. Each session's keeper (enter_session) holds its id while the reaper sweeps, so the id is never another
# session's then; the keepers go last, and a session whose keeper is already gone is not touched.
REAPER = r'''import os, signal, subprocess, sys, time
keepers = dict(map(int, line.split()) for line in sys.stdin)


def held(session):
    try:
        return os.getsid(keepers[session]) == session
    except OSError:
        return False


for attempt in range(25):
    live = {session for session in keepers if held(session)}
    left = []
    for row in subprocess.run(['ps', '-A', '-o', 'pid=,uid=,stat='], capture_output=True, text=True).stdout.splitlines():
        pid, uid, stat = row.split()[:3]
        if int(uid) != os.getuid() or stat.startswith('Z') or int(pid) in keepers.values():
            continue
        try:
            if os.getsid(int(pid)) in live:
                left.append(int(pid))
        except OSError:
            pass
    if not left:
        break
    for pid in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.2)
for session, keeper in keepers.items():
    if held(session):
        os.kill(keeper, signal.SIGKILL)
'''
STARTED = []
REAPERS = []


@pytest.fixture(autouse=True)
def reap_sessions():
    reaper = subprocess.Popen([sys.executable, '-c', REAPER], stdin=subprocess.PIPE, start_new_session=True)
    REAPERS[:] = [reaper]
    yield
    REAPERS.clear()
    reaper.communicate(timeout=60)
    while STARTED:
        process = STARTED.pop()
        process.wait(timeout=30)
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()


def enter_session(reaper):
    """In the child, before it runs anything: its own session with a keeper, a detached member no signal but the
    reaper's KILL ends, so the session id stays taken (never another session's) until the reaper is done; both
    registered with the reaper before the command runs (a pytest killed this very moment still leaves the
    reaper's pipe open until they are)."""
    os.setsid()
    middle = os.fork()
    if middle == 0:
        keeper = os.fork()
        if keeper == 0:
            os.closerange(0, 65536)
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
                signal.signal(number, signal.SIG_IGN)
            while True:
                signal.pause()
        os.write(reaper, f'{os.getsid(0)} {keeper}\n'.encode())
        os._exit(0)
    os.waitpid(middle, 0)
    os.close(reaper)


def start(command, **options):
    reaper = REAPERS[0].stdin.fileno()
    process = subprocess.Popen(command, pass_fds=(reaper,), preexec_fn=lambda: enter_session(reaper), **options)
    STARTED.append(process)
    return process


def run_tracked(command, timeout, **options):
    process = start(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **options)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def remote(env, *args, **extra):
    return run_tracked(['bash', str(SCRIPT), *map(str, args)], 120, env=dict(env, **extra))


def background(env, *args, **extra):
    return start(['bash', str(SCRIPT), *map(str, args)], env=dict(env, **extra), stdout=subprocess.PIPE,
                 stderr=subprocess.PIPE, text=True)


def files_under(root):
    return {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and '.git' not in p.parts}


def log_lines(home, prefix):
    return [line for line in (home / 'log').read_text().splitlines() if line.startswith(prefix)]


def pid_of(line):
    return int(line.split('pid=')[1].split()[0])


def worker_dir(home):
    return home / 'service' / 'deedkit-ci' / WORKER


def runner_pid(home):
    return int((worker_dir(home) / 'run.pid').read_text().split()[0])


def recorded(home, pid):
    """Whether a run has recorded this step. A step records itself before it runs anything, so this holds once
    the step has logged; test_a_runner_killed_the_moment_a_step_starts_leaves_no_step_behind kills without it."""
    runs = worker_dir(home) / 'runs'
    return runs.exists() and any(f'group {pid} ' in (run / 'owned').read_text()
                                 for run in runs.iterdir() if (run / 'owned').exists())


def load_rows(home):
    return [line.split('\t') for line in (home / 'service' / 'deedkit-ci' / 'load.log').read_text().splitlines()]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_for(condition, seconds=30):
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, 'timed out'
        time.sleep(0.2)


# spec: ANYM-638
def test_the_list_holds_tracked_and_untracked_files_but_no_secret_environment_or_deleted_file(mini, worktree):
    _, env = mini
    result = remote(env, '--list', worktree)
    assert result.returncode == 0, result.stderr
    assert set(result.stdout.split('\n')) - {''} == SENT


# spec: ANYM-638
def test_a_run_sends_exactly_the_listed_files_and_runs_the_suite_as_the_service_user(mini, worktree):
    home, env = mini
    result = remote(env, '--full', worktree, 'gateway')
    assert result.returncode == 0, result.stderr
    assert 'FAKE SUITE OUTPUT' in result.stdout
    assert files_under(home / 'stage' / 'src') == SENT
    assert files_under(home / 'shared' / 'stage' / WORKER) == SENT
    # The mini stage belongs to the admin account and is read by _deedkitci: every staged file is readable by others.
    assert (home / 'shared' / 'stage' / WORKER / 'private_notes.txt').stat().st_mode & 0o044 == 0o044
    assert (worktree / 'private_notes.txt').stat().st_mode & 0o777 == 0o600
    copy = worker_dir(home) / 'src'
    assert files_under(copy) == SENT
    # The copy is a one-commit repository of itself, for the tests that read `git ls-files`.
    tracked = subprocess.run(['git', '-C', str(copy), 'ls-files'], capture_output=True, text=True, check=True)
    assert set(tracked.stdout.split()) == SENT
    assert any(f'-u _deedkitci {home / "shim"} --run {WORKER} gateway full' in line for line in log_lines(home, 'sudo'))
    assert log_lines(home, 'uv run pytest -q | cwd=gateway')


# spec: ANYM-638
def test_a_second_run_removes_what_the_worktree_no_longer_has_and_keeps_the_environment(mini, worktree):
    home, env = mini
    assert remote(env, '--full', worktree, 'gateway').returncode == 0
    copy = worker_dir(home) / 'src'
    write(copy / '.venv' / 'kept.py', '', 0o644)
    (worktree / 'new_module.py').unlink()
    assert remote(env, '--full', worktree, 'gateway').returncode == 0
    assert files_under(copy) == SENT - {'new_module.py'} | {'.venv/kept.py'}


# spec: ANYM-638
def test_by_default_a_run_takes_ruff_and_the_touched_test_modules_of_its_suite(mini, worktree):
    home, env = mini
    git(worktree, 'checkout', '-qb', 'feature')
    (worktree / 'tests' / 'test_app.py').write_text('def test_app(): assert True\n')
    (worktree / 'app.py').write_text('print(2)\n')
    write(worktree / 'services' / 'calendar' / 'tests' / 'service' / 'test_cal.py', 'def test_cal(): pass\n', 0o644)
    assert remote(env, worktree, 'root').returncode == 0
    [ruff] = log_lines(home, 'uv run --project tools/dev --locked ruff check')
    assert ruff.split(' |')[0].split('ruff check ')[1].split() == ['app.py', 'new_module.py', 'tests/test_app.py']
    [pytest_line] = log_lines(home, 'uv run pytest')
    assert pytest_line.split(' |')[0].split(' --junitxml=')[0] == 'uv run pytest tests/test_app.py'
    assert remote(env, worktree, 'calendar').returncode == 0
    assert log_lines(home, 'uv run pytest tests/service/test_cal.py | cwd=calendar')
    assert log_lines(home, 'uv run --project tools/dev --locked ruff check services/calendar/tests/service/test_cal.py')


# spec: ANYM-638
def test_a_suite_with_nothing_touched_runs_nothing_and_says_ci_covers_it(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'gateway')
    assert result.returncode == 0
    assert 'nothing touched for gateway' in result.stderr and 'runs in CI' in result.stderr
    assert not log_lines(home, 'ssh')


# spec: ANYM-638
def test_the_root_suite_gets_a_postgres_on_localhost_and_a_private_dsn_file(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', 'tests/test_app.py')
    assert result.returncode == 0, result.stderr
    [postgres] = log_lines(home, 'postgres -D')
    assert '-c listen_addresses=127.0.0.1' in postgres
    assert '-c unix_socket_directories= ' in postgres and ' -k ' not in postgres
    assert '-c timezone=UTC ' in postgres  # as CI's postgres:18 container, whatever the mini's own zone
    port = postgres.split(' -p ')[1].split()[0]
    [pytest_line] = log_lines(home, 'uv run pytest tests/test_app.py')
    assert 'dsnmode=-rw------- ' in pytest_line
    dsn_text = pytest_line.split('dsn=')[1].split()[0]
    assert dsn_text.startswith('postgresql://probe_owner:')
    assert dsn_text.endswith(f'@127.0.0.1:{port}/messaging_probe_test')
    syncs = [line.split('cwd=')[1].split()[0] for line in log_lines(home, 'uv sync --frozen --group dev')]
    assert syncs == ['src', 'gateway', 'calendar']
    # Stopped at exit (immediate shutdown); the run's directory, its cluster and DSN file are gone.
    assert log_lines(home, 'postgres stopped by QUIT')
    assert not list((worker_dir(home) / 'runs').iterdir())
    assert 'skipped: needs docker (CI covers)' in result.stderr


# spec: ANYM-639
def test_the_local_lane_runs_here_with_no_ssh_or_sudo_and_a_ci_postgres_container(local, worktree):
    home, env = local
    result = remote(env, worktree, 'root', 'tests/test_app.py')
    assert result.returncode == 0, result.stderr
    assert not log_lines(home, 'ssh ') and not log_lines(home, 'sudo ')
    [run] = log_lines(home, 'docker run')
    assert ' --rm -d ' in run and ' -p 127.0.0.1::5432 ' in run and ' postgres:18-bookworm@sha256:' in run
    assert ' -e POSTGRES_PASSWORD -e ' in run and run.endswith(' pwenv=set')  # the value never in the arguments
    name = run.split(' --name ')[1].split()[0]
    assert name.startswith(f'deedkit_pg_{WORKER}_') and name.endswith('_pg1')
    [pytest_line] = log_lines(home, 'uv run pytest tests/test_app.py')
    dsn_text = pytest_line.split('dsn=')[1].split()[0]
    assert dsn_text.startswith('postgresql://probe_owner:') and dsn_text.endswith('@127.0.0.1:55432/messaging_probe_test')
    assert dsn_text.split(':')[2].split('@')[0] not in run
    assert f' container={name} ' in pytest_line
    assert ' lane= ' in pytest_line  # the lane's own settings never reach the suite (its tests run this script too)
    # Stopped at exit (immediate shutdown) and gone; the run's directory and load line are the local lane's own.
    assert log_lines(home, f'docker kill --signal=QUIT {name}') and not list((home / 'containers').iterdir())
    assert not list((home / 'local' / 'ci' / WORKER / 'runs').iterdir())
    row = (home / 'local' / 'ci' / 'load.log').read_text().splitlines()[-1].split('\t')
    assert row[:2] == [WORKER, 'root'] and row[5:] == ['-', '0']
    assert not (home / 'service' / 'deedkit-ci').exists()


# spec: ANYM-639
def test_the_local_lane_without_docker_running_exits_92_and_ci_covers(local, worktree):
    home, env = local
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_DOCKER_DOWN='1')
    assert result.returncode == 92, result.stderr
    assert 'orb start' in result.stderr and 'CI covers' in result.stderr
    assert not log_lines(home, 'docker run') and not log_lines(home, 'uv ')


# spec: ANYM-639
def test_a_killed_local_runner_leaves_no_database_container_behind(local, worktree):
    home, env = local
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='60')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    runs = home / 'local' / 'ci' / WORKER / 'runs'
    os.kill(int((home / 'local' / 'ci' / WORKER / 'run.pid').read_text().split()[0]), signal.SIGKILL)
    process.communicate(timeout=30)
    # The watchdog stops the container it recorded before docker started it, then removes the run's record.
    wait_for(lambda: not list((home / 'containers').iterdir()))
    wait_for(lambda: not list(runs.iterdir()))
    assert not alive(pid_of(log_lines(home, 'uv run pytest')[0]))


# spec: ANYM-639
def test_the_local_lane_runs_two_suites_at_once_by_default(local, worktree):
    home, env = local
    first = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='5', DEEDKIT_REMOTE_WORKER='lane_a')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    second = remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_REMOTE_WORKER='lane_b')
    assert second.returncode == 0, second.stderr  # WAIT_SECONDS=0: a single slot would have made it exit 90
    _, stderr = first.communicate(timeout=60)
    assert first.returncode == 0, stderr
    assert len(log_lines(home, 'docker run')) == 2


# spec: ANYM-639
@pytest.mark.parametrize('listed', ['between-memory-pg \n', 'app-ready-1 io.between.local-ci.run=abc\n'],
                         ids=['between-container', 'between-label'])
def test_the_laptops_own_between_containers_never_queue_a_local_run(local, worktree, listed):
    home, env = local
    # The laptop's caps (WAIT_SECONDS=0): a run held behind Between would exit 90 here, not wait.
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_DOCKER_PS=listed)
    assert result.returncode == 0, result.stderr
    assert 'Between' not in result.stderr and 'queue' not in result.stderr
    assert log_lines(home, 'uv run pytest tests/test_app.py')
    # A local run that does give up says so on one line naming its own lane and exits non-zero.
    busy = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_DOCKER_PS=listed, FAKE_LOAD='99.0')
    assert busy.returncode == 90, busy.stderr
    assert 'local lane busy (host load 99.0 is above 16), CI covers' in busy.stderr and 'mini' not in busy.stderr
    assert len(log_lines(home, 'uv run pytest')) == 1


# spec: ANYM-639
def test_a_run_takes_the_next_test_host_only_when_one_is_down_or_not_set_up(local, worktree):
    home, env = local
    env = {k: v for k, v in env.items() if k != 'DEEDKIT_REMOTE_HOST'}
    # The laptop's list: a host that is down, then this machine; comments and blank lines are skipped.
    write(home / 'laptop' / '.config' / 'deedkit' / 'test-hosts', '# fallback order\nadmin@air.invalid\n\nlocal\n', 0o600)
    listed = remote(env, worktree, 'root', 'tests/test_app.py', HOME=str(home / 'laptop'), FAKE_SSH_DOWN='1')
    assert listed.returncode == 0, listed.stderr
    assert 'trying the next test host' in listed.stderr and 'test host 2 of 2' in listed.stderr
    assert log_lines(home, 'ssh ') and not log_lines(home, 'sudo ') and len(log_lines(home, 'docker run')) == 1
    # docker not running here (92): the mini takes the run, with its own database.
    down = remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_TEST_HOSTS='local mini', FAKE_DOCKER_DOWN='1')
    assert down.returncode == 0, down.stderr
    assert 'orb start' in down.stderr and 'test host 2 of 2' in down.stderr
    assert len(log_lines(home, 'docker run')) == 1 and log_lines(home, 'postgres -D')
    assert ' lane= ' in log_lines(home, 'uv run pytest')[-1]  # the host list never reaches the suite
    # A busy host keeps the run in its own queue (here past its deadline: 90); the next host never sees it.
    busy = remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_TEST_HOSTS='local mini', FAKE_LOAD='99.0')
    assert busy.returncode == 90, busy.stderr
    assert 'trying the next test host' not in busy.stderr and len(log_lines(home, 'postgres -D')) == 1


# spec: ANYM-639
def test_cleanup_and_load_reach_every_test_host_and_skip_one_that_is_down(local, worktree):
    home, env = local
    env = {k: v for k, v in env.items() if k != 'DEEDKIT_REMOTE_HOST'}
    assert remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_TEST_HOSTS='local').returncode == 0
    assert remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_TEST_HOSTS='mini').returncode == 0
    assert (home / 'local' / 'ci' / WORKER).exists() and worker_dir(home).exists()
    hosts = dict(DEEDKIT_TEST_HOSTS='admin@air.invalid local mini', FAKE_SSH_FAIL='air.invalid')
    load = remote(env, '--load', **hosts)
    assert load.returncode == 0, load.stderr
    assert load.stdout.splitlines()[0] == '# admin@air.invalid' and 'admin@air.invalid unreachable, skipped' in load.stderr
    assert '# local' in load.stdout and '# mini' in load.stdout and load.stdout.count(f'{WORKER}\troot') == 2
    result = remote(env, '--cleanup', WORKER, **hosts)
    assert result.returncode == 0, result.stderr
    assert 'admin@air.invalid unreachable, skipped' in result.stderr
    assert not (home / 'local' / 'ci' / WORKER).exists() and not worker_dir(home).exists()
    assert not (home / 'local' / 'shared' / 'stage' / WORKER).exists()


# spec: ANYM-639
def test_a_worktree_that_fails_to_stage_sends_nothing_and_runs_no_suite(mini, worktree):
    home, env = mini
    # The laptop's own tar fails to pack (a file vanished, say); the runner's PATH keeps the real one.
    write(home / 'tbin' / 'tar', f'#!/usr/bin/env bash\ncase " $* " in *" -cf "*) exit 1 ;; esac\nexec {shutil.which("tar")} "$@"\n')
    result = remote(env, worktree, 'root', 'tests/test_app.py', PATH=f"{home / 'tbin'}:{env['PATH']}")
    assert result.returncode == 2, result.stderr
    assert 'staging the worktree' in result.stderr and 'nothing was sent' in result.stderr
    assert not [line for line in log_lines(home, 'ssh') if '--run' in line or 'rsync' in line]
    assert not log_lines(home, 'uv ')


# spec: ANYM-639
def test_a_stage_removal_that_fails_on_one_host_still_cleans_the_next(local, worktree):
    home, env = local
    env = {k: v for k, v in env.items() if k != 'DEEDKIT_REMOTE_HOST'}
    assert remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_TEST_HOSTS='local').returncode == 0
    result = remote(env, '--cleanup', WORKER, DEEDKIT_TEST_HOSTS='mini local', FAKE_SSH_FAIL='rm -rf')
    assert result.returncode == 1, result.stderr
    assert f'mini: removing the stage of {WORKER} failed' in result.stderr
    assert not (home / 'local' / 'ci' / WORKER).exists() and not (home / 'local' / 'shared' / 'stage' / WORKER).exists()


# spec: ANYM-639
def test_a_local_run_keeps_its_record_while_docker_cannot_say_the_container_is_gone(local, worktree):
    home, env = local
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='3')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    (home / 'containers.down').touch()
    _, stderr = process.communicate(timeout=90)
    # The stop cannot be confirmed: the run fails and its record, naming the container, stays.
    assert process.returncode == 1, stderr
    runs = home / 'local' / 'ci' / WORKER / 'runs'
    assert list(runs.iterdir()) and len(list((home / 'containers').iterdir())) == 1
    (home / 'containers.down').unlink()
    result = remote(env, '--cleanup', WORKER)
    assert result.returncode == 0, result.stderr
    assert not list((home / 'containers').iterdir()) and not (home / 'local' / 'ci' / WORKER).exists()


JUNIT = '''<testsuites><testsuite>
<testcase file="tests/test_auto_migration.py" name="a"><skipped type="pytest.skip" message="isolated PostgreSQL container unavailable locally"/></testcase>
<testcase file="tests/test_auto_migration.py" name="b"><skipped type="pytest.skip" message="isolated PostgreSQL container unavailable locally"/></testcase>
<testcase file="tests/test_compose.py" name="c"><skipped type="pytest.skip" message="Docker is required"/></testcase>
<testcase file="tests/test_age.py" name="d"><skipped type="pytest.skip" message="age binaries unavailable"/></testcase>
<testcase file="tests/test_known.py" name="e"><skipped type="pytest.xfail" message="known"/></testcase>
<testcase file="tests/test_app.py" name="f"/>
</testsuite></testsuites>'''


# spec: ANYM-639
def test_a_root_run_names_each_module_whose_tests_it_skipped(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_JUNIT=JUNIT)
    assert result.returncode == 0, result.stderr
    assert ('skipped: needs docker (CI covers): 3 tests did not run here: tests/test_auto_migration.py (2), '
            'tests/test_compose.py (1)') in result.stderr
    assert 'skipped for another reason: 1 tests did not run here: tests/test_age.py (1)' in result.stderr
    assert 'test_known' not in result.stderr and 'test_app.py (' not in result.stderr


# spec: ANYM-639
def test_the_full_root_suite_adds_up_the_skips_of_every_shard(mini, worktree):
    home, env = mini
    result = remote(env, '--full', worktree, 'root', FAKE_JUNIT=JUNIT)
    assert result.returncode == 0, result.stderr
    assert 'needs docker (CI covers): 6 tests did not run here: tests/test_auto_migration.py (4), tests/test_compose.py (2)' in result.stderr


# spec: ANYM-639
def test_a_module_level_docker_skip_counts_as_docker(mini, worktree):
    home, env = mini
    report = ('<testsuites><testsuite><testcase classname="" name="tests.test_mod"><skipped message="collection skipped">'
              "('tests/test_mod.py', 1, 'Skipped: Docker is required')</skipped></testcase></testsuite></testsuites>")
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_JUNIT=report)
    assert 'needs docker (CI covers): 1 tests did not run here: tests.test_mod (1)' in result.stderr, result.stderr


# spec: ANYM-639
def test_a_report_path_that_is_no_regular_file_never_stalls_the_run(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_JUNIT=JUNIT, FAKE_JUNIT_FIFO='1', FAKE_UV_EXIT='3')
    assert result.returncode == 3, result.stderr
    assert 'tests/test_compose.py (1)' in result.stderr
    assert not list((worker_dir(home) / 'runs').iterdir())


# spec: ANYM-639
def test_the_skip_summary_is_best_effort_in_the_exit_trap():
    text = SCRIPT.read_text()
    # A here-string needs a temporary file under bash 3.2, and a failure there would end `finish` under set -e.
    assert 'report_skips || true' in text and 'done <<<' not in text


# spec: ANYM-639
def test_an_unreadable_skip_report_never_changes_the_runs_status(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_JUNIT='not xml', FAKE_UV_EXIT='3')
    assert result.returncode == 3, result.stderr
    assert 'skipped: needs docker (CI covers): the modules that use' in result.stderr


# spec: ANYM-638
def test_a_long_worker_name_still_gets_its_database(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', 'tests/test_app.py', DEEDKIT_REMOTE_WORKER='w' * 63)
    assert result.returncode == 0, result.stderr
    assert not log_lines(home, 'postgres: socket path too long')
    assert log_lines(home, 'uv run pytest tests/test_app.py')


# spec: ANYM-638
def test_the_full_root_suite_runs_parallel_shards_each_with_its_own_database(mini, worktree):
    home, env = mini
    result = remote(env, '--full', worktree, 'root')
    assert result.returncode == 0, result.stderr
    lines = log_lines(home, 'uv run python scripts/python_shards.py')
    assert sorted(line.split('shard=')[1].split()[0] for line in lines) == ['1/2', '2/2']
    assert len({line.split('dsn=')[1].split()[0] for line in lines}) == 2
    assert len(log_lines(home, 'postgres -D')) == 2
    assert '[1/2] FAKE SUITE OUTPUT 1/2' in result.stdout and '[2/2] FAKE SUITE OUTPUT 2/2' in result.stdout


# spec: ANYM-638
def test_caps_on_the_mini_drop_the_root_suite_to_one_process_without_a_code_change(mini, worktree):
    home, env = mini
    write(home / 'shared' / 'caps.conf', CAPS + 'PARALLEL=1\nMAX_RUNS=1\n', 0o644)
    assert remote(env, '--full', worktree, 'root').returncode == 0
    assert not log_lines(home, 'uv run python scripts/python_shards.py')
    assert len(log_lines(home, 'uv run pytest --tb=short')) == 1


# spec: ANYM-638
def test_the_go_frontend_and_node_suites_run_the_ci_commands(mini, worktree):
    home, env = mini
    for args in (('--full', worktree, 'go'), (worktree, 'frontend'), (worktree, 'node')):
        result = remote(env, *args)
        assert result.returncode == 0, result.stderr
    assert log_lines(home, 'go vet ./... | cwd=whatsmeow gomaxprocs=2')
    assert log_lines(home, 'go test -race -p 2 ./... | cwd=whatsmeow gomaxprocs=2')
    assert [line.split(' |')[0] for line in log_lines(home, 'npm')] == [
        'npm ci --ignore-scripts --no-audit --no-fund', 'npm test', 'npm run build', 'npm test --prefix packages/npm']
    assert log_lines(home, 'node --test whatsapp/tests/a.test.mjs')


# spec: ANYM-638
def test_the_build_suite_brings_dist_back_to_the_worktree(mini, worktree):
    _, env = mini
    result = remote(env, worktree, 'build')
    assert result.returncode == 0, result.stderr
    assert (worktree / 'dist' / 'anymsg-0.0.0.whl').read_text() == 'synthetic'


# spec: ANYM-638
def test_the_disk_guard_refuses_under_15_gigabytes_before_anything_runs(mini, worktree):
    home, env = mini
    result = remote(env, worktree, 'root', FAKE_FREE_GB='14')
    assert result.returncode == 90
    assert 'disk guard: 14 G free, need 15 G' in result.stderr and 'CI covers' in result.stderr
    assert not log_lines(home, 'postgres') and not log_lines(home, 'uv')
    assert not (home / 'shared' / 'stage' / WORKER).exists()


# spec: ANYM-638
def test_a_failing_suite_stops_postgres_and_returns_the_suite_status(mini, worktree):
    home, env = mini
    result = remote(env, '--full', worktree, 'calendar', FAKE_UV_EXIT='3')
    assert result.returncode == 3
    assert log_lines(home, 'postgres stopped by QUIT')
    assert 'fcs=postgresql://probe_owner:' in log_lines(home, 'uv run pytest -m not live')[0]


# spec: ANYM-638
def test_a_terminated_run_stops_its_children_and_postgres(mini, worktree):
    home, env = mini
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='60')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    os.kill(runner_pid(home), signal.SIGTERM)
    _, stderr = process.communicate(timeout=30)
    assert process.returncode == 143, stderr
    assert log_lines(home, 'postgres stopped by QUIT')
    assert not alive(pid_of(log_lines(home, 'uv run pytest')[0]))
    assert not (worker_dir(home) / 'run.pid').exists()
    assert load_rows(home)[-1][1] == 'root' and load_rows(home)[-1][-1] == '143'


# spec: ANYM-638
@pytest.mark.parametrize('signal_name', ['TERM', 'KILL'])
def test_a_suite_that_ignores_term_is_killed_once_the_stop_bound_passes(mini, worktree, signal_name):
    home, env = mini
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='120', FAKE_UV_IGNORE_TERM='1')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    suite = pid_of(log_lines(home, 'uv run pytest')[0])
    wait_for(lambda: recorded(home, suite))
    os.kill(runner_pid(home), getattr(signal, f'SIG{signal_name}'))
    process.communicate(timeout=60)
    # STOP_SECONDS=3: TERM, then KILL; then PostgreSQL, the run directory and the load line.
    wait_for(lambda: not alive(suite), 30)
    wait_for(lambda: not list((worker_dir(home) / 'runs').iterdir()), 30)
    assert log_lines(home, 'postgres stopped by QUIT')
    assert load_rows(home)[-1][-1] == {'TERM': '143', 'KILL': 'killed'}[signal_name]


# spec: ANYM-639
def test_a_runner_killed_the_moment_a_step_starts_leaves_no_step_behind(mini, worktree):
    home, env = mini
    hold = home / 'ps-hold'
    # The suite step's record waits on the hold; the runner dies inside that window, then the record goes on.
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_PS_HOLD=str(hold), FAKE_ARM_PS_HOLD='1',
                         FAKE_UV_SLEEP='120', FAKE_UV_IGNORE_TERM='1')
    wait_for(lambda: log_lines(home, 'ps-hold'), 60)
    os.kill(runner_pid(home), signal.SIGKILL)
    hold.unlink()
    process.communicate(timeout=60)
    wait_for(lambda: not list((worker_dir(home) / 'runs').iterdir()), 30)
    # Recorded, the step found its runner gone: no suite started, so none runs.
    assert not any(alive(pid_of(line)) for line in log_lines(home, 'uv run pytest'))
    assert not log_lines(home, 'uv run pytest')


# spec: ANYM-639
def test_a_descendant_left_by_a_finished_step_is_stopped_before_the_run_ends(mini, worktree):
    home, env = mini
    result = remote(env, '--full', worktree, 'gateway', FAKE_UV_ORPHAN='1')
    assert result.returncode == 0, result.stderr
    # The step's leader exited; its background child still held the step's process group.
    orphans = [pid_of(line) for line in log_lines(home, 'orphan')]
    assert orphans
    wait_for(lambda: not any(alive(pid) for pid in orphans), 10)
    assert not list((worker_dir(home) / 'runs').iterdir())


# spec: ANYM-638
@pytest.mark.parametrize('stage', ['copy', 'initdb', 'suite'])
def test_a_killed_runner_leaves_no_process_database_or_held_slot_behind(mini, worktree, stage):
    home, env = mini
    slow, marker = {'copy': ('FAKE_RSYNC_SLEEP', 'runner-rsync'), 'initdb': ('FAKE_INITDB_SLEEP', 'initdb'),
                    'suite': ('FAKE_UV_SLEEP', 'uv run pytest')}[stage]
    process = background(env, worktree, 'root', 'tests/test_app.py', **{slow: '60'})
    wait_for(lambda: log_lines(home, marker), 60)
    wait_for(lambda: recorded(home, pid_of(log_lines(home, marker)[0])))
    os.kill(runner_pid(home), signal.SIGKILL)
    process.communicate(timeout=30)
    # The watchdog stops the orphan and any PostgreSQL; the slot died with the runner.
    wait_for(lambda: not alive(pid_of(log_lines(home, marker)[0])))
    wait_for(lambda: not list((worker_dir(home) / 'runs').iterdir()))
    for line in log_lines(home, 'postgres -D'):
        assert not alive(pid_of(line))
    # The watchdog accounts for the killed run; its CPU is unknown.
    assert load_rows(home)[-1][:2] == [WORKER, 'root'] and load_rows(home)[-1][4:] == ['-', '-', 'killed']
    write(home / 'shared' / 'caps.conf', 'WAIT_SECONDS=10\nPOLL_SECONDS=1\n', 0o644)
    again = remote(env, '--full', worktree, 'gateway')
    assert again.returncode == 0, again.stderr


# spec: ANYM-638
def test_a_run_started_right_after_a_killed_one_is_not_touched_by_the_old_watchdog(mini, worktree):
    home, env = mini
    write(home / 'shared' / 'caps.conf', 'WAIT_SECONDS=10\nPOLL_SECONDS=1\n', 0o644)
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='60')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    wait_for(lambda: recorded(home, pid_of(log_lines(home, 'uv run pytest')[0])))
    os.kill(runner_pid(home), signal.SIGKILL)
    process.communicate(timeout=30)
    # At once: the old watchdog wakes while this run's suite and database are up, and must leave them be.
    again = remote(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='4')
    assert again.returncode == 0, again.stderr
    # This run's line and the killed run's (from its watchdog), in either order.
    wait_for(lambda: sorted(row[-1] for row in load_rows(home)) == ['0', 'killed'])


# spec: ANYM-638
def test_each_mini_run_appends_one_load_line(mini, worktree):
    home, env = mini
    assert remote(env, worktree, 'root', 'tests/test_app.py').returncode == 0
    assert remote(env, '--full', worktree, 'gateway').returncode == 0
    rows = load_rows(home)
    assert [(row[0], row[1], row[-1]) for row in rows] == [(WORKER, 'root', '0'), (WORKER, 'gateway', '0')]
    (_, _, start, wall, cpu, pg, _), (_, _, _, _, gateway_cpu, gateway_pg, _) = rows
    assert start.endswith('Z') and int(wall) >= 0
    # The suite and the database each burn 0.3 s of CPU in their fakes.
    assert float(pg) >= 0.2 and float(cpu) >= float(pg) + 0.2
    assert float(gateway_cpu) >= 0.2 and gateway_pg == '0'
    assert remote(env, '--load').stdout.count(WORKER) == 2


# spec: ANYM-638
def test_a_taken_slot_makes_the_run_wait_in_the_mini_queue_then_ci_covers(mini, worktree):
    home, env = mini
    locks = home / 'service' / 'deedkit-ci' / '.locks'
    locks.mkdir(parents=True)
    with open(locks / 'slot1', 'a') as slot:
        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = remote(env, '--full', worktree, 'gateway')
        assert refused.returncode == 90, refused.stderr
        assert 'all 1 DeedKit slot(s) taken' in refused.stderr and 'CI covers' in refused.stderr
        assert not log_lines(home, 'uv run pytest')
        write(home / 'shared' / 'caps.conf', 'WAIT_SECONDS=30\nPOLL_SECONDS=1\n', 0o644)
        threading.Timer(2, lambda: fcntl.flock(slot, fcntl.LOCK_UN)).start()
        waited = remote(env, '--full', worktree, 'gateway')
    assert waited.returncode == 0, waited.stderr
    assert 'waiting in the mini queue' in waited.stderr
    assert log_lines(home, 'uv run pytest -q | cwd=gateway')


# spec: ANYM-769
@pytest.mark.parametrize('stall,named,caps', [('busy', 'did not exit', 'SLOT_TAKE_SECONDS=5\nHOLDER_NOTE_SECONDS=25\n'),
                                              ('silent', 'wrote no note', 'SLOT_TAKE_SECONDS=25\nHOLDER_NOTE_SECONDS=5\n')],
                         ids=['never-exits', 'never-writes-its-note'])
def test_a_slot_holder_that_stalls_ends_the_run_at_its_bound_and_ci_covers(mini, worktree, stall, named, caps):
    home, env = mini
    bound = 5  # only the wait under test is short: the other one must not end the run first on a loaded runner
    write(home / 'rbin' / 'python3', STALLED_HOLDER)
    write(home / 'shared' / 'caps.conf', CAPS + caps, 0o644)
    # The guard: without a bound this run never ends.
    result = run_tracked(['bash', str(SCRIPT), '--full', str(worktree), 'gateway'], 30,
                         env=dict(env, FAKE_HOLDER=stall))
    ended = time.time()
    assert result.returncode == 90, result.stderr
    assert 'mini busy' in result.stderr and 'CI covers' in result.stderr and named in result.stderr
    holder = log_lines(home, 'holder')[0]
    assert ended - int(holder.split('at=')[1]) <= bound + 5
    assert not alive(pid_of(holder))
    assert not list((home / 'service' / 'deedkit-ci' / '.locks').glob('holder.*'))
    assert not log_lines(home, 'uv')


# spec: ANYM-769
def test_a_slot_holder_that_ignores_term_after_the_between_check_is_killed_and_ci_covers(mini, worktree):
    home, env = mini
    write(home / 'rbin' / 'python3', STALLED_HOLDER)
    # The guard: a wait for a holder that ignores TERM never ends.
    result = run_tracked(['bash', str(SCRIPT), '--full', str(worktree), 'gateway'], 30,
                         env=dict(env, FAKE_HOLDER='held', FAKE_DOCKER_PS_FILE=str(home / 'between-containers')))
    assert result.returncode == 90, result.stderr
    assert 'a Between container is running' in result.stderr and 'CI covers' in result.stderr
    assert not alive(pid_of(log_lines(home, 'holder')[0]))
    assert not log_lines(home, 'uv')


# spec: ANYM-638
def test_a_run_that_waited_for_a_slot_checks_for_between_again_before_it_starts(mini, worktree):
    home, env = mini
    write(home / 'shared' / 'caps.conf', 'WAIT_SECONDS=60\nPOLL_SECONDS=1\n', 0o644)
    between = home / 'between-containers'
    locks = home / 'service' / 'deedkit-ci' / '.locks'
    locks.mkdir(parents=True)
    with open(locks / 'slot1', 'a') as slot:
        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        process = background(env, '--full', worktree, 'gateway', FAKE_DOCKER_PS_FILE=str(between))
        wait_for(lambda: any(' --run ' in line for line in log_lines(home, 'sudo')), 60)
        # Between starts while the run waits for the slot; then the slot frees.
        between.write_text('between-ci-77-test \n')
        fcntl.flock(slot, fcntl.LOCK_UN)
        time.sleep(4)
        assert not log_lines(home, 'uv run pytest')
        between.unlink()
        _, stderr = process.communicate(timeout=60)
    assert process.returncode == 0, stderr
    assert 'a Between container is running' in stderr
    assert log_lines(home, 'uv run pytest -q | cwd=gateway')


# spec: ANYM-638
@pytest.mark.parametrize('extra', [{'FAKE_DOCKER_PS': 'between-ci-1234-test \n'},
                                   {'FAKE_DOCKER_PS': 'app-ready-1 io.between.local-ci.run=abc\n'},
                                   {'FAKE_LOAD': '9.50'}, {'FAKE_FREE_MEM_GB': '2'}],
                         ids=['between-container', 'between-label', 'load', 'memory'])
def test_between_activity_or_low_memory_keeps_the_run_off_the_mini(mini, worktree, extra):
    home, env = mini
    result = remote(env, '--full', worktree, 'gateway', **extra)
    assert result.returncode == 90 and 'mini busy' in result.stderr and 'CI covers' in result.stderr
    assert not log_lines(home, 'sudo')


# spec: ANYM-638
@pytest.mark.parametrize('extra,code', [({'FAKE_SSH_DOWN': '1'}, 91), ({'FAKE_NO_SERVICE': '1'}, 92),
                                        ({'FAKE_SSH_FAIL': 'mkdir -p'}, 91), ({'FAKE_SSH_FAIL': 'rsync --server'}, 91)],
                         ids=['unreachable', 'no-service-user', 'mkdir-fails', 'rsync-fails'])
def test_a_mini_that_cannot_start_the_suite_leaves_it_to_ci_and_runs_nothing_locally(mini, worktree, extra, code):
    home, env = mini
    result = remote(env, '--full', worktree, 'gateway', **extra)
    assert result.returncode == code
    assert 'CI covers' in result.stderr
    assert not log_lines(home, 'uv')
    assert not (worker_dir(home) / 'src').exists()


# spec: ANYM-769
@pytest.mark.parametrize('double', ['far-end', 'openrsync-reports-a-timeout', 'rsync'])
def test_a_copy_that_stalls_ends_at_its_bound_and_ci_covers(mini, worktree, double):
    home, env = mini
    bound = 8  # long enough that a loaded runner has started the double when the bound ends the copy
    extra = {'DEEDKIT_REMOTE_COPY_IO_SECONDS': '3', 'DEEDKIT_REMOTE_COPY_SECONDS': str(bound)}
    if double == 'far-end':  # the real rsync: GNU exits 30 past --timeout, openrsync reports it and then waits for its ssh
        extra['FAKE_SSH_STALL'] = 'rsync --server'
    elif double == 'rsync':
        write(home / 'bin' / 'rsync', STALLED_RSYNC)
    else:  # its ssh ended after the I/O timeout: openrsync's exit 1 is still a timeout, whichever rsync is here
        write(home / 'bin' / 'rsync', OPENRSYNC_TIMEOUT)
    # The guard: without a bound this run never ends.
    result = run_tracked(['bash', str(SCRIPT), '--full', str(worktree), 'gateway'], 30, env=dict(env, **extra))
    ended = time.time()
    assert result.returncode == 91, result.stderr
    assert 'copying to the mini timed out, CI covers' in result.stderr
    stalled = log_lines(home, 'stalled')[0]
    assert ended - int(stalled.split('at=')[1].split()[0]) <= bound + 5
    assert not alive(pid_of(stalled))
    if double != 'far-end':
        assert '--timeout=3' in stalled.split()
    assert not log_lines(home, 'uv')
    assert not (worker_dir(home) / 'src').exists()


# spec: ANYM-638
def test_the_mini_address_comes_from_the_laptops_config_and_never_reaches_ssh_as_an_option(mini, worktree):
    home, env = mini
    env = dict({k: v for k, v in env.items() if k != 'DEEDKIT_REMOTE_HOST'}, HOME=str(home / 'laptop'))
    missing = remote(env, '--full', worktree, 'gateway')
    assert missing.returncode == 91 and 'no mini address' in missing.stderr, missing.stderr
    config = home / 'laptop' / '.config' / 'deedkit' / 'mini-host'
    write(config, '-oProxyCommand=sh\n', 0o600)
    bad = remote(env, '--full', worktree, 'gateway')
    assert bad.returncode != 0 and 'bad mini address' in bad.stderr, bad.stderr
    assert not log_lines(home, 'ssh')
    write(config, 'admin@mini.invalid\n', 0o600)
    result = remote(env, '--full', worktree, 'gateway')
    assert result.returncode == 0, result.stderr
    # rsync hands ssh the account as `-l admin`; every connection goes to the configured host.
    assert any('admin@mini.invalid' in line.split() for line in log_lines(home, 'ssh'))
    assert all('mini.invalid' in line for line in log_lines(home, 'ssh'))


# spec: ANYM-638
def test_an_ssh_drop_mid_run_stops_the_run_on_the_mini_and_does_not_rerun_locally(mini, worktree):
    home, env = mini
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='60', FAKE_SSH_DROP='1')
    wait_for(lambda: log_lines(home, 'uv run pytest') and log_lines(home, 'ssh-session'), 60)
    os.kill(pid_of(log_lines(home, 'ssh-session')[0]), signal.SIGTERM)
    _, stderr = process.communicate(timeout=60)
    assert process.returncode == 255, stderr
    assert 'failed mid-run' in stderr
    assert any(f'--here stop {WORKER}' in line for line in log_lines(home, 'sudo'))
    wait_for(lambda: log_lines(home, 'postgres stopped by QUIT'))
    assert not alive(pid_of(log_lines(home, 'uv run pytest')[0]))
    assert len(log_lines(home, 'uv run pytest')) == 1


# spec: ANYM-639
def test_a_run_whose_laptop_is_gone_ends_at_its_lease(mini, worktree):
    home, env = mini
    write(home / 'shared' / 'caps.conf', CAPS + 'RUN_SECONDS=15\n', 0o644)
    # The ssh session drops and the stop that follows cannot reach the mini either: only the lease ends the run.
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='300', FAKE_SSH_DROP='1',
                         FAKE_SSH_FAIL='--here stop')
    wait_for(lambda: log_lines(home, 'uv run pytest') and log_lines(home, 'ssh-session'), 60)
    os.kill(pid_of(log_lines(home, 'ssh-session')[0]), signal.SIGTERM)
    _, stderr = process.communicate(timeout=120)
    assert process.returncode == 255 and 'failed mid-run' in stderr, stderr
    assert any(f'--here stop {WORKER}' in line for line in log_lines(home, 'ssh'))
    wait_for(lambda: log_lines(home, 'postgres stopped by QUIT'))
    assert not alive(pid_of(log_lines(home, 'uv run pytest')[0]))
    wait_for(lambda: load_rows(home) and load_rows(home)[-1][-1] == '143')


# spec: ANYM-639
def test_a_stop_that_stalls_after_the_lease_still_ends_the_run(mini, worktree):
    home, env = mini
    write(home / 'shared' / 'caps.conf', CAPS + 'RUN_SECONDS=15\nSTOP_SECONDS=2\n', 0o644)
    hold = home / 'ps-hold'
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='300', FAKE_PS_HOLD=str(hold))
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    suite = pid_of(log_lines(home, 'uv run pytest')[0])
    wait_for(lambda: recorded(home, suite))
    runner = runner_pid(home)
    # From here every start-time lookup hangs, so the stop the lease's TERM starts stalls in its record check.
    hold.touch()
    wait_for(lambda: log_lines(home, 'ps-hold'), 60)
    # STOP_SECONDS=2: the lease's KILL comes 10 x 2 s after its TERM.
    wait_for(lambda: not alive(runner), 60)
    hold.unlink()
    process.communicate(timeout=60)
    wait_for(lambda: not list((worker_dir(home) / 'runs').iterdir()), 30)
    assert log_lines(home, 'postgres stopped by QUIT') and not alive(suite)
    assert load_rows(home)[-1][-1] == 'killed'


INNER_TEST = '''from pathlib import Path
from test_remote_test import background, log_lines, wait_for


def test_fails_mid_run(mini, worktree):
    home, env = mini
    process = background(env, worktree, 'root', 'tests/test_app.py', FAKE_UV_SLEEP='120', FAKE_SSH_DROP='1')
    Path(home, 'session').write_text(str(process.pid))
    wait_for(lambda: log_lines(home, 'uv run pytest') and log_lines(home, 'ssh-session'), 60)
    assert False, 'the test fails while its run goes on'
'''


# spec: ANYM-639
def test_a_test_that_fails_mid_run_leaves_no_process_of_its_run_behind(tmp_path):
    # A pytest session of its own, with this module's fixtures, runs a test that fails while its run (ssh session,
    # runner, watchdog, suite, PostgreSQL, slot holder) is alive; once that session has ended, none of them may be,
    # and a process of no test's run is untouched.
    inner = tmp_path / 'inner'
    write(inner / 'conftest.py', "pytest_plugins = ['test_remote_test']\n", 0o644)
    write(inner / 'pytest.ini', '[pytest]\n', 0o644)
    write(inner / 'test_inner.py', INNER_TEST, 0o644)
    basetemp = tmp_path / 'base'
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTEST_')}
    env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(ROOT / 'tests'), env.get('PYTHONPATH')]))
    bystander = start(['sleep', '120'])  # this test's own session: the nested session's reaper never sees it
    try:
        result = run_tracked([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--basetemp',
                              str(basetemp), 'test_inner.py'], 300, cwd=inner, env=env)
        assert result.returncode == 1 and '1 failed' in result.stdout, result.stdout + result.stderr
        home = basetemp / 'test_fails_mid_run0'
        session = int((home / 'session').read_text())
        pids = [pid_of(line) for prefix in ('uv run pytest', 'ssh-session', 'postgres -D')
                for line in log_lines(home, prefix)]
        pids.append(runner_pid(home))
        assert len(pids) == 4

        def member(pid):
            try:
                return os.getsid(pid) == session
            except OSError:
                return False

        def gone():
            listing = subprocess.run(['ps', '-A', '-o', 'pid=,stat=,command='], capture_output=True, text=True).stdout
            live = [row for row in (line.split(None, 2) for line in listing.splitlines())
                    if len(row) == 3 and not row[1].startswith('Z')]
            return not any(int(row[0]) in pids or member(int(row[0])) or str(basetemp) in row[2] for row in live)
        wait_for(gone, 15)
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


# spec: ANYM-638
def test_cleanup_removes_the_workers_copies_and_leftover_databases_only(mini, worktree):
    home, env = mini
    assert remote(env, '--full', worktree, 'gateway').returncode == 0
    other = home / 'service' / 'deedkit-ci' / 'other_worker' / 'src'
    write(other / 'kept.py', '', 0o644)
    cluster = worker_dir(home) / 'runs' / '1-1' / 'pg1' / 'cluster'
    cluster.mkdir(parents=True)
    leftover = start([str(home / 'pgbin' / 'postgres'), '-D', str(cluster)], env=env)
    wait_for(lambda: (cluster / 'postmaster.pid').exists())
    result = remote(env, '--cleanup', WORKER)
    assert result.returncode == 0, result.stderr
    assert leftover.wait(timeout=10) == 0 and log_lines(home, 'postgres stopped by QUIT')
    assert not worker_dir(home).exists()
    assert not (home / 'shared' / 'stage' / WORKER).exists()
    assert (other / 'kept.py').exists()


def make_zombie():
    """A process no signal ends (it stays until its parent, this test, reaps it) and its record line."""
    zombie = subprocess.Popen(['true'], start_new_session=True)
    wait_for(lambda: subprocess.run(['ps', '-o', 'stat=', '-p', str(zombie.pid)], capture_output=True,
                                    text=True).stdout.strip().startswith('Z'))
    stamp = subprocess.run(['bash', '-c', f'ps -o lstart= -p {zombie.pid} | tr -s " " "_"'], capture_output=True,
                           text=True, check=True).stdout.strip('\n')
    return zombie, f'group {zombie.pid} {stamp}\n'


# spec: ANYM-639
def test_cleanup_keeps_the_record_of_a_run_whose_process_does_not_stop(mini, worktree):
    home, env = mini
    assert remote(env, '--full', worktree, 'gateway').returncode == 0
    zombie, record = make_zombie()
    run_dir = worker_dir(home) / 'runs' / '1-1'
    run_dir.mkdir(parents=True)
    (run_dir / 'owned').write_text(record)
    kept = remote(env, '--cleanup', WORKER)
    assert kept.returncode == 1 and 'does not stop' in kept.stderr, kept.stderr
    assert (run_dir / 'owned').exists() and not (worker_dir(home) / 'src').exists()
    zombie.wait()
    again = remote(env, '--cleanup', WORKER)
    assert again.returncode == 0, again.stderr
    assert not worker_dir(home).exists()


# spec: ANYM-639
def test_a_run_whose_recorded_process_does_not_stop_fails_and_keeps_its_record(mini, worktree):
    home, env = mini
    process = background(env, '--full', worktree, 'gateway', FAKE_UV_SLEEP='3')
    wait_for(lambda: log_lines(home, 'uv run pytest'), 60)
    zombie, record = make_zombie()
    (run_dir,) = (worker_dir(home) / 'runs').iterdir()
    with (run_dir / 'owned').open('a') as owned:
        owned.write(record)
    _, stderr = process.communicate(timeout=60)
    # The suite passed but its stop did not finish: the run fails, its load line says so and the record stays.
    assert process.returncode == 1 and 'does not stop' in stderr, stderr
    assert load_rows(home)[-1][1] == 'gateway' and load_rows(home)[-1][-1] == '1'
    assert (run_dir / 'owned').exists()
    zombie.wait()


# spec: ANYM-639
def test_finish_ends_within_its_bound_when_the_watchdog_outlives_its_kill(tmp_path):
    # The script's functions without its dispatch, and a `kill` that drops the watchdog's KILL: a watchdog stuck
    # in the kernel. An unbounded wait on it would hold the run for the watchdog's 60 s.
    functions = SCRIPT.read_text().rsplit('\ncase "${1:-}" in', 1)[0]
    run_dir = tmp_path / 'runs' / '1-1'
    run_dir.mkdir(parents=True)
    driver = functions + f'''
kill() {{ if [ "$1" = -KILL ] && [ "$2" = "$WATCHDOG" ]; then return 0; fi; builtin kill "$@"; }}
set -m
sleep 60 </dev/null >/dev/null 2>&1 & WATCHDOG=$!
echo "$WATCHDOG" > {tmp_path}/watchdog.pid
WORKER=w SUITE=gateway START_ISO=t START_EPOCH=$SECONDS ROOT_DIR={tmp_path} WORKER_DIR={tmp_path}
RUN_DIR={run_dir} CHILDREN="" DATABASES="" HOLDER="" STOP_SECONDS=1
trap finish EXIT
exit 0
'''
    started = time.time()
    result = run_tracked(['bash', '-c', driver], 30)
    watchdog = int((tmp_path / 'watchdog.pid').read_text())
    try:
        assert result.returncode == 0, result.stderr
        assert time.time() - started < 15
        assert alive(watchdog) and not run_dir.exists()
        assert (tmp_path / 'load.log').read_text().split('\t')[-1] == '0\n'
    finally:
        os.kill(watchdog, signal.SIGKILL)


# docs/operations/remote-test-mini-setup.md section 1, run as written: its blocks with the system paths moved under
# a temporary root, and fakes of ssh/scp (the mini's shell runs here), sudo, dscl, install, chown and visudo.
SETUP_DOC = ROOT / 'docs' / 'operations' / 'remote-test-mini-setup.md'
SETUP_SHELLS = ['bash'] + (['zsh'] if shutil.which('zsh') else [])  # zsh: the mini's login shell
SETUP_FAKES = {
    # Both reach only the address in the laptop's config (FAKE_MINI), and log every call.
    'ssh': '''#!/usr/bin/env bash
echo "ssh $*" >> "$FAKE_ROOT/remote.log"
while [ $# -gt 0 ]; do case "$1" in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done
[ "$1" = "$FAKE_MINI" ] || exit 255
shift
cd "$FAKE_OWNER_HOME" || exit 255
HOME="$FAKE_OWNER_HOME" exec "$FAKE_SHELL" -c "$*"
''',
    'scp': '''#!/usr/bin/env bash
echo "scp $*" >> "$FAKE_ROOT/remote.log"
dest="${@: -1}"; [ "${dest%%:*}" = "$FAKE_MINI" ] || exit 1; dest="${dest#*:}"
case "$dest" in /*) ;; *) dest="$FAKE_OWNER_HOME/$dest" ;; esac
cp "${@:1:$#-1}" "$dest"
''',
    # FAKE_FAIL: the sudo command line that fails, as a denied or broken step would.
    'sudo': '''#!/usr/bin/env bash
while [ $# -gt 0 ]; do case "$1" in -n) shift ;; -u) shift 2 ;; *) break ;; esac; done
if [ -n "${FAKE_FAIL:-}" ]; then case "$*" in *"$FAKE_FAIL"*) echo "sudo: synthetic failure: $*" >&2; exit 1 ;; esac; fi
exec "$@"
''',
    'dscl': '''#!/usr/bin/env bash
op="$2" rec="${3#"$FAKE_ROOT"}"; shift 3
f="$FAKE_DS$rec"
case "$op" in
  -read) [ -f "$f" ] && cat "$f" ;;
  -create) mkdir -p "${f%/*}"; touch "$f"; if [ $# -gt 0 ]; then echo "$1: ${2:-}" >> "$f"; fi ;;
  -delete) rm -f "$f" ;;
  -list) for g in "$f"/*; do [ -f "$g" ] || continue; v="$(sed -n "s/^$1: //p" "$g")"; [ -z "$v" ] || echo "${g##*/} $v"; done ;;
esac
''',
    'install': '''#!/usr/bin/env bash
mode=644
while [ $# -gt 2 ]; do case "$1" in -m) mode="$2"; shift 2 ;; -o|-g) shift 2 ;; *) break ;; esac; done
cp "$1" "$2" && chmod "$mode" "$2"
''',
    'chown': '#!/usr/bin/env bash\nexit 0\n',
    # FAKE_VISUDO_OUT: what a full `visudo -c` also reports about other sudoers files (it then exits 1).
    # FAKE_VISUDO_SILENT: a full `visudo -c` fails without a word; FAKE_VISUDO_EXIT: it fails after the first
    # file parsed (killed, say).
    'visudo': '''#!/usr/bin/env bash
if [ "$*" = -c ]; then
  [ "${FAKE_VISUDO_SILENT:-0}" = 0 ] || exit 1
  echo "/private/etc/sudoers: parsed OK"
  if [ -n "${FAKE_VISUDO_OUT:-}" ]; then printf '%s\\n' "$FAKE_VISUDO_OUT" >&2; exit 1; fi
  exit "${FAKE_VISUDO_EXIT:-0}"
fi
echo "${@: -1}: parsed OK"
''',
}


@pytest.fixture
def mini_setup(tmp_path):
    root = tmp_path / 'mini'
    for name in ('owner', 'ds', 'Users', 'tmp', 'sudoers.d'):
        (root / name).mkdir(parents=True)
    for name, text in SETUP_FAKES.items():
        write(tmp_path / 'setupbin' / name, text)
    section = SETUP_DOC.read_text().split('\n## 1.')[1].split('\n## ')[0]
    blocks = [part.split('\n', 1)[1].split('```')[0] for part in section.split('```bash')[1:]]
    for system, moved in (('/tmp/deedkit-setup', f'{root}/tmp/deedkit-setup'), ('/Users/$U', f'{root}/Users/$U'),
                          ('/usr/local/libexec', f'{root}/libexec'), ('/etc/sudoers.d', f'{root}/sudoers.d')):
        blocks = [block.replace(system, moved) for block in blocks]
    # preflight, steps 1-4, read-back (not run here), undo
    assert len(blocks) == 7 and 'preflight-ok' in blocks[0] and 'undo-ok' in blocks[6]
    # The laptop: its own home, whose config holds a synthetic mini address.
    write(tmp_path / 'laptop' / '.config' / 'deedkit' / 'mini-host', 'admin@mini.invalid\n', 0o600)
    env = dict(os.environ, PATH=f"{tmp_path / 'setupbin'}:{os.environ['PATH']}", FAKE_OWNER_HOME=str(root / 'owner'),
               FAKE_DS=str(root / 'ds'), FAKE_ROOT=str(root), HOME=str(tmp_path / 'laptop'),
               FAKE_MINI='admin@mini.invalid')
    return root, env, blocks


def setup_block(env, block, shell, **extra):
    return subprocess.run(['bash', '-c', block], cwd=ROOT, env=dict(env, FAKE_SHELL=shell, **extra),
                          capture_output=True, text=True, timeout=60)


def setup_leftovers(root):
    paths = [root / 'Users' / '_deedkitci', root / 'libexec' / 'deedkit-remote-test',
             root / 'sudoers.d' / 'deedkit-remote-test', root / 'ds' / 'Users' / '_deedkitci',
             root / 'ds' / 'Groups' / '_deedkitci', root / 'owner' / 'deedkit-ci-setup.created',
             root / 'owner' / 'deedkit-ci-setup.left']
    return [path for path in paths if path.exists()] + list((root / 'tmp').iterdir())


# spec: ANYM-638
@pytest.mark.parametrize('shell', SETUP_SHELLS)
def test_the_setup_creates_and_its_undo_removes_exactly_the_ledgered_resources(mini_setup, shell):
    root, env, blocks = mini_setup
    write(root / 'owner' / 'deedkit-remote-test', 'an owner file\n', 0o600)
    for block in blocks[:5]:
        result = setup_block(env, block, shell)
        assert result.returncode == 0, result.stdout + result.stderr
    ledger = (root / 'owner' / 'deedkit-ci-setup.created').read_text().splitlines()
    assert ledger[:3] == ['group', 'user', 'home'] and ledger[4:] == ['shim', 'sudoers']
    assert ledger[3].startswith(f'stage {root}/tmp/deedkit-setup.')
    assert 'UniqueID: 453' in (root / 'ds' / 'Users' / '_deedkitci').read_text()
    assert (root / 'libexec' / 'deedkit-remote-test').read_text() == SHIM.read_text()
    # The repository's sudoers line names no account; the installed one names the account that ran the setup.
    admin = subprocess.run(['id', '-un'], capture_output=True, text=True, check=True).stdout.strip()
    rule = 'ALL=(_deedkitci) NOPASSWD: /usr/local/libexec/deedkit-remote-test'
    assert SUDOERS.read_text().splitlines()[-1] == f'@ADMIN@ {rule}'
    assert (root / 'sudoers.d' / 'deedkit-remote-test').read_text().splitlines()[-1] == f'{admin} {rule}'
    # The files travelled through a private directory, now gone; the owner's own file is untouched.
    assert (root / 'owner' / 'deedkit-remote-test').read_text() == 'an owner file\n'
    assert not list((root / 'tmp').iterdir())
    undo = setup_block(env, blocks[6], shell)
    assert undo.returncode == 0 and 'undo-ok' in undo.stdout, undo.stdout + undo.stderr
    assert setup_leftovers(root) == []


# spec: ANYM-638
@pytest.mark.parametrize('address', ['', '-V', 'admin@mini.invalid -oProxyCommand=sh'],
                         ids=['empty', 'option', 'two-words'])
def test_no_setup_block_connects_with_a_missing_or_option_shaped_mini_address(mini_setup, tmp_path, address):
    root, env, blocks = mini_setup
    write(tmp_path / 'laptop' / '.config' / 'deedkit' / 'mini-host', f'{address}\n', 0o600)
    for block in blocks:
        result = setup_block(env, block, SETUP_SHELLS[-1])
        assert result.returncode != 0 and 'bad mini address' in result.stdout, result.stdout + result.stderr
    assert not (root / 'remote.log').exists()


# spec: ANYM-638
@pytest.mark.parametrize('fail', ['PrimaryGroupID 453', 'UniqueID 453', 'chown', 'sudoers.d'],
                         ids=['group', 'user', 'home', 'sudoers'])
def test_a_setup_that_fails_midway_is_undone_completely(mini_setup, fail):
    root, env, blocks = mini_setup
    for block in blocks[:5]:
        if setup_block(env, block, SETUP_SHELLS[-1], FAKE_FAIL=fail).returncode:
            break
    else:
        pytest.fail(f'no step failed on {fail}')
    undo = setup_block(env, blocks[6], SETUP_SHELLS[-1])
    assert undo.returncode == 0 and 'undo-ok' in undo.stdout, undo.stdout + undo.stderr
    assert setup_leftovers(root) == []


# spec: ANYM-639
@pytest.mark.parametrize('shell', SETUP_SHELLS)
@pytest.mark.parametrize('visudo,ok', [
    ({'FAKE_VISUDO_OUT': '/private/etc/sudoers.d/ego: bad permissions, should be mode 0440'}, True),
    ({'FAKE_VISUDO_OUT': '>>> /etc/sudoers.d/other: syntax error near line 2 <<<'}, False),
    ({'FAKE_VISUDO_SILENT': '1'}, False), ({'FAKE_VISUDO_EXIT': '137'}, False)],
    ids=['permission-warning', 'syntax-error', 'silent-failure', 'killed'])
def test_the_setup_accepts_the_owners_sudoers_permission_warnings_and_no_other_failure(mini_setup, visudo, ok, shell):
    root, env, blocks = mini_setup
    results = [setup_block(env, block, shell, **visudo) for block in blocks[:5]]
    assert [result.returncode for result in results[:4]] == [0, 0, 0, 0]
    assert (results[4].returncode == 0) == ok, results[4].stdout + results[4].stderr
    undo = setup_block(env, blocks[6], shell, **visudo)
    if ok:
        assert undo.returncode == 0 and 'undo-ok' in undo.stdout, undo.stdout + undo.stderr
        assert setup_leftovers(root) == []
    else:
        assert undo.returncode == 1 and 'ledger kept' in undo.stdout, undo.stdout + undo.stderr
        assert (root / 'owner' / 'deedkit-ci-setup.created').exists()


# spec: ANYM-638
def test_an_undo_that_cannot_remove_a_resource_keeps_it_in_the_ledger_and_fails(mini_setup):
    root, env, blocks = mini_setup
    shell = SETUP_SHELLS[-1]
    for block in blocks[:5]:
        assert setup_block(env, block, shell).returncode == 0
    failed = setup_block(env, blocks[6], shell, FAKE_FAIL=f'-delete {root}/Users')
    assert failed.returncode == 1 and 'still present' in failed.stdout, failed.stdout + failed.stderr
    assert (root / 'owner' / 'deedkit-ci-setup.created').read_text() == 'user\n'
    assert (root / 'ds' / 'Users' / '_deedkitci').exists() and not (root / 'ds' / 'Groups' / '_deedkitci').exists()
    again = setup_block(env, blocks[6], shell)
    assert again.returncode == 0 and 'undo-ok' in again.stdout, again.stdout + again.stderr
    assert setup_leftovers(root) == []


# spec: ANYM-639
def test_a_hyphenated_worker_name_is_one_directory_for_a_run_and_its_cleanup(mini, worktree):
    home, env = mini
    assert remote(env, worktree, 'gateway', 'tests/test_x.py', DEEDKIT_REMOTE_WORKER='fix-defects-11-05').returncode == 0
    directory = home / 'service' / 'deedkit-ci' / 'fix_defects_11_05'
    assert directory.is_dir()
    assert remote(env, '--cleanup', 'fix-defects-11-05').returncode == 0
    assert not directory.exists() and not (home / 'shared' / 'stage' / 'fix_defects_11_05').exists()


# spec: ANYM-639
def test_a_long_derived_worker_name_is_cut_and_stays_apart_from_a_near_twin(mini, worktree):
    home, env = mini
    previous = worktree
    for last in ('one', 'two'):
        tree = worktree.parent / ('Long-Branch-' * 8 + last)
        previous.rename(tree)
        previous = tree
        result = remote(env, tree, 'gateway', 'tests/test_x.py', DEEDKIT_REMOTE_WORKER='')
        assert result.returncode == 0, result.stderr
    names = {path.name for path in (home / 'service' / 'deedkit-ci').iterdir() if path.is_dir() and path.name != '.locks'}
    assert len(names) == 2 and all(len(name) <= 63 and name.startswith('infra_long_branch') for name in names), names


# spec: ANYM-638
@pytest.mark.parametrize('name', ['../owner', 'A', '', 'a/b', '_x'])
def test_a_worker_name_that_could_leave_its_directory_is_refused(mini, name):
    home, env = mini
    result = remote(env, '--cleanup', name)
    assert result.returncode == 2
    assert not log_lines(home, 'ssh')


# spec: ANYM-639
def test_every_bounded_stop_looks_again_after_a_tenth_of_a_second_before_it_waits_whole_seconds():
    # A stopped process is nearly always gone within milliseconds: a full second before the second look made each run
    # wait seconds for nothing. Look 0 is extra, so every bound keeps the seconds its table row names.
    script = SCRIPT.read_text()
    loops = [line for line in script.splitlines() if line.strip().startswith('for i in ')]
    assert len(loops) == 9 and all(line.strip().startswith('for i in 0 ') for line in loops), loops
    assert not [line for line in loops if 'sleep' in line] and script.count('pause "$i"') == 9
    pauses = subprocess.run(['bash', '-c', 'sleep() { echo "$1"; }\n' + next(
        line for line in script.splitlines() if line.startswith('pause()')) + '\nfor i in 0 1 2; do pause "$i"; done'],
        capture_output=True, text=True, check=True).stdout.split()
    assert pauses == ['0.1', '1', '1']

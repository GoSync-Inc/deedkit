"""ANYM-588: database copies against the isolated PostgreSQL container through `docker exec`; Docker fakes for the
cleanup read back. No production host, state or provider is touched."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from scripts import production as p

SHA = "c" * 40
ROOT = Path(__file__).resolve().parents[1]
CONTAINER = os.environ.get("ANYMSG_TEST_POSTGRES_CONTAINER")
OWNER = "probe_owner"
PRIVATE = "synthetic-private-value"
PLENTY = (1 << 40, 1 << 40)


@pytest.fixture(autouse=True)
def no_host_state(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "PAUSE", tmp_path / "autodeploy.pause")


def live():
    if not CONTAINER:
        if os.environ.get("CI"):
            pytest.fail("CI must provide the isolated PostgreSQL container")
        pytest.skip("isolated PostgreSQL container unavailable locally")


def psql(database, text):
    return subprocess.run(["docker", "exec", "-i", CONTAINER, "psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
                           "-U", OWNER, "-d", database], input=text, text=True, capture_output=True, check=True,
                          timeout=60).stdout.strip()


def scratch_sql(copy_id, database, text):
    return subprocess.run(["docker", "exec", "-i", "deedkit-copy-" + copy_id, "psql", "-X", "-q", "-A", "-t", "-v",
                           "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-U", OWNER, "-d", database], input=text, text=True,
                          capture_output=True, check=True, timeout=60).stdout.strip()


def copy_sessions(copy_id, step=""):
    return int(psql("postgres", "SELECT count(*) FROM pg_stat_activity WHERE starts_with(application_name, "
                                f"'deedkit-copy-{copy_id}-{step}')"))


def labelled(copy_id):
    return subprocess.run(["docker", "ps", "-a", "-q", "--filter", "label=deedkit-copy=" + copy_id],
                          capture_output=True, text=True, check=True).stdout.strip()


def settings_for(tmp_path, database, **migration):
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    return {"version": 1, "state_directory": str(state), "migration": {
        "databases": {"main": {"container": CONTAINER, "owner": OWNER, "database": database}}, **migration}}


def copies(settings):
    return sorted((Path(settings["state_directory"]) / p.COPIES).iterdir())


@pytest.fixture
def source(tmp_path, monkeypatch):
    """A fresh database in the isolated cluster with a table, an enum, a view and a synthetic private row."""
    live()
    database = "anymsg_copy_" + uuid4().hex[:12] + "_test"
    psql("messaging_probe_test", f"CREATE DATABASE {database}")
    psql(database, "CREATE TYPE mood AS ENUM ('calm', 'busy'); "
                   "CREATE TABLE items (id serial PRIMARY KEY, value text NOT NULL, mood mood DEFAULT 'calm'); "
                   "CREATE TABLE empty_one (id bigint); CREATE VIEW calm AS SELECT id FROM items WHERE mood = 'calm'; "
                   "CREATE TABLE events (id int, at date) PARTITION BY RANGE (at); CREATE TABLE events_2026 PARTITION "
                   "OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01'); "
                   "INSERT INTO events SELECT n, '2026-10-28' FROM generate_series(1, 3) n; "
                   f"INSERT INTO items (value) SELECT 'row ' || n FROM generate_series(1, 19) n; "
                   f"INSERT INTO items (value) VALUES ('{PRIVATE}');")
    monkeypatch.setattr(p, "filesystem", lambda path: PLENTY)
    settings = settings_for(tmp_path, database)
    yield settings, database
    root = Path(settings["state_directory"]) / p.COPIES
    for directory in sorted(root.iterdir()) if root.exists() else ():
        subprocess.run(["docker", "stop", "-t", "1", "deedkit-copy-" + directory.name], capture_output=True)
    psql("messaging_probe_test", f"DROP DATABASE {database} WITH (FORCE)")


def released(settings, copy_id):
    """Every resource of the copy is gone and `released.json` says so."""
    directory = Path(settings["state_directory"]) / p.COPIES / copy_id
    assert (directory / "released.json").exists()
    assert not (directory / "scratch").exists()
    assert not labelled(copy_id) and copy_sessions(copy_id) == 0
    return directory


def wrap_watched(monkeypatch, before=None, after=None):
    original = p.watched
    def watched(copy, argv, **kwargs):
        argv = before(copy, argv) or argv if before else argv
        original(copy, argv, **kwargs)
        if after:
            after(copy, argv)
    monkeypatch.setattr(p, "watched", watched)


# spec: ANYM-588
def test_copy_holds_the_snapshot_counts_while_a_writer_inserts_and_restores_them(source, monkeypatch):
    settings, database = source
    seen = []
    def writer(copy, argv):
        if not seen:
            # Every session the copy opened carries its prefix; the keeper still holds the snapshot.
            seen.append(copy_sessions(copy["id"], "keeper"))
            psql(database, "INSERT INTO items (value) SELECT 'later ' || n FROM generate_series(1, 50) n")
    wrap_watched(monkeypatch, before=writer)
    with p.database_copy(settings, "main", SHA) as record:
        copy_id = record["id"]
        assert record["verified"] and record["counts"] == {"public.empty_one": 0, "public.events": 3,
                                                           "public.events_2026": 3, "public.items": 20}
    assert seen == [1] and psql(database, "SELECT count(*) FROM items") == "70"
    directory = released(settings, copy_id)
    assert copy_id.startswith(SHA[:12] + "-main-") and p.COPY_ID.fullmatch(copy_id)
    assert json.loads((directory / "copy.json").read_text())["counts"] == record["counts"]
    assert (directory / "copy.json").stat().st_mode & 0o777 == 0o600 and directory.stat().st_mode & 0o777 == 0o700
    for name in (f"{database}.dump", "roles.sql"):
        assert (directory / name).stat().st_mode & 0o777 == 0o600
        assert record["files"][name] == p.file_digest(directory / name)
    assert record["server_version"].startswith("18") and record["database_bytes"] > 0


# spec: ANYM-588
def test_a_role_membership_the_bootstrap_superuser_granted_restores_in_the_copy(source):
    # Incident 11-06: pg_dumpall writes `GRANTED BY <bootstrap superuser>`; PostgreSQL 16+ refuses that grant from a
    # role without ADMIN OPTION, and the scratch server's bootstrap superuser had another name: restore_failed.
    settings, database = source
    group, member = ("anymsg_copy_" + uuid4().hex[:10] + suffix for suffix in ("_g", "_m"))
    psql("postgres", f"CREATE ROLE {group} NOLOGIN; CREATE ROLE {member} NOLOGIN; GRANT {group} TO {member};")
    membership = (f"SELECT pg_get_userbyid(grantor) || ' ' || (grantor = 10) FROM pg_auth_members"
                  f" WHERE roleid = '{group}'::regrole AND member = '{member}'::regrole")
    try:
        bootstrap = psql("postgres", "SELECT rolname FROM pg_roles WHERE oid = 10")
        assert psql("postgres", membership) == bootstrap + " true"
        with p.database_copy(settings, "main", SHA, keep=True) as record:
            assert record["verified"] and record["scratch_user"] == bootstrap
            # The copy's membership keeps its grantor: the scratch server's own bootstrap superuser of that name.
            assert scratch_sql(record["id"], "postgres", membership) == bootstrap + " true"
        released(settings, record["id"])
    finally:
        psql("postgres", f"DROP ROLE IF EXISTS {member}; DROP ROLE IF EXISTS {group};")


# spec: ANYM-842
def test_a_source_with_the_statement_statistics_extension_restores_it_in_the_copy(source):
    # Production's database has pg_stat_statements (ANYM-842); the copy restores as the scratch bootstrap superuser.
    settings, database = source
    psql(database, "CREATE EXTENSION pg_stat_statements")
    columns = ("SELECT e.extname || ' ' || count(a.attname) FROM pg_extension e JOIN pg_attribute a ON a.attrelid ="
               " 'pg_stat_statements'::regclass AND a.attname IN ('queryid', 'calls', 'total_exec_time')"
               " WHERE e.extname = 'pg_stat_statements' GROUP BY e.extname")
    assert psql(database, columns) == "pg_stat_statements 3"
    with p.database_copy(settings, "main", SHA, keep=True) as record:
        assert record["verified"]
        # No preload on the test servers, so the view's columns read back, not its rows.
        assert scratch_sql(record["id"], database, columns) == "pg_stat_statements 3"
    released(settings, record["id"])


# spec: ANYM-588
def test_a_check_whose_text_reads_back_flattened_still_verifies_the_copy(source):
    # Incident 11-06: a BETWEEN inside an AND is stored nested and prints `((a) AND (b)) AND (c)`; parsed again it
    # prints `(a) AND (b) AND (c)`, so the restored schema text differed from the live one: schema_mismatch.
    settings, database = source
    psql(database, "CREATE TABLE notes (note text CHECK (length(note) BETWEEN 1 AND 200 AND note !~ '[x]'));"
                   " INSERT INTO notes VALUES ('synthetic');")
    assert ")) AND (" in psql(database, "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = "
                                        "'notes_note_check'")
    with p.database_copy(settings, "main", SHA) as record:
        assert record["verified"] and record["counts"]["public.notes"] == 1
    directory = released(settings, record["id"])
    assert not (directory / "restored.schema").exists() and not (directory / "round-trip.schema").exists()


# spec: ANYM-588
def test_a_database_named_like_the_bootstrap_superuser_is_copied(tmp_path, monkeypatch):
    # Astra r1 (PR #726): the image creates a database named POSTGRES_USER unless POSTGRES_DB names another.
    live()
    bootstrap = psql("postgres", "SELECT rolname FROM pg_roles WHERE oid = 10")
    created = psql("postgres", f"SELECT count(*) FROM pg_database WHERE datname = '{bootstrap}'") == "0"
    if created:
        psql("postgres", f"CREATE DATABASE {bootstrap}")
    try:
        psql(bootstrap, "CREATE TABLE anymsg_copy_named (id int); INSERT INTO anymsg_copy_named VALUES (1);")
        monkeypatch.setattr(p, "filesystem", lambda path: PLENTY)
        settings = settings_for(tmp_path, bootstrap)
        with p.database_copy(settings, "main", SHA) as record:
            assert record["verified"] and record["counts"]["public.anymsg_copy_named"] == 1
        released(settings, record["id"])
    finally:
        if created:
            psql("postgres", f"DROP DATABASE {bootstrap} WITH (FORCE)")
        else:
            psql(bootstrap, "DROP TABLE IF EXISTS anymsg_copy_named")


# spec: ANYM-588
def test_only_the_top_level_create_role_of_the_bootstrap_superuser_is_left_out(tmp_path):
    source, target = tmp_path / "roles.sql", tmp_path / "scratch-roles.sql"
    dumped = ("SET standard_conforming_strings = on;\nCREATE ROLE helper;\nALTER ROLE helper WITH NOLOGIN;\n"
              "COMMENT ON ROLE helper IS 'it''s\nCREATE ROLE boss;\nkept';\nCREATE ROLE boss;\n"
              "ALTER ROLE boss WITH SUPERUSER;\nGRANT helper TO boss GRANTED BY boss;\n").encode() + b"\xff\n"
    source.write_bytes(dumped)
    p.scratch_roles({"id": "x"}, source, target, "boss")
    assert target.read_bytes() == dumped.replace(b"kept';\nCREATE ROLE boss;\n", b"kept';\n")
    assert target.stat().st_mode & 0o777 == 0o600
    # Sol r2 (PR #726): an apostrophe in a quoted identifier or a comment opens no literal.
    quoted = (b'CREATE ROLE "a\'b";\nALTER ROLE "a\'b" WITH NOLOGIN;\nCOMMENT ON ROLE "a\'b" IS \'x\';\n'
              b'-- User Config "a\'b"\nALTER ROLE "a\'b" SET work_mem TO \'1MB\';\nCREATE ROLE boss;\n'
              b'ALTER ROLE boss WITH SUPERUSER;\n')
    source.write_bytes(quoted)
    target.unlink()
    p.scratch_roles({"id": "x"}, source, target, "boss")
    assert target.read_bytes() == quoted.replace(b"CREATE ROLE boss;\n", b"")
    with pytest.raises(p.CopyFailed, match="restore_failed"):
        p.scratch_roles({"id": "x"}, tmp_path / "missing.sql", tmp_path / "other.sql", "boss")


# spec: ANYM-588
def test_a_working_file_that_cannot_be_removed_ends_in_a_fixed_code_unless_the_step_failed(tmp_path, monkeypatch):
    path = tmp_path / "scratch-roles.sql"
    path.write_text("synthetic")
    def refuse(self, missing_ok=False):
        raise PermissionError("synthetic")
    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(p.CopyFailed, match="restore_failed"):
        p.discard({"id": "x"}, path, False)
    p.discard({"id": "x"}, path, True)  # the step's own failure keeps its code


def fail_dump(copy, argv):
    if "-Fc" in argv:
        return [*argv, "--no-such-option"]


def fail_restore(copy, argv):
    if "pg_restore" in argv:
        return [*argv[:-1], "no_such_database"]


def add_row(copy, argv):
    if "pg_restore" in argv:
        scratch_sql(copy["id"], argv[-1], "INSERT INTO items (value) VALUES ('extra')")


def change_schema(copy, argv):
    if "pg_restore" in argv:
        scratch_sql(copy["id"], argv[-1], "COMMENT ON TABLE items IS 'changed'")


# spec: ANYM-588
@pytest.mark.parametrize("code, before, after", [("dump_failed", fail_dump, None), ("restore_failed", fail_restore, None),
                                                 ("count_mismatch", None, add_row),
                                                 ("schema_mismatch", None, change_schema)])
def test_a_failed_dump_restore_or_comparison_ends_with_its_code_and_no_copy_record(source, monkeypatch, code, before,
                                                                                   after):
    settings, _ = source
    wrap_watched(monkeypatch, before, after)
    with pytest.raises(p.CopyFailed) as failed:
        with p.database_copy(settings, "main", SHA):
            pytest.fail("a failed copy yields no record")
    assert failed.value.code == code and str(failed.value).endswith("failed: " + code)
    [directory] = copies(settings)
    assert not (directory / "copy.json").exists()
    released(settings, directory.name)


# spec: ANYM-588
def test_a_failing_restore_never_puts_a_row_value_into_receipts_or_output(source, monkeypatch, tmp_path, capsys):
    settings, _ = source
    project = tmp_path / "compose.json"
    project.write_text("{}")
    configuration = tmp_path / "production.json"
    configuration.write_text(json.dumps({**settings, "projects": [{
        "name": "synthetic", "directory": str(tmp_path), "files": [str(project)], "services": {"api": "runtime"}}]}))
    configuration.chmod(0o600)
    def leak(copy, argv):
        # The helper prints every row of the archive to stdout and stderr, then fails.
        if "pg_restore" in argv:
            return [*argv[:6], "sh", "-c", "pg_restore -f - | tee /dev/stderr; exit 1"]
    wrap_watched(monkeypatch, before=leak)
    with pytest.raises(SystemExit):
        p.main(["copy-database", "--config", str(configuration), "--database", "main", "--sha", SHA])
    out, err = capsys.readouterr()
    assert "failed: restore_failed" in err and PRIVATE not in out + err
    [directory] = copies(settings)
    assert not (directory / "copy.json").exists() and not p.PAUSE.exists()
    for receipt in ("owner.json", "released.json"):
        assert PRIVATE not in (directory / receipt).read_text()
    released(settings, directory.name)


# spec: ANYM-588
def test_too_little_free_space_refuses_before_any_dump(source, monkeypatch):
    settings, database = source
    # Above the 10 GiB reserve, below the reserve plus twice the database.
    monkeypatch.setattr(p, "filesystem", lambda path: ((10 << 30) + (1 << 20), 50 << 30))
    with pytest.raises(p.CopyFailed, match="disk_reserve"):
        with p.database_copy(settings, "main", SHA):
            pass
    [directory] = copies(settings)
    assert not (directory / f"{database}.dump").exists() and not (directory / "copy.json").exists()
    released(settings, directory.name)


# spec: ANYM-588
def test_space_running_out_during_the_restore_cancels_it_and_cleans_up(source, monkeypatch):
    settings, _ = source
    restoring = []
    monkeypatch.setattr(p, "filesystem", lambda path: (1 << 30, 100 << 30) if restoring else PLENTY)
    def low(copy, argv):
        if "pg_restore" in argv:
            restoring.append(True)
    wrap_watched(monkeypatch, before=low)
    with pytest.raises(p.CopyFailed, match="disk_reserve"):
        with p.database_copy(settings, "main", SHA):
            pass
    [directory] = copies(settings)
    assert restoring and not (directory / "copy.json").exists()
    released(settings, directory.name)


# spec: ANYM-588
def test_a_dump_past_its_deadline_is_cancelled(source, monkeypatch):
    settings, database = source
    original = p.watched
    def late(copy, argv, **kwargs):
        if "-Fc" not in argv:
            return original(copy, argv, **kwargs)
        moments = iter(range(0, 10**6, 2000))
        monkeypatch.setattr(p, "copy_clock", lambda: next(moments))
        try:
            return original(copy, argv, **kwargs)
        finally:
            monkeypatch.setattr(p, "copy_clock", time.monotonic)
    monkeypatch.setattr(p, "watched", late)
    with pytest.raises(p.CopyFailed, match="deadline"):
        with p.database_copy(settings, "main", SHA):
            pass
    [directory] = copies(settings)
    assert not (directory / "copy.json").exists()
    released(settings, directory.name)


CHILD = """
import json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import production as p
point, settings, marks = sys.argv[2], json.loads(sys.argv[3]), Path(sys.argv[4])
p.filesystem = lambda path: (1 << 40, 1 << 40)
original = p.watched
def hold(name):
    (marks / name).write_text("")
    while not (marks / "go").exists():
        time.sleep(0.1)
def watched(copy, argv, **kwargs):
    if point == "keeper" and "--schema-only" in argv:
        hold("ready"); time.sleep(600)
    if point == "dump" and "-Fc" in argv:
        # A dump still reading: a session of the dump step that does not end by itself.
        argv = [*argv[:6], "psql", "-X", "-q", "-U", argv[-3], "-d", argv[-1], "-c", "SELECT pg_sleep(600)"]
        hold("ready")
    if point == "scratch" and "127.0.0.1" in argv:
        hold("ready"); time.sleep(600)
    return original(copy, argv, **kwargs)
p.watched = watched
with p.database_copy(settings, "main", sys.argv[5], keep=point == "kept"):
    hold("ready"); time.sleep(600)
"""


# spec: ANYM-588
@pytest.mark.parametrize("point", ["keeper", "dump", "scratch", "kept"])
def test_a_copy_killed_at_any_point_is_stopped_and_released_by_the_next_run(source, tmp_path, point):
    settings, database = source
    marks = tmp_path / "marks"
    marks.mkdir()
    child = subprocess.Popen([sys.executable, "-c", CHILD, str(ROOT), point, json.dumps(settings), str(marks), SHA],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 120
        while not (marks / "ready").exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        [directory] = copies(settings)
        copy_id = directory.name
        (marks / "go").write_text("")
        if point == "dump":
            while copy_sessions(copy_id, "dump") == 0:
                assert time.monotonic() < deadline
                time.sleep(0.2)
        if point in ("scratch", "kept"):
            assert labelled(copy_id)
        if point == "kept":
            assert json.loads((directory / "copy.json").read_text())["verified"]
        assert copy_sessions(copy_id) == {"keeper": 1, "dump": 2}.get(point, 0)
        child.send_signal(signal.SIGKILL)
        child.wait(30)
        assert (directory / "owner.json").exists() and not (directory / "released.json").exists()
        assert p.reconcile_copies(Path(settings["state_directory"])) == ([copy_id], [])
        released(settings, copy_id)
        if point in ("scratch", "kept"):
            assert (directory / f"{database}.dump").exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


# spec: ANYM-588
def test_copy_database_refuses_without_the_migration_section(tmp_path):
    settings = {"version": 1, "state_directory": str(tmp_path / "state"), "projects": []}
    with pytest.raises(p.Refused, match="no migration section"):
        with p.database_copy(settings, "main", SHA):
            pass
    assert not (tmp_path / "state").exists()


class FakeDocker:
    """Answers the cleanup's `docker` commands: `stop` and `rm` lose their answers, the read back tells. The session
    count through `bounded` is 0."""

    def __init__(self, monkeypatch, *, stops=True, containers=1):
        self.stops, self.calls, self.running = stops, [], containers
        monkeypatch.setattr(p, "run", self)
        monkeypatch.setattr(p, "bounded", self.bounded)

    def bounded(self, argv, **kwargs):
        self.calls.append(argv)
        return 0, "0\n"

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[:2] in (["docker", "stop"], ["docker", "rm"]):
            self.running = 0 if self.stops else self.running
            raise p.Refused("docker failed (exit 1); production was not accepted")
        if argv[:3] == ["docker", "ps", "-a"] and "-q" in argv:
            return "".join(f"{index:012x}\n" for index in range(self.running))
        return ""


def unreleased(state, copy_id):
    state.mkdir(mode=0o700, exist_ok=True)
    root = p.copies_root(state, create=True)
    directory = root / copy_id
    directory.mkdir(mode=0o700)
    copy = {"id": copy_id, "directory": str(directory), "container": "deedkit-copy-" + copy_id,
            "application_name": "deedkit-copy-" + copy_id, "resources": [], "created_at": p.now(),
            "source": {"container": "db", "owner": "probe", "database": "probe"}}
    p.write_record(directory / "owner.json", copy)
    (directory / "probe.dump").write_bytes(b"synthetic")
    return directory


def stamp(hours):
    return f"{SHA[:12]}-main-{datetime.now(timezone.utc) - timedelta(hours=hours):%Y%m%dT%H%M%SZ}"


# spec: ANYM-588
def test_a_lost_docker_stop_answer_is_read_back_before_the_run_goes_on(tmp_path, monkeypatch):
    docker = FakeDocker(monkeypatch)
    directory = unreleased(tmp_path, stamp(1))
    assert p.reconcile_copies(tmp_path) == ([directory.name], [])
    stop = next(index for index, argv in enumerate(docker.calls) if argv[:2] == ["docker", "stop"])
    assert any(argv[:2] == ["docker", "ps"] for argv in docker.calls[stop:])
    assert (directory / "released.json").exists() and (directory / "probe.dump").exists()


# spec: ANYM-588
def test_a_container_still_there_after_stop_pauses_with_the_copy_id(tmp_path, monkeypatch):
    FakeDocker(monkeypatch, stops=False)
    monkeypatch.setattr(p, "COPY_STOP_READBACK", 0)
    directory = unreleased(tmp_path, stamp(1))
    with pytest.raises(p.CopyStuck, match="a database copy could not be stopped: " + directory.name):
        p.settle_copies(tmp_path)
    assert not (directory / "released.json").exists()


# spec: ANYM-588
def test_a_stuck_copy_never_holds_back_the_expiry_of_the_others(tmp_path, monkeypatch):
    FakeDocker(monkeypatch, stops=False)
    monkeypatch.setattr(p, "COPY_STOP_READBACK", 0)
    stuck, old = unreleased(tmp_path, stamp(50)), unreleased(tmp_path, stamp(49))
    p.write_record(old / "released.json", {"id": old.name})
    with pytest.raises(p.CopyStuck, match=stuck.name):
        p.settle_copies(tmp_path)
    assert not old.exists() and [path.name for path in stuck.iterdir()] == ["owner.json"]


# spec: ANYM-588
def test_cleanup_never_touches_a_container_or_network_that_only_shares_a_claimed_name(tmp_path, monkeypatch):
    docker = FakeDocker(monkeypatch, containers=0)
    directory = unreleased(tmp_path, stamp(1))
    copy = p.owned_copy(directory)
    p.claim(copy, "container", "anymsg-db-1")
    p.claim(copy, "network", "anymsg_backend")
    assert p.reconcile_copies(tmp_path) == ([directory.name], [])
    assert not [argv for argv in docker.calls if "anymsg-db-1" in argv or "anymsg_backend" in argv]
    assert [argv for argv in docker.calls if argv[:2] == ["docker", "stop"]] == []


# spec: ANYM-588
def test_a_bad_database_entry_is_refused_before_any_copy_record(tmp_path):
    settings = settings_for(tmp_path, "probe")
    for entry in ({"container": 123, "owner": "probe", "database": "probe"},
                  {"container": "db", "owner": "Probe; x", "database": "probe"},
                  {"container": "db", "owner": "probe", "database": "probe", "extra": "x"}):
        settings["migration"]["databases"]["main"] = entry
        with pytest.raises(p.Refused, match="must name the database's container, owner and database"):
            with p.database_copy(settings, "main", SHA):
                pass
    assert not (tmp_path / "state" / p.COPIES).exists()


def image_of(container):
    return subprocess.run(["docker", "inspect", "--type", "container", "--format", "{{.Image}}", container],
                          capture_output=True, text=True, check=True).stdout.strip()


# spec: ANYM-588
def test_a_container_left_created_or_started_after_its_release_is_removed(source, tmp_path):
    settings, database = source
    state = Path(settings["state_directory"])
    created, late = unreleased(state, stamp(2)), unreleased(state, stamp(1))
    for directory in (created, late):
        record = p.read(directory / "owner.json")
        p.write_record(directory / "owner.json", {**record, "source": {"container": CONTAINER, "owner": OWNER,
                                                                         "database": database}})
    p.write_record(late / "released.json", {"id": late.name})
    for directory in (created, late):
        # A crash between create and start, and a start a killed run left in flight after its release.
        subprocess.run(["docker", "create", "--name", "deedkit-copy-" + directory.name, "--label",
                        "deedkit-copy=" + directory.name, "--network", "none", "--log-driver", "none",
                        image_of(CONTAINER)], capture_output=True, check=True)
    assert labelled(created.name) and labelled(late.name)
    assert p.reconcile_copies(state) == ([created.name], [])
    assert not labelled(created.name) and not labelled(late.name)


# spec: ANYM-588
def test_a_late_container_that_cannot_be_removed_keeps_its_copy_unreleased_and_pauses(tmp_path, monkeypatch):
    docker = FakeDocker(monkeypatch, stops=False, containers=0)
    monkeypatch.setattr(p, "COPY_STOP_READBACK", 0)
    late = unreleased(tmp_path, stamp(47.5))
    p.write_record(late / "released.json", {"id": late.name})
    original = docker.__call__
    def listing(argv, **kwargs):
        if "--format" in argv:
            docker.calls.append(argv)
            docker.running = 1
            return late.name + "\n"
        return original(argv, **kwargs)
    monkeypatch.setattr(p, "run", listing)
    with pytest.raises(p.CopyStuck, match=late.name):
        p.settle_copies(tmp_path)
    assert not (late / "released.json").exists() and (late / "owner.json").exists()
    # Past 48 h the dump goes, the owner record stays for the next run.
    assert p.expire_copies(tmp_path, at=datetime.now(timezone.utc) + timedelta(hours=1)) == [late.name]
    assert [path.name for path in late.iterdir()] == ["owner.json"]


# spec: ANYM-588
def test_an_unreadable_container_listing_keeps_every_released_copy_for_the_next_run(tmp_path, monkeypatch):
    docker = FakeDocker(monkeypatch, containers=0)
    old = unreleased(tmp_path, stamp(49))
    p.write_record(old / "released.json", {"id": old.name})
    def listing(argv, **kwargs):
        if "--format" in argv:
            raise p.Refused("docker failed (exit 1); production was not accepted")
        return docker(argv, **kwargs)
    monkeypatch.setattr(p, "run", listing)
    with pytest.raises(p.CopyStuck, match=old.name):
        p.settle_copies(tmp_path)
    # Expired: the dump is gone, the owner record stays until a run confirms no container is left.
    assert [path.name for path in old.iterdir()] == ["owner.json"]
    monkeypatch.setattr(p, "run", docker)
    p.settle_copies(tmp_path)
    assert not old.exists()


# spec: ANYM-588
def test_free_space_read_while_the_restore_runs_cancels_it_below_the_reserve(source, monkeypatch):
    settings, _ = source
    reads = []
    def space(path):
        if reads:
            reads.append(path)
            return (1 << 30, 100 << 30) if len(reads) > 3 else PLENTY
        return PLENTY
    monkeypatch.setattr(p, "filesystem", space)
    def slow(copy, argv):
        # A restore that is still running at the next 2 s read.
        if "pg_restore" in argv:
            reads.append("start")
            return [*argv[:6], "psql", "-X", "-q", "-h", "127.0.0.1", "-U", OWNER, "-d", "postgres", "-c",
                    "SELECT pg_sleep(60)"]
    wrap_watched(monkeypatch, before=slow)
    started = time.monotonic()
    with pytest.raises(p.CopyFailed, match="disk_reserve"):
        with p.database_copy(settings, "main", SHA):
            pass
    # The first read (both filesystems) passed; the next one, 2 s later, cancelled the running restore.
    assert len(reads) == 4 and 2 <= time.monotonic() - started < 30
    [directory] = copies(settings)
    assert not (directory / "copy.json").exists()
    released(settings, directory.name)


# spec: ANYM-588
def test_copies_expire_after_48_hours_on_a_paused_run(tmp_path, monkeypatch):
    FakeDocker(monkeypatch)
    settings = {"state_directory": str(tmp_path / "state")}
    old, kept, _ = (unreleased(tmp_path / "state", stamp(hours)) for hours in (49, 47, 50))
    for directory in (old, kept):
        p.write_record(directory / "released.json", {"id": directory.name})
    p.PAUSE.write_text('{"status": "halted", "reason": "synthetic"}\n')
    assert p.deploy(settings, {})["status"] == "paused"
    # The unreleased old copy was released first, then expired with the rest.
    assert [path.name for path in copies(settings)] == [kept.name]
    assert (kept / "probe.dump").exists()


# spec: ANYM-588
def test_an_expired_copy_whose_resources_are_unconfirmed_keeps_only_its_owner_record(tmp_path):
    directory = unreleased(tmp_path, stamp(49))
    (directory / "scratch").mkdir()
    assert p.expire_copies(tmp_path) == [directory.name]
    assert [path.name for path in directory.iterdir()] == ["owner.json"]


def rooted(tmp_path, root, monkeypatch=None):
    """Docker-free settings whose copies go to `root` (`migration.copy_root`); with `monkeypatch`, `volume` below
    tmp_path reads as another filesystem than the state's."""
    (tmp_path / "state").mkdir(mode=0o700, exist_ok=True)
    if monkeypatch is not None:
        monkeypatch.setattr(p, "device", lambda path: 2 if str(path).startswith(str(tmp_path / "volume")) else 1)
    return {"version": 1, "state_directory": str(tmp_path / "state"), "migration": {
        "databases": {"main": {"container": "db", "owner": "probe", "database": "probe"}}, "copy_root": str(root)}}


# spec: ANYM-588
def test_a_configured_copy_root_takes_new_copies_and_the_states_older_ones_are_still_settled(tmp_path, monkeypatch):
    # 2026-11-09: the root filesystem was too small for messaging's dump and restore; another disk holds the copies.
    FakeDocker(monkeypatch)
    (tmp_path / "volume").mkdir()
    settings = rooted(tmp_path, tmp_path / "volume" / "copies", monkeypatch)
    left, old = unreleased(tmp_path / "state", stamp(1)), unreleased(tmp_path / "state", stamp(50))
    p.write_record(old / "released.json", {"id": old.name})
    made = []
    monkeypatch.setattr(p, "snapshot_copy", lambda copy, timeout, keep, catalog=None: made.append(copy) or {"verified": True})
    with p.database_copy(settings, "main", SHA) as found:
        assert found == {"verified": True}
    directory = Path(made[0]["directory"])
    assert directory.parent == tmp_path / "volume" / "copies" and (directory / "owner.json").exists()
    assert (directory.parent.stat().st_mode & 0o777) == 0o700 and (directory / "released.json").exists()
    # The copy a crash left in the state's own root is released, the expired one deleted, by the same pass.
    assert (left / "released.json").exists() and not old.exists()
    assert [root.name for root in p.copy_roots(settings)] == ["copies", p.COPIES]
    assert p.read(tmp_path / "state" / p.COPY_ROOTS) == {"roots": [str(tmp_path / "volume" / "copies")]}


# spec: ANYM-588
@pytest.mark.parametrize("root", ["relative/copies", "/srv/../copies", "/srv/copies/", "/", 7])
def test_a_copy_root_that_is_not_an_absolute_normalized_path_is_refused_before_any_record(tmp_path, root):
    settings = rooted(tmp_path, "unused")
    settings["migration"]["copy_root"] = root
    with pytest.raises(p.Refused, match="migration.copy_root must be an absolute normalized directory path"):
        with p.database_copy(settings, "main", SHA):
            pass
    assert list((tmp_path / "state").iterdir()) == []


# spec: ANYM-588
def test_a_copy_root_below_a_missing_mount_is_refused_and_never_created(tmp_path):
    settings = rooted(tmp_path, tmp_path / "unmounted" / "copies")
    with pytest.raises(p.Refused, match="does not exist; no database is copied"):
        with p.database_copy(settings, "main", SHA):
            pass
    assert not (tmp_path / "unmounted").exists() and list((tmp_path / "state").iterdir()) == []


def owner_record(model, directory):
    """`model`'s owner.json for the copy at `directory` (its ID, container and session prefix)."""
    return {**p.read(model / "owner.json"), "id": directory.name, "directory": str(directory),
            "container": "deedkit-copy-" + directory.name, "application_name": "deedkit-copy-" + directory.name}


# spec: ANYM-588
@pytest.mark.parametrize("case", ["bare-mountpoint", "symlinked-parent", "writable-parent"])
def test_a_copy_root_on_the_states_disk_or_below_an_untrusted_parent_is_refused(tmp_path, monkeypatch, case):
    # Astra r1 on #807: an unmounted volume keeps its mount point; a parent symlink or a writable parent redirects it.
    (tmp_path / "volume").mkdir()
    root = tmp_path / "volume" / "copies"
    settings = rooted(tmp_path, root, None if case == "bare-mountpoint" else monkeypatch)
    if case == "symlinked-parent":
        (tmp_path / "volume-link").symlink_to(tmp_path / "volume")
        settings["migration"]["copy_root"] = str(tmp_path / "volume-link" / "copies")
    if case == "writable-parent":
        (tmp_path / "volume").chmod(0o777)
    message = {"bare-mountpoint": "is on the state's filesystem",
               "symlinked-parent": "is a symlink or writable by another user",
               "writable-parent": "is a symlink or writable by another user"}[case]
    with pytest.raises(p.Refused, match=message):
        with p.database_copy(settings, "main", SHA):
            pass
    assert not root.exists() and list((tmp_path / "state").iterdir()) == []


# spec: ANYM-588
def test_a_sticky_world_writable_parent_like_tmp_is_trusted(tmp_path, monkeypatch):
    (tmp_path / "volume").mkdir()
    (tmp_path / "volume").chmod(0o1777)
    settings = rooted(tmp_path, tmp_path / "volume" / "copies", monkeypatch)
    p.trusted_parents(tmp_path / "volume" / "copies", tmp_path / "state")
    assert p.copy_roots(settings)[:1] == []  # nothing made yet, nothing recorded


# spec: ANYM-588
def test_a_recorded_root_is_tended_after_the_key_moves_halts_while_missing_and_is_forgotten_once_empty(tmp_path,
                                                                                                       monkeypatch):
    # Astra r1 on #807: copies on a root the configuration no longer names must still be released and expired.
    FakeDocker(monkeypatch)
    (tmp_path / "volume").mkdir()
    root = tmp_path / "volume" / "copies"
    settings = rooted(tmp_path, root, monkeypatch)
    root.mkdir(mode=0o700)
    p.record_root(tmp_path / "state", root)
    del settings["migration"]["copy_root"]
    left = unreleased(tmp_path / "state", stamp(1))
    moved = root / stamp(2)
    moved.mkdir(mode=0o700)
    p.write_record(moved / "owner.json", owner_record(left, moved))
    p.tend_copies(settings, locked=True)
    assert (moved / "released.json").exists() and (left / "released.json").exists()
    assert p.recorded_roots(tmp_path / "state") == [root]
    # The volume unmounted: its copies cannot be seen, so the run refuses instead of forgetting them.
    hidden = tmp_path / "volume-away"
    (tmp_path / "volume").rename(hidden)
    with pytest.raises(p.Refused, match="records is missing; mount it"):
        p.tend_copies(settings, locked=True)
    hidden.rename(tmp_path / "volume")
    p.expire_copies(tmp_path / "state", at=datetime.now(timezone.utc) + timedelta(hours=49), roots=[root])
    p.tend_copies(settings, locked=True)
    assert p.recorded_roots(tmp_path / "state") == []


# spec: ANYM-588
def test_a_copy_id_found_in_two_roots_is_stuck_and_neither_record_is_released_or_expired(tmp_path, monkeypatch):
    # Astra r1 on #807: one record must never stand for the other's resources.
    docker = FakeDocker(monkeypatch)
    (tmp_path / "volume").mkdir()
    root = tmp_path / "volume" / "copies"
    settings = rooted(tmp_path, root, monkeypatch)
    root.mkdir(mode=0o700)
    p.record_root(tmp_path / "state", root)
    name = stamp(50)
    default = unreleased(tmp_path / "state", name)
    p.write_record(default / "released.json", {"id": name})
    twin = root / name
    twin.mkdir(mode=0o700)
    p.write_record(twin / "owner.json", owner_record(default, twin))
    with pytest.raises(p.CopyStuck, match=name):
        p.tend_copies(settings, locked=True)
    assert default.exists() and twin.exists() and not (twin / "released.json").exists()
    assert [argv for argv in docker.calls if argv[:2] == ["docker", "stop"]] == []


# spec: ANYM-588
def test_the_keeper_watches_the_reserve_while_a_snapshot_query_runs(tmp_path, monkeypatch):
    # Astra r1 on #807: the snapshot holds the live database's old row versions between the dumps too.
    monkeypatch.setattr(p, "filesystem", lambda path: (1 << 30, 76 << 30))
    keeper = p.Keeper({"id": "synthetic"}, [sys.executable, "-c", "import time; time.sleep(30)"],
                      p.copy_clock() + 20, [str(tmp_path)])
    started = time.monotonic()
    try:
        with pytest.raises(p.CopyFailed, match="disk_reserve"):
            keeper.query("SELECT 1;")
    finally:
        keeper.close()
    assert time.monotonic() - started < 5


# spec: ANYM-588
@pytest.mark.parametrize("live_free_gib, copy_free_gib, same, refused", [
    (11, 30, False, False),  # another live filesystem needs only the reserve
    (9, 30, False, True),
    (11, 30, True, True),  # one filesystem: twice the database and the reserve, as before
    (30, 18, False, False),
    (30, 17, False, True)])
def test_twice_the_database_is_needed_only_where_the_copy_is_written(tmp_path, monkeypatch, live_free_gib, copy_free_gib,
                                                                       same, refused):
    gib, copy_dir, live = 1 << 30, tmp_path / "copy", tmp_path / "live"
    free = {str(copy_dir): copy_free_gib * gib, str(live): live_free_gib * gib}
    monkeypatch.setattr(p, "filesystem", lambda path: (free[str(path)], 76 * gib))
    real = os.stat
    devices = {str(copy_dir): 1, str(live): 1 if same else 2}
    monkeypatch.setattr(p.os, "stat", lambda path, *args, **kwargs: os.stat_result(
        (0, 0, devices[str(path)], 0, 0, 0, 0, 0, 0, 0)) if str(path) in devices else real(path, *args, **kwargs))
    copy, paths = {"id": "synthetic"}, [str(copy_dir), str(live)]
    if refused:
        with pytest.raises(p.CopyFailed, match="disk_reserve"):
            p.copy_room(copy, paths, 4 * gib)
    else:
        p.copy_room(copy, paths, 4 * gib)


# spec: ANYM-588
def test_a_planted_symlink_is_never_followed_or_removed_through(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("synthetic")
    (tmp_path / "state").mkdir(mode=0o700)
    root = p.copies_root(tmp_path / "state", create=True)
    planted = root / stamp(60)
    planted.symlink_to(target)
    assert p.expire_copies(tmp_path / "state") == [] and p.reconcile_copies(tmp_path / "state") == ([], [])
    assert (target / "keep").exists()
    with pytest.raises(FileExistsError):
        p.new_file(planted)
    other = tmp_path / "other"
    other.mkdir()
    (other / p.COPIES).symlink_to(target)
    with pytest.raises(p.Refused, match="private operator-owned directory"):
        p.copies_root(other)


# spec: ANYM-588
def test_the_moved_copy_code_calls_the_production_names_a_test_patches(tmp_path, monkeypatch):
    # W5-1c: database copies live in scripts/release_copies.py; `production.device` patched is the one it calls.
    seen = []
    monkeypatch.setattr(p, "device", lambda path: seen.append(path) or 1)
    (tmp_path / "state").mkdir(mode=0o700)
    (tmp_path / "volume").mkdir()
    with pytest.raises(p.Refused, match="on the state's filesystem"):
        p.copies_root(tmp_path / "state", root=tmp_path / "volume" / "copies")
    assert seen == [tmp_path / "volume", tmp_path / "state"]
    assert p.copies_root.__globals__["__file__"] == str(ROOT / "scripts" / "release_copies.py")

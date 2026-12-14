"""Online recovery must preserve the boundary between the two Telegram queues."""
from contextlib import closing
import subprocess

from telethon import types
from telethon.sessions import SQLiteSession

from messaging_service import backup
from messaging_service.archive import Archive
from messaging_service.collector_state import session_lock
from messaging_service.recovery_state import materialize_recovery
from messaging_service.store import Store
from services.telegram_holder.journal import Journal
from test_backup_calendar import calendar_db as calendar_db
from test_backup_calendar import docker_tool, pg_tools
from test_recovery import recovery_fixture
from test_telegram_update_journal import NOW, message, policy


# spec: ANYM-939, ANYM-1009
def test_online_backup_during_reader_handoff_restores_only_unacknowledged_updates(
        seeded, calendar_db, tmp_path, monkeypatch):
    source, *_ = seeded
    container = pg_tools()
    config = recovery_fixture(source, tmp_path)
    session = tmp_path / 'session/example.session'
    session.unlink()  # Replace the fixture bytes with a local Telethon database.
    spool = tmp_path / 'spool/pending.json'
    snapshot = tmp_path / 'snapshot'
    export = backup.export_snapshot
    attempts = []
    with session_lock(session), closing(SQLiteSession(str(session))) as tg:
        Archive(source).acquire('recovery-fixture', 'reader', 60)
        journal = Journal(session.parent)

        def append(pts):
            journal.append(message(17, pts), [types.User(17, first_name='Test')], [], policy())
            tg.set_update_state(0, types.updates.State(pts, 7, NOW, 4, 0))
            tg.save()

        def handoff(connection):
            cut = export(connection)
            attempts.append(cut['id'])
            if len(attempts) == 1:
                spool.write_text('{"pts":11}')
                journal.ack(1)
                append(12)
                journal.append(types.UpdatePhoneCallSignalingData(12, b'fixture'), [], [], policy())
            return cut

        def after_capture():
            spool.write_text('{"pts":12}')
            journal.ack(2)
            journal.ack(3)
            append(13)

        append(11)
        monkeypatch.setattr(backup, 'export_snapshot', handoff)
        backup.create_snapshot(source, snapshot, docker_tool(container, source.pool.conninfo, 'pg_dump'),
                               config, online_sqlite=True, captured_callback=after_capture)
        assert len(attempts) == 2
        assert tg.get_update_state(0).pts == 13 and journal.read()['seq'] == 4

    # Reuse the isolated PostgreSQL fixture with an empty target.
    dsn = calendar_db(schema=None)
    with (snapshot / 'database.dump').open('rb') as dump:
        subprocess.run([*docker_tool(container, dsn, 'pg_restore'), '--exit-on-error', '--no-owner', '--no-acl'],
                       stdin=dump, check=True)
    with closing(Store(dsn, snapshot / 'files', 'http://testserver')) as restored:
        assert backup.verify_snapshot(restored, snapshot)['status'] == 'verified'
        backup.quarantine_restore(restored)
    root = tmp_path / 'quarantine'
    assert materialize_recovery(snapshot, root)['activated'] is False
    directory = root / 'telegram-session/root'
    with closing(SQLiteSession(str(directory / 'example.session'))) as restored_session:
        assert restored_session.get_update_state(0).pts == 12
    assert (root / 'telegram-spool/root/pending.json').read_text() == '{"pts":11}'
    recovered = Journal(directory)
    assert (recovered.acked, recovered.tail) == (1, 3)
    record = Journal.decode(recovered.read())
    assert record.pts == 12 and record._entities[17].first_name == 'Test'
    recovered.ack(2)
    replacement = Journal(directory)
    assert Journal.decode(replacement.read()).data == b'fixture'
    replacement.ack(3)
    assert Journal(directory).read() is None

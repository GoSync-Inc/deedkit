"""A new Telegram reader cannot attach during an account-wide wait, even on rollback."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from messaging_service.telegram_governor import RequestGovernor
from scripts import production as p
from test_collectors import worker as worker
from test_production import Deployer, NEWEST, waiting_apply
from test_production import no_host_state as no_host_state, no_apply_settle as no_apply_settle


def pair(account='tg-collector'):
    project = {'name': 'fixture', 'services': {'reader': 'runtime', 'holder': 'telegram-holder'},
               'sessions': {'holder': {'collector': 'reader'}}}
    settings = {'projects': [project], 'migration': {'databases': {'messaging': {
        'container': 'fixture', 'owner': 'probe_owner', 'database': 'messaging_probe_test'}}}}
    receipt = {'projects': [{'name': 'fixture', 'kept': {'holder': True}}]}
    docs = {'fixture': {'services': {'holder': {'command': ['python', '-m', 'telegram_session_holder',
                                                            '--account', account]}}}}
    return settings, receipt, docs


# spec: ANYM-938
def test_release_keeps_the_receiving_reader_while_a_new_reader_cannot_attach(worker, monkeypatch):
    reader, store, _ = worker
    reader.state.defer(9928)
    slept = []

    async def pause(delay):
        slept.append(delay)
        raise TimeoutError

    reader.provider.governor = RequestGovernor(reader.state, sleep=pause)
    reader.provider.holder = AsyncMock()
    reader.provider.connect = AsyncMock()
    with pytest.raises(TimeoutError):
        asyncio.run(reader.connect_provider())
    reader.provider.connect.assert_not_awaited()
    assert slept == [30] and reader.state.cooldown_remaining() > p.HOLDER_ATTACH_S

    def probe(source, step, sql):
        assert 'READ ONLY' in sql and reader.account not in sql
        with store.pool.connection() as c:
            with c.cursor() as cur:
                cur.execute(sql)
                while cur.description is None:
                    assert cur.nextset()
                return [str(next(iter(row.values()))) for row in cur.fetchall()]

    monkeypatch.setattr(p, 'live_lines', probe)
    with pytest.raises(p.TelegramWait, match='cooldown'):
        p.check_telegram_wait(*pair())
    assert reader.state.cooldown_remaining() > p.HOLDER_ATTACH_S
    with store.pool.connection() as c:
        c.execute("UPDATE collector_health SET cooldown_until=now()-interval '1 s' WHERE account=%s", (reader.account,))
    p.check_telegram_wait(*pair())


# spec: ANYM-896
def test_telegram_probe_ignores_unchanged_readers_and_rejects_an_unreadable_wait(monkeypatch):
    settings, receipt, docs = pair()
    monkeypatch.setattr(p, 'live_lines', lambda *_: pytest.fail('unexpected query'))
    receipt['projects'][0]['kept']['reader'] = True
    p.check_telegram_wait(settings, receipt, docs)
    receipt['projects'][0]['kept'].clear()
    settings['projects'][0]['services']['holder'] = 'whatsapp-holder'
    p.check_telegram_wait(settings, receipt, docs)
    settings['projects'][0]['services']['holder'] = 'telegram-holder'
    def unavailable(*args):
        raise p.MigrationRefused('database unavailable')

    monkeypatch.setattr(p, 'live_lines', unavailable)
    with pytest.raises(p.Refused, match='could not check the Telegram'):
        p.check_telegram_wait(settings, receipt, docs)
    for bad in ([], [''], ['not a delay'], ['0', '1']):
        monkeypatch.setattr(p, 'live_lines', lambda *_: bad)
        with pytest.raises(p.Refused, match='Telegram'):
            p.check_telegram_wait(settings, receipt, docs)


# spec: ANYM-407
def test_deploy_waits_before_the_first_stop_without_failing_rollback_or_spending_call_waits(tmp_path, monkeypatch):
    host = Deployer(tmp_path, monkeypatch)
    waiting_apply(host, monkeypatch, [p.TelegramWait('Telegram cooldown')])
    result = host.deploy()
    assert result['status'] == 'waiting' and 'Telegram cooldown' in result['reason']
    assert host.paused() is None and 'call_waits' not in result
    assert not (host.state / NEWEST / 'attempted.json').exists()
    assert host.deploy()['status'] == 'deployed'


# spec: ANYM-896
def test_telegram_wait_is_checked_before_any_project_stops(tmp_path, monkeypatch):
    from pathlib import Path
    from test_production import SHA, fixture
    settings, calls, _ = fixture(tmp_path, monkeypatch)
    p.prepare(settings, SHA)
    calls.clear()

    def blocked(*args):
        raise p.Refused('fixture Telegram cooldown')

    monkeypatch.setattr(p, 'check_telegram_wait', blocked, raising=False)
    with pytest.raises(p.Refused, match='fixture Telegram cooldown'):
        p.apply(settings, SHA)
    assert not (Path(settings['state_directory']) / SHA / 'attempted.json').exists()
    assert not any('stop' in cmd or 'up' in cmd for cmd in calls)

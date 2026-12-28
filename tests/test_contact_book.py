"""The stored Telegram contact list (ANYM-673): one background read, agents answered from the database. Synthetic data
on the isolated test database; no provider is ever reached."""
import asyncio
import time

import pytest

from messaging_service.archive import Archive
from messaging_service.blobs import BlobWriter
from messaging_service.collector_state import CaptureSpool, CollectorState
from messaging_service.commands import CommandRejected, CommandWorker
from messaging_service.telegram_collector import TelegramCollector
from messaging_service.telegram_contacts import STORED_READS
from messaging_service.telegram_governor import ProviderRateLimited
from messaging_service.telegram_operations import execute

ACCOUNT = 'tg-book'


def person(user, first='Synthetic', last=None, username=None, phone=None):
    return {'id': user, 'first_name': first, 'last_name': last, 'username': username, 'phone': phone, 'is_bot': False}


class Provider:
    """Telegram's answer, or its refusal, to the one background read; every operation runs without a client."""

    def __init__(self, *people, wait=None):
        self.people, self.wait, self.reads = list(people), wait, 0

    async def contact_book(self):
        self.reads += 1
        if self.wait:
            raise ProviderRateLimited(self.wait)
        return self.people

    async def execute_operation(self, job):
        if job['operation'] == 'add_contact':
            return {'outcome': 'confirmed', 'data': {'user_id': '300'}}
        if job['operation'] == 'delete_contact':
            return {'outcome': 'accepted', 'data': {}}
        return await execute(None, job)  # any Telegram request would fail on the missing client


@pytest.fixture
def book(seeded, tmp_path):
    store, _, _ = seeded
    archive = Archive(store)
    archive.register(ACCOUNT, 'telegram', 'Synthetic Telegram contacts', discover=True)
    worker = TelegramCollector(archive, ACCOUNT, Provider(person('100', 'Анна', 'Ким', 'anna_k', '10000000001'),
        person('200', 'Фёдор')), CaptureSpool(tmp_path / 'book', reserve_bytes=0),
        writer=BlobWriter(store.files, reserve_bytes=0), owner='fixture-owner')
    worker.state = CollectorState(archive, ACCOUNT, ('fixture-owner', archive.acquire(ACCOUNT, 'fixture-owner')))
    worker.policy = worker.state.policy()
    return worker, store


def ask(worker, operation='list_contacts', **parameters):
    return asyncio.run(worker.execute_operation({'operation': operation, 'parameters': parameters,
        'provider_chat': '', 'expires_at': time.time() + 60}))['data']


def shift(store, seconds):
    with store.pool.connection() as c:
        c.execute("""UPDATE collector_health SET operations=jsonb_set(operations,'{contact_book_next}',
            to_jsonb((operations->>'contact_book_next')::timestamptz-%s*interval '1 second')) WHERE account=%s""", (seconds, ACCOUNT))


# spec: ANYM-673
def test_a_burst_of_agent_reads_is_answered_from_the_database_after_one_background_read(book):
    worker, _ = book
    with pytest.raises(CommandRejected, match='contacts_not_synced'):
        ask(worker)
    for _ in range(3):
        asyncio.run(worker.contact_book_pass())
    for _ in range(13):
        assert [r['id'] for r in ask(worker)['contacts']] == ['100', '200']
    found = ask(worker, 'get_contact', user_id='100')
    assert found['contact'] == person('100', 'Анна', 'Ким', 'anna_k', '10000000001') and found['as_of']
    assert [r['id'] for r in ask(worker, query='anna')['contacts']] == ['100']
    assert worker.provider.reads == 1


# spec: ANYM-673
def test_a_refresh_replaces_the_list_and_keeps_only_allowed_chats(book):
    worker, store = book
    asyncio.run(worker.contact_book_pass())
    worker.provider.people = [person('200', 'Фёдор', 'Новый'), person('400', 'Скрытый')]
    worker.policy = {**worker.policy, 'exclude_chats': ['400']}
    asyncio.run(worker.contact_book_pass())
    assert worker.provider.reads == 1  # not due yet
    shift(store, 6 * 3600)
    asyncio.run(worker.contact_book_pass())
    assert [(r['id'], r['last_name']) for r in ask(worker)['contacts']] == [('200', 'Новый')]


# spec: ANYM-673
def test_a_long_wait_keeps_the_stored_list_and_puts_off_only_the_next_refresh(book):
    worker, store = book
    asyncio.run(worker.contact_book_pass())
    shift(store, 6 * 3600)
    worker.provider.wait = 9928
    with pytest.raises(ProviderRateLimited):
        asyncio.run(worker.contact_book_pass())
    shift(store, 9000)
    asyncio.run(worker.contact_book_pass())
    assert worker.provider.reads == 2  # Telegram's wait is not over
    assert ask(worker)['reported_count'] == 2 and worker.state.cooldown_remaining() == 0
    shift(store, 928)
    worker.provider.wait = None
    asyncio.run(worker.contact_book_pass())
    assert worker.provider.reads == 3


# spec: ANYM-673
def test_a_contact_changed_through_deedkit_shows_at_once(book):
    worker, _ = book
    asyncio.run(worker.contact_book_pass())
    ask(worker, 'add_contact', phone='10000000003', first_name='Борис')
    ask(worker, 'delete_contact', user_id='200')
    assert [(r['id'], r['first_name']) for r in ask(worker)['contacts']] == [('100', 'Анна'), ('300', 'Борис')]
    assert worker.provider.reads == 1


# spec: ANYM-673
def test_an_account_wait_leaves_only_stored_reads_to_the_command_worker(book, monkeypatch):
    worker, _ = book
    worker.state.defer(600)
    asked = []
    commands = CommandWorker(worker.state, worker.execute_operation, None, STORED_READS)
    monkeypatch.setattr(commands, 'claim', lambda only=None: asked.append(only))
    asyncio.run(commands.once())
    assert asked == [['list_contacts', 'get_contact', 'list_birthdays']]
    assert CommandWorker(worker.state, worker.execute_operation).claim(asked[0]) is None  # the filtered query runs
    asyncio.run(CommandWorker(worker.state, worker.execute_operation).once())

"""The account's contact list in our database (ANYM-673): the collector refreshes it, agents only read it.

Telegram limits the whole-list request hard: 13 agent reads within 75 seconds earned a wait of 2 h 45 min. So one
background pass reads `contacts.getContacts` every 6 hours and replaces the account's `contact_book` rows;
`list_contacts` and `get_contact` are answered from them, also while Telegram makes the account wait. A FloodWait on
the read stops only the next refresh. Logs carry counts only.
"""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
import json
import logging

from .telegram_governor import ProviderRateLimited

EVERY, RETRY, CHECK = 6 * 3600, 1800, 60
READ_TIMEOUT = 60
STORED_READS = ('list_contacts', 'get_contact', 'list_birthdays')  # answered from the database, no provider request
COLUMNS = ('provider_user', 'first_name', 'last_name', 'username', 'phone', 'is_bot')
log = logging.getLogger(__name__)


def book_rows(response):
    """The provider's contacts as whitelisted `profile` fields, without the other users the answer mentions."""
    from telethon import types
    from .telegram_operations import profile
    ids = {u.user_id for u in getattr(response, 'contacts', [])}
    return [profile(u) for u in getattr(response, 'users', []) if isinstance(u, types.User) and u.id in ids]


class ContactBookProvider:
    async def contact_book(self):
        from telethon import functions

        async def read():
            async with asyncio.timeout(READ_TIMEOUT):
                return await self.client(functions.contacts.GetContactsRequest(0))
        governor = getattr(self, 'governor', None)
        # The 'contacts' scope: a FloodWait here never pauses the account.
        return book_rows(await (governor.scoped_call(read, 'telegram_contacts', 'contacts') if governor else read()))


class ContactBookCollector:
    """TelegramCollector's contact pass and its stored reads."""

    async def contact_book_loop(self):
        """Never ends the collector: a failed pass is logged by class and the stored list stays."""
        while not self.stopping.is_set():
            try:
                await self.contact_book_pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                with suppress(Exception):
                    log.warning('contact_book_failed: %s', type(exc).__name__)
            with suppress(TimeoutError):
                async with asyncio.timeout(CHECK):
                    await self.stopping.wait()

    async def contact_book_pass(self):
        if not await asyncio.to_thread(self.contact_book_claim):
            return False
        try:
            found = await self.provider.contact_book()
        except Exception as exc:
            wait = max(RETRY, exc.seconds) if isinstance(exc, ProviderRateLimited) else RETRY
            await asyncio.to_thread(self.contact_book_defer, wait)
            raise
        await asyncio.to_thread(self.contact_book_write, found)
        print(json.dumps({'event': 'telegram_contact_book', 'contacts': len(found)}), flush=True)
        return True

    def contact_book_claim(self):
        """Reserve the next read before the request, so neither a failure nor a restart repeats it at once."""
        st = self.state
        with st.archive.store.pool.connection() as c:
            row = st._operations(c)
            value, now = row['operations'], row['observed']
            due = value.get('contact_book_next')
            if due is not None and now < datetime.fromisoformat(due):
                return False
            value['contact_book_next'] = (now + timedelta(seconds=EVERY)).isoformat()
            st._save_operations(c, value)
            return True

    def contact_book_defer(self, seconds):
        st = self.state
        with st.archive.store.pool.connection() as c:
            row = st._operations(c)
            st._save_operations(c, {**row['operations'],
                'contact_book_next': (row['observed'] + timedelta(seconds=seconds)).isoformat()})

    def contact_book_write(self, found):
        """Replace the account's list with one complete answer (only chats the collection policy allows)."""
        st = self.state
        rows = {r['id']: (st.account, r['id'], *(r[k] for k in COLUMNS[1:])) for r in found if st.allows(self.policy, r['id'])}
        with st.archive.store.pool.connection() as c:
            row = st._operations(c)  # the lease fence, and the account's health row locked for the whole replace
            c.execute('DELETE FROM contact_book WHERE account=%s', (st.account,))
            with c.cursor() as cur:
                cur.executemany('INSERT INTO contact_book(account,provider_user,first_name,last_name,username,phone,is_bot)'
                    ' VALUES(%s,%s,%s,%s,%s,%s,%s)', list(rows.values()))
            st._save_operations(c, {**row['operations'], 'contact_book_at': row['observed'].isoformat()})

    def stored_contacts(self):
        """The job's `_contacts`: the stored list and the time Telegram gave it, from one snapshot."""
        from .commands import CommandRejected
        st = self.state
        with st.archive.store.pool.connection() as c:
            # FOR SHARE waits for a refresh in progress, so rows and time belong together.
            row = c.execute("SELECT operations->>'contact_book_at' AS at FROM collector_health WHERE account=%s FOR SHARE",
                (st.account,)).fetchone()
            if not row or not row['at']:
                raise CommandRejected('contacts_not_synced')
            rows = c.execute('SELECT provider_user AS id,first_name,last_name,username,phone,is_bot FROM contact_book'
                ' WHERE account=%s ORDER BY lower(concat_ws(\' \',first_name,last_name)),provider_user', (st.account,)).fetchall()
        return {'as_of': row['at'], 'rows': rows}

    async def contact_changed(self, job, answer):
        """After Telegram confirmed an added or deleted contact, show it in the stored list at once. The change itself
        is done: a failure here only leaves the list to the next refresh."""
        parameters = job.get('parameters') or {}
        data = answer.get('data') if isinstance(answer, dict) else None
        user = parameters.get('user_id') if job['operation'] == 'delete_contact' else (data or {}).get('user_id')
        if not user or (data or {}).get('outcome', answer.get('outcome')) not in ('confirmed', 'accepted'):
            return

        def write():
            st = self.state
            with st.archive.store.pool.connection() as c:
                st.archive.fence(c, st.account, st.lease)
                if job['operation'] == 'delete_contact':
                    c.execute('DELETE FROM contact_book WHERE account=%s AND provider_user=%s', (st.account, str(user)))
                elif st.allows(self.policy, str(user)):
                    c.execute('''INSERT INTO contact_book(account,provider_user,first_name,last_name,phone)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT(account,provider_user) DO UPDATE SET first_name=excluded.first_name,
                        last_name=excluded.last_name,phone=excluded.phone''', (st.account, str(user),
                        parameters.get('first_name'), parameters.get('last_name') or None, parameters.get('phone')))
        try:
            await asyncio.to_thread(write)
        except Exception as exc:
            log.warning('contact_book_change_failed: %s', type(exc).__name__)

"""New personal installs use the same permission and account boundaries as the operator."""
import json
import subprocess
import sys
from pathlib import Path

from messaging_service.messenger_operations import OPT_IN_AS, operation_manifest
from messaging_service.policy import MAINTAINER_PERMISSIONS, PERMISSIONS

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/personal_access.py'


# spec: ANYM-1015
def test_owner_install_scopes_and_opt_ins_match_both_supported_providers():
    def read(field, *options):
        return subprocess.check_output([sys.executable, str(SCRIPT), field, *options], text=True).strip()

    owner = json.loads(read('profile'))
    permissions = set(read('messaging').split())
    assert permissions == PERMISSIONS - MAINTAINER_PERMISSIONS - {'webview-open'}
    assert owner['grants'] == {'messaging': sorted(permissions)}
    assert set(read('messaging', '--mode', 'reader').split()) == {'read', 'download'}
    assert read('calendar', '--mode', 'reader') == 'agenda:read,availability:read'
    assert 'event:delete' in read('calendar').split(',')
    for platform, provider in [('telegram', None), ('whatsapp', 'whatsmeow')]:
        operations = {row['operation'] for row in operation_manifest(platform, provider=provider) if row['supported']}
        assert set(read(platform).split()) == {OPT_IN_AS.get(op, op) for op in operations}
        assert read(platform, '--mode', 'reader') == ''


# spec: ANYM-1015
def test_installed_owner_can_manage_groups_on_both_synthetic_accounts(seeded):
    from messaging_service.archive import Archive

    from scripts.personal_access import OPERATIONS, OWNER

    store, _, _ = seeded
    archive = Archive(store)
    accounts = {'owner-tg': 'telegram', 'owner-wa': 'whatsapp'}
    for account, platform in accounts.items():
        archive.register(account, platform, 'Synthetic', discover=True)
    with store.pool.connection() as c:
        c.execute("""INSERT INTO collector_health(account,operations) VALUES
            ('owner-wa','{"provider":{"name":"whatsmeow","contract_version":1}}')""")
    key = store.issue_key('owner-test', list(accounts), new_principal=True, permissions=OWNER['messaging'])
    for account, platform in accounts.items():
        store.set_messenger_operations(account, OPERATIONS[platform])
        archive.set_sending(account, True)
        items = store.list_messenger_operations(key, account)['items']
        assert all(item['available'] for item in items)
        assert 'set_group_info_admins_only' in {item['operation'] for item in items}

"""One verified Android wake binding can be routed through the installed gateway policy."""
import json
import os

import pytest

from scripts import deedkit_admin, seamless_release
from tests.deedkit_admin_fakes import Site, private


@pytest.fixture
def site(tmp_path, monkeypatch):
    mask = os.umask(0o077)
    try:
        yield Site(tmp_path, monkeypatch, deedkit_admin, seamless_release)
    finally:
        os.umask(mask)


# spec: ANYM-997
def test_operator_can_enable_one_verified_android_route_and_restore_the_old_policy(site, capsys):
    policy = site.policy()
    principal = next(p for p in policy['principals'] if p['id'] == 'src')
    principal['credentials']['android'] = principal['credentials']['calendar']
    private(site.gw / 'policy.json', policy)
    endpoint = '00000000-0000-4000-8000-000000000003'
    blockers = ['state_paused']

    def operator(service, args, data):
        if args[0] == 'android-wake-binding-info':
            assert service == 'messaging' and args[-2:] == ['--device', 'phone']
            return {'found': True, 'activation_blockers': list(blockers),
                    'binding': dict(principal=args[2], key_id=args[4], device_id='phone', owner_id='owner',
                                    source_id='source', auth_epoch=7, generation=3, endpoint_id=endpoint),
                    'endpoint': dict(endpoint_id=endpoint, version=2)}
        return site.operator(service, args, data)

    args = ['android-wake-route', 'enable', 'src', '--device', 'phone', '--endpoint', endpoint,
            '--endpoint-version', '2', '--generation', '3', '--revision', str(policy['revision'])]
    assert site.main(*args, run=operator) != 0 and site.policy() == policy
    capsys.readouterr()
    blockers.clear()
    assert site.main(*args, run=operator) == 0
    op = json.loads(capsys.readouterr().out)['operation']
    expected = dict(principal_id='src', owner_id='owner', device_id='phone', source_id='source', auth_epoch=7, enabled=True)
    assert site.policy() == policy | {'revision': policy['revision'] + 1, 'android_wakes': [expected]}
    assert site.main(*args, run=operator) != 0  # stale revision cannot alter a later policy
    capsys.readouterr()
    applied = site.policy()
    changed = applied | {'revision': applied['revision'] + 1}
    private(site.gw / 'policy.json', changed)
    assert site.main('undo', op) != 0
    assert site.policy() == changed
    private(site.gw / 'policy.json', applied)
    capsys.readouterr()
    assert site.main('undo', op) == 0
    assert site.policy() == policy | {'revision': policy['revision'] + 2}


# spec: ANYM-997
def test_wake_route_respects_the_existing_deploy_pause(site, capsys):
    before = site.policy()
    site.tool.PAUSE.write_text('migration_by_hand')
    code = site.main('android-wake-route', 'enable', 'src', '--device', 'phone',
                     '--endpoint', '00000000-0000-4000-8000-000000000003', '--endpoint-version', '1',
                     '--generation', '3', '--revision', str(before['revision']))
    assert code != 0 and 'deploys are paused' in capsys.readouterr().err
    assert site.policy() == before

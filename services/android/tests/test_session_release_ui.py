"""Releasing a phone session stops that phone's UI automation helper (DK-106)."""
from test_device_service import post, service, session  # noqa: F401 - `service` is the shared fixture
from deedkit_android.config import Refused


class FakeUi:
    def __init__(self, fail=False):
        self.closed, self.fail = [], fail

    async def close(self, device=None):
        self.closed.append(device)
        if self.fail:
            raise Refused('uiautomator_cleanup_required', 503)

    async def ensure_fenced_process_stopped(self, device):
        pass


# spec: ANYM-953
def test_release_stops_the_ui_helper_so_other_screen_readers_are_not_blocked(service):  # noqa: F811
    devices = service[0].app.state.devices
    devices.ui = FakeUi()
    token = session(service)
    released = post(service, 'session', {'device_id': 'home', 'action': 'release', 'session_id': token})
    assert released.status_code == 200 and released.json()['released'] is True
    assert devices.ui.closed == ['home']
    # A refused release (wrong token) never touches the helper.
    other = session(service)
    assert post(service, 'session', {'device_id': 'home', 'action': 'release', 'session_id': 'wrong'}).status_code == 409
    assert devices.ui.closed == ['home']
    # A helper that cannot be stopped now still releases the phone; the next phone operation fences it first.
    devices.ui = FakeUi(fail=True)
    released = post(service, 'session', {'device_id': 'home', 'action': 'release', 'session_id': other})
    assert released.status_code == 200 and released.json()['ui_helper'] == 'cleanup_pending'
    assert devices.ui.closed == ['home']
    devices.ui = None  # app shutdown closes the helper again

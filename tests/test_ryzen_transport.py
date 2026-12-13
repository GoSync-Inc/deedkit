import httpx
import pytest

from messaging_service import enrichment_providers as providers
from messaging_service import inference_confinement

URL = 'unix:///run/deedkit-audio/audio.sock'


def profile():
    return dict(provider='deedkit_inference', local_inference=True, model='audio-default',
                api_key_file=providers.RYZEN_AUDIO_KEY, base_url=URL)


# spec: ANYM-1010
def test_ryzen_audio_route_is_unix_only_and_never_overrides_mini_or_dns(tmp_path):
    raw = profile()
    p = providers.validate_profile(raw, 'audio')
    for invalid in [URL + '.other', 'unix:///run/docker.sock', URL + '?url=x', 'http://localhost/v1']:
        with pytest.raises(ValueError):
            providers.validate_profile(dict(raw, base_url=invalid, api_key_file='/test/mini'), 'audio')
    with pytest.raises(ValueError):
        providers.validate_profile(dict(raw, model='vision-default'), 'image')
    mini = providers.validate_profile(dict(raw, base_url='https://mini.test.ts.net/v1', api_key_file='/test/mini', model='vision-default'), 'image')
    cfg = {'profiles': {'audio': p, 'image': mini}}
    assert inference_confinement.mini_hosts(cfg) == ['mini.test.ts.net']
    assert inference_confinement.required({'profiles': {'audio': p}})


# spec: ANYM-1010
@pytest.mark.parametrize('failure', ['missing', 'overload', 'timeout', 'broken'])
def test_ryzen_defers_without_trying_any_other_target(failure, tmp_path, monkeypatch):
    monkeypatch.setattr(providers, 'RYZEN_AUDIO_KEY', str(tmp_path / 'test.key'))
    p = providers.validate_profile(profile(), 'audio')
    file = tmp_path / 'sample.ogg'
    file.write_bytes(b'OggS fake only')
    key = tmp_path / 'test.key'
    key.write_text('synthetic')
    key.chmod(0o600)
    monkeypatch.setattr(providers, 'audio_probe', lambda *_: (5.0, 'opus', 'ogg'))
    targets = []

    def request(req):
        assert req.url.path == '/v1/audio/transcriptions'
        assert req.headers['Authorization'] == 'Bearer synthetic'
        targets.append(req.url.host)
        if failure == 'missing':
            raise httpx.ConnectError('missing')
        if failure == 'timeout':
            raise httpx.ReadTimeout('timeout')
        if failure == 'broken':
            raise httpx.RemoteProtocolError('disconnect')
        return httpx.Response(503, headers={'Retry-After': '10'})

    def transport(**kwargs):
        assert kwargs['uds'] == URL.removeprefix('unix://')
        return httpx.MockTransport(request)

    monkeypatch.setattr(httpx, 'HTTPTransport', transport)
    with pytest.raises(providers.ModelBackpressure):
        providers.infer_audio(p, file, 'audio/ogg')
    assert targets == ['localhost']


# spec: ANYM-1010
def test_ryzen_and_mini_credentials_cannot_be_crossed(tmp_path):
    raw = profile()
    with pytest.raises(ValueError, match='dedicated_audio_key_required'):
        providers.validate_profile(dict(raw, api_key_file='/run/secrets/inference/inference.key'), 'audio')
    with pytest.raises(ValueError, match='dedicated_audio_key_required'):
        providers.validate_profile(dict(raw, base_url='https://mini.test.ts.net/v1',
                                        api_key_file='/run/secrets/inference/ryzen.key'), 'audio')


# spec: ANYM-1010
def test_socket_reconnect_keeps_worker_inputs_hashable(tmp_path, monkeypatch):
    import socket
    from pathlib import Path

    import yaml

    from scripts.production import host_inputs

    root = Path(__file__).resolve().parents[1] / 'deploy'
    overlay = yaml.safe_load((root / 'compose.ryzen-audio.yaml').read_text())
    worker = overlay['services']['enricher-mini']
    mount, = worker['volumes']
    assert mount['type'] == 'bind' and mount['source'] == './private/ryzen-audio'
    assert mount['bind']['create_host_path'] is False
    assert mount['target'] + '/audio.sock' == providers.RYZEN_AUDIO_SOCKET
    assert not providers.RYZEN_AUDIO_KEY.startswith(mount['target'] + '/')
    mount['source'] = str(tmp_path)
    before = host_inputs(overlay, 'enricher-mini')
    with socket.socket(socket.AF_UNIX) as link:
        monkeypatch.chdir(tmp_path)
        link.bind('audio.sock')
        assert host_inputs(overlay, 'enricher-mini') == before

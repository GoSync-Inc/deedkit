"""Synthetic BB image round trips with no phone, sender, or external service."""
import base64
import hashlib
import io
import json
from pathlib import Path
import uuid

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from deedkit_android.app import create_app
from test_bb_conversation_http import backend, post, TARGET  # noqa: F401


def picture(fmt='PNG', color='red'):
    stream = io.BytesIO()
    Image.new('RGB', (4, 3), color=color).save(stream, fmt)
    return stream.getvalue()


# spec: ANYM-1008
@pytest.mark.parametrize('fmt', ['PNG', 'JPEG'])
def test_task_image_is_attached_once_and_never_used_as_message_text(backend, monkeypatch, fmt):  # noqa: F811
    from deedkit_android import bb_conversation
    config, bb = backend
    image = picture(fmt)
    inputs = []

    def check(target, args, text=None):
        if args[1] == 'tell':
            path = Path(args[args.index('--image') + 1])
            assert path.is_absolute() and path.read_bytes() == image
            assert not path.stat().st_mode & 0o077
            inputs.append((args[2], text, path))
        return bb(target, args, text)

    monkeypatch.setattr(bb_conversation, 'run_cli', check)
    args = dict(text='Compare this photo', request_id=str(uuid.uuid4()), image_base64=base64.b64encode(image).decode())
    with TestClient(create_app(config)) as client:
        sent = post(client, 'message', **args)
        assert sent.status_code == 200 and sent.json()['delivery'] == 'sent'
        assert sent.json()['image_sha256'] == hashlib.sha256(image).hexdigest()
        assert post(client, 'message', **args).json() == sent.json()
        assert post(client, 'message', **dict(args, image_base64=base64.b64encode(picture(color='blue')).decode())).json()['error'] == 'request_id_conflict'
        assert post(client, 'message', **dict(args, image_base64=None)).json()['error'] == 'request_id_conflict'
        assert post(client, 'status', image_base64=args['image_base64']).status_code == 422
        assert post(client, 'message', **dict(args, image_base64='YWJj')).status_code == 422
        assert post(client, 'message', **dict(args, image_base64='!')).status_code == 422
        assert post(client, 'message', **dict(args, image_base64='A'*5592410)).status_code == 422
    (thread, text, path), = inputs
    assert thread == TARGET['thread_id'] and text == args['text'] and not path.exists()
    assert all(args['image_base64'].encode() not in p.read_bytes() for p in config.parent.rglob('*.json'))


# spec: ANYM-1008
def test_only_explicit_private_shares_are_fetchable_in_the_same_conversation(backend, monkeypatch):  # noqa: F811
    from deedkit_android import bb_images
    config, bb = backend
    raw = picture()
    monkeypatch.setenv('BB_THREAD_ID', 'other')
    with pytest.raises(ValueError):
        bb_images.publish(config, raw)
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    ref = bb_images.publish(config, raw)
    with TestClient(create_app(config)) as client:
        result = post(client, 'image', image_id=ref)
        assert result.status_code == 200
        assert base64.b64decode(result.json()['image']['data']) == raw
        assert post(client, 'image', image_id=ref, key='two').status_code == 404
        assert post(client, 'image', image_id='../config.json').status_code == 422
        assert post(client, 'image', image_id='0'*64).status_code == 404
        value = json.loads(config.read_text())
        config.write_text(json.dumps(value | {'bb_conversation': TARGET | {'thread_id': 'other'}}))
        assert post(client, 'image', image_id=ref).status_code == 404
        config.write_text(json.dumps(value))
        monkeypatch.setattr(bb_images, 'TTL', -1)
        assert post(client, 'image', image_id=ref).status_code == 404
    assert not bb.calls


# spec: ANYM-1008
def test_gallery_import_uses_only_bound_serial_and_reports_indexing_separately(backend, monkeypatch):  # noqa: F811
    from deedkit_android import bb_images
    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    image = picture('JPEG')
    calls = []

    def adb(args, **kwargs):
        assert args[:3] == ['/synthetic/forbidden-adb', '-s', 'synthetic']
        calls.append(args[3:])
        if args[3] == 'push':
            assert Path(args[4]).read_bytes() == image
            assert args[5].startswith('/sdcard/Pictures/DeedKit/') and args[5].endswith('.jpg')
        if 'query' in args:
            return b'Row: 0 _id=12'
        return b''

    monkeypatch.setattr('subprocess.check_output', adb)
    receipt = bb_images.gallery(config, image)
    assert receipt['indexed'] and receipt['sha256'] == hashlib.sha256(image).hexdigest()
    assert receipt['path'] == calls[1][-1]
    assert calls[2][-1] == 'file://' + receipt['path']
    assert len(calls) == 4 and not bb.calls
    monkeypatch.setenv('BB_THREAD_ID', 'unrelated')
    with pytest.raises(ValueError):
        bb_images.gallery(config, image)
    assert len(calls) == 4


# spec: ANYM-1008, ANYM-993
def test_soft_stop_and_updated_picture_enter_same_active_thread_without_stopping_runtime(backend):  # noqa: F811
    config, bb = backend
    words = 'Pause now. Report what already happened. Do not place any order.'
    with TestClient(create_app(config)) as client:
        assert post(client, 'status').json()['status'] == 'active'
        pause = dict(request_id=str(uuid.uuid4()), text=words)
        assert post(client, 'message', **pause).json()['delivery'] == 'sent'
        assert post(client, 'message', **pause).json()['delivery'] == 'sent'
        bb.fail = True
        change = dict(request_id=str(uuid.uuid4()), text='Use the updated menu instead.',
                      image_base64=base64.b64encode(picture()).decode())
        assert post(client, 'message', **change).json()['delivery'] == 'unknown'
        assert post(client, 'receipt', request_id=change['request_id']).json()['delivery'] == 'unknown'
        assert post(client, 'message', **change).json()['delivery'] == 'unknown'
    tells = [(args, text) for args, text in bb.calls if args[1] != 'show']
    assert [text for _, text in tells] == [words, change['text']]
    assert all(args[:5] == ['thread', 'tell', TARGET['thread_id'], '--mode', 'auto'] for args, _ in tells)
    assert '--image' in tells[-1][0]


# spec: ANYM-1008
def test_only_the_gateway_can_resolve_a_chat_image_and_forward_larger_originals(backend):  # noqa: F811
    from deedkit_android.bb_conversation import TaskCall
    from pydantic import ValidationError

    config, bb = backend
    buf = io.BytesIO()
    Image.new('RGB', (360, 360)).save(buf, 'PNG', compress_level=0)
    encoded = base64.b64encode(buf.getvalue()).decode()
    args = dict(text='Use this attachment', request_id=str(uuid.uuid4()))
    with pytest.raises(ValidationError):
        TaskCall(device_id='home', action='message', **args, image_base64=encoded)
    with TestClient(create_app(config)) as client:
        assert post(client, 'message', **args, image_attachment_id='archive-only').status_code == 422
        assert not bb.calls
        assert post(client, 'message', **args, image_base64=encoded).json()['delivery'] == 'sent'


# spec: ANYM-1008, ANYM-993
@pytest.mark.parametrize('scenario', [
    'photo', 'long_history', 'legacy', 'null', 'boolean', 'missing', 'wrong_kind', 'wrong_caption',
    'no_acceptance', 'other_image', 'text_only',
])
def test_status_uses_the_accepted_event_not_a_neighbour_with_the_same_caption(backend, monkeypatch, scenario):  # noqa: F811
    import time
    from deedkit_android import bb_conversation

    config, bb = backend
    rows = []
    key = str(uuid.uuid4())
    caption = 'Check this label'

    def event(kind, turn=None, **data):
        rows.append(dict(seq=len(rows) + 1, threadId=TARGET['thread_id'], createdAt=time.time_ns() // 1_000_000,
                         type=kind, scope=dict(kind='turn', turnId=turn), data=data))

    def log_input(name, photo, text):
        parts = [dict(type='text', text=text)]
        if photo:
            parts.append(dict(type='localImage', path='/synthetic/private.png'))
        event('client/turn/requested', requestId=name, source='tell', initiator='user', input=parts)
        seq = len(rows)
        if name != 'ours' or scenario != 'no_acceptance':
            event('turn/input/accepted', name, clientRequestId=name)
            event('item/completed', name, item=dict(type='agentMessage', id=name + '-update', text='private'))
        return seq

    def cli(target, args, text=None):
        if args[1] == 'log':
            after = int(args[args.index('--after-seq') + 1])
            return rows[after:after + 64]
        reply = bb(target, args, text)
        if args[1] == 'tell':
            if scenario == 'long_history':
                for _ in range(300):
                    event('turn/completed', 'past')
            log_input('unrelated', scenario == 'other_image', text)
            seq = log_input('ours', scenario not in ('wrong_kind', 'text_only'),
                            'different' if scenario == 'wrong_caption' else text)
            if scenario != 'legacy':
                reply['messageSequence'] = {'null': None, 'boolean': True, 'missing': seq + 10}.get(scenario, seq)
        return reply

    monkeypatch.setattr(bb_conversation, 'run_cli', cli)
    params = {} if scenario == 'text_only' else dict(image_base64=base64.b64encode(picture()).decode())
    with TestClient(create_app(config)) as client:
        sent = post(client, 'message', request_id=key, text=caption, **params).json()
    with TestClient(create_app(config)) as client:
        assert post(client, 'receipt', request_id=key).json() == sent
        assert 'sequence' not in str(sent).lower()
        response = post(client, 'status', request_id=key)
        assert response.status_code == 200 and 'private' not in response.text
        progress = response.json()['input_progress']
        expected = dict(request_id=key, delivery='sent', link='unconfirmed', outcome='unknown')
        if scenario in ('photo', 'long_history', 'other_image', 'text_only'):
            expected.update(link='matching_input', turn_id='ours', public_item_id='ours-update')
        assert progress == expected
    assert sum(args[1] == 'tell' for args, _ in bb.calls) == 1


# spec: ANYM-1008, ANYM-993
@pytest.mark.parametrize('kind', ['photo', 'photo_without_sequence', 'text'])
def test_progress_keeps_the_previous_reader_receipt_and_cannot_lend_a_photo_to_text(backend, monkeypatch, kind):  # noqa: F811
    from deedkit_android import bb_conversation

    config, bb = backend
    key = str(uuid.uuid4())

    def cli(target, args, text=None):
        reply = bb(target, args, text)
        if args[1] == 'tell' and kind != 'photo_without_sequence':
            reply['messageSequence'] = 12
        return reply

    monkeypatch.setattr(bb_conversation, 'run_cli', cli)
    args = {} if kind == 'text' else {'image_base64': base64.b64encode(picture()).decode()}
    with TestClient(create_app(config)) as client:
        sent = post(client, 'message', request_id=key, text='Same caption', **args).json()
    path, = config.parent.rglob(f'bb-message-{key}.json')
    record = json.loads(path.read_text())
    # Older hosts expose everything except these two fields and only match text inside send_window.
    assert {k: v for k, v in record.items() if k not in ('digest', 'send_window')} == sent
    assert 'send_window' not in record
    assert sent['delivery'] == 'sent'
    if kind != 'photo_without_sequence':
        progress = path.with_suffix('.progress')
        assert progress.stat().st_mode & 0o077 == 0
        assert 'Same caption' not in progress.read_text()
        progress.write_text('{')  # Simulate an interruption after the receipt was committed.
    with TestClient(create_app(config)) as client:
        assert post(client, 'receipt', request_id=key).json() == sent
        assert post(client, 'status', request_id=key).json()['input_progress'] == dict(
            request_id=key, delivery='sent', link='unconfirmed', outcome='unknown')
    assert sum(args[1] == 'tell' for args, _ in bb.calls) == 1


# spec: ANYM-1008, ANYM-993
def test_missing_photo_progress_does_not_change_a_committed_delivery(backend, monkeypatch):  # noqa: F811
    import os
    from deedkit_android import bb_conversation

    config, bb = backend
    key = str(uuid.uuid4())
    original = os.open
    committed = []

    def fail_progress(path, flags, *args, **kwargs):
        if isinstance(path, Path) and path.suffix == '.progress' and flags & os.O_CREAT:
            committed.append(json.loads(path.with_suffix('.json').read_text())['delivery'])
            raise OSError('no space for optional progress')
        return original(path, flags, *args, **kwargs)

    def cli(target, args, text=None):
        reply = bb(target, args, text)
        if args[1] == 'tell':
            reply['messageSequence'] = 8
        return reply

    monkeypatch.setattr(bb_conversation, 'run_cli', cli)
    with monkeypatch.context() as failure:
        failure.setattr(os, 'open', fail_progress)
        with TestClient(create_app(config)) as client:
            sent = post(client, 'message', request_id=key, text='Check label',
                        image_base64=base64.b64encode(picture()).decode()).json()
    assert committed == ['sent']
    with TestClient(create_app(config)) as client:
        assert post(client, 'receipt', request_id=key).json() == sent
        assert post(client, 'status', request_id=key).json()['input_progress']['link'] == 'unconfirmed'
    assert sum(args[1] == 'tell' for args, _ in bb.calls) == 1


# spec: ANYM-1008, ANYM-993
@pytest.mark.parametrize('fmt', ['PNG', 'JPEG'])
def test_restart_removes_only_interrupted_bb_image_uploads(backend, monkeypatch, fmt):  # noqa: F811
    from deedkit_android import bb_conversation

    config, bb = backend
    raw = picture(fmt)
    staged = []
    key = str(uuid.uuid4())

    def interrupt(target, args, text=None):
        if args[1] == 'tell':
            staged.append(Path(args[args.index('--image') + 1]))
            assert staged[0].read_bytes() == raw
            raise TimeoutError
        return bb(target, args, text)

    monkeypatch.setattr(bb_conversation, 'run_cli', interrupt)
    with TestClient(create_app(config)) as client:
        receipt = post(client, 'message', text='Synthetic input', request_id=key,
                       image_base64=base64.b64encode(raw).decode()).json()
    assert receipt['delivery'] == 'unknown'
    path, = staged
    assert not path.exists()
    # Model the filesystem after process death, before the context manager could unlink it.
    path.write_bytes(raw)
    path.chmod(0o600)
    other = path.with_name('unrelated.png')
    other.write_bytes(raw)
    with TestClient(create_app(config)) as client:
        assert not path.exists()
        assert other.read_bytes() == raw
        assert post(client, 'receipt', request_id=key).json() == receipt
        assert post(client, 'status', request_id=key).json()['input_progress']['outcome'] == 'unknown'
    assert len(staged) == 1


# spec: ANYM-1008
def test_upload_recovery_preserves_busy_files_and_unrelated_paths(tmp_path):
    import os
    from deedkit_android import bb_images
    from deedkit_android.store import Store

    root = tmp_path / 'state'
    uploads = root / 'bb-uploads'
    uploads.mkdir(mode=0o700, parents=True)
    raw = picture()
    outside = tmp_path / 'kept.png'
    outside.write_bytes(raw)
    outside.chmod(0o600)
    alias = uploads / ('a'*32 + '.png')
    alias.symlink_to(outside)
    linked = uploads / ('b'*32 + '.png')
    linked.hardlink_to(outside)
    subdir = uploads / ('c'*32 + '.jpg')
    subdir.mkdir()
    public = uploads / ('d'*32 + '.png')
    public.write_bytes(raw)
    public.chmod(0o644)
    with bb_images.attachment(uploads, (raw, 'image/png')) as flags:
        path = Path(flags[-1])
        first = Store(root)
        try:
            assert path.read_bytes() == raw
            with pytest.raises(ValueError, match='state_directory_already_in_use'):
                Store(root)
        finally:
            first.close()
    assert not path.exists()
    assert alias.is_symlink() and os.path.samefile(linked, outside)
    assert subdir.is_dir() and public.read_bytes() == outside.read_bytes() == raw


# spec: ANYM-1008
def test_upload_remains_locked_in_the_cli_until_it_exits(tmp_path):
    import sys
    from types import SimpleNamespace
    from deedkit_android import bb_conversation, bb_images

    path = tmp_path / ('e'*32 + '.png')
    path.write_bytes(picture())
    path.chmod(0o600)
    # Reading stdin waits for the parent to close its copy of the inherited descriptor.
    cli = tmp_path / 'fixture.py'
    cli.write_text("""import fcntl, json, sys
sys.stdin.read()
with open(sys.argv[-1], 'rb') as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({'pinned': True}))
    else:
        print(json.dumps({'pinned': False}))
""")
    target = SimpleNamespace(cli=str(cli), node=sys.executable, server_url='http://127.0.0.1:1',
                             cli_sha256=hashlib.sha256(cli.read_bytes()).hexdigest())
    result = bb_conversation.run_cli(target, ['thread', 'tell', 'fixture', '--image', str(path)], 'fixture')
    assert result == {'pinned': True}
    bb_images.recover_uploads(tmp_path)
    assert not path.exists()


# spec: ANYM-1008
def test_partial_share_leaves_capacity_for_the_next_requested_image(backend, monkeypatch):  # noqa: F811
    from contextlib import contextmanager
    import errno
    import os

    from deedkit_android import bb_images
    from deedkit_android.config import Refused

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    monkeypatch.setattr(bb_images, 'SLOTS', 2)
    original = bb_images.publish(config, picture())
    fdopen = os.fdopen

    @contextmanager
    def interrupted(fd, mode):
        with fdopen(fd, mode) as stream:
            yield stream
            raise OSError(errno.ENOSPC, 'synthetic flush failure')

    with monkeypatch.context() as fault:
        fault.setattr(os, 'fdopen', interrupted)
        with pytest.raises(OSError) as error:
            bb_images.publish(config, picture(color='blue'))
        assert error.value.errno == errno.ENOSPC
    next_image = picture('JPEG')
    current = bb_images.publish(config, next_image)
    with pytest.raises(Refused, match='image_slots_full'):
        bb_images.publish(config, picture())
    with TestClient(create_app(config)) as client:
        for ref, expected in [(original, picture()), (current, next_image)]:
            result = post(client, 'image', image_id=ref)
            assert base64.b64decode(result.json()['image']['data']) == expected
    assert not bb.calls


# spec: ANYM-1008
def test_recover_staged_share_without_overwriting_a_published_picture(backend, monkeypatch):  # noqa: F811
    import os

    from deedkit_android import bb_images

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    settings, target = bb_images.bound_host(config)
    directory = Path(settings.state_dir) / 'bb-images'
    staging = directory / '.share-incomplete'
    ref = bb_images.publish(config, picture())
    published = bb_images.share_path(directory, target, ref)

    # Process exited after link, before removing the staging name.
    os.link(published, staging)
    with monkeypatch.context() as collision:
        collision.setattr(bb_images.secrets, 'token_hex', lambda size: ref)
        with pytest.raises(FileExistsError):
            bb_images.publish(config, picture(color='blue'))
    assert not staging.exists() and published.read_bytes() == picture()

    # Process exited during the write, before link.
    staging.write_bytes(b'partial')
    staging.chmod(0o600)
    second = bb_images.publish(config, picture('JPEG'))
    assert not staging.exists() and published.read_bytes() == picture()
    assert bb_images.share_path(directory, target, second).read_bytes() == picture('JPEG')
    assert not bb.calls


# spec: ANYM-1008
def test_local_image_receipt_recovers_only_the_completed_share(backend, monkeypatch):  # noqa: F811
    import os

    from deedkit_android import bb_images
    from deedkit_android.config import Refused

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    monkeypatch.setattr(bb_images, 'SLOTS', 1)
    request = str(uuid.uuid4())
    raw = picture()
    link = os.link

    def lose_reply(*args):
        link(*args)
        raise BrokenPipeError

    with monkeypatch.context() as loss:
        loss.setattr(bb_images.os, 'link', lose_reply)
        with pytest.raises(BrokenPipeError):
            bb_images.publish(config, raw, request_id=request)
    settings, target = bb_images.bound_host(config)
    directory = Path(settings.state_dir) / 'bb-images'
    before = {p.name: p.stat().st_mtime_ns for p in directory.iterdir()}
    token = bb_images.share_receipt(config, request)
    assert bb_images.share_receipt(config, request) == token
    with pytest.raises(Refused):
        bb_images.share_receipt(config, str(uuid.uuid4()))
    assert before == {p.name: p.stat().st_mtime_ns for p in directory.iterdir()}
    with TestClient(create_app(config)) as client:
        assert base64.b64decode(post(client, 'image', image_id=token).json()['image']['data']) == raw
        assert post(client, 'image', image_id=token, key='two').status_code == 404
    value = json.loads(config.read_text())
    config.write_text(json.dumps(value | {'bb_conversation': TARGET | {'host_id': 'other'}}))
    with pytest.raises(Refused):
        bb_images.share_receipt(config, request)
    config.write_text(json.dumps(value))
    path = bb_images.share_path(directory, target, token)
    os.utime(path, (1, 1))
    with pytest.raises(Refused):
        bb_images.share_receipt(config, request)
    second = bb_images.publish(config, picture('JPEG'))
    assert token != second and not path.exists()
    assert {p.name for p in directory.iterdir()} == {'.lock', bb_images.share_path(directory, target, second).name}
    assert not bb.calls


# spec: ANYM-1008
def test_receipt_alone_never_proves_image_publication(backend, monkeypatch):  # noqa: F811
    from deedkit_android import bb_images
    from deedkit_android.config import Refused

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    request = str(uuid.uuid4())

    def fail_link(*args):
        raise OSError('synthetic')

    with monkeypatch.context() as loss:
        loss.setattr(bb_images.os, 'link', lambda *_: pytest.fail('invalid ID reached publication'))
        with pytest.raises(Refused):
            bb_images.publish(config, picture(), request_id='../bad')
        loss.setattr(bb_images.os, 'link', fail_link)
        with pytest.raises(OSError):
            bb_images.publish(config, picture(), request_id=request)
    with pytest.raises(Refused):
        bb_images.share_receipt(config, request)
    other = str(uuid.uuid4())
    token = bb_images.publish(config, picture(), request_id=other)
    with pytest.raises(Refused):
        bb_images.publish(config, picture('JPEG'), request_id=other)
    assert bb_images.share_receipt(config, other) == token
    with pytest.raises(Refused):
        bb_images.share_receipt(config, request)
    assert not bb.calls


# spec: ANYM-1008
def test_concurrent_local_shares_have_one_winner_per_request(backend, monkeypatch):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from deedkit_android import bb_images
    from deedkit_android.config import Refused

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    request = str(uuid.uuid4())
    ready = Barrier(2, timeout=5)

    def share(raw):
        ready.wait()
        try:
            return bb_images.publish(config, raw, request_id=request), raw
        except Refused as error:
            assert error.code == 'image_already_shared'

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, = filter(None, pool.map(share, [picture(), picture('JPEG')]))
    token, raw = winner
    assert bb_images.share_receipt(config, request) == token
    with TestClient(create_app(config)) as client:
        assert base64.b64decode(post(client, 'image', image_id=token).json()['image']['data']) == raw
    assert not bb.calls


# spec: ANYM-1008
def test_local_share_cli_read_receipt_does_not_consume_input(backend, monkeypatch, capsys):  # noqa: F811
    import sys

    from deedkit_android import cli

    config, bb = backend
    monkeypatch.setenv('BB_THREAD_ID', TARGET['thread_id'])
    request = str(uuid.uuid4())
    args = ['share-image', '--config', str(config)]
    monkeypatch.setattr(sys, 'stdin', io.TextIOWrapper(io.BytesIO(picture())))
    cli.main([*args, '--request-id', request])
    published = capsys.readouterr().out.strip()
    assert len(published) == 64
    monkeypatch.setattr(sys, 'stdin', None)
    cli.main([*args, '--read-receipt', request])
    assert capsys.readouterr().out.strip() == published
    assert not bb.calls


# spec: ANYM-1008
def test_share_help_distinguishes_local_image_recovery_from_delivery(capsys):
    from deedkit_android import cli

    with pytest.raises(SystemExit) as stop:
        cli.main(['share-image', '--help'])
    assert stop.value.code == 0
    help_text = ' '.join(capsys.readouterr().out.split())
    assert '--request-id' in help_text and '--read-receipt' in help_text
    assert 'same UUID' in help_text and 'without stdin' in help_text
    assert 'do not publish again' in help_text.lower()
    assert 'local availability' in help_text and 'delivery' in help_text.lower()
    with pytest.raises(SystemExit) as stop:
        cli.main(['gallery-image', '--help'])
    assert stop.value.code == 0
    assert '--read-receipt' not in capsys.readouterr().out

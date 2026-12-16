"""One explicit image at a time. The remote caller never supplies a local path."""
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import io
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
import time
import uuid

from .config import Configuration, Refused

MAX_BYTES = 4 * 1024 * 1024
TTL = 3600
SLOTS = 16


def validate(raw):
    from PIL import Image

    try:
        if not 0 < len(raw) <= MAX_BYTES:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=('JPEG', 'PNG')) as picture:
            if picture.width * picture.height > 16_000_000 or getattr(picture, 'is_animated', False):
                raise ValueError
            picture.load()
            return 'image/png' if picture.format == 'PNG' else 'image/jpeg'
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise Refused('invalid_task_image', 422) from None


def decode(encoded):
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise Refused('invalid_task_image', 422) from None
    return raw, validate(raw)


@contextmanager
def attachment(directory, picture):
    if picture is None:
        yield []
        return
    from .bb_conversation import Conversation
    directory.mkdir(mode=0o700, exist_ok=True)
    Conversation.check_directory(directory)
    raw, mime = picture
    path = directory / (secrets.token_hex(16) + ('.png' if mime == 'image/png' else '.jpg'))
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w+b') as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            stream.write(raw)
            stream.flush()
            yield ['--image', str(path)]
    finally:
        path.unlink(missing_ok=True)


@contextmanager
def cli_upload(args):
    """Keep the upload pinned if the CLI outlives the service that started it."""
    if args[:2] != ['thread', 'tell'] or '--image' not in args:
        yield ()
        return
    with open(args[args.index('--image') + 1], 'rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        yield (stream.fileno(),)


def recover_uploads(directory):
    """Called under the exclusive service lock. Never look inside a receipt or shared image."""
    from .bb_conversation import Conversation
    try:
        Conversation.check_directory(directory)
        if directory.resolve() != directory.absolute():
            return
        paths = list(directory.iterdir())
    except (OSError, Refused):
        return
    for path in paths:
        if not re.fullmatch(r'[0-9a-f]{32}\.(png|jpg)', path.name):
            continue
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or info.st_mode & 0o077):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.path.samestat(os.fstat(fd), path.lstat()):
                    path.unlink()
            finally:
                os.close(fd)
        except OSError:
            continue  # A surviving CLI can still be reading it. Check again at the next start.


def _bound_name(target, token):
    from .bb_relay import binding_key
    return hashlib.sha256((binding_key(target) + token).encode()).hexdigest()


def share_path(directory, target, token):
    return directory / _bound_name(target, token)


def bound_host(config):
    settings = Configuration(config).initial
    target = settings.bb_conversation
    if not target or os.environ.get('BB_THREAD_ID') != target.thread_id:
        raise ValueError('wrong_conversation')
    return settings, target


def gallery(config, raw):
    """Only the bound local agent imports an explicit photo. Never open the app or authorize payment."""
    settings, target = bound_host(config)
    serial = settings.devices[target.device_id]
    mime = validate(raw)
    digest = hashlib.sha256(raw).hexdigest()
    filename = digest + ('.jpg' if mime == 'image/jpeg' else '.png')
    folder = '/sdcard/Pictures/DeedKit'
    path = folder + '/' + filename

    def adb(*args):
        return subprocess.check_output([settings.adb, '-s', serial, *args],
                                       timeout=15, stderr=subprocess.DEVNULL)

    adb('shell', 'mkdir', '-p', folder)
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(raw)
        tmp.flush()
        adb('push', tmp.name, path)
    result = dict(path=path, sha256=digest, indexed=False)
    try:
        adb('shell', 'am', 'broadcast', '-a', 'android.intent.action.MEDIA_SCANNER_SCAN_FILE', '-d', 'file://' + path)
        for attempt in range(4):
            if attempt:
                time.sleep(0.5)
            row = adb('shell', 'content', 'query', '--uri', 'content://media/external/images/media',
                      '--projection', '_id', '--where', f"\"_display_name='{filename}' AND relative_path='Pictures/DeedKit/'\"")
            if re.search(rb'\b_id=\d+', row):
                result['indexed'] = True
                break
    except subprocess.SubprocessError:
        pass  # The push already succeeded. A scanner error is not a reason to repeat it.
    return result


def _receipt_prefix(target, request_id):
    try:
        if str(uuid.UUID(request_id)) != request_id:
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise Refused('invalid_request_id') from None
    return '.receipt-' + _bound_name(target, request_id) + '-'


def share_receipt(config, request_id):
    """Recover a local ID only when the bound, unexpired image is actually readable."""
    from .bb_conversation import Conversation
    settings, target = bound_host(config)
    root = Path(settings.state_dir)
    directory = root / 'bb-images'
    prefix = _receipt_prefix(target, request_id)
    try:
        Conversation.check_directory(directory)
        receipt, = directory.glob(prefix + '*')
        with os.fdopen(os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise Refused('not_found', 404)
            token = stream.read(65).decode('ascii')
        if not re.fullmatch('[0-9a-f]{64}', token) or receipt.name != prefix + _bound_name(target, token):
            raise Refused('not_found', 404)
    except (OSError, ValueError):
        raise Refused('not_found', 404) from None
    fetch(root, target, token)
    return token


def publish(config, raw, *, request_id=None):
    from .bb_conversation import Conversation
    settings, target = bound_host(config)
    validate(raw)
    prefix = _receipt_prefix(target, request_id) if request_id is not None else None
    directory = Path(settings.state_dir) / 'bb-images'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    Conversation.check_directory(directory)
    token = secrets.token_hex(32)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Only the lock owner uses this name. A killed writer may have left it
        # behind, even after linking a complete image into its public slot.
        staging = directory / '.share-incomplete'
        staging.unlink(missing_ok=True)
        live = set()
        entries = list(directory.iterdir())
        for path in entries:
            if re.fullmatch('[0-9a-f]{64}', path.name):
                if time.time() - path.lstat().st_mtime >= TTL:
                    path.unlink(missing_ok=True)
                else:
                    live.add(path.name)
        # The suffix names the final slot, so cleanup also works across binding changes.
        for path in entries:
            receipt = re.fullmatch(r'\.receipt-[0-9a-f]{64}-([0-9a-f]{64})', path.name)
            if receipt and receipt[1] not in live:
                path.unlink(missing_ok=True)
            elif receipt and prefix and path.name.startswith(prefix):
                raise Refused('image_already_shared')
        if len(live) >= SLOTS:
            raise Refused('image_slots_full')
        final = share_path(directory, target, token)
        if prefix and final.name in live:
            raise FileExistsError
        fd = os.open(staging, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
            # Write the private lookup first. Its presence alone does not commit a share.
            if prefix:
                receipt = directory / (prefix + final.name)
                with os.fdopen(os.open(receipt, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), 'wb') as out:
                    out.write(token.encode('ascii'))
            # Publish only after close, never replacing an existing share.
            os.link(staging, final)
        finally:
            staging.unlink(missing_ok=True)
    return token


def fetch(directory, target, token):
    from .bb_conversation import Conversation
    try:
        directory = directory / 'bb-images'
        Conversation.check_directory(directory)
        path = share_path(directory, target, token)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not 0 <= time.time() - info.st_mtime < TTL):
                raise Refused('not_found', 404)
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        raise Refused('not_found', 404) from None
    return {'task_id': target.thread_id, 'image_id': token,
            'image': {'mime_type': validate(raw), 'data': base64.b64encode(raw).decode('ascii')}}

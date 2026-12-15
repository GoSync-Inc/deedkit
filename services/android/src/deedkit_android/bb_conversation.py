"""One configured existing BB conversation; no queue, model or phone driver of our own."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import time
from threading import Lock
import uuid

from pydantic import Field, ValidationError, model_validator
from typing import Literal

from .config import Refused, Strict
from . import bb_images

LIMIT = 131072


class WakeCall(Strict):
    # Actual validation and receipt handling still use AgentCall.
    action: Literal['fetch', 'read_receipt']
    wake_id: str = Field(min_length=1)
    wake_digest: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    model_config = {**Strict.model_config, 'json_schema_extra': {
        'if': {'properties': {'action': {'const': 'read_receipt'}}},
        'then': {'required': ['wake_digest'], 'properties': {'wake_digest': {'type': 'string'}}},
        'else': {'not': {'required': ['wake_digest']}},
    }}


class TaskCall(Strict):
    model_config = {**Strict.model_config, 'json_schema_extra': {'allOf': [
        {'if': {'properties': {'action': {'enum': ['message', 'receipt']}}},
         'then': {'required': ['request_id'], 'properties': {'request_id': {'type': 'string'}}}},
        {'if': {'properties': {'action': {'const': 'message'}}},
         'then': {'required': ['text'], 'properties': {'text': {'type': 'string'}}},
         'else': {'properties': {'text': {'type': 'null'}}}},
        {'if': {'properties': {'action': {'const': 'image'}}},
         'then': {'required': ['image_id'], 'properties': {'image_id': {'type': 'string'}}},
         'else': {'properties': {'image_id': {'type': 'null'}}}},
        {'if': {'properties': {'action': {'const': 'message'}}},
         'then': {'not': {'required': ['image_attachment_id', 'image_base64'],
                          'properties': {'image_attachment_id': {'type': 'string'}, 'image_base64': {'type': 'string'}}}},
         'else': {'properties': {'image_base64': {'type': 'null'}, 'image_attachment_id': {'type': 'null'}}}},
        {'if': {'properties': {'action': {'enum': ['image', 'result']}}},
         'then': {'properties': {'request_id': {'type': 'null'}}}},
    ]}}
    device_id: str
    action: Literal['message', 'status', 'result', 'receipt', 'image']
    image_attachment_id: str | None = Field(default=None, min_length=1, max_length=256)
    image_base64: str | None = Field(default=None, min_length=4, max_length=349528)
    image_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')
    request_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    text: str | None = Field(default=None, min_length=1, max_length=32768, pattern=r"\S")

    @model_validator(mode='before')
    @classmethod
    def action_fields(cls, value):
        if not isinstance(value, dict):
            return value
        fields = {'message': {'request_id', 'text'}, 'receipt': {'request_id'}, 'status': set(), 'result': set(), 'image': {'image_id'}}
        if value.get('image_attachment_id') is not None and value.get('image_base64') is not None:
            raise ValueError('one_image_source_required')
        required = fields.get(value.get('action'))
        if required is not None:
            errors = [{'type': 'missing', 'loc': (key,), 'input': value}
                      for key in sorted(required) if value.get(key) is None]
            errors += [{'type': 'extra_forbidden', 'loc': (key,), 'input': value[key]}
                       for key in ('request_id', 'text', 'image_id', 'image_base64', 'image_attachment_id') if key not in required and value.get(key) is not None
                       and not (value.get('action') == 'message' and key in ('image_base64', 'image_attachment_id'))
                       and not (value.get('action') == 'status' and key == 'request_id')]
            if errors:
                raise ValidationError.from_exception_data(cls.__name__, errors)
        return value


class ResolvedTaskCall(TaskCall):
    """The gateway resolves a permitted original to bytes before calling the private host."""
    image_attachment_id: None = None
    image_base64: str | None = Field(default=None, min_length=4, max_length=5592408)


def private_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused('private_receipt_required')
        if info.st_size > LIMIT:
            raise Refused('receipt_too_large')
        value = json.load(stream)
        if not isinstance(value, dict):
            raise Refused('receipt_invalid')
        return value


def run_cli(target, args, text=None):
    if hashlib.sha256(Path(target.cli).read_bytes()).hexdigest() != target.cli_sha256:
        raise Refused('bb_cli_changed')
    env = dict(os.environ, BB_CLI=target.cli, BB_SERVER_URL=target.server_url)
    env.pop('BB_THREAD_ID', None)  # Owner message, not a send attributed to another agent.
    with bb_images.cli_upload(args) as fds:
        process = subprocess.Popen([target.node, target.cli, *args], env=env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True, pass_fds=fds)
    try:
        stdout, _ = process.communicate(text, timeout=30)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
        except ProcessLookupError:
            process.wait()
        raise
    if process.returncode != 0 or len(stdout) > 4 * 1024 * 1024:
        raise Refused('bb_command_unconfirmed')
    value = json.loads(stdout)
    if args[:2] == ['thread', 'log'] and isinstance(value, list):
        return value
    if not isinstance(value, dict) or value.get('ok') is False:
        raise Refused('bb_command_unconfirmed')
    return value


LOG_PAGE = 64
PUBLIC_UPDATE_THRESHOLD_S = 600


def public_message(event):
    item = (event.get('data') or {}).get('item') or {}
    if (event.get('type') == 'item/completed' and item.get('type') == 'agentMessage'
            and (event.get('scope') or {}).get('kind') == 'turn'
            and isinstance(item.get('text'), str) and item['text'].strip()):
        return item


def match_input(result, events, record, start, end, sequence):
    """Check BB's delivered event, or a unique legacy text input, then follow its request ID."""
    photo = 'image_sha256' in record
    matches = []
    for row in events:
        if sequence is not None and row['seq'] != sequence:
            continue
        if (row.get('type') != 'client/turn/requested' or type(row.get('createdAt')) is not int
                or not start <= row['createdAt'] <= end):
            continue
        data = row.get('data') or {}
        inputs = data.get('input') or []
        if (data.get('source') != 'tell' or data.get('initiator') != 'user' or not data.get('requestId')
                or not isinstance(data['requestId'], str) or not isinstance(inputs, list) or len(inputs) != (2 if photo else 1)
                or not isinstance(inputs[0], dict) or inputs[0].get('type') != 'text'):
            continue
        if photo and (not isinstance(inputs[1], dict) or inputs[1].get('type') != 'localImage'):
            continue
        text = inputs[0].get('text')
        if isinstance(text, str) and hashlib.sha256(text.encode()).hexdigest() == record['digest']:
            matches.append((row['seq'], data['requestId']))
    if len(matches) != 1:
        return result
    seq, client = matches[0]
    accepted = [row for row in events if row.get('type') == 'turn/input/accepted' and row['seq'] > seq
                and (row.get('data') or {}).get('clientRequestId') == client]
    if len(accepted) != 1:
        return result
    turn = (accepted[0].get('scope') or {}).get('turnId')
    if not isinstance(turn, str) or not turn:
        return result
    latest = None
    for row in events:
        if row['seq'] <= seq:
            continue
        if row.get('type') == 'client/turn/requested':
            break
        if row['seq'] <= accepted[0]['seq']:
            continue
        if row.get('type') in ('turn/input/accepted', 'turn/started', 'turn/completed'):
            break
        item = public_message(row)
        if item and row['scope'].get('turnId') == turn:
            latest = item.get('id') if isinstance(item.get('id'), str) else None
    return dict(result, link='matching_input', turn_id=turn, public_item_id=latest)


class Progress:
    """One service-local cursor. Only sequence and time survive the status read."""
    def __init__(self):
        self.lock = Lock()
        self.target = self.after = self.anchor_ms = None

    def observe(self, target, after, rows):
        with self.lock:
            if target != self.target or after > self.after:
                # An enrolled relay may already be far into a long conversation.
                self.target, self.after, self.anchor_ms = target, after, None
            for row in rows:
                if row['seq'] <= self.after:
                    continue
                started = row.get('type') == 'turn/started' and (row.get('scope') or {}).get('kind') == 'turn'
                if self.anchor_ms is None or started or public_message(row):
                    self.anchor_ms = row.get('createdAt')
                self.after = row['seq']
            if len(rows) == LOG_PAGE:
                return None  # A later update may be waiting on the next page.
            if self.anchor_ms is None:
                self.anchor_ms = time.time_ns() // 1_000_000  # first observed silence after cutover
            return self.anchor_ms

    def position(self, target):
        with self.lock:
            return self.after if self.target == target else target.relay_after_seq or 0

    def read(self, conversation):
        target = conversation.target
        after = self.position(target)
        rows = conversation.log_page(after)
        return self.observe(target, after, rows)


class Conversation:
    def __init__(self, target, journal, authorize=lambda: None, run=None, progress=None, uploads=None):
        self.progress = progress if progress is not None else Progress()
        self.target, self.authorize = target, authorize
        self.journal = Path(journal).absolute()
        self.uploads = uploads if uploads is not None else self.journal / 'bb-uploads'
        if self.journal.resolve() != self.journal:
            raise Refused('private_journal_required')
        if self.journal.exists():
            self.check_directory(self.journal)
        self.run = run or run_cli

    @staticmethod
    def check_directory(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused('private_journal_required')

    def _run(self, args, text=None):
        self.authorize()
        try:
            return self.run(self.target, args, text)
        except (OSError, ValueError, TimeoutError, subprocess.TimeoutExpired):
            raise Refused('bb_transport_unconfirmed', 503) from None

    def _metadata(self):
        value = self._run(['thread', 'show', self.target.thread_id, '--json'])
        thread, environment = value.get('thread', {}), value.get('environment') or {}
        if (thread.get('id') != self.target.thread_id or thread.get('projectId') != self.target.project_id
                or thread.get('environmentId') != self.target.environment_id or thread.get('providerId') != self.target.provider
                or environment.get('id') != self.target.environment_id or environment.get('hostId') != self.target.host_id
                or environment.get('path') != self.target.workspace):
            raise Refused('conversation_binding_changed')
        return thread

    def log_page(self, after):
        rows = self._run(['thread', 'log', self.target.thread_id, '--after-seq', str(after),
                          '--limit', str(LOG_PAGE), '--json'])
        self.authorize()
        if not isinstance(rows, list) or len(rows) > LOG_PAGE:
            raise Refused('bb_log_invalid')
        for row in rows:
            if (not isinstance(row, dict) or row.get('threadId') != self.target.thread_id
                    or type(row.get('seq')) is not int or row['seq'] <= after):
                raise Refused('bb_log_invalid')
            after = row['seq']
        return rows

    def status(self):
        thread = self._metadata()
        age = None
        if thread.get('status') == 'active' and type(thread.get('updatedAt')) is int:
            try:
                anchor = self.progress.read(self)
            except Refused as exc:
                if exc.code not in ('bb_transport_unconfirmed', 'bb_command_unconfirmed'):
                    raise
                anchor = None
            # A turn can finish (and another start) while reading the log.
            thread = self._metadata()
            updated = thread.get('updatedAt')
            if thread.get('status') == 'active' and type(anchor) is int and type(updated) is int:
                now = time.time_ns() // 1_000_000
                if 0 < anchor <= now and 0 < updated <= now:
                    age = (now - max(anchor, updated)) // 1000
        return {'task_id': self.target.thread_id, 'scope': 'conversation', 'status': thread.get('status'),
                'queued_messages': thread.get('queuedMessageCount'), 'public_update_age_s': age,
                'public_update_overdue': None if age is None else age >= PUBLIC_UPDATE_THRESHOLD_S}

    def result(self):
        status = self.status()
        if status['status'] != 'idle' or status['queued_messages'] != 0:
            return {**status, 'result': None}
        value = self._run(['thread', 'output', self.target.thread_id, '--json'])
        return {**status, 'scope': 'latest_conversation_result', 'result': value.get('output')}

    def _path(self, request_id):
        try:
            if str(uuid.UUID(request_id)) != request_id:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise Refused('invalid_request_id') from None
        return self.journal / ('bb-message-' + request_id + '.json')

    def _record(self, request_id):
        self.authorize()
        try:
            value = private_json(self._path(request_id))
        except (OSError, ValueError):
            raise Refused('receipt_unavailable_do_not_resend') from None
        if value.get('task_id') != self.target.thread_id or value.get('request_id') != request_id:
            raise Refused('receipt_binding_changed')
        return value

    def receipt(self, request_id):
        value = self._record(request_id)
        return {key: val for key, val in value.items() if key not in ('digest', 'send_window')}

    def input_progress(self, request_id):
        """A matching log input gives turn context. No event proves a task outcome."""
        record = self._record(request_id)
        result = dict(request_id=request_id, delivery=record['delivery'], link='unconfirmed', outcome='unknown')
        if record['delivery'] != 'sent':
            return result
        sequence = None
        if 'send_window' in record:
            if 'image_sha256' in record:
                return result  # A legacy caption alone cannot identify the uploaded picture.
            after, start, end = record['send_window']
        else:
            try:
                hint = private_json(self._path(request_id).with_suffix('.progress'))
            except (OSError, ValueError, Refused):
                return result
            sequence, start, end = hint.get('sequence'), hint.get('start'), hint.get('end')
            if (hint.get('request_id') != request_id or hint.get('task_id') != record['task_id']
                    or not all(type(v) is int for v in (sequence, start, end)) or sequence <= 0):
                return result
            after = sequence - 1
        events = []
        for _ in range(4):
            try:
                page = self.log_page(after)
            except Refused as exc:
                if exc.code not in ('bb_transport_unconfirmed', 'bb_command_unconfirmed'):
                    raise
                return result
            events.extend(page)
            if len(page) < LOG_PAGE:
                break
            after = page[-1]['seq']
        else:
            return result  # partial history could hide a duplicate
        return match_input(result, events, record, start, end, sequence)

    def message(self, request_id, text, image_base64=None):
        path = self._path(request_id)
        if not isinstance(text, str) or not text.strip() or len(text) > 32768:
            raise Refused('invalid_message')
        digest = hashlib.sha256(text.encode()).hexdigest()
        picture = bb_images.decode(image_base64) if image_base64 is not None else None
        image_sha = hashlib.sha256(picture[0]).hexdigest() if picture else None
        if path.exists() or path.is_symlink():
            try:
                old = private_json(path)
            except (OSError, ValueError):
                raise Refused('receipt_unavailable_do_not_resend') from None
            if old.get('digest') != digest or old.get('image_sha256') != image_sha:
                raise Refused('request_id_conflict')
            return self.receipt(request_id)
        thread = self._metadata()
        if thread.get('archivedAt') or thread.get('deletedAt') or thread.get('status') == 'stopping':
            raise Refused('conversation_not_writable')
        for directory in (self.journal.parent, self.journal):
            directory.mkdir(mode=0o700, exist_ok=True)
            self.check_directory(directory)
        record = {'task_id': self.target.thread_id, 'request_id': request_id, 'digest': digest, 'delivery': 'unknown'}
        if image_sha:
            record['image_sha256'] = image_sha
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process owns this send; never issue a second CLI message.
            raise Refused('receipt_pending_read_original') from None
        with os.fdopen(fd, 'w') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        self._sync_directory()
        after = self.progress.position(self.target)
        started = time.time_ns() // 1_000_000
        hint = None
        try:
            with bb_images.attachment(self.uploads, picture) as flags:
                value = self._run(['thread', 'tell', self.target.thread_id, '--mode', 'auto',
                                   '--message-file', '-', '--json', *flags], text)
            if value.get('ok') is True and value.get('delivery') in {'sent', 'queued'}:
                record['delivery'] = value['delivery']
                if value['delivery'] == 'sent':
                    ended = time.time_ns() // 1_000_000
                    sequence = value.get('messageSequence')
                    if type(sequence) is int and sequence > after:
                        hint = dict(request_id=request_id, task_id=record['task_id'], sequence=sequence,
                                    start=started, end=ended)
                    elif not image_sha and sequence is None:
                        record['send_window'] = [after, started, ended]
                queued = value.get('queuedMessage')
                if isinstance(queued, dict) and isinstance(queued.get('id'), str):
                    record['queued_message_id'] = queued['id']
        except (OSError, ValueError, TimeoutError, Refused, subprocess.TimeoutExpired):
            pass  # Original intent stays unknown; no retry and no replacement request ID.
        temporary = path.with_suffix('.accepted')
        with temporary.open('x') as stream:
            os.chmod(temporary, 0o600)
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        self._sync_directory()
        # Old readers expose new receipt fields and try text matching whenever send_window exists.
        # Keep the exact event separate. Losing it can only leave progress unconfirmed.
        if hint is not None:
            try:
                fd = os.open(path.with_suffix('.progress'), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'w') as stream:
                    json.dump(hint, stream)
            except OSError:
                pass
        return self.receipt(request_id)

    def _sync_directory(self):
        fd = os.open(self.journal, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def call(self, arguments):
        if not isinstance(arguments, dict):
            raise Refused('invalid_arguments')
        action = arguments.get('action')
        if action == 'status' and set(arguments) == {'action', 'request_id'}:
            status = self.status()
            return {**status, 'input_progress': self.input_progress(arguments['request_id'])}
        if action == 'message' and set(arguments) == {'action', 'request_id', 'text', 'image_base64'}:
            return self.message(arguments['request_id'], arguments['text'], arguments['image_base64'])
        fields = {'message': {'action', 'request_id', 'text'}, 'status': {'action'},
                  'result': {'action'}, 'receipt': {'action', 'request_id'}}
        if action not in fields or set(arguments) != fields[action]:
            raise Refused('invalid_arguments')
        if action == 'message':
            return self.message(arguments['request_id'], arguments['text'])
        if action == 'receipt':
            return self.receipt(arguments['request_id'])
        return self.status() if action == 'status' else self.result()


def _target(configuration):
    try:
        return configuration.read().bb_conversation
    except (OSError, ValueError):
        raise Refused('configuration_unavailable', 503) from None


def configured_for(configuration, owner):
    target = _target(configuration)
    return target is not None and target.principal_id == owner


def binding(configuration, authorization, device=None):
    principal = configuration.authenticate(authorization)
    if 'android:control' not in principal.permissions:
        raise Refused('forbidden', 403)
    target = _target(configuration)
    if target is None:
        raise Refused('bb_conversation_disabled', 503)
    if (target.principal_id != principal.id or target.device_id not in principal.devices
            or device is not None and device != target.device_id):
        raise Refused('not_found', 404)
    return principal, target


def capabilities(configuration, authorization, schemas):
    principal = configuration.authenticate(authorization)
    target = _target(configuration)
    enabled = bool(target and target.principal_id == principal.id and target.device_id in principal.devices
                   and 'android:control' in principal.permissions)
    if principal.task_only:
        schemas = {k: WakeCall if k == 'agent' else v for k, v in schemas.items()
                   if k in ('agent', 'capabilities', 'task')}
    return {'service': 'deedkit-android', 'permissions': principal.permissions,
            'devices': [{'device_id': name} for name in principal.devices],
            'device_status_observed': False,
            'tool_manifest': {'version': 1, 'names': list(schemas)},
            'input_schemas': {name: schema.model_json_schema() for name, schema in schemas.items()},
            'bb_conversation': {'enabled': enabled, 'images': enabled, 'scope': 'conversation', 'tool': 'android_task',
                                'relay_messages': bool(enabled and target.relay_after_seq is not None)}}


async def handle(configuration, authorization, store, values):
    principal, target = binding(configuration, authorization, values['device_id'])

    def authorize():
        current, selected = binding(configuration, authorization, values['device_id'])
        if current.id != principal.id or selected != target:
            raise Refused('conversation_binding_changed')

    if values['action'] == 'image':
        result = await asyncio.to_thread(bb_images.fetch, store.directory, target, values['image_id'])
        authorize()
        return result
    namespace = hashlib.sha256((principal.id + '\0' + target.device_id).encode()).hexdigest()
    conversation = Conversation(target, store.directory / 'bb-conversation' / namespace, authorize,
                                progress=store.bb_progress, uploads=store.bb_uploads)
    arguments = {key: value for key, value in values.items() if key != 'device_id' and value is not None}
    return await asyncio.to_thread(conversation.call, arguments)

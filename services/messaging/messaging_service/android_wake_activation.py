"""Operator-only, one original verification wake before an Android binding is enabled."""
from . import android_wake as wake
from .android_wake_admin import BINDING, Refused, _binding_request, _endpoint, _key, _view
from .policy import lock_principal
from .store import APIError


FIELDS = {
    'verify': {'journal_id', 'sequence', 'event'},
    'activate': {'read_receipt'},
    'pause': set(),
}
COMMON = {'operation', 'binding', 'generation', 'endpoint_version'}


def change(store, document, *, check=False):
    operation = document.get('operation')
    if not isinstance(operation, str) or operation not in FIELDS or set(document) != COMMON | FIELDS[operation]:
        raise Refused('invalid_binding_change')
    for field in ('generation', 'endpoint_version'):
        if type(document[field]) is not int or not 1 <= document[field] < 2**63 - 1:
            raise Refused('invalid_binding_change')
    settings = _binding_request(document['binding'])
    coordinates = tuple(settings[key] for key in ('principal', 'key_id', 'device_id'))
    where = ' WHERE principal=%s AND key_id=%s AND device_id=%s'
    with store.pool.connection() as c, c.transaction():
        if check:
            c.execute('SET TRANSACTION READ ONLY')
        if not wake.tables(c):
            raise Refused('android_wake_not_installed')
        if not check:
            lock_principal(c, settings['principal'], shared=True)
        binding = c.execute('SELECT ' + BINDING + ' FROM android_wake_bindings' + where +
                            ('' if check else ' FOR UPDATE'), coordinates).fetchone()
        if (not binding or binding['generation'] != document['generation']
                or str(binding['endpoint']) != settings['endpoint_id']
                or any(binding[key] != settings[key] for key in ('owner_id', 'source_id', 'auth_epoch'))):
            raise Refused('android_wake_binding_conflict')
        if operation == 'pause':
            if binding['state'] not in ('active', 'paused'):
                raise Refused('android_wake_binding_conflict')
            if check:
                return {'check': 'ok', 'binding': _view(binding)}
            paused = c.execute("""UPDATE android_wake_bindings SET state='paused',generation=generation+1,
                routine_verified=false,installed_verified=false""" + where + ' RETURNING ' + BINDING,
                coordinates).fetchone()
            return {'binding': _view(paused)}
        actor = {'id': settings['principal'], 'key_id': settings['key_id']}
        key = _key(c, *coordinates[:2])
        endpoint = _endpoint(c, *coordinates[:2], binding['endpoint'])
        if (not key or not key['principal_enabled'] or key['revoked'] or not key['live'] or not key['wake_rights']
                or settings['valid_until'] > key['expires_at']):
            raise Refused('android_wake_key_unavailable')
        if (not endpoint['same_key'] or endpoint['state'] != 'enabled' or not endpoint['at_most_once_under_policy']
                or endpoint['version'] != document['endpoint_version']):
            raise Refused('android_wake_endpoint_changed')
        if binding['state'] not in ('active', 'paused') or not wake.ready(c):
            raise Refused('android_wake_not_ready')
        try:
            if operation == 'verify':
                return verify(c, actor, binding, where, coordinates, settings, document, check)
            return activate(c, actor, binding, where, coordinates, settings, document, check)
        except APIError as error:
            raise Refused(error.code) from None


def verify(c, actor, binding, where, coordinates, settings, document, check):
    if binding['state'] != 'paused' or binding['routine_verified'] or binding['installed_verified']:
        raise Refused('android_wake_binding_conflict')
    item, sequence, journal = document['event'], document['sequence'], document['journal_id']
    digest, until = wake.validate(item)
    if (type(sequence) is not int or not 1 <= sequence < 2**63 or not isinstance(journal, str)
            or not wake.REF.fullmatch(journal) or binding['journal_id'] not in (None, journal)
            or any(item[key] != binding[key] for key in ('device_id', 'owner_id', 'source_id', 'auth_epoch'))):
        raise Refused('invalid_binding_change')
    previous = c.execute("""SELECT * FROM android_wake_intents WHERE principal=%s AND key_id=%s AND device_id=%s
        AND binding_generation=%s AND identity ? 'verification_endpoint_version'""",
        (*coordinates, binding['generation'])).fetchone()
    if previous:
        if (previous['identity_hash'] != digest or previous['journal_id'] != journal or previous['source_seq'] != sequence
                or previous['identity']['verification_endpoint_version'] != document['endpoint_version']
                or settings['valid_until'] != binding['valid_until']):
            raise Refused('android_wake_verification_conflict')
        return {'wake': wake._view(previous)} | ({'check': 'ok'} if check else {})
    now = c.execute('SELECT clock_timestamp() AS now').fetchone()['now']
    if min(settings['valid_until'], until) <= now or sequence <= binding['after_seq']:
        raise Refused('android_wake_verification_stale')
    if wake._owned(c, actor, item['wake_id']):
        raise Refused('android_wake_verification_conflict')
    if check:
        return {'check': 'ok', 'would_verify': item['wake_id']}
    c.execute('UPDATE android_wake_bindings SET valid_until=%s' + where, (settings['valid_until'], *coordinates))
    result = wake._stage(c, actor, binding, {'device_id': binding['device_id'], 'journal_id': journal,
        'after': binding['after_seq'], 'next_after': sequence, 'events': [item | {'sequence': sequence}]},
        verification_version=document['endpoint_version'])
    return {'wake': result['items'][0]}


def activate(c, actor, binding, where, coordinates, settings, document, check):
    read = document['read_receipt']
    if (not isinstance(read, dict) or set(read) != {'wake_id', 'grok_state', 'native_status'}
            or read['grok_state'] != 'read' or read['native_status'] != 'not_observed'):
        raise Refused('android_wake_read_receipt_required')
    sent = wake._owned(c, actor, read['wake_id'])
    if (not sent or sent['state'] != 'accepted' or sent['device_id'] != binding['device_id']
            or sent['binding_generation'] != binding['generation'] or sent['endpoint'] != binding['endpoint']
            or sent['identity'].get('verification_endpoint_version') != document['endpoint_version']
            or sent['journal_id'] != binding['journal_id'] or sent['source_seq'] != binding['after_seq']
            or settings['valid_until'] != binding['valid_until'] or not binding['live']):
        raise Refused('android_wake_verification_not_accepted')
    if check:
        return {'check': 'ok', 'binding': _view(binding)}
    active = c.execute("""UPDATE android_wake_bindings SET state='active',routine_verified=true,installed_verified=true"""
                       + where + ' RETURNING ' + BINDING, coordinates).fetchone()
    return {'binding': _view(active)}

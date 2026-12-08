"""Text selection on the exact journal revision before recording a reference or hint."""
from functools import lru_cache
from unicodedata import normalize

from pydantic_core import SchemaError, SchemaValidator, core_schema

from . import subscription_transcripts
from .store import APIError

TRANSCRIPT = 'file.transcript.ready'


def _terms(values):
    if (not isinstance(values, list) or not 1 <= len(values) <= 16
            or any(not isinstance(v, str) or not v.strip() or len(v) > 128 or '\x00' in v for v in values)):
        raise APIError('invalid_filter')
    return values


def _fold(value):
    return normalize('NFC', normalize('NFC', value).casefold())


@lru_cache(maxsize=4)
def _pattern(source):
    # Rust regex has a compiled-size limit and no backtracking, backreferences or lookaround.
    try:
        return SchemaValidator(core_schema.str_schema(pattern=source, regex_engine='rust-regex'))
    except SchemaError:
        raise APIError('invalid_filter') from None


def configure(c, selector, terms, predicate, *, mixed_sources):
    if terms is None and predicate is None:
        return
    supported = {'message.created', 'message.edited'}
    if predicate is not None and TRANSCRIPT in selector['kinds']:
        if not subscription_transcripts.reader_ready(c):
            raise APIError('transcript_predicate_unavailable', 409)
        supported.add(TRANSCRIPT)
    if mixed_sources or set(selector['kinds']) - supported:
        raise APIError('invalid_filter')
    if predicate is None:
        selector['text_any'] = _terms(terms)
    else:
        if terms is not None or not isinstance(predicate, dict) or not predicate or predicate.keys() - {
                'words', 'substrings', 'regex', 'exclude_prefixes', 'exclude_own_sends'}:
            raise APIError('invalid_filter')
        for field in ('words', 'substrings', 'exclude_prefixes'):
            if field in predicate:
                _terms(predicate[field])
        if any(not _pattern(r'\A\w+\z').isinstance_python(_fold(term)) for term in predicate.get('words', ())):
            raise APIError('invalid_filter')
        if 'regex' in predicate:
            source = _terms([predicate['regex']])[0]
            if _pattern(source).isinstance_python(''):
                raise APIError('invalid_filter')
        own = predicate.get('exclude_own_sends', False)
        if type(own) is not bool or not any(predicate.values()):
            raise APIError('invalid_filter')
        if own:
            # A rolling install may still have the old metadata-only receipt grants.
            ready = c.execute("""SELECT coalesce(has_column_privilege(r.oid,'outgoing_messages','archive_reference','SELECT')
                AND has_column_privilege(r.oid,'chats','provider_chat','SELECT'),true) AS ok
                FROM (SELECT to_regrole('messaging_subscriptions') AS oid) r""").fetchone()['ok']
            if not ready:
                raise APIError('send_provenance_unavailable', 409)
        selector['text_predicate'] = predicate
    # An older matcher cannot recognize these kinds and emit an unfiltered stream.
    # ANYM-1006 already decodes text: and reads the message body. Keep transcript candidates
    # opaque to that matcher too, otherwise a rolling downgrade would select by caption.
    selector['kinds'] = [('transcript:' if kind == TRANSCRIPT else 'text:') + kind for kind in selector['kinds']]


def public_selector(selector):
    if 'text_any' not in selector and 'text_predicate' not in selector:
        return selector
    return {**selector, 'kinds': [kind.removeprefix('text:').removeprefix('transcript:') for kind in selector['kinds']]}


def compile_matcher(selector):
    """Build a body predicate for an already scoped, exact message or artifact revision."""
    if 'text_any' in selector:
        terms = tuple(term.casefold() for term in selector['text_any'])
        def legacy_matches(body):
            folded = body.casefold()
            return any(term in folded for term in terms)
        return legacy_matches

    predicate = selector['text_predicate']
    words = [_fold(word) for word in predicate.get('words', ())]
    # Validated words consist solely of Unicode word characters, including combining marks.
    whole = _pattern(r'\b(?:' + '|'.join(words) + r')\b') if words else None
    literals = tuple(map(_fold, predicate.get('substrings', ())))
    prefixes = tuple(map(_fold, predicate.get('exclude_prefixes', ())))
    regex = _pattern(predicate['regex']) if 'regex' in predicate else None

    def matches(body):
        folded = _fold(body) if whole or literals or prefixes else ''
        if folded.startswith(prefixes):
            return False
        if whole and whole.isinstance_python(folded) or any(term in folded for term in literals):
            return True
        if regex:
            return len(body) <= 65536 and regex.isinstance_python(body)
        return not (whole or literals)
    return matches


def _own_sends(c, ids, row):
    # Match the confirmed wire receipt when present, including WhatsApp PN/LID aliases.
    # Legacy sends have an exact archive chat and provider ID. Ambiguous receipts stay visible.
    return {entry['id'] for entry in c.execute("""SELECT e.id FROM events e
        JOIN chats ch ON ch.account=e.account AND ch.id=e.snapshot->>'chat'
        JOIN outgoing_messages o ON o.account=e.account AND o.status='sent' AND
            ((o.archive_reference IS NULL AND o.chat=ch.id AND o.provider_message_id=e.snapshot->>'provider_id')
             OR (o.archive_reference->>'provider_chat_id'=ch.provider_chat
                 AND o.archive_reference->>'provider_message_id'=e.snapshot->>'provider_id'))
        WHERE e.id=ANY(%s) AND e.snapshot->>'direction'='outgoing' AND e.snapshot->>'provider_id'<>''
        GROUP BY e.id HAVING count(*)=1 AND bool_and(o.principal=%s AND o.key_id=%s)""",
        (ids, row['principal'], row['key_id']))}


def matching_ids(c, events, row, visible, excluded):
    selector = row['selector']
    ids = [event['id'] for event in events if event['kind'] in selector['kinds']
           and (event['account'], event['snapshot'].get('chat')) in visible
           and (event['account'], event['snapshot'].get('chat')) not in excluded
           and (not selector['direction'] or event['snapshot'].get('direction') == selector['direction'])]
    if not ids:
        return set()
    predicate = selector.get('text_predicate', {})
    own = _own_sends(c, ids, row) if predicate.get('exclude_own_sends') else set()
    wanted = [i for i in ids if i not in own]
    if not wanted:
        return set()
    matches = compile_matcher(selector)
    transcript_ids = {event['id'] for event in events if event['kind'] == TRANSCRIPT}
    matched = subscription_transcripts.matching_ids(c, row['id'], [i for i in wanted if i in transcript_ids], matches)
    messages = [i for i in wanted if i not in transcript_ids]
    if predicate.keys() == {'exclude_own_sends'}:
        matched.update(messages)
    elif messages:
        rows = c.execute("SELECT id,snapshot->>'body' AS body FROM events WHERE id=ANY(%s)", (messages,))
        matched.update(entry['id'] for entry in rows if matches(entry['body'] or ''))
    return matched

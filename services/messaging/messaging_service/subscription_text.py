"""Literal text selection for message events, before a match or delivery hint exists."""


def configure(selector, terms, *, mixed_sources):
    from .store import APIError
    if (mixed_sources or set(selector['kinds']) - {'message.created', 'message.edited'}
            or not isinstance(terms, list) or not 1 <= len(terms) <= 16
            or any(not isinstance(term, str) or not term.strip() or len(term) > 128 or '\x00' in term
                   for term in terms)):
        raise APIError('invalid_filter')
    selector['text_any'] = terms
    # An older matcher only knows literal journal kinds. It must never send an unfiltered stream.
    selector['kinds'] = ['text:' + kind for kind in selector['kinds']]


def public_selector(selector):
    if 'text_any' not in selector:
        return selector
    return {**selector, 'kinds': [kind.removeprefix('text:') for kind in selector['kinds']]}


def matching_ids(c, events, selector, visible, excluded):
    """Read exact event snapshots for just the bounded page and the selected visible chats."""
    terms = tuple(term.casefold() for term in selector['text_any'])
    ids = [event['id'] for event in events if event['kind'] in selector['kinds']
           and (event['account'], event['snapshot'].get('chat')) in visible
           and (event['account'], event['snapshot'].get('chat')) not in excluded
           and (not selector['direction'] or event['snapshot'].get('direction') == selector['direction'])]
    if not ids:
        return set()
    rows = c.execute("SELECT id,snapshot->>'body' AS body FROM events WHERE id=ANY(%s)", (ids,))
    matched = set()
    for row in rows:
        body = (row['body'] or '').casefold()
        if any(term in body for term in terms):
            matched.add(row['id'])
    return matched

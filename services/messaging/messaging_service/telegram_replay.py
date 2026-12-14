"""Keep in-flight Telegram mutations off the reconnect queue."""
import contextlib


@contextlib.contextmanager
def without_transport_replay(client, request):
    """Telethon's sender re-queues every pending request after a reconnect (its own message and session IDs),
    whatever request_retries says. While a mutation is in flight a reconnect first takes THIS request
    out of the pending set and fails its future; when the call ends, however it ends (answer, error, timeout,
    cancellation), every trace of the request is purged from the pending set and the send queue, so no later
    reconnect can send it. A late response is ignored by the sender (no parent request). Other requests, and the
    reconnect itself, are untouched."""
    sender = getattr(client, '_sender', None)
    original = getattr(sender, '_reconnect', None)
    if sender is None or original is None:
        yield
        return

    def ours(state):
        asked = getattr(state, 'request', None)
        return asked is request or getattr(asked, 'query', None) is request

    def forget():
        pending = getattr(sender, '_pending_state', None)
        if isinstance(pending, dict):
            for key in [key for key, state in pending.items() if ours(state)]:
                state = pending.pop(key)
                if not state.future.done():
                    state.future.set_exception(ConnectionError('press_not_replayed'))
        queued = getattr(getattr(sender, '_send_queue', None), '_deque', None)
        if queued is not None:
            for state in [state for state in queued if ours(state)]:
                queued.remove(state)
                if not state.future.done():
                    state.future.cancel()

    async def reconnect(last_error):
        forget()
        return await original(last_error)
    sender._reconnect = reconnect
    try:
        yield
    finally:
        forget()
        if sender.__dict__.get('_reconnect') is reconnect:
            del sender.__dict__['_reconnect']

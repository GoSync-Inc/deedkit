"""Durable, per-account state owned by the holder under its session lock."""
import json
import math
import os
import secrets
import time


def private_write(path, value):
    tmp = path.with_name('.' + path.name + '.' + secrets.token_hex(8))
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as output:
        output.write(value)
        output.flush()
        os.fsync(output.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class FloodWaits:
    """One event loop writes both lanes. Only RPC constructors, DCs and UTC deadlines persist."""

    def __init__(self, directory):
        self.path = directory / '.holder-flood-waits'
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            saved = {}
        if not isinstance(saved, dict) or any(type(v) not in (float, int) or not 0 < v < 2**63
                                              for v in saved.values()):
            raise ValueError('invalid_holder_flood_waits')
        self.deadlines = saved

    @staticmethod
    def key(client, request, dc_id=None):
        dc = dc_id if dc_id is not None else getattr(getattr(client, 'session', None), 'dc_id', 'main')
        return f'{request.CONSTRUCTOR_ID}:{dc}'

    def remaining(self, key):
        return max(0, math.ceil(self.deadlines.get(key, 0) - time.time()))

    def record(self, key, seconds):
        now = time.time()
        self.deadlines = {k: v for k, v in self.deadlines.items() if v > now}
        self.deadlines[key] = max(self.deadlines.get(key, 0), now + seconds)
        private_write(self.path, json.dumps(self.deadlines))

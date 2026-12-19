"""Publish one local supervisor/relay snapshot without unlinking the previous one."""
import errno
import json
import os
import time


def _retry_sharing_violation(operation):
    # Windows readers can block rename and vice versa. The CRT may report only
    # EACCES when opening a file. Keep the wait below one heartbeat interval.
    for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0.32):
        try:
            return operation()
        except PermissionError as exc:
            code = getattr(exc, 'winerror', None)
            if code not in (5, 32, 33) and not (code is None and os.name == 'nt' and exc.errno == errno.EACCES):
                raise
            time.sleep(delay)
    return operation()


def read_state(path):
    return json.loads(_retry_sharing_violation(path.read_bytes))


def publish_state(path, value):
    # Each state file has one writer. Only retry the swap, never a delivery.
    tmp = path.with_suffix('.new')
    tmp.write_text(json.dumps(value, indent=2), encoding='utf-8')
    _retry_sharing_violation(lambda: os.replace(tmp, path))

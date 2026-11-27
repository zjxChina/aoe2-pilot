"""Atomic file transport shared by the XS backend and its experiments."""

from pathlib import Path
import tempfile
import time


def publish(path, payload):
    # Replace a complete message. A sharing violation leaves the old message intact.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".gva-xs-", delete=False) as temp:
        pending = Path(temp.name)
        temp.write(payload)
    try:
        deadline = time.monotonic() + 2.0
        while True:
            try:
                pending.replace(path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    finally:
        pending.unlink(missing_ok=True)

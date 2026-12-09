"""Keep observation milestones and fatal Python tracebacks in one run log."""

import faulthandler
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock


@contextmanager
def runner_diagnostics(output, *, resume):
    with (output / "runner-diagnostics.log").open("a", encoding="utf-8") as log:
        was_enabled = faulthandler.is_enabled()
        faulthandler.enable(file=log, all_threads=True)
        pid = os.getpid()
        lock = Lock()

        def record(event, **details):
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            with lock:
                log.write(json.dumps(dict(event=event, timestamp=timestamp, pid=pid, **details)) + "\n")
                log.flush()

        try:
            record("runner_started", resume=resume)
            yield record
        finally:
            if was_enabled:
                # Keep startup-enabled diagnostics on stderr once this run log closes.
                faulthandler.enable(file=2, all_threads=True)
            else:
                faulthandler.disable()

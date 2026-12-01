"""Share service capacity across workers using the same temporary directory."""
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import gettempdir
from time import sleep

from filelock import FileLock, Timeout


@contextmanager
def service_slot(service, env_key, default=None):
    configured = os.getenv(env_key, default)
    if configured is None:
        yield
        return
    limit = int(configured)
    if limit < 1:
        raise ValueError(f"{env_key} must be positive")
    while True:
        for index in range(limit):
            slot = FileLock(Path(gettempdir()) / f"collage-{service}-{index}.lock")
            try:
                slot.acquire(timeout=0)
            except Timeout:
                continue
            try:
                yield
            finally:
                slot.release()
            return
        sleep(0.05)

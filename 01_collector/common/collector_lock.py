"""Prevent overlapping exports from publishing the same source state."""

from contextlib import contextmanager
import os


class CollectorBusy(ValueError):
    pass


@contextmanager
def collector_lock(root, source):
    path = root / "01_collector" / "state" / f"{source}-export.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        if not handle.read(1):
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise CollectorBusy(f"Another {source} collector is running") from None
        yield

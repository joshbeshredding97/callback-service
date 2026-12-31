"""One bot per data directory, so two processes never trade the same account state."""
from __future__ import annotations

import os
from pathlib import Path


def acquire(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    handle = open(data_dir / "bot.lock", "a+")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"Another bot is already running with data directory {data_dir}") from None
    return handle  # keep referenced for the life of the process

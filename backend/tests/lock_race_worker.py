"""Worker for the multi-process lock race test (a module so spawned processes can import it)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from tik.db import lock


def race(
    worker: int, lock_dir: str, trials: int, no_links: bool, barrier: Any, results: Any
) -> None:
    if no_links:

        def refuse_link(src: object, dst: object) -> None:
            raise OSError(45, "Operation not supported")

        real_fdopen = os.fdopen

        def slow_fdopen(fd: int, *args: Any, **kwargs: Any) -> Any:
            time.sleep(0.02)  # hold the O_EXCL file empty, so rivals must wait for its contents
            return real_fdopen(fd, *args, **kwargs)

        os.link = refuse_link  # type: ignore[assignment]
        os.fdopen = slow_fdopen  # type: ignore[assignment]
    me = lock.LockInfo(hostname=f"machine-{worker}", pid=os.getpid())
    for trial in range(trials):
        barrier.wait()
        result = lock.acquire(Path(lock_dir) / f"lock-{trial}", me)
        holder = result.holder.hostname if result.holder else None
        results.put((trial, worker, result.acquired, result.read_only, holder))

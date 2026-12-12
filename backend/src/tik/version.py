"""The running code's commit: `TIK_COMMIT`, else git, else None.

Images set `TIK_COMMIT` when built. The git fallback reports the HEAD of the checkout the
package sits in, which is the running code only for a source checkout.
"""

from __future__ import annotations

import functools
import os
import subprocess
from pathlib import Path

GIT_TIMEOUT = 2.0  # seconds


@functools.cache
def _from_git() -> str | None:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


def commit() -> str | None:
    env = os.environ.get("TIK_COMMIT", "").strip()
    return env or _from_git()

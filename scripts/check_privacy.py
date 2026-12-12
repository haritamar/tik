#!/usr/bin/env python3
"""Pre-commit privacy hook: block real reports and local data from reaching git.

Blocks:
- anything under data/ or backend/tests/fixtures/
- report-like files (.xls, .xlsx, .xlsm, .ods, .csv, .zip, .pdf, .xml) outside backend/tests/synthetic/
- database files (.db, .sqlite, .sqlite3) anywhere

Usage: check_privacy.py FILE [FILE ...]   (pre-commit passes staged paths)
"""

from __future__ import annotations

import sys
from pathlib import PurePosixPath

BLOCKED_DIRS = ("data/", "backend/tests/fixtures/")
SYNTHETIC_DIR = "backend/tests/synthetic/"
REPORT_EXTS = {".xls", ".xlsx", ".xlsm", ".ods", ".csv", ".zip", ".pdf", ".xml"}
DB_EXTS = {".db", ".sqlite", ".sqlite3"}


def violation(path: str) -> str | None:
    p = path.replace("\\", "/").removeprefix("./")
    ext = PurePosixPath(p).suffix.lower()
    for d in BLOCKED_DIRS:
        if p.startswith(d):
            return f"path under {d} is local-only"
    if ext in DB_EXTS:
        return "database files are never committed"
    if ext in REPORT_EXTS and not p.startswith(SYNTHETIC_DIR):
        return f"{ext} files are allowed only under {SYNTHETIC_DIR}"
    return None


def main(argv: list[str]) -> int:
    bad = [(f, v) for f in argv if (v := violation(f))]
    for f, v in bad:
        print(f"privacy: blocked {f}: {v}", file=sys.stderr)
    if bad:
        print("privacy: real reports and local data must never be committed.", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Per-package coverage gate on top of the global threshold in pyproject.toml.

Reads a coverage.py JSON report and fails if a core package is below its threshold.
Packages that don't exist yet are skipped.

Usage: check_coverage.py backend/coverage.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

CORE_THRESHOLD = 95.0
CORE_PACKAGES = ("importers", "ingest", "reconcile", "analytics", "diagnostics")


def package_coverage(report: dict[str, dict[str, dict[str, int]]], package: str) -> float | None:
    prefix = f"src/tik/{package}/"
    covered = total = 0
    for path, data in report["files"].items():
        if path.replace("\\", "/").startswith(prefix):
            covered += data["summary"]["covered_lines"]
            total += data["summary"]["num_statements"]
    return None if total == 0 else 100.0 * covered / total


def main(argv: list[str]) -> int:
    report = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    failed = False
    for package in CORE_PACKAGES:
        pct = package_coverage(report, package)
        if pct is None:
            print(f"coverage: {package}/ not present yet, skipped")
        elif pct < CORE_THRESHOLD:
            print(f"coverage: {package}/ {pct:.1f}% < {CORE_THRESHOLD}%")
            failed = True
        else:
            print(f"coverage: {package}/ {pct:.1f}% ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

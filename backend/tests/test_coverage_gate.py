"""The per-package coverage gate used in CI."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_coverage.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_coverage", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = load_script()


def report(files: dict[str, tuple[int, int]]) -> dict[str, object]:
    return {
        "files": {
            path: {"summary": {"covered_lines": c, "num_statements": n}}
            for path, (c, n) in files.items()
        }
    }


def write(tmp_path: Path, files: dict[str, tuple[int, int]]) -> str:
    out = tmp_path / "coverage.json"
    out.write_text(json.dumps(report(files)), encoding="utf-8")
    return str(out)


def test_missing_packages_are_skipped(tmp_path: Path) -> None:
    assert gate.main([write(tmp_path, {"src/tik/cli.py": (1, 10)})]) == 0


def test_core_package_below_threshold_fails(tmp_path: Path) -> None:
    path = write(tmp_path, {"src/tik/ingest/a.py": (90, 100), "src/tik/ingest/b.py": (4, 4)})
    assert gate.main([path]) == 1


def test_core_package_at_threshold_passes(tmp_path: Path) -> None:
    path = write(tmp_path, {"src/tik/analytics/xirr.py": (95, 100)})
    assert gate.main([path]) == 0

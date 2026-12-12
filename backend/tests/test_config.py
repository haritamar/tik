from pathlib import Path

import pytest

from tik import config
from tik.config import ConfigError, get_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.sqlite_only
def test_defaults_anchor_to_repo_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TIK_DATA_DIR")
    monkeypatch.chdir(tmp_path)  # the current directory must not matter
    s = get_settings()
    assert s.data_dir == REPO_ROOT / "data"
    assert s.db_url == f"sqlite:///{s.data_dir / 'tik.db'}"
    assert s.raw_store == s.data_dir / "raw"
    assert s.lock_path == s.data_dir / ".lock"
    assert s.backups_dir == s.data_dir / "backups"
    assert not s.data_dir.exists() or s.data_dir.is_dir()  # settings never create anything


def test_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TIK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TIK_DB_URL", "postgresql://x/y")
    s = get_settings()
    assert s.data_dir == tmp_path.resolve()
    assert s.db_url == "postgresql://x/y"


def test_relative_overrides_resolve_against_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TIK_DATA_DIR", "rel")
    monkeypatch.setenv("TIK_RAW_STORE", "rawstore")
    s = get_settings()
    assert s.data_dir == (tmp_path / "rel").resolve()
    assert s.raw_store == (tmp_path / "rawstore").resolve()


def test_outside_checkout_requires_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TIK_DATA_DIR")
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    with pytest.raises(ConfigError, match="TIK_DATA_DIR"):
        get_settings()


def test_is_source_checkout(tmp_path: Path) -> None:
    assert config.is_source_checkout()
    assert not config.is_source_checkout(tmp_path)

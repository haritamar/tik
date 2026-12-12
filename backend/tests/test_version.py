import subprocess
from unittest import mock

import pytest

from tik import version


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    version._from_git.cache_clear()
    monkeypatch.delenv("TIK_COMMIT", raising=False)


def test_the_environment_wins_and_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_COMMIT", "  abc1234\n")
    with mock.patch("subprocess.run") as run:
        assert version.commit() == "abc1234"
    run.assert_not_called()


def test_a_blank_environment_falls_back_to_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIK_COMMIT", "   ")
    done = subprocess.CompletedProcess([], 0, stdout="deadbee\n")
    with mock.patch("subprocess.run", return_value=done) as run:
        assert version.commit() == "deadbee"
        assert version.commit() == "deadbee"
    run.assert_called_once()  # cached
    assert run.call_args.kwargs["timeout"] == version.GIT_TIMEOUT


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError(),
        subprocess.CalledProcessError(128, "git"),
        subprocess.TimeoutExpired("git", 2),
    ],
)
def test_git_failing_gives_none(failure: Exception) -> None:
    with mock.patch("subprocess.run", side_effect=failure):
        assert version.commit() is None


def test_empty_git_output_gives_none() -> None:
    with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="\n")):
        assert version.commit() is None


def test_health_reports_the_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from tik.api.main import create_app

    monkeypatch.setenv("TIK_COMMIT", "abc1234")
    with TestClient(create_app()) as client:
        body = client.get("/api/health").json()
    assert body["commit"] == "abc1234" and body["status"] == "ok"

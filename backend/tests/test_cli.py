import json
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock, patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from uvicorn.config import STARTUP_FAILURE

from tik.cli import SERVE_DIST_ENV, main, serve_app
from tik.config import ConfigError
from tik.db.seed import SEED_MAPPINGS


def test_openapi_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["openapi"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert "/api/health" in schema["paths"]


def test_openapi_to_file(tmp_path: Path) -> None:
    out = tmp_path / "openapi.json"
    assert main(["openapi", "-o", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["info"]["title"] == "tik"


def test_migrate_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["migrate"]) == 0
    assert f"seed mappings: {len(SEED_MAPPINGS)} added" in capsys.readouterr().out


def test_serve_without_build_fails(tmp_path: Path) -> None:
    assert main(["serve", "--dist", str(tmp_path / "missing"), "--no-open"]) == 1


def test_serve_runs_uvicorn(tmp_path: Path) -> None:
    with patch("tik.cli.uvicorn.run") as run, patch("tik.cli.webbrowser.open") as browser:
        assert main(["serve", "--dist", str(tmp_path), "--port", "9001"]) == 0
    browser.assert_called_once_with("http://127.0.0.1:9001/")
    assert run.call_args.kwargs == {"host": "127.0.0.1", "port": 9001, "log_config": None}


@pytest.mark.parametrize(
    ("host", "opened", "hint"),
    [
        ("0.0.0.0", "http://127.0.0.1:9001/", False),
        ("::", "http://[::1]:9001/", False),
        ("localhost", "http://localhost:9001/", False),
        ("::1", "http://[::1]:9001/", False),
        ("192.168.1.5", None, True),
        ("mybox.lan", None, True),
        ("fe80::1", None, True),
    ],
)
def test_serve_opens_an_address_the_app_answers_to(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    host: str,
    opened: str | None,
    hint: bool,
) -> None:
    monkeypatch.setenv("TIK_ALLOW_NETWORK", "1")
    with patch("tik.cli.uvicorn.run"), patch("tik.cli.webbrowser.open") as browser:
        assert main(["serve", "--dist", str(tmp_path), "--port", "9001", "--host", host]) == 0
    out = capsys.readouterr().out
    assert ("TIK_ALLOWED_HOSTS" in out) is hint
    if opened is None:
        browser.assert_not_called()
    else:
        browser.assert_called_once_with(opened)


def test_serve_opens_a_listed_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TIK_ALLOWED_HOSTS", "mybox.lan")
    monkeypatch.setenv("TIK_ALLOW_NETWORK", "1")
    with patch("tik.cli.uvicorn.run"), patch("tik.cli.webbrowser.open") as browser:
        assert (
            main(["serve", "--dist", str(tmp_path), "--port", "9001", "--host", "MyBox.lan"]) == 0
        )
    browser.assert_called_once_with("http://mybox.lan:9001/")
    assert "TIK_ALLOWED_HOSTS" not in capsys.readouterr().out


NETWORK_HOSTS = ["0.0.0.0", "", "::", "[::]", "192.168.1.5", "fe80::1", "mybox.lan", "127.1"]


@pytest.mark.parametrize("host", NETWORK_HOSTS)
@pytest.mark.parametrize("allow", [None, "", "0", "maybe"])
def test_the_local_mode_refuses_to_listen_on_a_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    host: str,
    allow: str | None,
) -> None:
    monkeypatch.setenv("TIK_ALLOWED_HOSTS", "mybox.lan")  # a name to answer to, not a permission
    if allow is not None:
        monkeypatch.setenv("TIK_ALLOW_NETWORK", allow)
    with patch("tik.cli.uvicorn.run") as run, patch("tik.cli.webbrowser.open") as browser:
        assert main(["serve", "--dist", str(tmp_path), "--host", host]) == 1
    run.assert_not_called()
    browser.assert_not_called()
    out = capsys.readouterr().out
    assert "refusing to listen" in out and "TIK_ALLOW_NETWORK=1" in out


@pytest.mark.parametrize("workers", ["1", "2"])
@pytest.mark.parametrize(
    ("name", "value"), [("TIK_CONNECTOR", "disabled"), ("TIK_HOSTING_NOTE_EN", "x" * 301)]
)
def test_serve_says_which_setting_stops_a_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers: str,
    name: str,
    value: str,
) -> None:
    for key, given in {
        "TIK_MODE": "server",
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": "id",
        "TIK_OAUTH_CLIENT_SECRET": "secret",
        "TIK_SESSION_KEY": "k" * 43,
        "TIK_PUBLIC_URL": "https://tik.example",
        "TIK_TASK_JOB": "job",
        name: value,
    }.items():
        monkeypatch.setenv(key, given)
    with patch("tik.cli.uvicorn.run") as run:
        serve = ["serve", "--dist", str(tmp_path), "--no-open", "--workers", workers]
        assert main(serve) == 1
    run.assert_not_called()
    assert f"{name} must be" in capsys.readouterr().out


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "LocalHost", "::1", "[::1]"])
def test_the_local_mode_listens_on_loopback(tmp_path: Path, host: str) -> None:
    with patch("tik.cli.uvicorn.run") as run:
        assert main(["serve", "--dist", str(tmp_path), "--no-open", "--host", host]) == 0
    run.assert_called_once()


def test_sign_in_alone_does_not_make_it_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Google sign-in in the local mode doesn't check for https: not on a network either."""
    for name, value in {
        "TIK_AUTH": "google",
        "TIK_OAUTH_CLIENT_ID": "id",
        "TIK_OAUTH_CLIENT_SECRET": "secret",
        "TIK_SESSION_KEY": "k" * 43,
        "TIK_PUBLIC_URL": "https://tik.example",
    }.items():
        monkeypatch.setenv(name, value)
    serve = ["serve", "--dist", str(tmp_path), "--no-open", "--host", "0.0.0.0"]
    with patch("tik.cli.uvicorn.run") as run:
        assert main(serve) == 1
        run.assert_not_called()
        monkeypatch.setenv("TIK_MODE", "server")
        assert main(serve) == 0
        run.assert_called_once()


def test_the_cli_acts_as_the_local_user(capsys: pytest.CaptureFixture[str]) -> None:
    from tik.config import get_settings
    from tik.db.models import Portfolio
    from tik.db.session import open_database

    assert main(["migrate"]) == 0
    db = open_database(get_settings())
    with db.sessions() as session:
        # Two portfolios with one name: only a database that held several users' can have it.
        session.add_all([Portfolio(name="Same"), Portfolio(name="Same"), Portfolio(name="Other")])
        session.commit()
    db.close()
    capsys.readouterr()
    assert main(["health", "--portfolio", "Same"]) == 1
    assert "several portfolios are named 'Same'; rename one first" in capsys.readouterr().out
    assert main(["health", "--portfolio", "Other"]) == 0


class FakeSupervisor:
    """uvicorn's Multiprocess, without processes: records what it was given, and how they ended."""

    exitcodes: tuple[int | None, ...] = (0, 0)
    made: ClassVar[list["FakeSupervisor"]] = []

    def __init__(self, config: uvicorn.Config, sockets: list[object]) -> None:
        self.config, self.sockets, self.ran = config, sockets, False
        self.processes = [SimpleNamespace(exitcode=code) for code in self.exitcodes]
        FakeSupervisor.made.append(self)

    def run(self) -> None:
        self.ran = True


@pytest.fixture
def hosted_workers(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[FakeSupervisor]]:
    monkeypatch.setenv("TIK_TASK_JOB", "tik-task")  # hosted
    monkeypatch.setenv("TIK_WORKERS", "2")
    monkeypatch.setenv(SERVE_DIST_ENV, "")  # restored after the test (serve sets it)
    monkeypatch.setattr(uvicorn.Config, "bind_socket", lambda self: "socket")
    monkeypatch.setattr("tik.cli.Multiprocess", FakeSupervisor)
    FakeSupervisor.made = []
    yield FakeSupervisor
    FakeSupervisor.exitcodes = (0, 0)


def test_serve_with_workers_runs_each_process_from_the_factory(
    tmp_path: Path, hosted_workers: type[FakeSupervisor]
) -> None:
    assert main(["serve", "--dist", str(tmp_path), "--no-open"]) == 0
    [supervisor] = hosted_workers.made
    assert supervisor.ran and supervisor.sockets == ["socket"]
    config = supervisor.config
    assert (config.app, config.factory, config.workers) == ("tik.cli:serve_app", True, 2)
    assert (config.host, config.port, config.log_config) == ("127.0.0.1", 8000, None)
    assert os.environ[SERVE_DIST_ENV] == str(tmp_path.resolve())
    app = serve_app()  # what each process runs
    assert TestClient(app).get("/api/health").status_code == 200


def test_serve_fails_when_a_worker_failed_to_start(
    tmp_path: Path, hosted_workers: type[FakeSupervisor], capsys: pytest.CaptureFixture[str]
) -> None:
    """The lifespan's checks or the app's configuration failed: uvicorn stopped every process, and
    `tik serve` ends as a failed start (the container fails, not a clean stop)."""
    hosted_workers.exitcodes = (STARTUP_FAILURE, None)
    assert main(["serve", "--dist", str(tmp_path), "--no-open"]) == STARTUP_FAILURE
    assert "couldn't start" in capsys.readouterr().out


@pytest.mark.parametrize("workers", ["1", "2"])
def test_a_server_without_sign_in_never_listens_and_says_why(
    tmp_path: Path,
    hosted_workers: type[FakeSupervisor],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers: str,
) -> None:
    monkeypatch.setenv("TIK_WORKERS", workers)
    monkeypatch.setenv("TIK_MODE", "server")
    monkeypatch.setenv("TIK_ALLOW_NETWORK", "1")  # doesn't weaken server mode
    with patch("tik.cli.uvicorn.run") as run:
        assert main(["serve", "--dist", str(tmp_path), "--no-open", "--host", "0.0.0.0"]) == 1
    run.assert_not_called()
    assert not hosted_workers.made
    assert "TIK_AUTH=oidc or google" in capsys.readouterr().out


def test_serve_fails_with_uvicorns_own_supervisor(tmp_path: Path) -> None:
    """The same with nothing of uvicorn's replaced: `tik serve` reads parts of its supervisor that
    aren't a documented API, so an update that changed them must fail here, not at a hosted start.
    In a process of its own: the supervisor takes over the signal handlers."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TIK_")}
    # A setting only the app itself checks is wrong: it refuses to be made in each worker.
    env |= {"TIK_TASK_JOB": "tik-task", "TIK_ALLOWED_HOSTS": "*", "TIK_DATA_DIR": str(tmp_path)}
    run = "import sys; from tik.cli import main; sys.exit(main(sys.argv[1:]))"
    serve = ["serve", "--dist", str(tmp_path), "--no-open", "--workers", "2", "--port", "0"]
    with subprocess.Popen(
        [sys.executable, "-c", run, *serve],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as process:
        try:
            out, _ = process.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)  # its workers too: they hold the pipe open
            raise
    assert process.returncode == STARTUP_FAILURE, out
    assert "the app couldn't start (ConfigError)" in out  # a worker's log: the factory failed
    assert "the app couldn't start" in out.splitlines(), out  # `tik serve` read its exit code


def test_a_worker_whose_app_cant_be_made_fails_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(SERVE_DIST_ENV, str(tmp_path))
    monkeypatch.setattr("tik.cli.create_app", Mock(side_effect=ConfigError("secret detail")))
    with pytest.raises(SystemExit) as stop:
        serve_app()
    assert stop.value.code == STARTUP_FAILURE
    assert "ConfigError" in caplog.text
    assert "secret detail" not in caplog.text  # the type only


def test_serve_refuses_workers_outside_hosted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TIK_TASK_JOB", raising=False)
    with patch("tik.cli.uvicorn.run") as run:
        assert main(["serve", "--dist", str(tmp_path), "--no-open", "--workers", "2"]) == 1
    run.assert_not_called()
    assert "only hosted" in capsys.readouterr().out


@pytest.mark.parametrize("workers", ["0", "9", "two"])
def test_serve_rejects_a_bad_worker_count(tmp_path: Path, workers: str) -> None:
    with pytest.raises(SystemExit):
        main(["serve", "--dist", str(tmp_path), "--no-open", "--workers", workers])

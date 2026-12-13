"""The guard that keeps unit tests off the network (`no_network` in conftest.py, #79)."""

import socket
import urllib.request

import pytest


def _look_up() -> None:
    socket.getaddrinfo("example.invalid", 443)


def _connect() -> None:
    with socket.socket() as s:
        s.connect(("192.0.2.1", 443))


def _connect_ex() -> None:
    with socket.socket() as s:
        s.connect_ex(("192.0.2.1", 443))


def _urllib() -> None:
    urllib.request.urlopen("https://example.invalid/", timeout=1)


def _curl() -> None:
    from curl_cffi import requests

    requests.get("https://example.invalid/", timeout=1)


@pytest.mark.parametrize("reach", [_look_up, _connect, _connect_ex, _urllib, _curl])
def test_reaching_out_is_refused_and_kept(no_network: list[str], reach: object) -> None:
    assert callable(reach)
    with pytest.raises(AssertionError, match="network access in a unit test"):
        reach()
    assert len(no_network) == 1
    assert "test_no_network.py" in no_network[0]  # the attempt says where it came from
    no_network.clear()  # else this test fails when it ends


def test_this_machine_is_reachable(no_network: list[str]) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        for host in ("127.0.0.1", "localhost"):
            socket.create_connection((host, port), timeout=5).close()
    assert no_network == []

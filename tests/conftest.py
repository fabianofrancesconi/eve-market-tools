"""Test-suite guard: no test may reach the internet.

A test that silently called EVE's servers (ESI, Fuzzwork, zKillboard) passed or
failed with the network: slow or down meant a timeout, an error, or a different
code path. That is how tests/test_regression.py::TestIndDetailSimMeTe was flaky
for months. Every outbound connection is refused here, so such a test fails at
once, every time, naming the host. Loopback stays open for the tests that start
a local server.

To test code that talks to a service, monkeypatch the fetch helper or the
requests session, as the rest of the suite does.
"""
import os
import socket
import traceback

import pytest

_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_GETADDRINFO = socket.getaddrinfo


def _is_local(host):
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = str(host)
    return host in ("", "localhost", "::1", "0.0.0.0") or host.startswith("127.")


class NetworkBlocked(OSError):
    pass


def _blocked(what):
    # NET_TRACE=1 pytest … prints where each attempt came from, for code that
    # swallows the error and quietly retries (it shows up as a slow test).
    if os.environ.get("NET_TRACE"):
        traceback.print_stack(limit=40)
    raise NetworkBlocked(
        f"Test tried to reach {what!r}. Tests must not use the network: "
        f"monkeypatch the fetch helper instead (see tests/conftest.py).")


def _connect(self, address):
    if isinstance(address, tuple) and not _is_local(address[0]):
        _blocked(address[0])
    return _REAL_CONNECT(self, address)


def _connect_ex(self, address):
    if isinstance(address, tuple) and not _is_local(address[0]):
        _blocked(address[0])
    return _REAL_CONNECT_EX(self, address)


def _getaddrinfo(host, *args, **kwargs):
    if not _is_local(host):
        _blocked(host)
    return _REAL_GETADDRINFO(host, *args, **kwargs)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # A blocked call that the code retries must fail at once, not sit out the
    # HTTP retry backoff (0.3 → 0.6 → 1.2 s per call): no waiting in tests.
    from urllib3.util.retry import Retry
    monkeypatch.setattr(Retry, "get_backoff_time", lambda self: 0)
    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    yield

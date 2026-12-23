"""Use actual loopback sockets and a fake registration service."""

from contextlib import ExitStack
from unittest.mock import Mock

import httpx
import pytest

import tests.conftest as targets
from tests.mock_llm_server import start_mock_server


def test_two_registrations_use_distinct_local_listeners(monkeypatch):
    monkeypatch.setattr(targets, "LIVE_TARGET_IS_SHARED", False)
    monkeypatch.setattr(targets, "_EPHEMERAL_REQUESTED", True)
    admin = Mock()
    admin.post.return_value.status_code = 200
    admin.post.return_value.json.side_effect = [{"id": "first"}, {"id": "second"}]
    with ExitStack() as stack, httpx.Client(trust_env=False) as client:
        servers = []
        for _ in range(2):
            fixture = targets.mock_server.__wrapped__(admin)
            stack.callback(fixture.close)
            server = next(fixture)["srv"]
            servers.append(server)
            assert server._httpd.socket.getsockname() == ("127.0.0.1", server.port)
            assert server.url == admin.post.call_args.kwargs["json"]["base_url"]
        first, second = servers
        assert first.port != second.port
        assert client.post(first.url + "/v1/chat/completions", json={"model": "local"}).is_success
        assert first.get_received() == [{"model": "local"}]
        assert second.get_received() == []
    assert admin.delete.call_count == 2
    assert all(server._httpd.socket.fileno() == -1 for server in servers)


def test_registration_failure_releases_the_listener(monkeypatch):
    from tests import mock_llm_server

    monkeypatch.setattr(targets, "LIVE_TARGET_IS_SHARED", False)
    monkeypatch.setattr(targets, "_EPHEMERAL_REQUESTED", True)
    server = start_mock_server()
    monkeypatch.setattr(mock_llm_server, "start_mock_server", lambda: server)
    admin = Mock()
    admin.post.side_effect = RuntimeError("registration failed")
    with pytest.raises(RuntimeError, match="registration failed"):
        next(targets.mock_server.__wrapped__(admin))
    assert server._httpd.socket.fileno() == -1


def test_only_local_mode_offers_test_controls():
    with pytest.raises(ValueError, match="specific interface"):
        start_mock_server(host="0.0.0.0")

    server = start_mock_server()
    try:
        with httpx.Client(base_url=server.url, trust_env=False) as client:
            assert client.get("/received").json() == []
            # Exercise the same handler mode as the bridge, still on loopback.
            server._httpd.local_controls = False
            assert client.get("/v1/models").status_code == 200
            assert client.post("/v1/chat/completions", json={"model": "mock"}).status_code == 200
            assert client.get("/received").status_code == 404
            assert client.delete("/received").status_code == 404
            assert client.post("/received/clear").status_code == 404
            assert client.post("/control", json={"type": "error"}).status_code == 404
            assert server.get_received() == [{"model": "mock"}]
            assert server.clear_queue() == 0
    finally:
        server.stop()

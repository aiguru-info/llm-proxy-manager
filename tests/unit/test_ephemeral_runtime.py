"""Test-only runtime boundaries. All subprocesses and requests are simulated."""

import secrets
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests import _ephemeral as launch
from tests._ephemeral_child import _check_destination


def test_disposable_children_use_the_same_private_directory_and_settings(monkeypatch):
    marker = secrets.token_urlsafe(32)
    for name in (
        "SECRET_KEY",
        "DATABASE_URL",
        "INTEGRATION_PASSPHRASE",
        "CLUSTER_HMAC_KEY",
        "HTTPS_PROXY",
        "PYTHONPATH",
        "HOME",
    ):
        monkeypatch.setenv(name, marker)
    monkeypatch.setenv("KEEPALIVE_ENABLED", "true")
    monkeypatch.setenv("CLUSTER_ENABLED", "true")
    serve = Mock()
    serve.return_value.poll.return_value = None
    bootstrap = Mock()
    monkeypatch.setattr(launch.subprocess, "Popen", serve)
    monkeypatch.setattr(launch.subprocess, "run", bootstrap)
    monkeypatch.setattr(launch, "_ready", lambda port: True)
    monkeypatch.setattr(launch.EphemeralDeployment, "_free_port", staticmethod(lambda: 3010))
    monkeypatch.setattr(launch.atexit, "register", lambda *_: None)
    server = launch.EphemeralDeployment()
    try:
        server.start(secrets.token_urlsafe(24))
        directory = Path(server.tmpdir)
        assert directory.is_dir() and not (directory / ".env").exists()
        serve.assert_called_once()
        bootstrap.assert_called_once()
        for child in (serve, bootstrap):
            command = child.call_args.args[0]
            options = child.call_args.kwargs
            assert "-I" in command
            assert Path(options["cwd"]) == directory
            env = options["env"]
            if marker in env.values():
                pytest.fail("A deployment setting reached the disposable process")
            assert env["HOME"] == str(directory)
            assert env["CLUSTER_ENABLED"] == env["KEEPALIVE_ENABLED"] == "false"
            assert env["SESSION_COOKIE_PATH"] == "/"
            assert env["DATABASE_URL"].endswith(directory.as_posix() + "/ephemeral.db")
            assert env["SECRET_KEY"]
        assert serve.call_args.kwargs["env"] is bootstrap.call_args.kwargs["env"]
        if launch._child_environment(str(directory))["SECRET_KEY"] == env["SECRET_KEY"]:
            pytest.fail("The next disposable run reused a setting")
    finally:
        server.stop()
    assert not directory.exists()


@pytest.mark.parametrize("status", [200, 301, 302, 307, 401, 503])
def test_readiness_is_direct_and_does_not_follow_redirects(monkeypatch, status):
    client = Mock()
    connection = client.return_value
    connection.getresponse.return_value.status = status
    monkeypatch.setattr(launch, "HTTPConnection", client)
    assert launch._ready(3010) is (status == 200)
    client.assert_called_once_with("127.0.0.1", 3010, timeout=2)
    connection.request.assert_called_once_with("GET", "/health")
    connection.close.assert_called_once()


@pytest.mark.parametrize("address", ["192.0.2.10", "0.0.0.0", "::", "127.example.invalid"])
def test_child_refuses_nonlocal_network_activity(address):
    with pytest.raises(PermissionError):
        _check_destination("socket.getaddrinfo", (address, 443))
    for event in ("socket.bind", "socket.connect", "socket.sendto", "socket.sendmsg"):
        with pytest.raises(PermissionError):
            _check_destination(event, (None, (address, 443)))


@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "localhost"])
def test_child_allows_local_services(address):
    _check_destination("socket.getaddrinfo", (address, 3010))
    _check_destination("socket.bind", (None, (address, 3010)))
    _check_destination("socket.connect", (None, (address, 3010)))

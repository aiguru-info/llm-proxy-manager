"""The startup warning must point operators to the gateway's runtime setting."""

import secrets
from unittest.mock import Mock

import pytest

from app import main
from app.cluster import auth
from app.config import Settings, settings


class DatabaseStart(Exception):
    """Stop the lifespan before opening a database or starting any services."""


@pytest.mark.parametrize("kind", ["default", "empty", "spaces", "padded", "configured"])
async def test_saved_key_advice_precedes_database_start(monkeypatch, kind):
    default = Settings.model_fields["secret_key"].default
    generated = secrets.token_urlsafe(48)
    value = {
        "default": default,
        "empty": "",
        "spaces": "  \t",
        "padded": f" {default} ",
        "configured": generated,
    }[kind]
    log = Mock()
    monkeypatch.setattr(main, "logger", log)
    monkeypatch.setattr(auth, "audit_cluster_auth_config", lambda: [])
    monkeypatch.setattr(settings, "secret_key", value)

    async def stop():
        raise DatabaseStart

    monkeypatch.setattr(main, "init_db", stop)
    with pytest.raises(DatabaseStart):
        async with main.lifespan(main.app):
            pytest.fail("The synthetic database boundary was bypassed")

    if default in str(log.mock_calls) or generated in str(log.mock_calls):
        pytest.fail("A setting value appeared in the startup diagnostic")
    log.warning.assert_not_called()
    if kind == "configured":
        log.error.assert_not_called()
    else:
        log.error.assert_called_once()
        message = log.error.call_args.args[0]
        assert "config.secret_key" in message
        assert " SECRET_KEY " in message
        assert "recovery" in message
    assert settings.secret_key == value

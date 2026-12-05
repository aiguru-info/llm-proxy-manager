"""Isolated checks for opt-in shared PostgreSQL settings behavior."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.sql.selectable import Select

from app import shared_postgres_settings as shared
from app.config import settings


@pytest.fixture
def shared_mode(monkeypatch):
    monkeypatch.setenv(shared._FLAG, "true")
    monkeypatch.setattr(settings, "cluster_enabled", False)
    monkeypatch.setattr(settings, "cot_max_iterations", 1)
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", "")
    monkeypatch.setattr(shared, "_baseline", None)
    monkeypatch.setattr(shared, "_lock", None)
    shared.initialize("postgresql")
    yield
    # Singleton changes must not leak to other tests.
    monkeypatch.setattr(settings, "cot_max_iterations", 1)
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", "")


def test_opt_in_and_incompatible_modes(monkeypatch):
    monkeypatch.delenv(shared._FLAG, raising=False)
    assert shared.enabled() is False
    shared.initialize("sqlite")
    monkeypatch.setenv(shared._FLAG, "true")
    monkeypatch.setattr(settings, "cluster_enabled", False)
    with pytest.raises(RuntimeError, match="require PostgreSQL"):
        shared.initialize("sqlite")
    monkeypatch.setattr(settings, "cluster_enabled", True)
    with pytest.raises(RuntimeError, match="cluster sync off"):
        shared.initialize("postgresql")
    monkeypatch.setenv(shared._FLAG, "unexpected")
    with pytest.raises(RuntimeError, match="invalid"):
        shared.enabled()


def test_snapshot_restores_captured_default_and_rejects_bad_policy(shared_mode):
    shared._apply(shared._snapshot([SimpleNamespace(key="cot_max_iterations", value="3")]))
    assert settings.cot_max_iterations == 3
    shared._apply(shared._snapshot([]))
    assert settings.cot_max_iterations == 1
    with pytest.raises(ValueError):
        shared._snapshot(
            [SimpleNamespace(key="compliance_system_blocked_companies", value="broken")]
        )
    assert settings.cot_max_iterations == 1


@pytest.mark.asyncio
async def test_refresh_serializes_reads_and_invalidates_policy(shared_mode, monkeypatch):
    from app.compliance import policy
    from app.models import database

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    queries = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, statement):
            queries.append(statement)
            if len(queries) == 1:
                first_entered.set()
                await release_first.wait()
                value = "2"
            else:
                value = "3"
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(
                    all=lambda: [SimpleNamespace(key="cot_max_iterations", value=value)]
                )
            )

    monkeypatch.setattr(database, "AsyncSessionLocal", Session)
    policy._BLOCKLIST_CACHE["warm"] = (9999999999, {"old"})
    a = asyncio.create_task(shared.refresh())
    await first_entered.wait()
    b = asyncio.create_task(shared.refresh())
    await asyncio.sleep(0)
    assert len(queries) == 1
    release_first.set()
    await asyncio.gather(a, b)
    assert len(queries) == 2
    assert settings.cot_max_iterations == 3
    assert policy._BLOCKLIST_CACHE == {}


class FakeDB:
    def __init__(self):
        self.committed = False
        self.rolled_back = False
        self.statements = []

    async def execute(self, statement, *args):
        self.statements.append(statement)
        if isinstance(statement, Select):
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(
                    all=lambda: [
                        SimpleNamespace(key="compliance_system_blocked_companies", value="[]")
                    ]
                )
            )
        return None

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


@pytest.mark.asyncio
async def test_policy_reason_and_failed_audit_roll_back_without_applying(shared_mode, monkeypatch):
    from app import compliance

    db = FakeDB()
    with pytest.raises(HTTPException) as missing:
        await shared.save(
            db, {"compliance_system_blocked_companies": '["anthropic"]'}, None, "admin"
        )
    assert missing.value.status_code == 422
    assert db.rolled_back and not db.committed
    assert settings.compliance_system_blocked_companies == ""

    db = FakeDB()
    monkeypatch.setattr(
        compliance,
        "emit_policy_change",
        AsyncMock(side_effect=RuntimeError("audit failure")),
    )
    with pytest.raises(RuntimeError, match="audit failure"):
        await shared.save(
            db,
            {"compliance_system_blocked_companies": '["anthropic"]'},
            "reason",
            "admin",
        )
    assert db.rolled_back and not db.committed
    assert settings.compliance_system_blocked_companies == ""


@pytest.mark.asyncio
async def test_policy_save_audits_and_applies_after_commit(shared_mode, monkeypatch):
    from app import compliance

    db = FakeDB()
    audit = AsyncMock()
    monkeypatch.setattr(compliance, "emit_policy_change", audit)
    await shared.save(
        db, {"compliance_system_blocked_companies": '["anthropic"]'}, "reason", "admin"
    )
    assert db.committed and not db.rolled_back
    assert settings.compliance_system_blocked_companies == '["anthropic"]'
    assert audit.await_count == 1
    assert audit.await_args.kwargs["commit"] is False


@pytest.mark.asyncio
async def test_admission_fails_closed_and_refreshes_once_per_stream(shared_mode, monkeypatch):
    from fastapi.responses import StreamingResponse

    from app.main import shared_postgres_settings_admission

    request = SimpleNamespace(url=SimpleNamespace(path="/v1/messages"))
    calls = []

    async def call_next(_request):
        async def chunks():
            yield b"one"
            yield b"two"

        return StreamingResponse(chunks())

    async def fail():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(shared, "refresh", fail)
    response = await shared_postgres_settings_admission(request, call_next)
    assert response.status_code == 503

    async def refresh():
        calls.append(1)

    monkeypatch.setattr(shared, "refresh", refresh)
    response = await shared_postgres_settings_admission(request, call_next)
    assert [chunk async for chunk in response.body_iterator] == [b"one", b"two"]
    assert len(calls) == 1


def test_bad_policy_environment_default_fails_closed(monkeypatch):
    monkeypatch.setenv(shared._FLAG, "true")
    monkeypatch.setattr(settings, "cluster_enabled", False)
    monkeypatch.setattr(settings, "compliance_system_blocked_companies", "not-json")
    monkeypatch.setattr(shared, "_baseline", None)
    monkeypatch.setattr(shared, "_lock", None)
    shared.initialize("postgresql")
    with pytest.raises(ValueError):
        shared._snapshot([])


@pytest.mark.asyncio
async def test_shared_per_key_policy_ignores_stale_cache_and_fails_closed(shared_mode):
    from app.compliance import policy

    policy._BLOCKLIST_CACHE["key"] = (9999999999, {"stale"})
    db = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError("database unavailable")))
    with pytest.raises(RuntimeError, match="database unavailable"):
        await policy.get_effective_blocklist(db, "key")
    with pytest.raises(RuntimeError, match="database unavailable"):
        await policy.get_effective_policy(db, "key")
    with pytest.raises(ValueError):
        policy._coerce_list('{"invalid":"policy"}')
    policy._BLOCKLIST_CACHE.clear()


@pytest.mark.asyncio
async def test_memory_skips_injection_when_policy_unavailable(shared_mode, monkeypatch):
    from app import compliance
    from app.memory import store
    from app.memory.inject import maybe_inject_memory

    monkeypatch.setattr(settings, "caller_memory_enabled", True)
    monkeypatch.setattr(
        compliance,
        "get_effective_blocklist",
        AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    get = AsyncMock()
    monkeypatch.setattr(store, "get", get)
    body = {"messages": []}
    result, injected = await maybe_inject_memory(
        None,
        body=body,
        api_key_id="fixture",
        conversation_id="fixture",
        memory_tag=None,
        endpoint="messages",
    )
    assert result is body and not injected
    get.assert_not_awaited()

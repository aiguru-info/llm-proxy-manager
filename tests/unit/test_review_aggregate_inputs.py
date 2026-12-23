"""Only counts and one-use source labels may reach a traffic reviewer."""

import json
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.keys import generate_api_key
from app.config import settings
from app.models.db import ActivityLog, ApiKey, ApiKeyAiReview, BlockedIp
from app.monitoring import ai_rate_limiter as limiter

IP = "192.0.2.67"
OTHER = "2001:db8::8"
KEY = "sample-id"
PRIVATE = "private-example"


def _activity(ip=IP, *, key=KEY, age=2, kind="llm_request", **extra):
    return ActivityLog(
        api_key_id=key,
        event_type=kind,
        created_at=datetime.now(UTC) - timedelta(minutes=age),
        message=PRIVATE,
        severity="warning" if ip == OTHER else "info",
        event_meta={
            "client_ip": ip,
            "client_ip_inside": "192.0.2.68",
            "request_preview": PRIVATE,
            "api_key_prefix": PRIVATE,
            "model": PRIVATE,
            "cost_class": PRIVATE,
            "in_tok": 15,
            **extra,
        },
    )


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'review.db'}")
    try:
        async with engine.begin() as conn:
            for model in (ApiKey, ApiKeyAiReview, ActivityLog, BlockedIp):
                await conn.run_sync(model.__table__.create)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            for key in (KEY, "other"):
                db.add(
                    ApiKey(
                        id=key,
                        name=PRIVATE,
                        key_prefix="example",
                        key_hash=generate_api_key()[1],
                    )
                )
            await db.commit()
        monkeypatch.setattr(settings, "ai_rate_limiter_internal_api_key", secrets.token_hex(24))
        monkeypatch.setattr(settings, "ai_rate_limiter_auto_apply", False)
        fail = AsyncMock(side_effect=AssertionError)
        monkeypatch.setattr(limiter, "post_internal_messages", fail)
        yield sessions, engine
    finally:
        await engine.dispose()


def _reply(verdict, **rest):
    text = json.dumps({"verdict": verdict, **rest})
    return SimpleNamespace(status_code=200, json=lambda: {"content": [{"text": text}]})


def _counts(request):
    assert request["headers"]["X-Internal-Source"] == "ai_rate_limiter"
    messages = request["json"]["messages"]
    assert len(messages) == 1
    prompt = messages[0]["content"]
    assert all(value not in prompt for value in (KEY, PRIVATE, IP, OTHER, "192.0.2.68"))
    summary = json.loads(prompt.splitlines()[-1])
    expected = {"total_requests", "error_count", "unique_ips", "unique_models", "sources"}
    assert set(summary) == expected
    return summary


async def test_only_recent_external_requests_for_one_key_contribute(store, monkeypatch):
    sessions, engine = store
    async with sessions() as db:
        db.add_all(
            [
                _activity(),
                _activity(),
                _activity(OTHER),
                _activity(key="other"),
                _activity(kind="keepalive_probe"),
                _activity(internal_source="ai_rate_limiter"),
                _activity(internal_source="other"),
                _activity(age=60),
                _activity(age=-5),
            ]
        )
        await db.commit()

    statements = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def observe(conn, cursor, statement, parameters, context, executemany):
        if "FROM activity_log" in statement:
            statements.append(statement)

    calls = []

    async def fake(**kwargs):
        stats = _counts(kwargs)
        calls.append(stats)
        source = next(iter(stats["sources"]))
        return _reply("block_ip", source=source, reasoning=source)

    monkeypatch.setattr(limiter, "post_internal_messages", fake)
    async with sessions() as db:
        result = await limiter.review_one_key(db, await db.get(ApiKey, KEY))
        assert result["verdict"] == "block_ip" and not result["auto_applied"]
        assert await db.get(BlockedIp, IP) is None
        saved = await db.get(ApiKeyAiReview, result["review_id"])
        assert saved.suggested_block_ip == IP
        assert "top_source_ips" not in saved.stats_summary
        assert PRIVATE not in json.dumps(saved.stats_summary)
        assert saved.llm_reasoning == "source 1"
    assert len(statements) == len(calls) == 1
    assert "activity_log.message" not in statements[0]
    selected = statements[0].replace("JSON_EXTRACT(activity_log.event_meta,", "")
    assert "activity_log.event_meta" not in selected
    assert calls[0]["total_requests"] == 3 and calls[0]["error_count"] == 1
    assert calls[0]["unique_ips"] == 2 and calls[0]["unique_models"] == 1
    assert list(calls[0]["sources"].values()) == [2, 1]


async def test_skip_internal_only_and_inactive_keys(store):
    sessions, _ = store
    async with sessions() as db:
        db.add(_activity(internal_source="ai_rate_limiter"))
        await db.commit()
        key = await db.get(ApiKey, KEY)
        assert await limiter.review_one_key(db, key) is None
        key.enabled = False
        db.add(_activity())
        await db.commit()
        assert await limiter.review_one_key(db, key) is None
        limiter.post_internal_messages.assert_not_called()


@pytest.mark.parametrize("deleted", [True, False])
async def test_key_revoked_while_waiting_for_reply(store, monkeypatch, deleted):
    sessions, _ = store
    monkeypatch.setattr(settings, "ai_rate_limiter_auto_apply", True)

    async def fake(**kwargs):
        source = next(iter(_counts(kwargs)["sources"]))
        async with sessions() as other:
            key = await other.get(ApiKey, KEY)
            if deleted:
                key.deleted_at = datetime.now(UTC)
            else:
                key.enabled = False
            await other.commit()
        return _reply("block_ip", source=source)

    monkeypatch.setattr(limiter, "post_internal_messages", fake)
    async with sessions() as db:
        db.add(_activity())
        await db.commit()
        assert await limiter.review_one_key(db, await db.get(ApiKey, KEY)) is None
        assert (await db.execute(select(ApiKeyAiReview))).first() is None
        assert await db.get(BlockedIp, IP) is None


@pytest.mark.parametrize("mode", ["label", "replay", "raw", "unrecognized"])
async def test_apply_only_a_label_from_this_request(store, monkeypatch, mode):
    sessions, _ = store
    monkeypatch.setattr(settings, "ai_rate_limiter_auto_apply", True)
    _, previous = limiter.build_prompt({"top_source_ips": {IP: 1}})

    async def fake(**kwargs):
        label = next(iter(_counts(kwargs)["sources"]))
        if mode == "replay":
            label = next(iter(previous))
        if mode == "raw":
            return _reply("block_ip", ip=IP)
        if mode == "unrecognized":
            return _reply([], source=label, reasoning="uncertain")
        return _reply("block_ip", source=label)

    monkeypatch.setattr(limiter, "post_internal_messages", fake)
    async with sessions() as db:
        db.add(_activity())
        await db.commit()
        result = await limiter.review_one_key(db, await db.get(ApiKey, KEY))
        valid = mode == "label"
        assert result["auto_applied"] is valid
        assert result["verdict"] == ("block_ip" if valid else "watch")
        assert (await db.get(BlockedIp, IP) is not None) is valid


async def test_cap_applies_after_internal_traffic_is_excluded(store):
    sessions, _ = store
    async with sessions() as db:
        db.add(_activity(OTHER, age=10))
        db.add_all([_activity() for _ in range(2000)])
        db.add(_activity(age=1, internal_source="ai_rate_limiter"))
        await db.commit()
        stats = await limiter._recent_stats(db, KEY, 30)
        assert stats["total_requests"] == 2000
        assert stats["top_source_ips"] == {IP: 2000}
        assert stats["error_count"] == 0


async def test_transport_errors_leave_no_review_and_no_details(store, monkeypatch, caplog):
    sessions, _ = store
    failure = AsyncMock(side_effect=RuntimeError(PRIVATE))
    monkeypatch.setattr(limiter, "post_internal_messages", failure)
    async with sessions() as db:
        db.add(_activity())
        await db.commit()
        assert await limiter.review_one_key(db, await db.get(ApiKey, KEY)) is None
        assert (await db.execute(select(ApiKeyAiReview))).first() is None
    failure.assert_awaited_once()
    assert PRIVATE not in caplog.text and IP not in caplog.text


@pytest.mark.parametrize("path", ["/api/keys/sample-id/ai-reviews", "/api/admin/blocked-ips"])
async def test_operator_lists_and_denials_are_private(store, path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api import ai_rate_limiter, blocked_ips
    from app.auth.admin import AdminUser, require_admin
    from app.models.database import get_db

    sessions, _ = store
    app = FastAPI()
    app.include_router(ai_rate_limiter.router)
    app.include_router(blocked_ips.router)

    async def local_db():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = local_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://unit.test") as client:
        denied = await client.get(path)
        assert denied.status_code == 401
        assert denied.headers.get("cache-control") == "private, no-store"
        app.dependency_overrides[require_admin] = lambda: AdminUser("fixture", "operator", "admin")
        accepted = await client.get(path)
        assert accepted.status_code == 200 and accepted.json() == []
        assert accepted.headers.get("cache-control") == "private, no-store"

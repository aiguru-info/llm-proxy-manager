from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import memory_scoped
from app.auth.keys import generate_api_key
from app.models.database import get_db
from app.models.db import ApiKey, Base


@pytest.mark.asyncio
async def test_two_api_keys_can_manage_the_same_conversation_independently(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("app.memory.store._get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr("app.memory.store._fallback", {})
    app = FastAPI()
    app.include_router(memory_scoped.router)

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    root = "/v1/memory/conversations"
    room = f"{root}/shared-room"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        headers = []
        async with sessions() as db:
            for label in ("one", "two"):
                raw, digest = generate_api_key()
                db.add(ApiKey(id=label, name=label, key_hash=digest, key_prefix="test"))
                headers.append({"x-api-key": raw})
            await db.commit()
        first, second = headers
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            for caller, value in ((first, "first"), (second, "second")):
                r = await client.put(f"{room}/note", headers=caller, json={"content": value})
                assert r.status_code == 200
            for caller, value in ((first, "first"), (second, "second")):
                assert (await client.get(root, headers=caller)).json()[0][
                    "conversation_id"
                ] == "shared-room"
                entries = (await client.get(room, headers=caller)).json()
                assert [e["content"] for e in entries] == [value]
            assert (await client.delete(f"{room}/note", headers=first)).status_code == 200
            assert (await client.get(room, headers=first)).json() == []
            assert (await client.delete(room, headers=first)).json()["memory_rows_tombstoned"] == 0
            assert (await client.get(room, headers=second)).json()[0]["content"] == "second"
            assert (await client.delete(room, headers=second)).json()["memory_rows_tombstoned"] == 1
            assert (await client.get(root, headers=second)).json() == []
    finally:
        await engine.dispose()

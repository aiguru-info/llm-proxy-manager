"""Pool budgets and PostgreSQL stale-connection recovery."""

import os
import subprocess
import sys

import pytest
from sqlalchemy.engine import make_url

_POOL_PROBE = """
import json
from app.models.database import engine
pool = engine.pool
print(json.dumps({"size": pool.size(), "overflow": pool._max_overflow,
                  "pre_ping": pool._pre_ping, "recycle": pool._recycle}))
"""


def run_probe(db_url, size):
    env = os.environ.copy()
    env.update(DATABASE_URL=db_url, POSTGRES_POOL_SIZE=str(size), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-c", _POOL_PROBE], env=env, text=True, capture_output=True
    )


def test_sqlite_pool_remains_fixed_at_50(tmp_path):
    import json

    result = run_probe("sqlite+aiosqlite:///" + str(tmp_path / "fixture.db"), 3)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "size": 50,
        "overflow": 0,
        "pre_ping": False,
        "recycle": -1,
    }


def test_postgres_pool_is_per_process_and_fixed():
    import json

    result = run_probe("postgresql+asyncpg://fixture:fixture@127.0.0.1/llmproxy_test_unused", 3)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"size": 3, "overflow": 0, "pre_ping": True, "recycle": -1}


@pytest.mark.parametrize("value", [0, -1, "not-an-integer"])
def test_invalid_postgres_pool_size_fails_fast(value):
    result = run_probe("postgresql+asyncpg://fixture:fixture@127.0.0.1/llmproxy_test_unused", value)
    assert result.returncode != 0
    assert "POSTGRES_POOL_SIZE" in result.stderr


def test_postgres_pool_reconnects_after_idle_backend_is_terminated():
    url = os.environ.get("LLMPROXY_TEST_POSTGRES_POOL_URL")
    if not url:
        pytest.skip("LLMPROXY_TEST_POSTGRES_POOL_URL is not configured")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+asyncpg" and parsed.database.startswith(
        "llmproxy_test_"
    )
    env = os.environ.copy()
    env.update(DATABASE_URL=url, POSTGRES_POOL_SIZE="1", PYTHONDONTWRITEBYTECODE="1")
    code = """
import asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.models.database import engine
from app.config import settings

async def test():
    observer = create_async_engine(settings.database_url, pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as connection:
            old_pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        async with observer.connect() as connection:
            result = await connection.execute(
                text("SELECT pg_terminate_backend(:pid)"), {"pid": old_pid}
            )
            assert result.scalar_one()
        async with engine.connect() as connection:
            new_pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            assert new_pid != old_pid
            assert (await connection.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await observer.dispose()
        await engine.dispose()

asyncio.run(test())
"""
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, text=True, capture_output=True, timeout=30
    )
    assert result.returncode == 0, result.stderr

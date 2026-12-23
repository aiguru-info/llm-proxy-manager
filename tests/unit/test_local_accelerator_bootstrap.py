"""Fresh native install using the actual settings, database and admin CLI."""

import asyncio
import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path


def test_native_first_run(tmp_path):
    # Neither the checkout's .env nor the operator's home may supply the installation.
    home = tmp_path / "new profile"
    home.mkdir()
    db = home / ".llm-proxy" / "llmproxy.db"
    safe = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
    env = {name: os.environ[name] for name in safe if name in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PYTHONPATH=os.pathsep.join(str(Path(p).resolve()) for p in sys.path if p),
        PYTHONDONTWRITEBYTECODE="1",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        SECRET_KEY=secrets.token_urlsafe(48),
    )
    if sys.platform != "win32":
        # Exercise the same workflow with an explicit, portable SQLite location.
        db.parent.mkdir()
        env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db.as_posix()}"
    else:
        assert not db.parent.exists()

    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=home,
        env=env,
        capture_output=True,
        timeout=120,
    )
    if result.returncode:
        steps = (b"database", b"bootstrap", b"reopen", b"access")
        reached = [s.decode() for s in steps if s in result.stdout.splitlines()]
        raise AssertionError(f"Native startup failed after steps {reached}")
    assert db.is_file()


async def _first_run():
    import httpx
    from sqlalchemy import text

    from app.main import app
    from app.models.database import engine, init_db

    expected = Path.cwd() / ".llm-proxy" / "llmproxy.db"
    assert Path(engine.url.database) == expected
    assert not expected.exists()
    await init_db()
    async with engine.connect() as db:
        assert await db.scalar(text("SELECT count(*) FROM users")) == 0
    await engine.dispose()
    print("database", flush=True)

    # Run bootstrap exactly as in the native quickstart. Supply input only on stdin.
    password = secrets.token_urlsafe(24)
    for value, success in [(password, True), (secrets.token_urlsafe(24), False)]:
        command = subprocess.run(
            [sys.executable, "-m", "app.auth.bootstrap"],
            input=(value + "\n").encode(),
            capture_output=True,
            timeout=30,
        )
        assert (command.returncode == 0) is success
        assert value.encode() not in command.stdout + command.stderr
        if not success:
            assert b"empty user table" in command.stderr

    print("bootstrap", flush=True)
    await init_db()
    async with engine.connect() as db:
        assert await db.scalar(text("PRAGMA quick_check")) == "ok"
        assert await db.scalar(text("SELECT count(*) FROM users")) == 1

    print("reopen", flush=True)
    path = "/api/local/accelerators"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://test.invalid",
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as browser:
        assert (await browser.get(path)).status_code == 401
        body = {"username": "admin", "password": password}
        assert (await browser.post("/api/auth/login", json=body)).status_code == 200
        reply = await browser.get(path)
        assert reply.status_code == 200
        assert reply.headers["cache-control"] == "private, no-store"
        assert reply.json()["enabled"] is False
        assert reply.json()["accelerators"] == []
        assert (await browser.post("/api/auth/logout")).status_code == 200
        assert (await browser.get(path)).status_code == 401
    await engine.dispose()
    print("access", flush=True)


if __name__ == "__main__":
    from tools.run_unit_suite_hermetic import _guarded_connect

    socket.socket.connect = _guarded_connect
    asyncio.run(_first_run())

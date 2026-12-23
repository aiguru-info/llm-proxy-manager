"""v5.0.4 — cursor-oauth JWT expiry monitor.

Pins:

- ``_decode_jwt_exp`` extracts the ``exp`` claim from a real
  Cursor-shape token (synthesized as ``user_<id>::<JWT>``) and from a
  bare JWT.
- ``_run_one_sweep`` backfills ``Provider.oauth_expires_at`` when NULL
  and produces a per-provider snapshot with days_left.
- The warn flag fires when days_left <= threshold.
- Providers without an applicable expiry are ignored.
- Malformed/missing tokens don't break the sweep.
"""

import base64
import json
import time

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import database
from app.models.db import ActivityLog, Base, Provider
from app.monitoring import cursor_oauth_expiry_monitor as monitor
from app.monitoring.cursor_oauth_expiry_monitor import (
    _days_until,
    _decode_jwt_exp,
    _run_one_sweep,
    get_last_sweep,
)


@pytest.fixture
async def sessions(monkeypatch):
    """Keep the sweep, its warnings and its last result local to this test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "AsyncSessionLocal", factory)
        monkeypatch.setattr(monitor, "_LAST_SWEEP", get_last_sweep())
        yield factory
    finally:
        await engine.dispose()


def _make_jwt(payload: dict) -> str:
    """Minimal JWT — header.payload.signature with the signature
    unverified (we don't check it; only the payload's exp claim)."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.unverified-signature"


# ── _decode_jwt_exp ───────────────────────────────────────────────────


def test_decode_jwt_exp_from_synthesized_cursor_token():
    """Cursor synthesizes the api_key as ``user_<id>::<JWT>`` — the
    decoder must split on ``::`` first."""
    exp_ts = 9999999999
    jwt = _make_jwt({"exp": exp_ts, "scope": "openid offline_access"})
    cursor_token = f"user_01ABC::{jwt}"
    assert _decode_jwt_exp(cursor_token) == float(exp_ts)


def test_decode_jwt_exp_from_bare_jwt():
    jwt = _make_jwt({"exp": 12345})
    assert _decode_jwt_exp(jwt) == 12345.0


def test_decode_jwt_exp_handles_missing_exp():
    jwt = _make_jwt({"scope": "openid"})
    assert _decode_jwt_exp(jwt) is None


def test_decode_jwt_exp_handles_garbage_token():
    assert _decode_jwt_exp("not a jwt") is None
    assert _decode_jwt_exp("") is None
    assert _decode_jwt_exp(None) is None
    assert _decode_jwt_exp("xx.yy") is None  # too few segments to be JWT
    assert _decode_jwt_exp("header.NOTBASE64.sig") is None


# ── _days_until ──────────────────────────────────────────────────────


def test_days_until_handles_none():
    assert _days_until(None) is None


def test_days_until_positive_for_future():
    future = time.time() + 86400 * 30
    assert _days_until(future) == pytest.approx(30, abs=0.01)


def test_days_until_negative_for_past():
    past = time.time() - 86400 * 5
    assert _days_until(past) < 0


# ── _run_one_sweep ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_one_sweep_backfills_oauth_expires_at_when_null(sessions):
    exp_ts = time.time() + 86400 * 30  # 30 days out
    jwt = _make_jwt({"exp": int(exp_ts), "scope": "offline_access"})
    async with sessions() as db:
        db.add(
            Provider(
                id="cur1",
                name="Cursor",
                provider_type="cursor-oauth",
                enabled=True,
                priority=10,
                api_key=f"user_1::{jwt}",
            )
        )
        await db.commit()

    snapshots = await _run_one_sweep()
    cur1 = next((s for s in snapshots if s["provider_id"] == "cur1"), None)
    assert cur1 is not None
    assert cur1["days_left"] == pytest.approx(30, abs=0.5)
    assert cur1["warn"] is False
    assert cur1["jwt_expires_at"] is not None

    # Persisted to the row
    async with sessions() as db:
        r = await db.execute(select(Provider).where(Provider.id == "cur1"))
        p = r.scalar_one()
        assert p.oauth_expires_at is not None


@pytest.mark.asyncio
async def test_run_one_sweep_warn_when_under_threshold(sessions):
    exp_ts = time.time() + 86400 * 7  # 7 days out
    jwt = _make_jwt({"exp": int(exp_ts)})
    async with sessions() as db:
        db.add(
            Provider(
                id="cur1",
                name="Cursor",
                provider_type="cursor-oauth",
                enabled=True,
                priority=10,
                api_key=f"user_1::{jwt}",
            )
        )
        await db.commit()

    snapshots = await _run_one_sweep(warn_threshold_days=14)
    cur1 = next((s for s in snapshots if s["provider_id"] == "cur1"), None)
    assert cur1 is not None
    assert cur1["warn"] is True
    assert cur1["days_left"] == pytest.approx(7, abs=0.5)

    # A repeated sweep inside the warning window must not add a second alert.
    await _run_one_sweep(warn_threshold_days=14)
    async with sessions() as db:
        warning = (await db.execute(select(ActivityLog))).scalar_one()
        assert warning.provider_id == "cur1"
        assert warning.event_type == "oauth_expiry_warning"


@pytest.mark.asyncio
async def test_run_one_sweep_ignores_non_cursor_oauth_providers(sessions):
    async with sessions() as db:
        db.add(
            Provider(
                id="oai1",
                name="OpenAI",
                provider_type="openai",
                enabled=True,
                priority=10,
                api_key="sk-not-a-jwt",
            )
        )
        await db.commit()
    snapshots = await _run_one_sweep()
    # This provider has neither a stored expiry nor a Cursor token.
    assert not any(s["provider_id"] == "oai1" for s in snapshots)


@pytest.mark.asyncio
async def test_run_one_sweep_handles_malformed_token(sessions):
    async with sessions() as db:
        db.add(
            Provider(
                id="cur1",
                name="Cursor-broken",
                provider_type="cursor-oauth",
                enabled=True,
                priority=10,
                api_key="this-is-not-a-jwt-at-all",
            )
        )
        await db.commit()
    snapshots = await _run_one_sweep()
    cur1 = next((s for s in snapshots if s["provider_id"] == "cur1"), None)
    assert cur1 is not None
    # No exp could be decoded → days_left None, no warn
    assert cur1["days_left"] is None
    assert cur1["warn"] is False


@pytest.mark.asyncio
async def test_get_last_sweep_returns_snapshot(sessions):
    """Admin endpoint consumes this — make sure it round-trips through
    the module-level state."""
    exp_ts = time.time() + 86400 * 30
    jwt = _make_jwt({"exp": int(exp_ts)})
    async with sessions() as db:
        db.add(
            Provider(
                id="cur1",
                name="Cursor",
                provider_type="cursor-oauth",
                enabled=True,
                priority=10,
                api_key=f"user_1::{jwt}",
            )
        )
        await db.commit()
    await _run_one_sweep()
    snap = get_last_sweep()
    assert snap["last_sweep_ts"] is not None
    assert any(p["provider_id"] == "cur1" for p in snap["providers"])
    assert snap["warn_threshold_days"] == 15  # v5.4.4 bumped 14 → 15 per operator ask

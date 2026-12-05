"""
Admin session authentication.
Web UI uses cookie-based sessions (persisted to SQLite); API callers use x-api-key.
"""

import logging
import os
import secrets
import time
from dataclasses import dataclass

import bcrypt as _bcrypt_lib
from fastapi import HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import AsyncSessionLocal
from app.models.db import Session, User

logger = logging.getLogger(__name__)

SESSION_TTL_SEC = 86400 * 7  # 7-day rolling sessions
SESSION_IDLE_SEC = 86400  # Extend last_seen on each /me call

# v2.6.1: unique cookie name + path scoped to this app. The old values
# (name="session", path="/") collided with other apps on the same domain
# causing clobber-and-logout every ~minute. Now that the cookie name is
# unique to this app (``llmproxy_session``), there's no collision risk
# from a wider path; v3.0.0-r5+ scopes Path=/ so the same code can serve
# at any URL prefix (production /llm-proxy2/, smoke /llm-proxy2-smoke/,
# future ports/subdomains) without dropping the cookie. Hub-team smoke
# bug #1 — cookie didn't follow the smoke prefix.
#
# v5.0.17: cookie name + path are now env-configurable. The clone-fork
# pattern (2026-06-05) put two independent llm-proxy2 instances on the
# same domain at different paths (/llm-proxy/ + /llm-proxy2/). With
# both using SESSION_COOKIE_NAME="llmproxy_session" + path="/", each
# login clobbered the other's cookie. Now: the clone runs with
# SESSION_COOKIE_NAME=llmproxy_clone_session (set in compose env), the
# original keeps the default, and both can be logged in concurrently.
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", "llmproxy_session")
SESSION_COOKIE_PATH = os.environ.get("SESSION_COOKIE_PATH", "/")

# v5.22.38 — the Secure flag was hardcoded `secure=True` at the set_cookie call.
# Correct for every real deployment (all served over HTTPS), but it made the
# integration suite impossible to run against a local instance: `requests` and
# browsers both refuse to send a Secure cookie over http://127.0.0.1, so login
# returned 200 and every authenticated call after it returned 401. That is why
# the suite had no target but a shared HTTPS deployment.
#
# Default stays True, so no deployment changes behaviour. Only an explicit
# SESSION_COOKIE_SECURE=false relaxes it, and only the ephemeral test harness
# sets that (tests/_ephemeral.py). Do not set it in compose.
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "true").strip().lower() not in (
    "false",
    "0",
    "no",
    "off",
)
_LEGACY_COOKIE_NAME = "session"  # accepted during migration window


def hash_password(plain: str) -> str:
    return _bcrypt_lib.hashpw(plain.encode(), _bcrypt_lib.gensalt()).decode()


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _bcrypt_lib.checkpw(plain.encode(), hashed.encode())
    except Exception:
        return False


async def create_session(user_id: str, username: str, role: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    async with AsyncSessionLocal() as db:
        db.add(
            Session(
                token=token,
                user_id=user_id,
                username=username,
                role=role,
                created_at=now,
                last_seen_at=now,
            )
        )
        await db.commit()
    return token


async def destroy_session(token: str):
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Session).where(Session.token == token))
        await db.commit()


async def _get_session(token: str) -> dict | None:
    now = time.time()
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Session).where(Session.token == token))
        s = result.scalar_one_or_none()
        if not s:
            # v4.4.16: downgraded WARNING→DEBUG. A token that isn't in the
            # sessions table is an EXPECTED condition — a browser tab with a
            # stale cookie (after a container restart wipes in-flight sessions,
            # or after the row aged out) polls an auth endpoint and gets a
            # 401, prompting re-login. Logged at WARNING this produced 207
            # identical lines in 12h from one dead cookie, burying real
            # warnings. The 401 response is the actual signal; the log line
            # is just noise. DEBUG keeps it available for auth debugging.
            logger.debug("session_not_found token_prefix=%s", token[:8])
            return None
        # Expire sessions idle > SESSION_TTL_SEC since last seen
        if now - s.last_seen_at > SESSION_TTL_SEC:
            # v4.4.16: also DEBUG — idle-expiry is normal lifecycle, not an
            # anomaly. (Kept the username + idle_sec detail for debugging.)
            logger.debug(
                "session_expired username=%s idle_sec=%s", s.username, int(now - s.last_seen_at)
            )
            await db.delete(s)
            await db.commit()
            return None
        return {"user_id": s.user_id, "username": s.username, "role": s.role}


async def touch_session(token: str):
    """Update last_seen_at to keep session alive."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Session).where(Session.token == token))
        s = result.scalar_one_or_none()
        if s:
            s.last_seen_at = time.time()
            await db.commit()


async def purge_expired_sessions():
    cutoff = time.time() - SESSION_TTL_SEC
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Session).where(Session.last_seen_at < cutoff))
        await db.commit()


@dataclass
class AdminUser:
    user_id: str
    username: str
    role: str


def _extract_token(request: Request) -> str | None:
    # Prefer the new scoped cookie; fall back to the legacy name during the
    # migration window so users mid-session don't get bounced to the login
    # page the moment v2.6.1 rolls out.
    token = request.cookies.get(SESSION_COOKIE_NAME) or request.cookies.get(_LEGACY_COOKIE_NAME)
    if token:
        return token
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return None


async def require_admin(request: Request) -> AdminUser:
    token = _extract_token(request)
    if not token:
        raise HTTPException(401, "Not authenticated")
    s = await _get_session(token)
    if not s:
        raise HTTPException(401, "Session expired or invalid")
    if s["role"] != "admin":
        raise HTTPException(403, "Admin role required")
    return AdminUser(user_id=s["user_id"], username=s["username"], role=s["role"])


async def require_any_user(request: Request) -> AdminUser:
    token = _extract_token(request)
    if not token:
        raise HTTPException(401, "Not authenticated")
    s = await _get_session(token)
    if not s:
        raise HTTPException(401, "Session expired or invalid")
    return AdminUser(user_id=s["user_id"], username=s["username"], role=s["role"])


async def ensure_default_admin(db: AsyncSession):
    """Create default admin/admin on first boot if no users exist.

    Tombstoned users are excluded from the active-user check. If a
    tombstone already owns the admin username, preserve it and fail rather
    than silently restore it or reset its password.
    """
    result = await db.execute(select(User).where(User.deleted_at.is_(None)))
    if result.first() is None:
        admin = User(
            id=secrets.token_hex(8),
            username="admin",
            password_hash=hash_password("admin"),
            role="admin",
        )
        db.add(admin)
        try:
            await db.commit()
        except IntegrityError:
            # Two gateways may both observe an empty database. Only suppress
            # the conflict when the other transaction created a live admin.
            # In particular, do not resurrect a tombstoned admin or reset its
            # password: an unresolved conflict remains a startup error.
            await db.rollback()
            existing = await db.execute(
                select(User).where(User.username == "admin", User.deleted_at.is_(None))
            )
            if existing.first() is None:
                raise
            return
        logger.warning("Created default admin user (admin/admin) — change immediately")

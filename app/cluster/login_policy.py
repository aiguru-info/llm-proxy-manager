"""Replicate the full login policy history and check what a peer actually saved."""

import asyncio
import json
import secrets
from datetime import datetime, timedelta
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.email_policy import ORDER, has_email, lock_admins
from app.cluster.auth import auth_headers_for, sign_payload, verify_payload
from app.cluster.transport import peer_http_options
from app.config import settings
from app.models.db_cluster_peer import ClusterPeer
from app.models.db_user import LoginPolicyChange as Change
from app.models.db_user import User

Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Entry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", from_attributes=True)

    revision: Revision
    parent: Revision | None
    generation: int = Field(gt=0)
    changed_at: str
    actor_id: str = Field(min_length=1)
    actor_username: str = Field(min_length=1)
    origin: str = Field(min_length=1)
    previous: bool
    required: bool


class Delivery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    target: str
    challenge: Revision
    changes: list[Entry] | None  # A read-only check omits the changes.


async def journal(db: AsyncSession) -> list[dict]:
    """Never trim to a recent window. A returning peer needs the first change too."""
    rows = await db.scalars(select(Change).order_by(*ORDER))
    return [Entry.model_validate(row).model_dump() for row in rows]


async def receive(db: AsyncSession, changes: list[dict]) -> None:
    """Reject conflicting IDs and incomplete history before writing any row."""
    if not isinstance(changes, list):
        raise ValueError("Invalid login policy history")
    if not changes:
        return
    incoming = [Entry.model_validate(row) for row in changes]
    local = await journal(db)
    if local == changes:
        return
    admins = await lock_admins(db)
    saved = await journal(db)
    known = {row["revision"]: row for row in saved}
    additions = []
    for entry in sorted(incoming, key=lambda x: x.generation):
        row = entry.model_dump()
        if entry.revision in known:
            if known[entry.revision] != row:
                raise ValueError("Conflicting login policy revision")
            continue
        parent = known.get(entry.parent)
        if (
            (entry.parent is not None and parent is None)
            or entry.generation != (parent["generation"] if parent else 0) + 1
            or entry.previous != (parent["required"] if parent else False)
            or entry.previous == entry.required
            or datetime.fromisoformat(entry.changed_at).utcoffset() != timedelta(0)
        ):
            raise ValueError("Invalid login policy transition")
        known[entry.revision] = row
        additions.append(Change(**row))
    if additions:
        latest = max(known.values(), key=lambda row: (row["generation"], row["revision"]))
        # Account replication can arrive later. Do not enable on a node
        # without a recovery administrator. Never undo an account revocation.
        if (
            latest["required"]
            and not (saved and saved[0]["required"])
            and not any(has_email(admin.email) for admin in admins)
        ):
            raise ValueError("Login policy requires an administrator email")
        db.add_all(additions)


def _receipt(request: Delivery, rows: list[dict]) -> bytes:
    """Bind a reply to this request, this peer and every durable audit entry."""
    return json.dumps(
        ["login-policy-receipt", request.target, request.challenge, rows], sort_keys=True
    ).encode()


async def _recovery_warning(db: AsyncSession, rows: list[dict]) -> bool:
    if not rows or not rows[0]["required"]:
        return False
    addresses = await db.scalars(
        select(User.email).where(User.role == "admin", User.deleted_at.is_(None))
    )
    return not any(has_email(address) for address in addresses)


async def acknowledge(db: AsyncSession, request: Delivery) -> str:
    if not settings.cluster_node_id or request.target != settings.cluster_node_id:
        raise ValueError("Unexpected login policy target")
    if request.changes is not None:
        await receive(db, [row.model_dump() for row in request.changes])
        await db.commit()
    rows = await journal(db)
    if await _recovery_warning(db, rows):
        raise ValueError("Administrator recovery unavailable")
    return sign_payload(_receipt(request, rows))


async def _peers(db: AsyncSession) -> list[Row]:
    # A removed peer can still be in the background worker's memory.
    # Take an immutable snapshot before releasing the database connection.
    result = await db.execute(
        select(ClusterPeer.id, ClusterPeer.url, ClusterPeer.legacy_transport_url)
        .where(ClusterPeer.removed_at.is_(None))
        .order_by(ClusterPeer.id)
    )
    return list(result)


async def policy_status(db: AsyncSession, *, publish: bool) -> dict:
    rows = await journal(db)
    status = "standalone"
    if settings.cluster_enabled:
        peers = await _peers(db)
        await db.rollback()
        status = await _deliver(rows, peers, publish=publish)
        # Another administrator may have changed the rule or peer membership
        # during the round trip. Never show an old confirmation for a new rule.
        latest = await journal(db)
        if rows != latest or peers != await _peers(db):
            rows = latest
            status = "unverified"
    warning = await _recovery_warning(db, rows)
    return {
        "required": bool(rows and rows[0]["required"]),
        "revision": rows[0]["revision"] if rows else None,
        "delivery": "unverified" if warning and status == "confirmed" else status,
        "recovery_warning": warning,
    }


async def _deliver(rows: list[dict], peers: list[Row], *, publish: bool) -> str:
    """A legacy 200 or an unreachable peer cannot confirm the applied policy."""
    if not peers or not settings.cluster_node_id:
        return "unverified"

    async def check(peer: Row) -> bool:
        if not peer.id or peer.id == settings.cluster_node_id:
            return False
        request = Delivery(
            target=peer.id,
            challenge=secrets.token_hex(16),
            changes=rows if publish else None,
        )
        payload = request.model_dump()
        try:
            async with (
                asyncio.timeout(4),
                httpx.AsyncClient(timeout=3, **peer_http_options(peer)) as client,
            ):
                response = await client.post(
                    peer.url.rstrip("/") + "/cluster/login-policy",
                    content=json.dumps(payload, sort_keys=True).encode(),
                    headers=auth_headers_for(payload),
                )
                if response.status_code != 200:
                    return False
                return verify_payload(_receipt(request, rows), response.json()["receipt"])
        except Exception:
            # Normal periodic sync retries complete history. Never log a peer body.
            return False

    matched = await asyncio.gather(*(check(peer) for peer in peers))
    return "confirmed" if all(matched) else "unverified"

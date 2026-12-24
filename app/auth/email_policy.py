"""The append-only history is the policy. Only a committed change can affect login."""

import re
import secrets
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db_user import LoginPolicyChange as Change
from app.models.db_user import User, reserve_user_writer


class PolicyConflict(Exception):
    """The administrator must review current account or policy state."""


class AdminAccessChanged(Exception):
    """The confirmed local account cannot safely make this change."""


def has_email(address: str | None) -> bool:
    value = (address or "").strip()
    return value.isprintable() and bool(re.fullmatch(r"[^@\s]+@[^@\s]+", value))


# Each actual change flips one bit. Simultaneous edits at the same depth
# therefore have the same effect. Use the revision to order their audit rows,
# independent of delivery time and of skew between node clocks.
ORDER = (Change.generation.desc(), Change.revision.desc())


def login_query():
    """Read account and policy in one snapshot, including on the first login."""
    required = select(Change.required).order_by(*ORDER).limit(1).scalar_subquery()
    return select(User, required).where(User.deleted_at.is_(None))


async def lock_admins(db: AsyncSession) -> list[User]:
    """Serialize policy edits with removals of the last eligible administrator."""
    await reserve_user_writer(db)
    query = (
        select(User)
        .where(User.role == "admin", User.deleted_at.is_(None))
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(await db.scalars(query))


async def email_admins(db: AsyncSession, admins: list[User]) -> set[str]:
    """Only constrain removals while the email requirement is active."""
    if not await db.scalar(select(Change.required).order_by(*ORDER).limit(1)):
        return set()
    return {user.id for user in admins if has_email(user.email)}


async def change_policy(
    db: AsyncSession,
    actor_id: str,
    checked_hash: str,
    expected_revision: str | None,
    required: bool,
    origin: str,
) -> None:
    """Confirm the authenticated account is still the one that passed re-auth."""
    admins = await lock_admins(db)
    actor = next((a for a in admins if a.id == actor_id), None)
    if actor is None or actor.password_hash != checked_hash:
        raise AdminAccessChanged
    current = await db.scalar(select(Change).order_by(*ORDER).limit(1))
    if (current.revision if current else None) != expected_revision:
        raise PolicyConflict("The policy changed. Review the latest choice.")
    previous = bool(current and current.required)
    if required == previous:
        await db.rollback()
        return
    if required and (
        not has_email(actor.email)
        or not actor.username.strip()
        or actor.username != actor.username.strip()
    ):
        raise AdminAccessChanged

    db.add(
        Change(
            revision=secrets.token_hex(16),
            parent=expected_revision,
            generation=(current.generation if current else 0) + 1,
            changed_at=datetime.now(UTC).isoformat(),
            actor_id=actor.id,
            actor_username=actor.username,
            origin=origin,
            previous=previous,
            required=required,
        )
    )
    await db.commit()

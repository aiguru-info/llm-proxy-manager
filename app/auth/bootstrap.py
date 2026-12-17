"""Provision the initial dashboard administrator from inside a running gateway."""

import asyncio
import getpass
import sys

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.admin import hash_password
from app.models.database import AsyncSessionLocal
from app.models.db import User


async def bootstrap_admin(db: AsyncSession, password: str) -> None:
    if await db.scalar(select(User.id).limit(1)) is not None:
        raise ValueError("Bootstrap requires an empty user table, including deleted accounts.")
    if not 12 <= len(password.encode()) <= 72:
        raise ValueError("Choose a password of 12 to 72 UTF-8 bytes.")
    db.add(User(username="admin", password_hash=hash_password(password), role="admin"))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValueError("An administrator already exists.") from None


async def main() -> None:
    password = (
        getpass.getpass("Initial admin password: ")
        if sys.stdin.isatty()
        else sys.stdin.readline().rstrip("\r\n")
    )
    async with AsyncSessionLocal() as db:
        await bootstrap_admin(db, password)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except ValueError as exc:
        sys.exit(str(exc))

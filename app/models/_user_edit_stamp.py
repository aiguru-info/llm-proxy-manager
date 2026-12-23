"""
SQLAlchemy event listener that auto-bumps ``Provider.last_user_edit_at``
when admin-meaningful columns change.

Background
----------

v3.0.11 introduced ``last_user_edit_at`` as a "real admin edit"
timestamp distinct from ``updated_at``. The intent: cluster sync's
LWW prefers ``last_user_edit_at`` so background mutations on a peer
(OAuth auto-refresh, deprecation auto-bump, priority tie-break)
can't revert a real admin edit on this node.

The discipline was: admin-facing API handlers in ``app/api/providers.py``
explicitly call ``_stamp_user_edit(p)`` before commit. That works as
long as every code path goes through those handlers — but doesn't
help when an admin script touches the DB directly, or when a future
handler is added without remembering to stamp.

v3.2.7 surfaced the gap: an ``extra_config.bridge_url`` change made
via ``sudo docker exec ... python3`` bumped ``updated_at`` (via the
SQLAlchemy ``onupdate`` hook on the column) but NOT
``last_user_edit_at`` — so peer LWW comparisons went into a tied
state and rejected the change. v3.2.7 fixed the comparison logic;
this module fixes the SOURCE so the stamp is always honored.

What this listener does
-----------------------

Hooks into the ORM ``before_update`` event for ``Provider``. If any
of the user-meaningful columns has been touched by the current
transaction, set ``last_user_edit_at = time.time()``.

What it does NOT do
-------------------

Doesn't bump on changes to columns that are explicitly background
machinery:
  - ``updated_at`` — the trigger we're trying to distinguish from
  - ``api_key`` / ``oauth_refresh_token`` / ``oauth_expires_at`` —
    these get rotated by OAuth refresh flows and shouldn't count as
    "admin edits"
  - ``deleted_at`` — handled separately (tombstone replication is
    its own LWW path)
  - ``last_user_edit_at`` — to avoid recursion if a caller already
    set it explicitly

If a real admin edit happens to ALSO touch one of those (e.g. admin
manually pastes a new api_key), the dedicated handler in
``app/api/providers.py`` calls ``_stamp_user_edit`` directly. So:
explicit stamp from handler beats this listener; this listener is
strictly the safety net.
"""

from __future__ import annotations

import logging
import time

from sqlalchemy import event, inspect, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import History, flag_modified, set_committed_value

from app.models.db import Provider

logger = logging.getLogger(__name__)

# Columns whose change should NOT trigger a user-edit stamp.
# Everything else on Provider is "user-meaningful" (rename, retype,
# api_base, default_model, priority, enabled, timeout, hold_down_sec,
# failure_threshold, daily_budget_usd, extra_config, owned_by_key_id,
# cost_class, usage_*).
_BACKGROUND_COLUMNS = frozenset(
    {
        "updated_at",
        "created_at",
        "last_user_edit_at",
        "api_key",
        "oauth_refresh_token",
        "oauth_expires_at",
        "deleted_at",
    }
)


def _has_user_edit(target: Provider) -> bool:
    """Inspect the SQLAlchemy attribute history; return True if any
    non-background column has a pending change."""
    insp = inspect(target)
    for attr in insp.attrs:
        if attr.key in _BACKGROUND_COLUMNS:
            continue
        hist: History = attr.history
        if hist.has_changes():
            return True
    return False


@event.listens_for(Provider, "before_update", propagate=True)
def _bump_user_edit_at_on_meaningful_change(mapper, connection, target):
    """Fired before each UPDATE; mutates target if the row has a
    user-meaningful change pending and the caller didn't already set
    ``last_user_edit_at`` themselves in this transaction."""
    insp = inspect(target)
    # If caller explicitly set last_user_edit_at in this transaction,
    # respect that — they may be importing data with a specific
    # historical timestamp and we don't want to clobber it.
    if insp.attrs.last_user_edit_at.history.has_changes():
        return
    if not _has_user_edit(target):
        return
    new_ts = time.time()
    target.last_user_edit_at = new_ts
    logger.debug(
        "auto-bumped Provider.last_user_edit_at id=%s ts=%s reason=column_change",
        target.id,
        new_ts,
    )


async def reserve_provider_writer(db: AsyncSession) -> None:
    """Reserve SQLite's writer slot until the provider section commits."""
    await db.execute(update(Provider).where(False).values(updated_at=Provider.updated_at))


def preserve_imported_timestamps(row: Provider) -> None:
    """Keep the accepted peer clocks, even for ties and older rows without an edit time."""
    # Assigning an equal value leaves no ORM history. A changed priority or
    # other setting would then look like a new local edit at flush time.
    # Mark both clocks explicit only for a real change so replay stays a no-op.
    if any(attr.history.has_changes() for attr in inspect(row).attrs):
        flag_modified(row, "last_user_edit_at")
        flag_modified(row, "updated_at")


async def repair_priority(db: AsyncSession, row: Provider, priority: int) -> bool:
    """Resolve a background tie without claiming a new operator decision."""
    # Both timestamps affect sync. An ORM assignment stamps a user edit,
    # and a Core update alone would still advance the secondary tie-breaker.
    changed = await db.scalar(
        update(Provider)
        .where(
            Provider.id == row.id,
            Provider.enabled.is_(True),
            Provider.deleted_at.is_(None),
            Provider.priority == row.priority,
            Provider.last_user_edit_at.is_not_distinct_from(row.last_user_edit_at),
        )
        .values(priority=priority, updated_at=Provider.updated_at)
        .returning(Provider.id)
        .execution_options(synchronize_session=False)
    )
    if changed is None:
        return False
    set_committed_value(row, "priority", priority)
    return True

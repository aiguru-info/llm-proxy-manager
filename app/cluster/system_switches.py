"""Apply the two dedicated administrator switches outside the general settings API."""

import json
import secrets
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.db import CompliancePolicyChange, SystemSetting
from app.monitoring import llm_emergency_stop, logging_controls
from app.monitoring._bool_system_setting import BoolSystemSetting


def _winner(rows: list[dict], restrictive: bool) -> tuple[float, bool]:
    """Choose once per delivery. Equal timestamps favor stopping or disabling capture."""
    candidates = []
    for row in rows:
        stamp, value = row.get("updated_at"), row.get("value")
        if (
            row.get("value_type") != "bool"
            or value not in ("true", "false")
            or type(stamp) not in (int, float)
            or not 0 < stamp < 253402300800  # finite Unix time before year 10000
        ):
            raise ValueError("Invalid peer switch")
        candidates.append((float(stamp), value == "true"))
    return max(candidates, key=lambda item: (item[0], item[1] == restrictive))


async def _receive(db: AsyncSession, switch: BoolSystemSetting, rows: list[dict]) -> None:
    # For these two controls the restrictive choice is the opposite of their default.
    stamp, enabled = _winner(rows, restrictive=not switch.default)
    row = await switch.lock_row(db)
    prior = switch.state(row)
    current = (row.updated_at or 0.0) if row else 0.0
    if current > stamp or (current == stamp and (prior == enabled or enabled == switch.default)):
        await db.commit()  # release the writer reservation
        return

    if row is None:
        row = SystemSetting(key=switch.setting_key)
        db.add(row)
    row.value = "true" if enabled else "false"
    row.value_type = "bool"
    row.updated_at = stamp

    # The separate history transfer carries the operator's original audit. Record
    # local acceptance even when that audit is outside the sender's recent window.
    db.add(
        CompliancePolicyChange(
            policy_change_id=secrets.token_urlsafe(16),
            changed_at=datetime.now(UTC).replace(tzinfo=None),
            changed_by_user_id=None,
            scope="system",
            target_id=settings.cluster_node_id or None,
            before_state=json.dumps({switch.audit_subject: prior}),
            after_state=json.dumps({switch.audit_subject: enabled}),
            reason=f"Peer application of {switch.setting_key} at revision {stamp}",
            applied_to_peers="[]",
            cluster_sync_status="local_only",
        )
    )
    await db.commit()
    switch.invalidate_cache()


async def apply_system_switches(db: AsyncSession, rows: list[dict]) -> bool:
    """Persist each switch and its receipt independently. Retry failures on the next sync."""
    complete = True
    for switch in (llm_emergency_stop._setting, logging_controls._setting):
        matching = [row for row in rows if row.get("key") == switch.setting_key]
        if not matching:
            continue
        try:
            await _receive(db, switch, matching)
        except Exception:
            # Do not expose row values or database error text in the partial response.
            await db.rollback()
            complete = False
    return complete

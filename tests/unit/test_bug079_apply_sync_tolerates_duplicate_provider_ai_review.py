"""BUG-079 regression — apply_sync must survive duplicate
(provider_id, captured_at) rows in provider_ai_review.

Pre-v4.4.24 ``_apply_provider_ai_reviews`` used ``scalar_one_or_none()`` with
no ``.limit(1)``; a legacy duplicate raised MultipleResultsFound and rolled
back the WHOLE inbound sync. v4.4.27 added a UNIQUE INDEX in ``init_db`` so new
dupes cannot be written, but nodes mid-rolling-deploy (or legacy DBs) can still
carry them, so the ``.limit(1)`` guard must keep working end to end.

The per-test schema uses create_all so the duplicate fixture can reproduce a
legacy database without changing the indexes used by other tests.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select


@pytest.mark.asyncio
async def test_apply_sync_survives_duplicate_provider_ai_review(isolated_sessions):
    from app.cluster.sync import apply_sync
    from app.models.db import Provider, ProviderAiReview

    captured = datetime(2026, 5, 21, 12, 8, 9)
    async with isolated_sessions() as db:
        db.add(
            Provider(
                id="pdup",
                name="dup-prov",
                provider_type="claude-oauth",
                priority=10,
                enabled=True,
                extra_config={},
                updated_at=datetime.now(UTC),
            )
        )
        await db.commit()
        # Two rows with the same (provider_id, captured_at): the stale one
        # (no lifecycle) and the one the operator acted on.
        db.add(ProviderAiReview(provider_id="pdup", captured_at=captured, llm_verdict="watch"))
        db.add(
            ProviderAiReview(
                provider_id="pdup",
                captured_at=captured,
                llm_verdict="watch",
                applied_at=datetime(2026, 5, 21, 13, 0, 0),
            )
        )
        await db.commit()

        payload = {
            "provider_ai_reviews": [
                {
                    "provider_id": "pdup",
                    "captured_at": captured.replace(tzinfo=UTC).isoformat(),
                    "llm_verdict": "watch",
                    "dismissed_at": "2026-05-21T14:00:00+00:00",
                }
            ]
        }
        # Must not raise MultipleResultsFound.
        await apply_sync(db, payload)
        await db.commit()

        n = (
            await db.execute(
                select(func.count())
                .select_from(ProviderAiReview)
                .where(ProviderAiReview.provider_id == "pdup")
            )
        ).scalar_one()
        assert n == 2, "apply_sync must neither crash nor add a third row"

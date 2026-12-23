"""Review sync should read in batches and keep lifecycle updates monotone."""

import asyncio
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.cluster import sync
from app.models.db import ApiKeyAiReview, Base, ProviderAiReview

STAMP = datetime(2026, 1, 1, 12)
CASES = [
    ("provider_ai_reviews", ProviderAiReview, "provider_id"),
    ("api_key_ai_reviews", ApiKeyAiReview, "api_key_id"),
]
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("section,model,field", CASES)]


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reviews.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def test_read_batches_and_replay(sessions, section, model, field):
    queries = []
    text_reads = []

    def count_reads(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and model.__tablename__ in statement:
            queries.append(len(parameters))
            if "llm_reasoning" in statement or "stats_summary" in statement:
                text_reads.append(True)

    event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", count_reads)
    rows = [
        {field: "a", "captured_at": (STAMP + timedelta(seconds=i)).isoformat(), "id": 8888}
        for i in range(401)
    ]
    rows.extend(
        [
            {field: "b", "captured_at": STAMP.isoformat()},
            {field: "a", "captured_at": "invalid"},
            {"captured_at": STAMP.isoformat()},
            {
                field: "a",
                "captured_at": STAMP.isoformat() + "Z",
                "applied_at": STAMP.isoformat(),
                "applied_action": "first",
            },
        ]
    )
    async with sessions() as db:
        await sync.apply_sync(db, {section: rows})
        assert len(queries) == 2 and max(queries) <= 800
        queries.clear()
        rows[-1].update(applied_action="later", dismissed_at=STAMP.isoformat())
        await sync.apply_sync(db, {section: rows[::-1]})
        assert len(queries) == 2 and max(queries) <= 800
        assert not text_reads
        reviews = (await db.scalars(select(model).order_by(model.id))).all()
        assert len(reviews) == 402
        assert reviews[0].id != 8888
        assert reviews[0].applied_at == reviews[0].dismissed_at == STAMP
        assert reviews[0].applied_action == "first"
        assert reviews[-1].applied_at is None


async def test_legacy_duplicates_keep_local_fields(sessions, section, model, field):
    # Legacy snapshots can predate the unique index created on startup.
    identity = {field: "a", "captured_at": STAMP}
    async with sessions() as db:
        for action in ("first", "second"):
            db.add(model(**identity, llm_verdict="normal", applied_action=action))
        await db.commit()

    async with sessions() as db:
        peer = dict(identity, llm_verdict="watch", applied_action="peer", reverted_at=STAMP)
        await sync.apply_sync(db, {section: [peer, peer]})
        reviews = (await db.scalars(select(model).order_by(model.id))).all()
        assert [r.applied_action for r in reviews] == ["first", "second"]
        assert [r.llm_verdict for r in reviews] == ["normal", "normal"]
        assert [r.reverted_at for r in reviews] == [STAMP, None]


async def test_concurrent_deliveries(sessions, section, model, field, monkeypatch):
    # Hold one review just before commit while the other delivery starts.
    entered = asyncio.Event()
    contender = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                contender.set()
            return await super().acquire()

    lock = "_key_review_lock" if model is ApiKeyAiReview else "_provider_review_lock"
    monkeypatch.setattr(sync, lock, ObservedLock(), raising=False)
    row = {field: "a", "captured_at": STAMP.isoformat()}

    async def deliver(first):
        async with sessions() as db:
            commit = db.commit

            async def gated_commit():
                if any(isinstance(item, model) for item in db.new):
                    if first:
                        entered.set()
                        await contender.wait()
                    else:
                        # Without serialization, both sessions prepare an insert.
                        contender.set()
                await commit()

            db.commit = gated_commit
            change = "applied_at" if first else "dismissed_at"
            await sync.apply_sync(db, {section: [{**row, change: STAMP.isoformat()}]})

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            group.create_task(deliver(True))
            await entered.wait()
            group.create_task(deliver(False))
    async with sessions() as db:
        review = (await db.scalars(select(model))).one()
        assert review.applied_at == review.dismissed_at == STAMP


@pytest.mark.parametrize("cancel", [False, True])
async def test_rollback_releases_review_lock(sessions, section, model, field, cancel):
    payload = {section: [{field: "a", "captured_at": STAMP.isoformat()}]}
    async with sessions() as db:
        commit = db.commit

        async def fail_write():
            if any(isinstance(item, model) for item in db.new):
                await db.flush()
                if cancel:
                    raise asyncio.CancelledError
                raise RuntimeError("fixture commit interrupted")
            await commit()

        db.commit = fail_write
        with pytest.raises(asyncio.CancelledError if cancel else sync.PartialSyncError):
            await sync.apply_sync(db, payload)

    async with sessions() as db:
        assert await db.scalar(select(model)) is None
        async with asyncio.timeout(5):
            await sync.apply_sync(db, payload)
        assert (await db.scalars(select(model))).one().captured_at == STAMP

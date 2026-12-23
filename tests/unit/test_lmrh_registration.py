"""Exercise registered hints in isolated databases, including delayed peer updates."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import lmrh
from app.cluster import manager, sync
from app.models.db import Base, LmrhDim


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dimensions.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def register(db, key, name="fixture", app="client", **fields):
    request = lmrh.RegisterRequest(
        name=name, owner_app=app, semantics=fields.pop("semantics", "test"), **fields
    )
    return await lmrh.register_dim(request, db=db, key_record=SimpleNamespace(id=key))


async def test_owner_retries_keep_the_original_suffix(sessions):
    async with sessions() as db:
        await register(db, "one")
        first = await register(db, "two", semantics="keep this record")
        assert first.suffix_applied and first.canonical_name == "fixture-2"
        assert (await register(db, "two", app="other")).canonical_name == "fixture-3"
        again = await register(db, "two", " Fixture ")
        assert again.canonical_name == first.canonical_name and again.suffix_applied
        assert (await register(db, "two", first.canonical_name)).canonical_name == "fixture-2"
        await lmrh.delete_dim("fixture", db=db)
        assert (await register(db, "two")).canonical_name == "fixture-2"
        assert (await db.get(LmrhDim, "fixture-2")).semantics == "keep this record"
        assert len((await db.scalars(select(LmrhDim))).all()) == 3


async def test_suffixes_stay_valid_for_long_names(sessions):
    base = "x" * 64
    async with sessions() as db:
        await register(db, "one", base)
        alias = (await register(db, "two", base)).canonical_name
        assert len(alias) == 64 and alias.endswith("-2")
        assert (await register(db, "two", alias)).canonical_name == alias
        near = base[:-1] + "z"
        await register(db, "one", near)
        assert (await register(db, "two", near)).canonical_name == base[:62] + "-3"


async def test_retirement_releases_the_name_and_replaces_all_metadata(sessions):
    async with sessions() as db:
        await register(db, "one", app="old", value_type="string", examples=["old"], kind="hard")
        await lmrh.delete_dim("fixture", db=db)
        removed = (await db.get(LmrhDim, "fixture")).deleted_at
        reply = await register(db, "two", app=None, semantics="new")
        assert reply.canonical_name == "fixture" and not reply.suffix_applied
        row = await db.get(LmrhDim, "fixture")
        assert row.registered_at > removed and row.deleted_at is None
        assert row.owner_key_id == "two" and row.owner_app is None
        assert row.kind == "advisory" and row.examples == [] and row.value_type is None
        assert row.semantics == "new"
        wire = (await manager._build_sync_payload(db))["lmrh_dims"]
        assert len(wire) == 1 and wire[0]["renewed_after"] == removed


async def test_suffix_reuse_and_older_duplicates(sessions):
    async with sessions() as db:
        await register(db, "a")
        await register(db, "b")
        db.add(
            LmrhDim(
                name="fixture-3",
                requested_name="fixture",
                owner_app="client",
                owner_key_id="b",
                registered_at=1.0,
            )
        )
        await db.commit()
        assert (await register(db, "b")).canonical_name == "fixture-2"
        await lmrh.delete_dim("fixture-2", db=db)
        assert (await register(db, "b")).canonical_name == "fixture-3"
        assert (await register(db, "c")).canonical_name == "fixture-2"


async def test_full_namespace_needs_one_read_and_no_write(sessions):
    async with sessions() as db:
        names = ["fixture"] + [f"fixture-{n}" for n in range(2, 100)]
        db.add_all([LmrhDim(name=n, registered_at=1.0) for n in names])
        await db.commit()
        reads = []

        def count(conn, cursor, statement, params, context, many):
            if "lmrh_dims" in statement:
                reads.append(statement.split()[0])

        event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", count)
        with pytest.raises(lmrh.HTTPException) as error:
            await register(db, "another")
        assert error.value.status_code == 409
        assert reads == ["SELECT"]


async def test_simultaneous_claims_and_retries(sessions, monkeypatch):
    monkeypatch.setattr("app.models.db_lmrh.dimension_lock", asyncio.Lock())

    async def claim(key):
        async with sessions() as db:
            return (await register(db, key)).canonical_name

    owners = ["a", "b", "c", "d"] * 3
    names = await asyncio.gather(*(claim(owner) for owner in owners), return_exceptions=True)
    assert all(isinstance(name, str) for name in names)
    assert set(names) == {"fixture", "fixture-2", "fixture-3", "fixture-4"}
    assert names[:4] == names[4:8] == names[8:]


def record(owner, stamp, **fields):
    return dict(
        name="fixture",
        owner_key_id=owner,
        registered_at=stamp,
        semantics=owner,
        registered_by_node=owner,
        **fields,
    )


async def deliver(db, *rows):
    await sync.apply_sync(db, {"lmrh_dims": list(rows)})
    return await db.get(LmrhDim, "fixture", populate_existing=True)


async def test_deletion_arriving_before_the_claim_remains_effective(sessions):
    async with sessions() as db:
        await deliver(db, record("one", 1, deleted_at=2))
        row = await deliver(db, record("one", 1))
        assert row.deleted_at == 2
        assert "fixture" not in await lmrh.known_dim_names(db)


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (0, 2, 1), (1, 0, 2)])
async def test_renewals_converge_across_reordered_messages(sessions, order):
    claims = [record("a", 1), record("a", 1, deleted_at=2), record("b", 3, renewed_after=2)]
    async with sessions() as db:
        for index in order:
            await deliver(db, claims[index])
        row = await deliver(db, *claims, *reversed(claims))
        assert row.owner_key_id == "b" and row.deleted_at is None
        assert row.semantics == "b"
        newer = record("b", 3, renewed_after=2, deleted_at=4)
        row = await deliver(db, newer, *claims)
        assert row.deleted_at == 4
        assert "fixture" not in await lmrh.known_dim_names(db)


async def test_keep_earliest_claim_within_each_generation(sessions):
    async with sessions() as db:
        row = await deliver(db, record("b", 2), record("a", 1))
        assert row.owner_key_id == "a"
        row = await deliver(db, record("x", 5, renewed_after=3), record("y", 4, renewed_after=3))
        assert row.owner_key_id == "y"
        assert (await deliver(db, record("a", 1))).owner_key_id == "y"


async def test_delayed_legacy_alias_survives_retries(sessions):
    base = "x" * 64
    async with sessions() as db:
        db.add(
            LmrhDim(
                name=base + "-2",
                requested_name=base,
                owner_key_id="two",
                owner_app="client",
                registered_at=1.0,
            )
        )
        await db.commit()
        assert (await register(db, "two", base)).canonical_name == base + "-2"
        assert (await register(db, "one", base)).canonical_name == base


async def test_renewals_under_a_slow_local_clock(sessions, monkeypatch):
    from app.routing.lmrh import registration

    monkeypatch.setattr(registration, "time", SimpleNamespace(time=lambda: 1.0))
    async with sessions() as db:
        await deliver(db, record("peer", 10))
        await lmrh.delete_dim("fixture", db=db)
        deletion = (await db.get(LmrhDim, "fixture")).deleted_at
        assert deletion > 10
        await register(db, "new")
        fresh = await db.get(LmrhDim, "fixture")
        assert fresh.registered_at > deletion
        assert fresh.renewed_after == deletion
        replay = await deliver(db, record("peer", 10, deleted_at=deletion))
        assert replay.deleted_at is None and replay.owner_key_id == "new"


async def test_equal_timestamps_have_a_stable_winner_and_invalid_stamps_are_ignored(sessions):
    async with sessions() as db:
        a, b = record("a", 2), record("b", 2)
        owner = (await deliver(db, a, b)).owner_key_id
        assert (await deliver(db, b, a)).owner_key_id == owner
        invalid = [
            record("bad", float("nan")),
            record("bad", 1, renewed_after=2),
            record("bad", 1, deleted_at="invalid"),
            record("bad", 1, deleted_at=float("inf")),
            {"name": "fixture"},
        ]
        assert (await deliver(db, *invalid)).owner_key_id == owner


async def test_queued_peer_update_invalidates_warning_cache_only_after_commit(
    sessions, monkeypatch
):
    from app import main
    from app.models import db_lmrh

    monkeypatch.setattr(main, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(main, "_REGISTRY_CACHE", {"ts": 0.0, "names": frozenset()})
    async with sessions() as db:
        assert "fixture" not in await main._registry_names_cached()
        await deliver(db, record("a", 1))
        assert "fixture" in await main._registry_names_cached()
        version = db_lmrh.dimension_revision
        await deliver(db, record("a", 1))
        assert db_lmrh.dimension_revision == version
        await deliver(db, record("a", 1, deleted_at=2))
        assert "fixture" not in await main._registry_names_cached()
        await register(db, "b")
        assert "fixture" in await main._registry_names_cached()
        await lmrh.delete_dim("fixture", db=db)
        assert "fixture" not in await main._registry_names_cached()


async def test_peer_batches_and_repeats_do_not_insert_duplicates(sessions):
    reads = []

    def count(conn, cursor, statement, params, context, many):
        if "lmrh_dims" in statement and statement.startswith("SELECT"):
            reads.append(len(params))

    rows = [dict(record("one", 1.0), name=f"dim-{i}") for i in range(401)]
    async with sessions() as db:
        event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", count)
        await sync.apply_sync(db, {"lmrh_dims": rows * 2})
        updates = [dict(row, owner_key_id="two", registered_at=4, renewed_after=3) for row in rows]
        await sync.apply_sync(db, {"lmrh_dims": updates + rows})
        await sync.apply_sync(db, {"lmrh_dims": rows})
        assert reads == [400, 1] * 3
        assert (await db.scalars(select(LmrhDim.owner_key_id))).all() == ["two"] * 401

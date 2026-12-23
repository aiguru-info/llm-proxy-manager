"""Synthetic, private fixtures. No external services or shared database."""

import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, Table, Text, event, insert, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from app.models.sqlite_timing import install


class TestTiming(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "synthetic.sqlite"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.path}",
            pool_size=1,
            max_overflow=0,
            connect_args={"timeout": 0.03},
        )
        self.addAsyncCleanup(self.engine.dispose)
        self.sync = self.engine.sync_engine
        self.table = Table(
            "private_table",
            MetaData(),
            Column("id", Integer, primary_key=True),
            Column("body", Text),
        )
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(self.table.create)
            await conn.execute(insert(self.table).values(id=1))
        self.write = (
            update(self.table)
            .values(body="fixture-value")
            .execution_options(proxy_write_operation="key_usage")
        )

    def enable(self):
        self.observer = install(self.sync, enabled=True)

    def counts(self):
        out = {}
        for row in self.observer.snapshot():
            key = row["operation"], row["phase"]
            out[key] = out.get(key, 0) + row["count"]
        return out

    async def test_opt_in_idempotent_and_private(self):
        self.assertIsNone(install(self.sync))
        self.enable()
        self.assertIs(self.observer, install(self.sync, enabled=True))
        async with self.engine.begin() as conn:
            await conn.execute(select(self.table))
            await conn.exec_driver_sql("UPDATE private_table SET body='raw-fixture'")
        self.assertEqual([], self.observer.snapshot())
        async with self.engine.begin() as conn:
            for label in ["tenant-123", "never-export", ["unexpected"], None]:
                await conn.execute(self.write.execution_options(proxy_write_operation=label))
        self.assertEqual(
            self.counts(), {("other", "execute_ok"): 4, ("other", "commit_requested"): 1}
        )
        snapshot = self.observer.snapshot()
        self.assertEqual({"operation", "phase", "bucket", "count"}, set(snapshot[0]))
        for value in ("tenant", "export", "private_table", "fixture", "unexpected", "UPDATE"):
            self.assertNotIn(value, json.dumps(snapshot))
        snapshot[0]["operation"] = "unsafe"
        self.assertNotIn("unsafe", json.dumps(self.observer.snapshot()))

    async def test_rollback_failure_and_reuse(self):
        self.enable()
        async with self.engine.connect() as conn:
            first = id(conn.sync_connection.connection.driver_connection)
            with self.assertRaises(IntegrityError):
                await conn.execute(insert(self.table).values(id=1))
            await conn.rollback()
            await conn.execute(self.write)
            with self.assertRaises(IntegrityError):
                await conn.execute(insert(self.table).values(id=1))
            await conn.rollback()
        async with self.engine.begin() as conn:
            self.assertEqual(first, id(conn.sync_connection.connection.driver_connection))
            await conn.execute(self.write.execution_options(proxy_write_operation="budget_reset"))
        self.assertEqual(
            self.counts(),
            {
                ("other", "execute_error"): 2,
                ("key_usage", "execute_ok"): 1,
                ("key_usage", "rollback_requested"): 1,
                ("budget_reset", "execute_ok"): 1,
                ("budget_reset", "commit_requested"): 1,
            },
        )

    async def test_writer_busy_then_recovers(self):
        self.enable()
        blocker = sqlite3.connect(self.path)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            with self.assertRaises(OperationalError):
                async with self.engine.begin() as conn:
                    await conn.execute(self.write)
        finally:
            blocker.close()
        self.assertEqual(self.counts(), {("key_usage", "execute_busy"): 1})
        async with self.engine.begin() as conn:
            await conn.execute(self.write)
        self.assertEqual(self.counts()[("key_usage", "commit_requested")], 1)

    async def test_nested_rollback_release_counts_outer_transaction_once(self):
        self.enable()
        nested = self.write.execution_options(proxy_write_operation="budget_reset")
        async with self.engine.begin() as conn:
            await conn.execute(self.write)
            sp = await conn.begin_nested()
            await conn.execute(nested)
            await sp.rollback()
            async with conn.begin_nested():
                await conn.execute(nested)
            self.assertTrue(all(k[1] == "execute_ok" for k in self.counts()))
        self.assertEqual(
            self.counts(),
            {
                ("key_usage", "execute_ok"): 1,
                ("budget_reset", "execute_ok"): 2,
                ("key_usage", "commit_requested"): 1,
            },
        )

    async def test_invalidation_drops_state(self):
        self.enable()
        async with self.engine.connect() as conn:
            await conn.execute(self.write)
            await conn.invalidate()
            await conn.rollback()
        async with self.engine.begin() as conn:
            await conn.execute(select(self.table))
        self.assertEqual(
            self.counts(), {("key_usage", "execute_ok"): 1, ("key_usage", "invalidated"): 1}
        )

    async def test_cancel_after_first_write_rolls_back(self):
        self.enable()
        entered = asyncio.Event()

        async def worker():
            async with self.engine.begin() as conn:
                await conn.execute(self.write)
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(worker())
        await asyncio.wait_for(entered.wait(), timeout=3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        async with self.engine.begin() as conn:
            self.assertIsNone((await conn.execute(select(self.table.c.body))).scalar_one())
        self.assertEqual(
            self.counts(), {("key_usage", "execute_ok"): 1, ("key_usage", "rollback_requested"): 1}
        )

    async def test_cancel_during_blocked_statement(self):
        self.enable()
        executing = asyncio.Event()

        @event.listens_for(self.sync, "before_cursor_execute")
        def started(conn, cursor, statement, parameters, context, executemany):
            if context.isupdate:
                executing.set()

        async def writer():
            async with self.engine.begin() as conn:
                await conn.exec_driver_sql("PRAGMA busy_timeout=500")
                await conn.execute(self.write)

        blocker = sqlite3.connect(self.path)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(writer())
            await asyncio.wait_for(executing.wait(), timeout=3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3)
        finally:
            blocker.close()
        async with self.engine.begin() as conn:
            self.assertIsNone((await conn.execute(select(self.table.c.body))).scalar_one())
        self.assertEqual(self.counts(), {("key_usage", "execute_cancelled"): 1})

    async def test_nested_first_write_ends_only_with_outer_rollback(self):
        self.enable()
        async with self.engine.connect() as conn:
            await conn.exec_driver_sql("BEGIN")
            async with conn.begin_nested():
                await conn.execute(self.write)
            self.assertEqual(self.counts(), {("key_usage", "execute_ok"): 1})
            await conn.rollback()
        self.assertEqual(
            self.counts(), {("key_usage", "execute_ok"): 1, ("key_usage", "rollback_requested"): 1}
        )

    async def test_deferred_commit_failure_does_not_stain_next_checkout(self):
        self.enable()
        async with self.engine.connect() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            await conn.exec_driver_sql("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
            await conn.exec_driver_sql(
                "CREATE TABLE child(pid INT REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
            )
            await conn.commit()
            await conn.execute(self.write)
            await conn.exec_driver_sql("INSERT INTO child VALUES(1)")
            with self.assertRaises(IntegrityError):
                await conn.commit()
            # Explicitly discard the failed driver's connection. The observer
            # must not treat this as another transaction.
            await conn.invalidate()
        async with self.engine.begin() as conn:
            self.assertIsNone((await conn.execute(select(self.table.c.body))).scalar_one())
        self.assertEqual(
            self.counts(), {("key_usage", "execute_ok"): 1, ("key_usage", "commit_requested"): 1}
        )

    async def test_unknown_tag_and_unbounded_cardinality(self):
        self.enable()
        async with self.engine.begin() as conn:
            for i in range(100):
                await conn.execute(
                    self.write.execution_options(proxy_write_operation=f"caller-{i}")
                )
        self.assertEqual(
            self.counts(), {("other", "execute_ok"): 100, ("other", "commit_requested"): 1}
        )
        self.assertNotIn("caller", json.dumps(self.observer.snapshot()))
        self.assertLessEqual(len(self.observer.snapshot()), 14)


class TestGatewayWrites(unittest.IsolatedAsyncioTestCase):
    async def test_budget_reset_can_block_key_usage_without_charging(self):
        from datetime import UTC, datetime
        from unittest.mock import patch

        from fastapi import HTTPException
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from app.auth.keys import generate_api_key, verify_api_key
        from app.budget.tracker import check_budget_pre_request
        from app.models.db import ApiKey, Base

        clock = self.enterContext(patch("app.budget.tracker.datetime"))
        clock.now.return_value = datetime(2026, 1, 1, 12, 15, tzinfo=UTC)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "isolated.sqlite"
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.run_sync(Base.metadata.create_all)
        raw, digest = generate_api_key()
        _, holder_digest = generate_api_key()
        key = ApiKey(name="fixture-target", key_hash=digest, key_prefix=raw[:8])
        holder = ApiKey(name="fixture-holder", key_hash=holder_digest, key_prefix="abc")
        async with sessions() as db:
            db.add_all([key, holder])
            await db.commit()
            await verify_api_key(db, raw)

        observer = install(engine.sync_engine, enabled=True)
        async with sessions() as writing, sessions() as waiting:
            await check_budget_pre_request(writing, await writing.get(ApiKey, holder.id))
            await waiting.execute(text("PRAGMA busy_timeout=40"))
            with self.assertRaises(HTTPException) as blocked:
                await verify_api_key(waiting, raw)
            self.assertEqual(blocked.exception.status_code, 503)
            self.assertEqual(blocked.exception.headers, {"Retry-After": "1"})
            self.assertFalse(waiting.in_transaction())
            await writing.rollback()
            await verify_api_key(waiting, raw)

        async with sessions() as db:
            target = await db.get(ApiKey, key.id)
            self.assertEqual(target.total_requests, 2)
            self.assertEqual(target.total_cost_usd, 0)
        rows = observer.snapshot()
        for value in (
            raw,
            raw[:8],
            digest,
            holder_digest,
            "fixture",
            "UPDATE",
            "database is locked",
        ):
            self.assertNotIn(value, json.dumps(rows))
        self.assertCountEqual(
            [(r["operation"], r["phase"], r["count"]) for r in rows],
            [
                ("budget_reset", "execute_ok", 1),
                ("budget_reset", "rollback_requested", 1),
                ("key_usage", "execute_busy", 1),
                ("key_usage", "execute_ok", 1),
                ("key_usage", "commit_requested", 1),
            ],
        )

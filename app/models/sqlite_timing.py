"""Optional, process-private SQLite write timings for SQLAlchemy engines.

Call install once at startup, before the first checkout. Read snapshot only
from privileged diagnostics. Timings end at the outer transaction request,
before the driver commit/rollback, and are not a lock ownership measurement.
Raw SQL and other processes are outside this observer's coverage.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections import Counter
from threading import Lock

from sqlalchemy import event
from sqlalchemy.engine import Engine

_OPERATIONS = frozenset({"key_usage", "budget_reset"})
_THRESHOLDS = (10, 100, 500, 1000, 5000, 10000)
_FIRST = "_proxy_first_dml"
_PENDING = "_proxy_pending_dml"
_OBSERVER = "_proxy_sqlite_observer"


class WriteTimings:
    def __init__(self):
        self._counts = Counter()
        self._lock = Lock()

    def snapshot(self) -> list[dict]:
        with self._lock:
            rows = self._counts.copy()
        return [
            dict(operation=op, phase=phase, bucket=bucket, count=count)
            for (op, phase, bucket), count in sorted(rows.items())
        ]

    def _record(self, start, phase):
        op, ns = start
        ms = (time.monotonic_ns() - ns) // 1_000_000
        bucket = next((f"lt_{n}ms" for n in _THRESHOLDS if ms < n), "ge_10000ms")
        with self._lock:
            self._counts[op, phase, bucket] += 1

    def before(self, conn, cursor, statement, parameters, context, executemany):
        if context is None or not (context.isinsert or context.isupdate or context.isdelete):
            return
        op = context.execution_options.get("proxy_write_operation")
        if type(op) is not str or op not in _OPERATIONS:
            op = "other"
        setattr(context, _PENDING, (op, time.monotonic_ns()))

    def after(self, conn, cursor, statement, parameters, context, executemany):
        start = getattr(context, _PENDING, None)
        if start is None:
            return
        delattr(context, _PENDING)
        # Track the first successful DML in the outer transaction. A rollback
        # to a savepoint does not end the enclosing transaction.
        conn.info.setdefault(_FIRST, (start[0], time.monotonic_ns()))
        self._record(start, "execute_ok")

    def failed(self, error):
        context = error.execution_context
        start = getattr(context, _PENDING, None)
        if start is None:
            return
        delattr(context, _PENDING)
        original = error.original_exception
        phase = "execute_error"
        if isinstance(original, asyncio.CancelledError):
            phase = "execute_cancelled"
        elif isinstance(original, sqlite3.Error):
            code = getattr(original, "sqlite_errorcode", 0)
            if code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                phase = "execute_busy"
        self._record(start, phase)

    def _finish(self, info, phase):
        first = info.pop(_FIRST, None)
        if first is not None:
            self._record(first, phase)

    def commit(self, conn):
        if not conn.closed and not conn.invalidated:
            self._finish(conn.info, "commit_requested")

    def rollback(self, conn):
        if not conn.closed and not conn.invalidated:
            self._finish(conn.info, "rollback_requested")

    def invalidate(self, dbapi_connection, record, exception):
        self._finish(record.info, "invalidated")

    def checkin(self, dbapi_connection, record):
        self._finish(record.info, "returned")


def install(engine: Engine, *, enabled: bool = False) -> WriteTimings | None:
    """Pass async_engine.sync_engine for an asynchronous gateway."""
    if not enabled or engine.dialect.name != "sqlite":
        return None
    installed = getattr(engine, _OBSERVER, None)
    if installed is not None:
        return installed
    observer = WriteTimings()
    for name, callback in (
        ("before_cursor_execute", observer.before),
        ("after_cursor_execute", observer.after),
        ("handle_error", observer.failed),
        ("commit", observer.commit),
        ("rollback", observer.rollback),
        ("invalidate", observer.invalidate),
        ("checkin", observer.checkin),
    ):
        event.listen(engine, name, callback)
    setattr(engine, _OBSERVER, observer)
    return observer

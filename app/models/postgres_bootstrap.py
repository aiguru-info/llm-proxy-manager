"""Bounded PostgreSQL bootstrap for fresh or current-compatible schemas."""

import time

from app.models.db import Base

# Common runtime indexes; bootstrap creates these on both supported dialects.
GATEWAY_BOOTSTRAP_INDEXES = [
    # Authenticated requests look up api_keys by key_hash on every call
    "CREATE INDEX IF NOT EXISTS ix_api_keys_key_hash ON api_keys(key_hash)",
    # Activity log: most queries are "recent events" or "recent events for provider X"
    "CREATE INDEX IF NOT EXISTS ix_activity_log_created_at ON activity_log(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_activity_log_provider_id ON activity_log(provider_id)",
    "CREATE INDEX IF NOT EXISTS ix_activity_log_severity ON activity_log(severity)",
    # v3.0.35: per-key filter on /api/monitoring/activity (DevinGPT
    # + operator ask 2026-05-01). Composite (api_key_id, created_at)
    # covers the common "events for this key in last 1h" query.
    "CREATE INDEX IF NOT EXISTS ix_activity_log_api_key_created "
    "ON activity_log(api_key_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_activity_log_event_type ON activity_log(event_type)",
    # Provider metrics rollup queries are always (provider_id, bucket_ts)
    "CREATE INDEX IF NOT EXISTS ix_provider_metrics_provider_bucket ON"
    " provider_metrics(provider_id, bucket_ts DESC)",
    # api_keys.last_used_at — used by activity rollup + key-usage UI
    "CREATE INDEX IF NOT EXISTS ix_api_keys_last_used_at ON api_keys(last_used_at DESC)",
    # v3.0 R1 — Run runtime hot paths
    "CREATE INDEX IF NOT EXISTS ix_runs_status ON runs(status)",
    "CREATE INDEX IF NOT EXISTS ix_runs_owner_node ON runs(owner_node_id)",
    "CREATE INDEX IF NOT EXISTS ix_runs_deadline ON runs(deadline_ts)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_run_messages_seq ON run_messages(run_id, seq)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_run_events_seq ON run_events(run_id, seq)",
    "CREATE INDEX IF NOT EXISTS ix_run_events_ts ON run_events(run_id, ts)",
    "CREATE INDEX IF NOT EXISTS ix_run_idempotency_created_at ON run_idempotency(created_at)",
    # Hub team flag A: secondary index for the 24h-TTL prune sweep.
    # Composite PK is (api_key_id, idempotency_key); prune walks by
    # created_at across all api_keys, so an index on (created_at)
    # alone (above) is the cheap right shape. Adding the leading-key
    # variant here so a future "purge keys for tenant X" lookup is
    # also indexed without a scan.
    "CREATE INDEX IF NOT EXISTS ix_run_idempotency_key_created "
    "ON run_idempotency(idempotency_key, created_at)",
    # v5.0.0 — compliance audit indices.
    "CREATE INDEX IF NOT EXISTS ix_compliance_events_api_key_created "
    "ON compliance_events(api_key_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS ix_compliance_events_event_type ON compliance_events(event_type)",
    "CREATE INDEX IF NOT EXISTS ix_compliance_policy_changes_at "
    "ON compliance_policy_changes(changed_at DESC)",
]


def _validate_postgres_schema(sync_conn):
    """Accept a fresh DB or a complete current schema; never auto-upgrade old PG DBs."""
    from sqlalchemy import UniqueConstraint, inspect

    inspector = inspect(sync_conn)
    expected = set(Base.metadata.tables)
    present = set(inspector.get_table_names()) & expected
    if not present:
        return
    if present != expected:
        raise RuntimeError("PostgreSQL schema is incomplete; migration is required")
    for name, table in Base.metadata.tables.items():
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        if not set(table.columns.keys()) <= set(columns):
            raise RuntimeError(f"PostgreSQL schema for {name} is incomplete; migration is required")
        for expected_column in table.columns:
            actual = columns[expected_column.name]
            if (
                actual["type"]._type_affinity != expected_column.type._type_affinity
                or actual["nullable"] != expected_column.nullable
            ):
                raise RuntimeError(
                    f"PostgreSQL schema for {name}.{expected_column.name} is incompatible"
                )
        primary_key = set(inspector.get_pk_constraint(name)["constrained_columns"])
        if primary_key != {column.name for column in table.primary_key}:
            raise RuntimeError(f"PostgreSQL primary key for {name} is incompatible")
        actual_unique = {
            tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)
        }
        expected_unique = {
            tuple(item.columns.keys())
            for item in table.constraints
            if isinstance(item, UniqueConstraint)
        }
        if not expected_unique <= actual_unique:
            raise RuntimeError(f"PostgreSQL unique constraints for {name} are incomplete")
        actual_fks = {
            (
                tuple(item["constrained_columns"]),
                item["referred_table"],
                tuple(item["referred_columns"]),
            )
            for item in inspector.get_foreign_keys(name)
        }
        expected_fks = {
            (
                tuple(element.parent.name for element in key.elements),
                key.referred_table.name,
                tuple(element.column.name for element in key.elements),
            )
            for key in table.foreign_key_constraints
        }
        if not expected_fks <= actual_fks:
            raise RuntimeError(f"PostgreSQL foreign keys for {name} are incomplete")


def _validate_postgres_unique_indexes(sync_conn):
    from sqlalchemy import inspect

    inspector = inspect(sync_conn)
    expected = {
        "provider_ai_review": (
            "ux_provider_ai_review_provider_id_captured_at",
            ["provider_id", "captured_at"],
        ),
        "api_key_ai_review": (
            "ux_api_key_ai_review_api_key_id_captured_at",
            ["api_key_id", "captured_at"],
        ),
        "run_messages": ("ux_run_messages_seq", ["run_id", "seq"]),
        "run_events": ("ux_run_events_seq", ["run_id", "seq"]),
    }
    for table, (index_name, columns) in expected.items():
        indexes = {item["name"]: item for item in inspector.get_indexes(table)}
        index = indexes.get(index_name)
        if (
            not index
            or not index.get("unique")
            or index.get("column_names") != columns
            or index.get("dialect_options", {}).get("postgresql_where")
        ):
            raise RuntimeError(f"PostgreSQL unique index {index_name} is incompatible")


async def init_postgres(conn):
    """Bootstrap only a fresh or schema-compatible PostgreSQL database."""
    from sqlalchemy import text

    # Serialize schema/bootstrap transactions, not the full application lifecycle.
    await conn.exec_driver_sql("SELECT pg_advisory_xact_lock(574029411602)")
    await conn.run_sync(_validate_postgres_schema)
    await conn.run_sync(Base.metadata.create_all)
    for statement in GATEWAY_BOOTSTRAP_INDEXES:
        await conn.exec_driver_sql(statement)
    for table, key in (
        ("provider_ai_review", "provider_id"),
        ("api_key_ai_review", "api_key_id"),
    ):
        # Fail on existing duplicate rows instead of deleting user data.
        await conn.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{table}_{key}_captured_at "
            f"ON {table}({key}, captured_at)"
        )
    await conn.run_sync(_validate_postgres_unique_indexes)
    await conn.execute(
        text("UPDATE providers SET provider_type='ChatGPT-oauth-plan' WHERE provider_type=:old"),
        {"old": "-".join(("codex", "oauth"))},
    )
    await conn.execute(
        text(
            "UPDATE providers SET manual_override_until='9999-12-31 23:59:59' "
            "WHERE enabled=false AND manual_override_until IS NULL "
            "AND deleted_at IS NULL"
        )
    )
    await conn.execute(
        text(
            "UPDATE model_capabilities SET native_tools=false "
            "WHERE provider_id IN (SELECT id FROM providers WHERE provider_type='grok-web')"
        )
    )
    from app.compliance.company_map import provider_type_to_company

    applied = await conn.execute(
        text("SELECT value FROM system_settings WHERE key='owner_company_backfill_applied'")
    )
    row = applied.fetchone()
    if not row or (row[0] or "").lower() not in ("1", "true", "yes"):
        providers = await conn.execute(
            text("SELECT id, provider_type FROM providers WHERE owner_company IS NULL")
        )
        for provider_id, provider_type in providers.fetchall():
            company = provider_type_to_company(provider_type)
            if company:
                await conn.execute(
                    text("UPDATE providers SET owner_company=:company WHERE id=:provider_id"),
                    {"company": company, "provider_id": provider_id},
                )
        await conn.execute(
            text(
                "INSERT INTO system_settings(key,value,value_type,updated_at) "
                "VALUES ('owner_company_backfill_applied','true','bool',:now) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, "
                "value_type=EXCLUDED.value_type, updated_at=EXCLUDED.updated_at"
            ),
            {"now": time.time()},
        )

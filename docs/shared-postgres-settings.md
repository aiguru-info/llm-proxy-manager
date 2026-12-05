# Experimental shared PostgreSQL settings

This opt-in slice is for gateway processes that share **one** PostgreSQL
database. Set `LLM_PROXY_SHARED_POSTGRES_SETTINGS=true` on every participating
process, provide its PostgreSQL `DATABASE_URL`, and set `CLUSTER_ENABLED=false`.
Startup rejects this flag with SQLite or enabled cluster sync. With the flag
absent or false, the existing SQLite and independent-node behavior is unchanged.
This mode does not migrate data or configure the database.

At each HTTP request admission, except health, version, metrics and static
assets, the process reads the committed settings rows in a short-lived session.
It builds and validates the full snapshot before applying it, restores captured
startup defaults when overrides disappear, and clears the local blocklist cache.
A refresh error returns HTTP 503 instead of admitting a request with stale or
invalid settings. The refresh happens once per request, never per stream chunk.
The settings GET endpoint reads the refreshed in-process values, masking secrets
as before. No notification delivery is required for an HTTP refresh.

A settings PUT serializes participating writers using a PostgreSQL transaction
advisory lock, validates values, uses an upsert and commits changes plus system
policy audit records in the same transaction. It only updates the local process
after commit. Other direct database writers are not serialized by this lock.
Operators must use the same environment defaults on all nodes, particularly for
policy settings that have no shared override. Secrets are not logged by this
mechanism.

This is not a full shared-database qualification. A read started before a
concurrent commit may see the prior snapshot. The mutable process singleton is
not a request-scoped immutable policy snapshot, and already-admitted or
streaming work is not retroactively revoked. Background workers and non-HTTP
entry points are not refreshed by this slice. Per-key blocklist caches are
bypassed and per-key policy read failures propagate in this mode, and memory
injection is skipped if policy lookup fails, but complete distributed per-key,
worker, and failover behavior still requires independent qualification. A
separate process can directly mutate the database without taking the advisory
lock; such writers need a coordinated contract before production use.

Validate with independent gateway processes and PostgreSQL, including immediate
cross-node settings reads, concurrent writes, audit failure rollback, invalid
policy values, database outage and reconnect, cache warming, and a streaming
request with no additional settings reads per chunk. Do not promote this mode
as production-ready solely on unit tests.

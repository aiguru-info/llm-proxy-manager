# Backup / snapshot / rollback plan

## SQLite recovery for a current gateway

Use a separate recovery point for each node. An image rollback replaces
code only. Peer synchronization cannot reconstruct the local database.

### Take an online snapshot

Use the authorized backup service for routine copies. For a separately
approved manual snapshot, verify the host, running image, mounts, service
user and database path. Set `GATEWAY_ID` to the verified full container ID.
This example assumes the default SQLite path on a private writable data
volume. Check space for a second database, journal growth and continuing
traffic first. Defer if storage is degraded or replacement is scheduled.

The image includes Python. Pass the script through standard input with
`docker exec -i`. Without `-i`, Python can exit successfully without reading
the script. Require both a successful exit and a fresh `SNAPSHOT_OK` receipt.

```bash
docker exec -i -w /app "${GATEWAY_ID:?verify the gateway container first}" python3 - <<'PY'
import hashlib
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

os.umask(0o077)
source = Path("/app/data/llmproxy.db")
if source.is_symlink() or not source.is_file():
    raise SystemExit("Check the configured database path")
before = source.stat()
deadline = time.monotonic() + 600

def check_time(*_):
    if time.monotonic() >= deadline:
        raise TimeoutError("Snapshot copy exceeded its time budget")

with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"users", "api_keys", "cluster_peers"} <= tables:
        raise SystemExit("Unexpected database schema")
    folder = Path(tempfile.mkdtemp(prefix="snapshot-", dir=source.parent))
    copy = folder / "gateway.db"
    with closing(sqlite3.connect(copy)) as dst:
        src.backup(dst, pages=256, progress=check_time)

if not os.path.samestat(before, source.stat()):
    raise SystemExit("Source changed during backup")
with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as check:
    if check.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("Integrity check failed")
    if check.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SystemExit("Foreign key check failed")
with copy.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
print("SNAPSHOT_OK", copy, copy.stat().st_size, digest)
PY
```

Treat any incomplete output as unverified. Keep the staging directory
private. Check the container identity again and use the approved backup
process to transfer the completed file to independent restricted storage.
Compare its size and SHA-256 with the receipt after transfer. Record node,
UTC capture window, image, database identity, storage location and restore
result in the private inventory. A file on the source volume alone cannot
protect against losing that volume. Apply the approved retention policy
to staging files after independent verification.

### Verify recovery and plan the switch

A structurally valid database can still be stale. For example, a key
revocation may be committed only in the write-ahead log. Copying just the
main file can leave the same row count and an enabled key. Verify the
digest against the original capture receipt. A digest computed only at
the destination cannot establish freshness.

1. Restore a working copy into a fresh isolated volume with the correct
   service ownership. Preserve the original backup. Check the digest before
   opening the copy. Run both SQLite checks above and compare expected
   schema and application counts with the capture record. Check the
   [access history](#check-access-history) before starting the copy.
2. Boot the matching image against the copy with restricted runtime settings,
   no external network, no peer access and no published ports. Verify
   readiness, version, expected users, administrator access restrictions and
   a second startup. Keep credentials and row contents out of reports.
3. For an authorized data recovery, pause traffic and peer writes to the
   affected node. Quiesce every writer and preserve the original volume
   including its WAL and shared-memory files. Never copy a database over
   an open file or combine a restored file with old journal files. Switch
   only the affected service to the verified replacement volume. Keep
   the original volume and image available for backout.
4. Keep traffic and replication paused while reconciling changes since
   capture. Check an independent record for revoked keys, disabled accounts,
   role changes, password changes, logouts and invalidated reset links.
   Verify the intended access state on the isolated copy with approved
   test identities. Never try recovered credentials or reset links. If a
   change cannot be reconciled, keep the copy isolated.
5. Recheck identity, mounts, integrity, access and readiness before allowing
   traffic or replication. Stop on drift or failed checks and preserve both
   copies for review. Reverting after new writes requires reconciling those
   writes first.

### Check access history

A backup can pass both SQLite checks and contain the expected number of
users and keys even when it predates a revocation. Compare the capture
window with the independent access change record for **each node**.
Sessions persist across restarts. Password reset links are local to the
issuing node. A peer sync cannot confirm that a link was used or cancelled.

With a verified clock, use a read-only connection to the isolated working
copy to count potentially active reset links. The query rounds down to
the second so it includes links at the expiry boundary.

```sql
SELECT COUNT(*) AS pending_reset_links
FROM password_reset_tokens
WHERE used_at IS NULL
  AND expires_at >= CAST(strftime('%s', 'now') AS INTEGER);
```

Record only the count and the check result. A positive count calls for
reconciliation with the issuing node's history. A zero count says nothing
about active sessions, account roles or API keys. If the query fails or
the history is incomplete, keep the copy isolated and obtain a verified
recovery point. Repeat the comparison through the final write cutoff.

In a rehearsal with synthetic identities, take snapshots before and after
a key revocation, role reduction, account removal, logout and reset link
invalidation. Confirm the older copy is held back. Start the reconciled
copy twice and check that the retired key is denied, an active key still
has its expected access and an ordinary user cannot open admin routes.
Preserve the original snapshots throughout the exercise.

## Historical release records

The following records describe earlier releases and their original topology.
Use the current procedure above for SQLite backups and recovery. Historical
versions, locations and migration commands are specific to those releases.

Pre-remediation backup procedure. Per the QA process, **no fix phase begins
until this plan is reviewed.** Written for the v4.3.0 QA-pass remediation
(2026-05-18); the procedure is reusable for any llm-proxy2 fix release.

---

## 2026-05-28 — v4.4.27 backup procedure executed cleanly (records the outcome)

The v4.4.27 schema migration (`UNIQUE(provider_id, captured_at)` on `provider_ai_review` + mirror on `api_key_ai_review`) followed the procedure documented in the 2026-05-27 addendum below. Outcome:

- **Pre-fix snapshots taken on all 3 nodes** BEFORE the deploy that ran the migration:
  - `/home/dblagbro/backups/llmproxy.www1.pre-v4427.20260529T155337.bak` (~1.1 GB)
  - On peers: `/home/dblagbro/llmproxy.www2.pre-v4427.20260529T155413.bak` (~30 MB) and `/home/dblagbro/llmproxy.c1conv.pre-v4427.20260529T155430.bak` (~30 MB)
- **Migration ran on container startup** via `init_db`'s idempotent block. De-dup ran first (preferring rows with non-NULL lifecycle fields), then `CREATE UNIQUE INDEX IF NOT EXISTS` succeeded.
- **Verified live** by attempting a direct duplicate INSERT on www1 — raised `sqlite3.IntegrityError: UNIQUE constraint failed`.
- **No rollback needed.** Snapshots retained as standing safety net.

The procedure documented below is the canonical pattern for any future migration that combines a data-fix with a constraint addition. Reusable.

---

## 2026-05-27 — Backup plan addendum for v4.4.24 (cluster-sync robustness)

The 2026-05-27 deep QA pass surfaced BUG-079..083 (see `docs/bug-log.md`). The remediation (`docs/remediation-plan.md` 2026-05-27 section) requires:

1. **Code changes** — 5 `.limit(1)` adds in `app/cluster/sync_handlers.py`; 1 line in `app/cluster/manager.py::push_sync`; 1 line in `app/api/monitoring.py` (Query bound). Code-only changes are recoverable via git tag — `git tag v4.4.23` once we cut it.
2. **Data fix on peers** — hard-DELETE the 2 duplicate rows on www2 + c1conv. **Irreversible without a DB snapshot.**
3. **Schema migration** (deferred to v4.4.25) — full table rewrite for UNIQUE constraint on `provider_ai_review` (+ potentially `api_key_ai_review`, `caller_memory`, `caller_memory_markers`, `blocked_ips`). Highest backup risk in the arc.

### What to back up before v4.4.24 deploy

#### 1. Code

- `git tag v4.4.23` to pin the pre-fix release (a tag at the current `e50276e` commit on branch `v2`).
- Branch from the tag for the v4.4.24 work: `git checkout -b v4.4.24-prep v4.4.23`.

#### 2. Database snapshots BEFORE the data fix

This is the new requirement vs the v4.3.0 plan. The data fix HARD-DELETES rows; we need point-in-time recovery.

Use the [online snapshot procedure](#take-an-online-snapshot) on each affected node.

Do this on **all 3 nodes** before the data fix runs. Total per-node footprint is ~30 MB.

#### 3. Application state

- `data/` directory in the container hosts the SQLite DB. The online backup includes committed WAL changes.
- Cron sentinels under `/home/dblagbro/log/*.done` should NOT be backed up — they're per-session and re-arming is intentional.

### Schema-migration backup (when v4.4.25 ships)

The `provider_ai_review` UNIQUE-constraint migration requires the SQLite shadow-table pattern:

```sql
BEGIN;
CREATE TABLE provider_ai_review__new AS SELECT * FROM provider_ai_review;
CREATE UNIQUE INDEX ix_pai_provider_captured_uniq ON provider_ai_review__new(provider_id, captured_at);
DROP TABLE provider_ai_review;
ALTER TABLE provider_ai_review__new RENAME TO provider_ai_review;
-- re-create any other indices that lived on the original table
COMMIT;
```

**Before running this:**
1. Full DB snapshot (per the data-fix backup above).
2. Confirm zero duplicates: `SELECT COUNT(*) FROM (SELECT 1 FROM provider_ai_review GROUP BY provider_id, captured_at HAVING COUNT(*) > 1)` returns 0.
3. Hold a read-lock window (~1s for ~3580 rows).

### Rollback procedure

If the v4.4.24 deploy goes wrong:

1. **Code rollback** — `sudo docker pull dblagbro/llm-proxy2:v4.4.23 && sudo docker tag dblagbro/llm-proxy2:v4.4.23 llm-proxy2:latest && sudo docker compose -f /home/dblagbro/docker/docker-compose.yml --project-directory /home/dblagbro/docker up -d --force-recreate --no-deps llm-proxy2`. The tag pins the binary state.
2. **Data rollback** requires a verified snapshot and a quiesced gateway.
   Follow [the recovery checks](#verify-recovery-and-plan-the-switch) before
   comparing the duplicate count with the pre-fix count.

### Restore verification

After a rollback:
1. `/health` returns 200 with correct `version`
2. Three-node `/cluster/status` shows healthy peers
3. The duplicate-detection probe matches the pre-fix counts (proving the snapshot is the right one)
4. Drive a live LWW test (the same test BUG-079 was found with): mint api_key, wait 70s, query peers. Should still show **broken sync** (we're back to pre-fix state).

### Who/what systems are affected

- llm-proxy2 service on www1 / www2 / c1conv
- coordinator-hub (depends on llm-proxy2 for routing — should be unaffected by sync internals)
- DevinGPT (depends on the proxy for memory write-back — unaffected by sync internals)

### Risks if rollback fails

- **Data**: the snapshot must be taken BEFORE the data fix. If the fix runs first and the snapshot fails after, the duplicate row is gone forever. **Sequence matters.**
- **Code**: rollback to v4.4.23 reintroduces BUG-079 — the cluster will resume the silently-broken state. Acceptable as a last resort but not a "fix."
- **Partial rollback**: if one peer is rolled back but not the others, the cluster runs mixed-version. Sync direction matrix in BUG-079's "Scope" section is the reference. Roll all peers together OR none.



## Scope of the planned fixes

The v4.3.0 remediation (`remediation-plan.md`) is **frontend-only product
code** (3 React components — a `prefers-reduced-motion` class and the
auth-probe console handling) plus **additive tests**, plus one **operational**
action (refresh a provider on c1conv). No backend, API, schema, or
infrastructure change. This bounds the backup needs accordingly.

## What to back up before fixes

### 1. Code

- The release branch `v2` is the source of truth; the fix work happens there.
- `git tag v4.3.0` already pins the released commit (`27c3b88`) — the exact
  pre-fix state is permanently recoverable via the tag. No extra code backup
  is needed beyond confirming the tag exists: `git tag -l v4.3.0`.
- Before starting fixes, branch from the tag if isolation is wanted:
  `git checkout -b v4.3.1-fixes v4.3.0`.

### 2. Docker images (the actual rollback artifact)

- `dblagbro/llm-proxy2:4.3.0` and `dblagbro/whisper-bridge:4.3.0` are on
  Docker Hub and pinned by digest
  (`llm-proxy2 @ sha256:023884c9…`, `whisper-bridge @ sha256:051b41e7…`).
  These ARE the rollback target — a fix release is reverted by redeploying
  these tags. No image needs to be re-saved; confirm they are present:
  `docker manifest inspect dblagbro/llm-proxy2:4.3.0`.
- The release ceremony (`tools/cut-release.sh`) also wrote a source tarball:
  `/home/dblagbro/backups/llm-proxy-v2-v4.3.0-*.tar.gz`.

### 3. Config (per-node compose)

- The fix is frontend-only and does **not** change any env var or compose
  service. Still, before touching any node take a compose snapshot:
  `cp /home/dblagbro/docker/docker-compose.yml{,.bak-pre-v431}` on tmrwww01
  / tmrwww02, and `/opt/C1/instance/docker-compose.yml` on c1conv.
- The `AIRI_TTS_ENABLED=true` env line is the only v4.3 compose change; it is
  already in place on all 3 nodes.

### 4. Database

- **Not affected.** v4.3.0 added no tables, columns, or migrations, and the
  planned fixes add none. No DB backup is required for this remediation.
- The nightly DB backup (per the standard backup cron) remains the baseline
  for the data layer; nothing in this fix set touches it.

### 5. Environment / fleet snapshot

- Record the pre-fix fleet state for comparison:
  `version`, `healthyProviders`, and whisper-bridge `tts` for each of
  tmrwww01 / tmrwww02 / c1conv (all currently v4.3.0, see `4.3-qa-report.md`
  §3 Group I).

## Rollback approach

A fix release (v4.3.1) is rolled back exactly like any llm-proxy2 release —
redeploy the prior image, one node at a time:

1. `docker tag dblagbro/llm-proxy2:4.3.0 llm-proxy2:latest` on tmrwww01 /
   tmrwww02 (and pull `dblagbro/llm-proxy2:4.3.0` on c1conv).
2. `docker compose up -d --force-recreate --no-deps llm-proxy2` per node.
3. `whisper-bridge` is **unchanged** by the planned fixes — it stays on
   `4.3.0` and need not be touched on rollback.
4. Restore the compose snapshot only if a compose change was made (none is
   planned).

Rollback is fast (one image retag + recreate per node) and low-risk because
the rollback target is a known-good, QA-passed release.

## Restore verification steps

After any rollback, per node:
- `GET /llm-proxy2/health` → `status:healthy`, `version` is the expected one.
- `healthyProviders` matches the pre-fix snapshot.
- whisper-bridge `tts:true`.
- AIRI panel loads, speaker toggle renders (`/api/airi/status` shows
  `tts_enabled`).

## Systems / people affected

- **Affected:** the 3 llm-proxy2 nodes (tmrwww01, tmrwww02, c1conv) and their
  `whisper-bridge` sidecars. A frontend-only fix means users see new asset
  bundles on next load; no API consumer is affected.
- **Not affected:** the proxy's API consumers (DevinGPT, Claude Code, etc.) —
  the fix changes no API surface; the database; other containers on the
  stack (`--no-deps` keeps the recreate scoped).

## Risks if rollback fails

- Low. The rollback target (`4.3.0`) is the currently-running, QA-passed
  release — "rolling back" a frontend patch is functionally identical to the
  state the fleet is in right now.
- The realistic failure mode is a node-level Docker/network issue during the
  recreate (cf. the tmrwww02 power outage during the v4.3.0 deploy) — handled
  the same way: deploy the reachable nodes, queue the unreachable one, the
  fleet tolerates a brief version skew (v4.3.x is backward-compatible).
- If a node cannot be recreated at all, the prior container (with
  `restart: unless-stopped`) keeps serving until it is — no outage from a
  failed *forward* deploy.

---

## Rollback drill — 2026-05-19 (BUG-036 closure)

First end-to-end exercise of the documented rollback procedure on a
throwaway `llm-proxy2-stage` container (per `docs/f3-runbooks.md`
§"BUG-036" option 2). The drill validates the image-swap mechanic; it
does NOT exercise persistent-data preservation (the stage container
used a tmpfs `/app/data` to stay isolated from prod).

**Setup**
- Host: tmrwww01
- Container name: `llm-proxy2-stage`
- Port: `13456` (host-side, isolated from prod's 3000/443)
- Image cycle: `4.3.4 → 4.3.6 → 4.3.4` (forward-roll then rollback)
- Env: `CLUSTER_ENABLED=false`, ephemeral secret, no peers — the stage
  container does NOT join the cluster (avoids polluting prod sync state)

**Outcomes (PASS)**

| Step | Operation | Image | Time to /health healthy | Result |
|---|---|---|---|---|
| 1 | Cold boot | `dblagbro/llm-proxy2:4.3.4` | **12.92 s** | `/health` returns `version: 4.3.4`, `status: degraded` (degraded is expected — no providers in the empty tmpfs DB; the drill validates startup-path, not data continuity) |
| 2 | Forward-roll | `dblagbro/llm-proxy2:4.3.6` | **13.66 s** | `/health` returns `version: 4.3.6` |
| 3 | Rollback | `dblagbro/llm-proxy2:4.3.4` | **12.99 s** | `/health` returns `version: 4.3.4` (rollback target restored) |

Each step: `docker stop` + `docker rm` + `docker run` of the new image.
The startup time (~13 s, dominated by FastAPI + SQLAlchemy import +
initial DB creation) is the floor for a *real* rollback on a prod node;
real prod nodes mount a persistent DB and won't pay the table-creation
cost, so expect faster ready-times in production.

**What this drill DID validate**
- The documented `docker compose up -d --force-recreate --no-deps
  llm-proxy2` invocation (mechanically identical to the `docker
  run`/`stop`/`rm` cycle the drill used) restores a clean container
  on the requested image.
- An older image tag (`4.3.4`) still boots cleanly with the current
  release's data shape — no migration-incompatibility breakage on
  rollback. (For v4.3.x specifically this is unsurprising; would need
  re-validating on any release that touches schema.)
- Time to ready ≤ 15 seconds. A 3-node rolling rollback completes in
  under a minute given sequential ordering.

**What this drill did NOT validate** (called out so a future deeper
drill is informed):
- Persistent-data preservation across rollback (the stage used
  `--tmpfs`; prod uses a real volume).
- Cluster-sync rejoin after rollback (the stage had
  `CLUSTER_ENABLED=false`; prod nodes do cluster sync).
- Real upstream-provider availability on the rollback image (no
  providers were configured in the stage DB).
- nginx + LB routing under partial-fleet states (drill is single-host).

The first three are best validated during a controlled prod-node skew
test — covered by BUG-037's runbook. The nginx-routing case is its
own follow-up.

**Cleanup** — the stage container was removed (`docker stop` +
`docker rm`) at the end of the drill; no compose-file or shared-
infrastructure changes were made.

**BUG-036 closed.**


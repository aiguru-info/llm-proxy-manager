# Testing — llm-proxy-v2

Pointer + quality-gate summary. The full strategy and case detail live in the root **`test-plan.md`**
and **`qa-notes.md`** — this file does not duplicate them.

## Layout
- `tests/unit/`: 378 test files (2026-11-18). Hermetic: no outbound connections, asserted in CI.
  Run: `make test` (`pytest tests/unit -v`).
- `tests/integration/`: 14 test files, incl. Playwright UI (`test_playwright_ui.py`). They skip
  unless a target is chosen: `LLMPROXY_TEST_EPHEMERAL=1` boots a private throwaway instance
  (`tests/_ephemeral.py`, what CI uses); `LLMPROXY_TEST_LIVE=1` + `LLMPROXY_TEST_BASE_URL=<url>`
  aims at a real deployment on purpose. Nothing targets production by default (`tests/conftest.py`).
- **`tests/known_failures.txt` is empty** (since v5.22.37) and must stay empty. Its header also
  records the few tests that fail only inside the production image. Triage lists for the other
  suites: `tests/known_integration_failures.txt`, `tests/known_ui_failures.txt`.

## How to run
- Run `make lint` using the development dependencies. It checks both lint and
  formatting across `app/` and `tests/` with Ruff 0.17.6.
- After building the gateway, run `make test-gateway-container GATEWAY_IMAGE=<local-image>`
  on a Docker host. It starts and replaces a gateway using its image-local
  account and checks that both containers see the same stored data and log marker.
- Import smoke: `python -c "import app.main"`.
- Focused area: `pytest tests/unit/test_<...>.py -q`.

## CI gates (`.github/workflows/`)
`ci.yml` runs on every push to `main` and every pull request to `main`. All four jobs block
(Python 3.13, `ubuntu-24.04`, pinned action versions):

- **`guard`**: runs `make lint`, builds the frontend (`npm ci` + `npm run build`), import smoke
  (`python -c "import app.main"`), the **full unit suite** (`pytest tests/unit -q`, blocking since
  v5.22.38), then `tools/run_unit_suite_hermetic.py`, which fails the build on any connect to a
  non-loopback address.
- **`secrets`**: `tools/secret_scan.py` over tracked files, plus a check that no forbidden path
  (`.env*`, key material, databases, dumps, `data/`, `backups/`) is tracked.
- **`integration-ephemeral`**: `tests/integration` with `LLMPROXY_TEST_EPHEMERAL=1`, excluding the
  browser-driven files and deselecting the entries in `tests/known_integration_failures.txt`; then
  `tools/check_integration_hermetic.py`.
- **`playwright-ui`**: builds the frontend, installs Chromium, runs
  `tests/integration/test_playwright_ui.py` against the ephemeral instance (12-minute job cap,
  120 s per-test timeout), deselecting the entries in `tests/known_ui_failures.txt`.

Path-filtered workflows run only when their area (or the `Makefile`) changes:
`gateway-offline-recovery.yml` (`make test-gateway-recovery lint-gateway-recovery`),
`grok-bridge-security.yml` (`make test-grok lint-grok lint-grok-browser test-grok-release
lint-grok-release`, plus a host-compatibility job), `whisper-runtime.yml` (`make lint-whisper
build-whisper test-whisper`).

Other local checks include `make verify-ci` (unit suite on the image's
Python 3.13), `make secret-scan`, and the `.githooks/` pre-commit and pre-push hooks
(`make install-hooks`).

## Definition of done (see `AGENTS.md`)
`make lint` clean · touched-area `make test` green with no new failures vs `known_failures.txt` ·
import smoke ok · a test for new behavior · version bump for shippable changes · docs updated.

## Test types by change (guidance)
- Routing/provider change → provider-selection unit tests + wire-format (Anthropic + OpenAI) checks.
- Streaming/DB change → pool + thread + `/health` behavior under load; **soak** (leaks manifest over
  time). See `architecture.md` "DB pool leak diagnostic path".
- UI change → Playwright. Auth/compliance change → authz + audit + `security-reviewer`.


## PostgreSQL bootstrap fixture

`tests/unit/test_postgres_bootstrap.py` always tests the SQLite bootstrap. It
optionally tests a real PostgreSQL database when five environment variables
are set: `LLMPROXY_TEST_POSTGRES_URL`, `LLMPROXY_TEST_POSTGRES_PARTIAL_URL`,
`LLMPROXY_TEST_POSTGRES_EXISTING_URL`, `LLMPROXY_TEST_POSTGRES_BAD_INDEX_URL`,
and `LLMPROXY_TEST_POSTGRES_BAD_CONSTRAINT_URL`. The first-admin concurrency test
uses a sixth distinct database in `LLMPROXY_TEST_POSTGRES_ADMIN_RACE_URL`. Each
must identify a different empty disposable database with a name starting `llmproxy_test_`, using the
`postgresql+asyncpg` driver. Do not point these variables at a deployment or a
database containing real data. Run `pytest tests/unit/test_postgres_bootstrap.py
tests/unit/test_default_admin_race.py` inside an isolated test environment; with
no PostgreSQL URLs, those cases skip.

The candidate was exercised on an isolated PostgreSQL 16 instance and SQLite:
six tests covered fresh and repeated bootstrap, concurrent schema bootstrap,
existing rows, incompatible partial schema and wrong constraints/indexes. A
separate three-test suite covers simultaneous first-admin creation and preserves
tombstoned accounts. A separate full FastAPI lifespan test started twice against a fresh synthetic
PostgreSQL database, returned HTTP 200 from `/health`, and retained the same
admin row. Its health status was degraded because no providers were configured.
That smoke test is not inference, migration, backup/restore or replica testing.


## PostgreSQL connection pool fixture

`tests/unit/test_postgres_pool.py` checks positive configuration, the unchanged
SQLite pool and PostgreSQL pool settings. Set `LLMPROXY_TEST_POSTGRES_POOL_URL`
to an isolated disposable `postgresql+asyncpg` database named with the
`llmproxy_test_` prefix to exercise stale idle-connection recovery. The test
terminates only its own checked-in fixture connection and verifies the next
checkout uses a new backend. Without the variable, this test skips.

In a separate PostgreSQL 16.14 fixture, two isolated gateway worker processes
with a cap of three each held three connections apiece as observed in
`pg_stat_activity`. A fourth checkout in each worker waited, then succeeded
after a connection was returned. The observer used an additional database
connection; the two workers had no remaining server connections after shutdown.
A worker with a checked-in idle connection also reconnected after the fixture
server was restarted and became reachable over TCP. An earlier checkout made
before TCP readiness failed with connection refused; pre-ping is not a retry
mechanism. This small fixture does not qualify failover, in-flight retries,
sustained load, resource sizing or a production replica count.

## Two-gateway PostgreSQL smoke test

Build the gateway image under review and make PostgreSQL 16 and nginx 1.27-alpine images
available in the local Docker daemon. The runner also uses the host's Python 3 and OpenSSL.
Invoke `make test-postgres-replicas GATEWAY_IMAGE=<local-image>`. The fixture creates an
internal Docker network with zero published ports, a fresh PostgreSQL database, two gateway
containers and a TLS nginx load balancer. It never consumes deployment credentials or data.

Both gateways start concurrently. The test logs in once, creates a synthetic user, then
checks the same session and row on each backend. It repeats those checks after stopping a
replica and again after replacing it with a new container at a different IP. nginx resolves
the replacement through Docker DNS. For a longer run, use
`python3 tests/replica_smoke/run.py --image <local-image> --soak-seconds 3600`. During the
soak it samples each backend and the database's client count once per minute. All fixture
containers, anonymous volumes, the network and the temporary certificate are cleaned up.

This test exercises authenticated API reads and a persisted write. Model inference, streaming,
policy propagation, worker coordination, database failover and multi-host networking each
require separate qualification.

With an image that supports the experimental shared PostgreSQL settings authority, pass
`--shared-settings` to the runner. It writes an override through nginx and requires each
backend to observe it for every subsequent read, including after replica replacement.
Deleting the override from the disposable database must restore the startup default on
both backends. This check is independent of standalone SQLite and peer-sync deployments.

# Testing — llm-proxy-v2

Pointer + quality-gate summary. The full strategy and case detail live in the root **`test-plan.md`**
and **`qa-notes.md`** — this file does not duplicate them.

## Unit database isolation

Run `make test` in a fresh process in an isolated development environment.
Unit collection replaces any inherited database URL with a new SQLite file
in a private temporary directory. Test processes do not share this file.
Audit worker, AIRI and cluster sync fixtures use separate in-memory schemas.
The sync fixture uses `create_all` to test legacy duplicates without removing
indexes from the process database. The pruning tests use a temporary SQLite
file so they can verify a real WAL checkpoint. Routing snapshots use private
fixtures. Local queue tests bind the API and workers to one temporary database
per test so requests cannot use providers left by other modules.
Start a new process if a plugin has already imported the application
settings or database. Keep deployment configuration out of the test
environment, including the working directory.

## Disposable integration process

Install the gateway and its test dependencies in the active Python environment.
The disposable gateway and its bootstrap command use isolated Python, a
temporary working directory and a fresh application secret. They ignore
deployment environment files, inherited proxy settings and user site packages.
Their Python network checks allow loopback only. The readiness check rejects
redirects. Use an isolated test network as well, especially for native tools
and browser processes. Never provide operator credentials to the suite.

## Gateway health boundaries

Verify the four public heartbeat fields with and without a session. Use
`tests/unit/test_health_privacy.py` for denial, role changes and revocation.
Run the ephemeral browser checks for account switching and failed refreshes.
The offline recovery probe checks both legacy and minimal response shapes
with `make test-gateway-recovery`. The pool load harness requires a private
`ARCH_A_ADMIN_SESSION` and a separately authorized test target. Its unit
tests use a mock transport and never generate gateway traffic.

## Layout
- `tests/unit/`: 378 test files (2026-11-18). Hermetic: no outbound connections, asserted in CI.
  Run: `make test` (`pytest tests/unit -v`).
- `tests/integration/`: 14 test files, incl. Playwright UI (`test_playwright_ui.py`). They skip
  unless a target is chosen: `LLMPROXY_TEST_EPHEMERAL=1` boots a private throwaway instance
  (`tests/_ephemeral.py`, what CI uses); `LLMPROXY_TEST_LIVE=1` + `LLMPROXY_TEST_BASE_URL=<url>`
  aims at a real deployment on purpose. Nothing targets production by default (`tests/conftest.py`).
- **`tests/known_failures.txt` is empty** (since v5.22.37) and must stay empty. Its header also
  records the few tests that fail only inside the production image. The original integration triage is
  archived in [the test history](recovery/integration-triage-history.txt).

## Streaming and dashboard coverage

The ephemeral integration suite has no exclusions. With a tool-capable mock,
planning and critique can run independently. With a compatible mock lacking
native tools, check that the combined streaming path makes one upstream call
and omits private response text. The dashboard suite exercises the key editor
on disposable keys, clears an activity filter and simulates speech support.
The cache check sends two identical requests through a single session with a
default key. Each must report a bypass and receive a distinct mock result.
Unit tests simulate a backend miss and hit and check both JSON and streaming
responses. This does not establish Redis or embedding service availability.
See the [original dashboard triage](recovery/dashboard-triage-history.txt).

## How to run
- Run `make lint` using the development dependencies. It checks both lint and
  formatting across `app/` and `tests/` with Ruff 0.17.6.
- From the clean checkout used for a build, run
  `make check-gateway-source GATEWAY_IMAGE=<local-image>` on a Docker host.
  It pins the local image ID and compares every Python file under `app/` by name
  and content with `/app/app` in a stopped container. Extra packaged files, including
  stale bytecode, fail the check. It starts no process inside the image and mounts
  no volumes. If it fails, check the selected revision and rebuild from a clean
  context. Check the frontend, dependencies and image layers separately.
- `make test-gateway-container GATEWAY_IMAGE=<local-image>` first performs the same
  source check. It then starts and replaces the gateway by that ID using its
  image-local account. Both must report the checkout version and see the same
  stored data and log marker.
- Import smoke: `python -c "import app.main"`.
- Focused area: `pytest tests/unit/test_<...>.py -q`.
- Run `pytest tests/unit/test_cursor_oauth_expiry_monitor.py -q` on its own to check
  setup from an empty database. Each sweep test creates its own schema and warning history.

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
  browser-driven files, followed by
  `tools/check_integration_hermetic.py`.
- **`playwright-ui`**: builds the frontend, installs Chromium, runs
  `tests/integration/test_playwright_ui.py` against the ephemeral instance (12-minute job cap,
  120 s per-test timeout), with no per-test deselections.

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

### Peer replication transport and acknowledgment

Use HTTPS peer URLs whose hostnames or IP addresses appear in the serving
certificates' subject alternative names. Verify private DNS routing and the
certificate chain from each container before rollout. For a private issuer,
mount the public CA bundle read-only and configure `SSL_CERT_FILE` to include
all roots needed by other HTTPX clients in the same container. Check both
persisted peers and environment seeds. A certificate mismatch makes the
peer unavailable until the address and configured trust agree. Prefer a
certificate-matching DNS name routed to the private interface. Settings →
Cluster Peers provides a “Require verified HTTPS” checkbox for each
outgoing connection. Clearing it skips HTTPS certificate verification or
permits plaintext HTTP on that specific URL, exposing replicated credentials
to interception. New, migrated, and replicated peers default to verified HTTPS.
The exception stays local and clears when a peer URL changes or is removed.
In a two-node deployment each direction has its own setting. The caller checks
the serving peer’s certificate. Signed cluster requests still require the
cluster HMAC in either transport mode. Ordinary API clients keep their normal
API-key or session authentication.

An inbound sync that rolls back a section returns HTTP 503 with
`detail.failed_sections`. Other committed sections remain durable. The next
periodic full push retries reconciliation. A manual sync reports each peer's
actual result; a non-200 push does not refresh its success timestamp.

## Gateway acceptance checks for 5.22.73

Run `make test` in an isolated environment. The following checks use fixtures.

- `test_audit_acceptance.py` uses separate sender and receiver databases. It signs account edits, verifies the receiving HTTP handler denies unsigned writes, and checks that the next protected request rejects an old session after demotion, deletion or bulk deletion. An unavailable peer produces a pending count. Network partitions still delay convergence.
- The same file replays a permitted and a forbidden request with a synthetic restricted key during a policy store outage. Both must return 503 before dispatch. It also checks persistent rejection alerts, browser probe deadlines and overlapping probes.
- `test_sync_integrity.py` covers trusted and untrusted TLS, a failed commit with a dashboard warning, retry and recovery. `test_auth_hardening.py` covers explicit provisioning and the empty user table requirement. `test_memory_http_isolation.py` exercises two keys with the same conversation identifier.
- The health cache tests change worker, pool and breaker state between two reads while the provider list remains cached. Half-open providers remain eligible for trial requests and count as recovering until the breaker closes.

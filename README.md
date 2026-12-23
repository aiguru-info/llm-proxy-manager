# llm-proxy v2

Self-hosted LLM routing gateway — Python/FastAPI rewrite of llm-proxy v1.

**LMRH semantic routing · circuit breaker failover · CoT-E augmentation · cluster sync · Run runtime · per-provider keep-alive probes · proxy-side caller memory (#267) · AIRI conversational config (v4.0+) · voice IO (v4.2+v4.3) · React dashboard**

Current version: **v5.23.0** (see [CHANGELOG.md](CHANGELOG.md))

## v4 highlights

- **v4.0** — AIRI (AI Router Interface): conversational supervisor UI on the Routing page; cross-user-searchable chat history; named rule-sets (`Default` / `Save as` / `Restore`); proactive email outreach. Design in [`docs/4.0-airi-design.md`](docs/4.0-airi-design.md).
- **v4.1** — capability-aware routing decisions live in the chat.
- **v4.2** — Voice input: whisper-bridge sidecar (faster-whisper + Vosk wake model "Airy"); push-to-talk + hands-free mode. Design in [`docs/4.2-voice-design.md`](docs/4.2-voice-design.md).
- **v4.3** — Voice output: Piper TTS via the whisper-bridge sidecar; per-user `airi_tts_enabled` flag. Design in [`docs/4.3-tts-design.md`](docs/4.3-tts-design.md).
- **v4.3.5** — `GET /api/admin/external-usage-summary` — HMAC-auth read-only surface for cross-team consumers (coordinator-hub uses this to render Anthropic-account utilization on the hub UI). Auth via `COORDINATOR_HMAC_KEY` shared secret.
- **v4.3.6** — `airi_notify(..., dry_run=True)` + `POST /api/airi/notify/_test_dispatch` — live-test the AIRI rule-fire SMTP path without spamming inboxes.
- **v4.3.7** — `system_settings` no longer persists Python `None` as the literal string `"None"`.
- **v4.3.8** — Anthropic→OpenAI/Cohere tool-def translation gate widened to cover first-turn requests with `body.tools`.
- **v4.3.9** — `circuit_breaker.classify_error` gained 404/grok-bridge-prose patterns.
- **v4.4.0** — grok-bridge **image hardening** (BUG-025 mechanically closed via `xdpyinfo` Xvfb readiness probe + compose `/healthz` healthcheck) **plus the full Path A backend scaffolding (M-2..M-5) shipped dormant** after the live empirical spike found grok.com enforces single-account-session semantics. The dormant code stays in the codebase for any future Grok-policy change that revives multi-IP sessions. Design + spike results: [`docs/4.4-per-node-bridge-design.md`](docs/4.4-per-node-bridge-design.md).
- **v4.4.1** — BUG-051: M-3 keepalive probe writer maps upstream 429 (`rate_limit`) to `bridge_down` (transient) instead of `needs_reauth`. Latent fix — only matters if Path A is ever re-activated.
- **v4.4.2** — BUG-053: cluster-sync now always propagates a tombstone when the peer has one and local doesn't, regardless of `local.updated_at`. The old gate (`peer_deleted_at >= local_updated`) silently dropped tombstones when background activity bumped the local row's `updated_at` past the originator's delete time — observed 2026-05-20 with a tombstone stranded on www1 for 18 hours.
- **v4.4.3** — BUG-054 (frontend `<title>llm-proxy v2`) + BUG-055 (`_prune_activity_log_orphans()` wired into the daily sweep — reclaims `activity_log` rows whose `provider_id` / `api_key_id` were hard-deleted by tombstone retention; one-shot cleanup deleted 21,230 orphans across the fleet).
- **v4.4.4** — BUG-052: `PRAGMA wal_checkpoint(TRUNCATE)` shipped as the last step of the daily prune sweep. SQLite WAL pages are reused in place across PASSIVE checkpoints; any past write burst (e.g. the 2026-05-13 RMAI 1.04B-token amplifier loop that drove 27× normal proxy volume) used to leave the WAL file at its high-water indefinitely. Now auto-reclaimed. Also ships **L3 pre-cut live-verify** in `tools/cut-release.sh` — hits the 3 canonical `/health` URLs before tagging; aborts the cut if any fails.
- **v4.4.5** — BUG-056: Anthropic streaming protocol now always emits at least one `content_block_start` / `content_block_stop` pair, even when the upstream provider returns no `delta.content` (Gemini's max_tokens-truncation pattern). Synthesized empty text block satisfies SDK clients' assistant-message construction.
- **v4.4.6** — BUG-057: OpenAI streaming `_stream_openai` now buffers one chunk and patches the FINAL chunk's `finish_reason` before serializing — modern OpenAI emits a usage-only chunk AFTER the finish chunk, which used to leave the last emitted chunk without `finish_reason` and break SDK clients' end-of-stream detection.
- **v4.4.8 / .9** — BUG-058: matrix test prompts now ask Gemini to skip preamble + raise `max_tokens` to give verbose models room. Test-side polish; no application behavior changed.

## Access

| Node | URL |
|------|-----|
| Primary | https://www.voipguru.org/llm-proxy/ |
| Backup | https://www2.voipguru.org/llm-proxy/ |

**First sign-in.** After the gateway is ready, run `docker compose exec llm-proxy2 python -m app.auth.bootstrap`, enter a password of 12 to 72 UTF-8 bytes at the hidden prompt, and sign in as `admin`. Bootstrap requires a completely empty user table. Existing and soft-deleted accounts are preserved.

Set `COMPLIANCE_DISCLAIMER_URL` to the published disclaimer for your deployment to show its link on the compliance page.

## Stack

- **Backend**: Python 3.13, FastAPI, SQLite (aiosqlite, WAL mode), uvicorn
- **Frontend**: React 19, TypeScript, Vite, TailwindCSS v4, TanStack Query v5
- **Auth**: bcrypt passwords, HTTP-only session cookies, API key auth (`x-api-key` or `Authorization: Bearer`)
- **Deployment**: Docker, served at `/llm-proxy/` via nginx reverse proxy

## Deploying the gateway container

Add the gateway to the Compose project that runs your reverse proxy. Select a reviewed
image tag or digest and supply a stable private secret. On the project's Docker network
nginx can route to `llm-proxy2:3000`. Configure the first admin login before exposing the
dashboard, then configure the model providers you intend to use.

```yaml
services:
  llm-proxy2:
    image: ${LLM_PROXY_IMAGE:?Set a gateway image tag or digest}
    restart: unless-stopped
    environment:
      SECRET_KEY: ${LLM_PROXY_SECRET_KEY:?Set a stable private secret}
    volumes:
      - gateway-data:/app/data
      - gateway-logs:/app/logs

volumes:
  gateway-data:
  gateway-logs:
```

The image provides its own non-root runtime account. Docker initializes fresh named
volumes from the image directories. Restored volumes must be writable by the image's
numeric UID/GID. The default data store is SQLite on the data volume. Standard proxy
traffic uses the operator's configured upstream endpoints and requires no host login,
host SSH keys, tunnel service or vendor CLI.

### Protecting saved credentials

The gateway process reads `SECRET_KEY`. In the Compose example above,
`LLM_PROXY_SECRET_KEY` supplies that value through the explicit mapping.
Use a stable, randomly generated value from restricted configuration and
keep a protected recovery copy. If the setting is blank or still uses the
development default, the gateway starts and existing API keys continue to
work. New keys, including copies and integration chat requests to create
one, return HTTP 503 until you configure the setting and restart. The
startup check cannot verify the quality of a supplied secret.

Before changing an existing installation, confirm which setting was used
with its data and verify recovery in isolation. Replacing that setting can
make saved credentials unreadable.

## Native Windows startup

1. Use Python 3.13 in a virtual environment. Install dependencies with
   `python -m pip install -r requirements-dev.txt`. For the dashboard,
   use Node.js 22 and run `npm ci` followed by `npm run build` in
   `frontend`. The source checkout omits the built dashboard.
2. Supply a stable, randomly generated `SECRET_KEY` through restricted
   runtime configuration before first use. Store a recovery copy securely.
   Keep its value out of the checkout and command history.
3. Start Uvicorn from the repository root. The following PowerShell
   example uses a trusted certificate for `localhost`. The two variables
   contain the file paths for your certificate and its protected key.

   ```powershell
   python -m uvicorn app.main:app --host 127.0.0.1 --port 3000 --ssl-certfile $certPath --ssl-keyfile $keyPath
   ```

   Keep secure session cookies enabled. Startup creates
   `%USERPROFILE%/.llm-proxy/llmproxy.db`. To use another directory,
   create it first and set `DATABASE_URL` to the complete SQLite URL
   in both terminals.
4. Once `https://localhost:3000/health` is ready, use another terminal
   with the same environment and directory. Run `python -m app.auth.bootstrap`
   once. Enter a password of 12 to 72 UTF-8 bytes at the hidden prompt.
   Sign in as `admin` at `https://localhost:3000/login`. For an existing
   installation, keep the original settings and use account recovery.
5. Local accelerator telemetry is off by default. To test read-only
   telemetry for a configured Ollama backend, set `LOCAL_ACCEL_ENABLED=true`
   before starting the server. Only administrators can read the inventory.

## TMR deployment

The service is in the main `docker-compose.yml` on both nodes (tmrwww01, tmrwww02):

```bash
sudo docker compose build llm-proxy2
sudo docker compose up -d --force-recreate --no-deps llm-proxy2
```

## API surface

### Existing endpoints (v1-shape, frozen indefinitely)

| Method | Path | Description |
|--------|------|-------------|
| POST   | `/v1/messages`              | Anthropic-format completions (streaming + non-streaming) |
| POST   | `/v1/chat/completions`      | OpenAI-format completions (streaming + non-streaming) |
| POST   | `/v1/embeddings`            | OpenAI-format embeddings (v3.0.23+) |
| GET    | `/v1/models`                | OpenAI-shape model list (with `kind` tag — chat/embedding/image/audio, v3.0.23+) |
| GET    | `/health`                   | Public status, version and provider counts |
| GET    | `/cluster/health`           | Live diagnostics with a dashboard administrator session |
| GET    | `/metrics`                  | Prometheus metrics |
| GET    | `/lmrh.md`                  | LMRH 1.1 spec (public, served from `docs/draft-blagbrough-lmrh-00.md`) |
| GET    | `/lmrh/registry`            | Public list of built-in + runtime-registered LMRH dims (v3.0.25+) |
| GET    | `/lmrh/registry/{name}`     | Public single-dim lookup |
| POST   | `/lmrh/register`            | Auth-required, register a new LMRH dim (collision-resolved -2/-3 suffix) |
| POST   | `/lmrh/propose`             | Auth-required, queue a free-form proposal for operator review |
| DELETE | `/lmrh/registry/{name}`     | Admin-only, soft-delete a registered dim (cluster-replicated tombstone, v3.0.29+) |

### LMRHv2 metrics-feedback endpoints (v3.3.0+, feature-flagged via `lmrh_v2_enabled`)

| Method | Path | Description |
|--------|------|-------------|
| GET    | `/.well-known/lmrh-config` | Public; protocol metadata + endpoint discovery (RFC 8615) |
| GET    | `/lmrh/providers`        | Live provider/model snapshot, key-scoped, ETag-cacheable, 30 s `max-age`. Default rate-limit 4/min. |
| GET    | `/lmrh/providers/{id}`   | Single-provider deep view |
| GET    | `/lmrh/quotes?model=X[&hint=...]` | Pre-flight an inference request — ranked candidates with predicted cost/latency, no dispatch. Default rate-limit 60/min (v3.3.1+). |
| GET    | `/lmrh/health`           | Aggregate fleet counters (CB-open, degraded, snapshot age) |

Every `/v1/*` response carries `Link` (RFC 8288) and `LMRH-Version` headers when the flag is enabled. v1.x clients ignore these unconditionally. **Public spec**: [`docs/lmrh-2.0-bidirectional.md`](docs/lmrh-2.0-bidirectional.md) (also served by the proxy at `/lmrh/v2.md`). **Reference SDK**: [`sdk/python/lmrh_client.py`](sdk/python/lmrh_client.py).

### Run runtime endpoints (v3.0.0+, joint contract with coordinator-hub)

Server-mediated agent loop. Replaces black-box `claude --print` invocations with state-machine-driven, observable, recoverable execution. Full operator reference in [`docs/runs-runbook.md`](docs/runs-runbook.md); wire spec in [`runs.openapi.json`](runs.openapi.json).

| Method | Path | Description |
|--------|------|-------------|
| POST | `/v1/runs` | Create a Run (idempotent on `idempotency_key`, 24h TTL) |
| GET | `/v1/runs/{id}` | Get current state (status, tokens, current tool_use, etc.) |
| POST | `/v1/runs/{id}/cancel` | Cancel (idempotent; broker fans `cancelled` to live SSE consumers within ~10ms) |
| POST | `/v1/runs/{id}/tool_result` | Post a tool result back into a run |
| GET | `/v1/runs/{id}/events` | SSE event stream OR `?since_ms=` polling |
| POST | `/v1/runs/{id}/adopt` | Peer takeover after owner-node failure (R5) |

State machine: `queued → running → requires_tool → running → … → completed | failed | expired | cancelled`

### Admin / observability

| Method | Path | Description |
|--------|------|-------------|
| GET/POST | `/api/providers` | List / add / edit / soft-delete providers |
| GET/POST | `/api/keys`      | List / create API keys (with bulk-delete) |
| GET/POST | `/api/users`     | List / create users; per-user timezone + 24h preference |
| PATCH    | `/api/auth/preferences` | Update logged-in user's display prefs |
| GET      | `/api/monitoring/status`   | Provider health + circuit breaker states |
| GET      | `/api/monitoring/activity` | Activity log (paginated, searchable) |
| GET      | `/api/monitoring/activity/stream` | SSE live activity stream |
| GET      | `/api/monitoring/metrics?hours=24` | Per-provider rollup (request count, success rate, latency, cost, tokens) |
| GET      | `/cluster/status`          | Cluster node status |
| POST     | `/cluster/circuit-breaker/{id}/reset` | Force-close a circuit breaker |
| POST     | `/cluster/sync`            | Receive sync push from peer (HMAC) |

## Configuration

All settings can be edited live on the Settings page; environment variables are the defaults.

### Selected env vars

| Variable | Default | Description |
|----------|---------|-------------|
| `SECRET_KEY` | Development placeholder | Supply a stable private setting for sessions and saved key recovery. |
| `DATABASE_URL` | `sqlite+aiosqlite:////app/data/llmproxy.db` | DB path |
| `LOG_LEVEL` | `info` | Logging level |
| `CIRCUIT_BREAKER_THRESHOLD` | `3` | Failures before opening circuit |
| `CIRCUIT_BREAKER_TIMEOUT_SEC` | `60` | Seconds circuit stays open |
| `HOLD_DOWN_SEC` | `120` | Post-failure provider hold-down |
| `RUNS_MAX_TURNS_CEILING` | `50` | Run runtime: max-turns admin ceiling (hard cap 200) |
| `RUNS_MAX_MODEL_CALLS_PER_MINUTE` | `5` | Per-Run rate limit |
| `KEEPALIVE_PROBE_INTERVAL_SEC` | `300` | Keep-alive probe interval (0 disables) |
| `ACTIVITY_LOG_RETENTION_DAYS` | `30` | Daily prune of activity_log + run_events + provider_metrics |
| `CLUSTER_ENABLED` | `false` | Enable cluster mode |
| `CLUSTER_NODE_ID` / `CLUSTER_NODE_URL` / `CLUSTER_PEERS` | — | Cluster identity + peers |
| `CLUSTER_SYNC_SECRET` | — | HMAC shared secret |
| `SMTP_ENABLED` | `false` | Enable email alerts |

## Routing

### LMRH protocol — semantic routing by task / cost / latency / modality

```
LLM-Hint: task=reasoning, cost=economy, region=us, exclude=codex-oauth;require
```

Append `;require` to any affinity to make it a hard constraint (returns 503 with the specific unmet dimension if it can't be satisfied). Response carries `LLM-Capability` with the chosen provider and model. Unknown dimensions surface in the `X-LMRH-Warnings` response header (v3.0.25+) with `register-at:/lmrh/register spec:/lmrh.md` discovery hints.

**Built-in dims:** `task`, `safety-min`, `safety-max`, `refusal-rate`, `region`, `latency`, `cost`, `context-length`, `modality`, `max-ttft`, `max-cost-per-1k`, `effort`, `cascade`, `hedge`, `tenant`, `freshness`, `exclude`, `provider-hint`. Runtime registration via `POST /lmrh/register` extends the canonical name space with collision-resolved `-2`/`-3` suffixes; the registry replicates across cluster peers.

**Hard model-family vs provider-type filter (v3.0.26+):** when a request pins a specific model (`claude-*`, `gpt-*`, `gemini-*`, etc.), the proxy filters candidates to provider types that can physically serve that family. Empty intersection → clean 503 instead of silent substitution.

**Embedding-on-chat rejection (v3.0.27+):** requests for embedding model names (`embed-*`, `text-embedding-*`) on `/v1/chat/completions` or `/v1/messages` return HTTP 400 pointing to `POST /v1/embeddings`.

### Sort modes — OpenRouter-parity model slug suffixes

| Suffix | Meaning |
|---|---|
| `:floor` | Cheapest provider that meets the request shape |
| `:nitro` | Lowest-latency provider |
| `:exacto` | Strict-precision provider (highest safety tier) |

### Auto-routing

Send `model: "auto"` (or `"llmp-auto"`) and let LMRH ranking pick provider AND model. Auto-task classifier infers a task dimension from the prompt before scoring.

## Failover + reliability

| Feature | Behavior |
|---|---|
| **Per-call hard deadline** | `asyncio.wait_for(connect=10s, read=60s)` wraps every upstream call. `ConnectTimeout` / `ReadTimeout` / `asyncio.TimeoutError` → immediate fail-over to next provider. |
| **Circuit breaker** | Three states (closed / open / half-open); auth-failure breaker has 24h hold (Anthropic OAuth-revocation pattern); billing breaker 1h. |
| **Provider failover** | Reuses ranked candidate list; `try_ranked_non_streaming` walks the chain on non-retriable failures. claude-oauth providers excluded from non-OAuth dispatch paths. |
| **Hedged requests** | Tail-at-scale pattern — fires backup on primary TTFT > 1.2× provider's p95. Token-bucket rate-limited (`HEDGE_MAX_PER_SEC`). |
| **Cluster stickiness (R5)** | Run-targeted endpoints redirect (307) to the run's `owner_node_id`. Debounced state replication via `/cluster/sync`; terminal pushes sync-acked. `POST /v1/runs/{id}/adopt` for owner-failure handoff. |
| **Recovery sweep** | On startup, scan for in-flight runs owned by this node + spawn workers from persisted message history. Emits `run_recovered` event. |

## Provider types

| Type | Auth | Notes |
|------|------|-------|
| `anthropic` | `x-api-key` (sk-ant-api03-…) | Standard Anthropic API keys |
| `openai` | `Authorization: Bearer` | OpenAI platform + any OpenAI-compatible endpoint |
| `google` | API key | Gemini / Vertex |
| `vertex` | Service account | Google Cloud Vertex AI |
| `grok` | `Authorization: Bearer` | xAI |
| `ollama` | none (local) | Self-hosted Ollama |
| `compatible` | varies | Generic OpenAI-compatible (LM Studio, LocalAI, etc.) |
| `claude-oauth` | OAuth `Bearer sk-ant-oat…` | **Claude Pro Max subscription** — see below |
| `codex-oauth` | OAuth bearer (JWT) + `ChatGPT-Account-ID` | **OpenAI Codex CLI / ChatGPT subscription** — see below |
| `openrouter` | `Authorization: Bearer sk-or-v1-…` | OpenRouter multi-vendor marketplace (v3.1.3+) |
| `azure` | `api-key` + Azure resource `base_url` | Microsoft Azure OpenAI Service (v3.0.66+) |
| `cohere` | `Authorization: Bearer` | Embeddings + rerank + chat (v3.0.23+) |
| `grok-web` | cookies (manual) **or** Playwright bridge | **grok.com web subscription** — see below (v3.2.0+) |

### Claude Pro Max subscription (`claude-oauth`)

Add a Claude Pro Max account as a provider without needing an Anthropic API key. In the Providers UI, pick `provider_type: claude-oauth` and click **Generate Auth URL**. Open the URL in a browser where you're signed in to claude.ai, approve, and paste the `CODE#STATE` string from the success page back into the form. The proxy handles the PKCE token exchange and stores access + refresh tokens (Fernet-encrypted at rest). Auto-refresh on 401 (one-shot, then surface).

Traffic to `claude-oauth` providers bypasses litellm and hits `platform.claude.com/v1/messages` directly with the Claude Code header bundle. Excluded from `/v1/chat/completions` routing (the OpenAI-format endpoint can't dispatch Anthropic-format upstream). Excluded from cascade / critique / hedging internal pipelines (those use litellm; OAuth needs the dedicated handler).

### OpenAI Codex CLI / ChatGPT subscription (`codex-oauth`, v3.0.16+)

Add a ChatGPT Plus / Pro / Team / Enterprise subscription as a provider without an `sk-…` API key. In the Providers UI, pick `provider_type: codex-oauth` and click **Generate Auth URL**. Open the URL in a browser where you're signed in to ChatGPT, approve, and paste the resulting `http://localhost:1455/auth/callback?code=…&state=…` URL from your browser's address bar back into the form. The browser will dead-end at that URL — that's expected; we just need the URL string for the code+state extraction.

Traffic to `codex-oauth` providers bypasses litellm and is dispatched to `chatgpt.com/backend-api/codex/responses` (OpenAI Responses API, **not** Chat Completions). The proxy translates Chat Completions ↔ Responses in both directions, including SSE streaming, so existing OpenAI-compatible clients (Cursor, aider, OpenAI Python/JS SDK with custom `base_url`, your bots) work unchanged. Always upstreams `stream: true` (the Codex backend rejects non-streaming) and accumulates if the caller asked for non-streaming.

Available models depend on subscription tier — fetch `GET /api/providers/{id}/scan-models` after creating the provider; Plus typically sees `gpt-5.5`, `gpt-5.4`, `gpt-5.4-mini`, `gpt-5.3-codex`, `gpt-5.2`, `codex-auto-review`. **Rate-limit awareness (v3.0.16+):** the proxy reads `x-codex-*` headers on every successful response (plan tier, primary 5h window % used, secondary weekly window % used, reset-at), and force-opens the CB on a 429 / limit-exceeded with a hold-down equal to the upstream's reset-after value. So when you hit the cap, traffic transparently fails over to the next provider until the subscription window resets — no manual intervention.

Both OAuth provider types share **cluster refresh-race recovery (v3.0.18)**: when two nodes refresh the same OAuth provider's access_token within the 60s sync window, the loser used to get `invalid_grant` (Anthropic and OpenAI both rotate the refresh_token on every call) and tripped a 24h auth-failure breaker. Now the loser fans out a signed `GET /cluster/oauth-pull/{provider_id}` to peers, adopts the freshest non-expired tokens it finds, and continues serving traffic. Only raises (back to the existing CB path) if no peer has fresher tokens — i.e. real upstream revocation.

### grok.com web subscription (`grok-web`, v3.2.0+)

Add a grok.com web subscription (Lite / Premium) as a provider without an xAI API key. Two modes — pick **Bridge** in the Providers UI for the recommended path:

**Bridge mode (recommended, v3.2.1+).** A separate container `llm-proxy2-grok-bridge` runs Playwright + Chromium + noVNC. Operator opens `/grok-bridge/login` (gated behind their llm-proxy2 admin session via `auth_request`), signs in to grok.com via Google OAuth in the embedded browser once, and the bridge holds the session indefinitely on a persistent `/data/playwright-state` volume. A 25-minute background loop visits grok.com so Cloudflare passively reissues `__cf_bm` / `cf_clearance` before they expire. Inference: llm-proxy2's grok-web dispatcher posts `/api/chat` to the bridge over the docker-compose internal network; bridge does the HTTP replay against grok.com using its live cookies, retries once on 401/403 after a `page.reload()`, returns OpenAI-shape JSON.

**Manual mode (legacy).** Operator captures a fresh cURL from a logged-in grok.com tab in their normal browser (DevTools Network → "Copy as cURL" on a `/responses` request) and pastes the cookie header + statsig-id + conversation_id into the form. No bridge container needed; cookies live on the Provider row. Tradeoff: `cf_clearance` rotates every few hours, `__cf_bm` every 30 minutes — re-paste required when callers start getting 401/403.

**Conversation reuse**: `POST /conversations/new` is rejected by Cloudflare anti-bot from server IPs. Operator supplies one existing conversation_id (any existing chat in their account works); each proxy call sends `parentResponseId: ""` so callers don't share thread context inside that conversation. The conversation grows in the operator's grok.com UI over time — pick a fresh one when it gets unwieldy.

**Models**: `grok-3` (modeId=fast) and `grok-4` (modeId=expert). Both stream and non-stream supported on `/v1/chat/completions` and `/v1/messages`.

**Vision / tool_use**: not supported on the web surface.

## Observability

- **Activity log** — every request → `activity_log` table; bodies captured (request + response, up to 50KB each, scrubbed of secrets); searchable, paginated, SSE-streamable. Auto-pruned daily (default 30 days).
- **Per-provider metrics** — 5-min bucketed `provider_metrics` table; surface on Metrics page (sortable columns) and inline on the Providers page (24h chips on each row).
- **Keep-alive probes** — every enabled provider gets a `Hi from <ProviderName>` synthetic call every 5 min (configurable). Tagged `[probe]` in activity log. Includes `claude-oauth` and `codex-oauth` (v3.0.19+) via dedicated OAuth dispatch paths — neither speaks litellm-via-OpenAI-API, so probes go to the right upstream with the right headers.
- **OTEL spans** — GenAI semantic conventions (`gen_ai.operation.name`, `gen_ai.provider.name`, etc.) plus gateway extensions (`gen_ai.routing.lmrh_hint`, `gen_ai.run.id`, etc.). OTLP HTTP exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; no-op otherwise.
- **Prometheus** — `/metrics` exposes per-provider request duration, token counts, TTFT, hedge attempts/wins, circuit-breaker state gauge.

## Cluster mode

Both nodes sync users + API keys + providers + system settings + run state via HMAC-authenticated `/cluster/sync` POST calls. SQLite uses **WAL mode** (v3.0.3) so concurrent writers don't lock the DB. Each node maintains independent provider configurations; spending caps are enforced cluster-wide via per-peer cost tracking.

```bash
curl -b cookies.txt https://www.voipguru.org/llm-proxy/cluster/status
```

## Development

```bash
cd /mnt/s/code/llm-proxy-v2

# Backend (hot reload)
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --port 3000

# Frontend (dev server)
cd frontend && npm install && npm run dev

# Tests
python -m pytest tests/unit -q                      # 800+ unit tests
python -m pytest tests/integration -q               # ~60 integration tests against live deployment
playwright install chromium                         # for the playwright UI suite
python -m pytest tests/integration/test_playwright_ui.py -v
```

## Rebuild + deploy (single node)

Per the project's docker rules — single container, never `down`:

```bash
cd /home/dblagbro/docker
sudo docker compose build llm-proxy2
sudo docker compose up -d --force-recreate --no-deps llm-proxy2
curl -s https://www.voipguru.org/llm-proxy/health | jq
```

### Rolling-deploy caveat (v3.0.11+)

Provider rows now carry a `last_user_edit_at` timestamp set only by admin-facing edits. During a rolling deploy from a pre-v3.0.11 release, a v3.0.11+ node will **reject** edits replicated from a still-old peer when the local row has a `last_user_edit_at` and the peer's payload doesn't. This is intentional — without the stamp we can't tell a real edit on the peer apart from an OAuth auto-refresh or other background mutation, so we keep the local edit. Convergence resumes once both nodes are on v3.0.11+; if a real edit is lost during the window, re-do it on the upgraded node.

## Key differences from v1

| Feature | v1 (Node.js) | v2 (Python) |
|---|---|---|
| Runtime | Node.js + Express | Python 3.13 + FastAPI |
| DB | JSON files | SQLite (async, WAL) |
| Frontend | Server-rendered EJS | React 19 SPA |
| Auth | express-session | HTTP-only cookies + bcrypt |
| URL path | `/llmProxy/` | `/llm-proxy/` |
| Port (internal) | 3000 | 3000 |
| Routing | priority + retry | LMRH semantic + circuit breaker + hedging + Run runtime |

## Documentation

- [`docs/runs-runbook.md`](docs/runs-runbook.md) — operator runbook for the Run runtime
- [`runs.openapi.json`](runs.openapi.json) — OpenAPI spec for `/v1/runs/*` endpoints (joint contract with coordinator-hub)
- [`docs/claude-pro-max-oauth-capture.md`](docs/claude-pro-max-oauth-capture.md) — OAuth capture flow notes
- [`docs/draft-blagbrough-lmrh-00.md`](docs/draft-blagbrough-lmrh-00.md) — LMRH 1.1 IETF draft (self-extension protocol)
- [`docs/lmrh-1.1-announcement.md`](docs/lmrh-1.1-announcement.md) — cross-project announcement of LMRH 1.1 features for consumer teams
- [`CHANGELOG.md`](CHANGELOG.md) — version history

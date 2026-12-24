# Operator and client help

Complete the [private installation](deployment.md) first. Paths in this
guide are relative to the mount. For example, `/health` is
`/llm-proxy/health` through the reverse proxy.

## Give an application access

1. Sign in as a dashboard administrator. Open **API Keys → Create Key**.
   Issue a separate standard key for each application. Set allowed paths,
   request limits and spending caps according to the workload. Use the
   exact backend paths such as `/v1/models` and `/v1/chat/completions`.
   Record a reason when setting restrictions. Deliver the key through
   the application's private configuration.
2. Confirm the billing account and permitted data destinations. For a
   shared route ready for use, open **Providers → Add Provider**. Choose
   an adapter, name, default model, priority and timeout. Lower numbers
   have higher priority. The form starts with the provider enabled.
3. For a private or staged route, use the administrator API instead.
   Send `POST /api/providers` with `enabled: false`. Set
   `owned_by_key_id` to the permitted key's ID for exclusive use.
   Unowned providers are shared. Preserve the owner explicitly in each
   `PUT /api/providers/{id}` and recheck isolation after edits. Enable
   only the intended route. Discovery, tests, retries, fallback, parallel
   requests and optional analysis can contact upstreams and incur costs.
   Test with disposable data and a controlled endpoint first.
4. Verify the key's catalog and send one authorized test request. Check
   the selected provider and model in **Activity**. With a second generated
   key, verify the first key's private provider and Runs are inaccessible.
   Disable the test key and verify it is rejected.

| Provider type | What to configure and verify |
| --- | --- |
| `anthropic`, `openai`, `google`, `grok`, `cohere` | Supply the corresponding API credential and a model enabled for that account. `google` selects Gemini and `grok` selects the xAI API. Verify each required modality separately. |
| `openrouter` | Use a marketplace API credential and the full vendor/model ID. Review which downstream providers may receive traffic. |
| `azure`, `vertex` | Supply an API key and the Azure deployment name or Vertex model ID. Configure the adapter's resource endpoint or project, region and runtime identity in restricted deployment settings. Verify actual dispatch with the chosen adapter. A provider form URL alone does not configure the cloud runtime. |
| `compatible` | Use the OpenAI-compatible API base expected by the upstream. Check the actual request URL. The scanner appends `/v1/models`, so verify the list and dispatch separately if the base includes `/v1`. |
| `ollama` | Supply the reachable Ollama origin without `/v1`, the installed model tag and enough time for a cold load. See [local routing](#local-routing). |

Use API access approved for the intended workload. The standard create
and type-change endpoints reject `ChatGPT-oauth-plan`, `claude-oauth`
and `grok-web`. Existing subscription rows, browser bridges and Cursor
session components have separate operational dependencies. They are
outside the fresh-install procedure. Do not import browser sessions.

## Connect a client

Use the HTTPS gateway origin plus `/llm-proxy/v1` for clients appending
`/chat/completions` or `/responses`. For clients appending `/v1/messages`,
use the origin plus `/llm-proxy`. Send one gateway credential using
`Authorization: Bearer` or `x-api-key`. Conflicting keys return 400.

This Python check requests only the catalog. Enter the trusted gateway
hostname without scheme or path. It prints a count and never follows a
redirect. A fresh account can see an empty list.

```python
import getpass
import http.client
import json

host = input("Trusted gateway hostname: ").strip()
conn = http.client.HTTPSConnection(host, timeout=10)
try:
    conn.request("GET", "/llm-proxy/v1/models",
                 headers={"x-api-key": getpass.getpass("Gateway key: ")})
    response = conn.getresponse()
    if response.status != 200:
        raise SystemExit(f"Catalog returned HTTP {response.status}")
    print("Visible models", len(json.load(response)["data"]))
finally:
    conn.close()
```

For Chat Completions, replace the fictional model with an ID from the
catalog and send this JSON to `POST /v1/chat/completions` with the same
authentication and `Content-Type: application/json`. This invokes a model.

```json
{"model":"example-chat","messages":[{"role":"user","content":"Reply with OK."}],"max_tokens":12,"stream":false}
```

Read `choices[0].message.content`. Messages clients send `messages` and
`max_tokens` to `/v1/messages`. Responses clients send `input` to
`/v1/responses`. For streaming, use `stream: true`, process server-sent
events and stop on a terminal event or error. Avoid replaying a request
after partial output.

## Routing and policy

- Use an explicit model for reproducibility. Where automatic selection is
  acceptable, try `model: "auto"` and a routing hint such as
  `LLM-Hint: task=reasoning, cost=economy`. Check `X-Resolved-Model`,
  `LLM-Capability` and `X-LMRH-Warnings` when present. Unknown hints
  can be ignored. Use enforced policies for data boundaries.
- Administrators can enable `COMPLIANCE_ENABLED`, configure system and
  per-key model and company rules and set `COMPLIANCE_DISCLAIMER_URL`.
  Verify both a permitted and a denied request on each node. Keep routing
  registry descriptions and examples free of private information.
- Ordinary users see Dashboard, Routing / LMRH, My Compliance and personal
  Settings. They should receive 403 from `GET /api/users` with a current
  ordinary session. Anonymous requests should receive 401. Test these
  permissions directly as well as checking navigation.
- Treat cost estimates as approximate. Unknown rates can yield zero.
  The standalone example disables price downloads. Setting
  `MODEL_COST_MAP_ENABLED=true` refreshes at startup and daily. Select
  an approved HTTPS mirror with `MODEL_COST_MAP_URL` or review the default
  public source first. Check provider billing independently.

## Local routing

Inside a container, loopback points to the gateway itself. Set
`OLLAMA_API_BASE` and the provider URL to the same approved backend. If
using accelerator telemetry, match `LOCAL_ACCEL_OLLAMA_URL` too. If a
process proxy applies, use authorized exact host exclusions in `NO_PROXY`
and `no_proxy` for discovery and inference. Use final URLs without redirects.

- **CPU or GPU.** Start with ordinary Ollama requests. To inspect a
  backend, set `LOCAL_ACCEL_ENABLED=true` and check the administrator
  endpoint `GET /api/local/accelerators`. CPU success does not establish
  GPU placement. Named GPU selection requires observed device and model
  memory on the same host.
- **Managed loading.** Use one worker and a dedicated backend. Supply
  measured `LOCAL_ACCEL_MODEL_MEMORY` profiles with `ram_mb`, `vram_mb`
  and optional `cold_load_ms`. Enable admission with
  `LOCAL_ACCEL_ADMISSION_ENABLED`. Only enable
  `LOCAL_ACCEL_MANAGE_RESIDENCY` if the gateway may load and evict models.
  Test memory pressure and cancellation before allowing real workloads.
- **Queued text.** With one slot and `LOCAL_ACCEL_ASYNC_ENABLED`,
  eligible clients can send `X-LLMP-Async: allow`. This requires an
  unrestricted standard key, a matching default on a keyless loopback or
  private-IP Ollama backend and plain, non-streaming text up to 1 MiB.
  Keep restrictions on clients that cannot meet those conditions.
  A 202 includes `poll` and `result` paths. Use the same node and key.
  Queued accelerator work expires on restart.
- **Private batch.** The [disabled example](examples/local-qwen.json)
  uses `compatible`. In private configuration supply a private IPv4 URL
  ending in `/v1`, no upstream key, an explicit model, positive context
  limit and timeout of at least 600 seconds. Keep `self_hosted` and
  `local_batch` true. Restrict ownership and request the model explicitly.
  This route has separate capacity limits.

## Optional integrations

Use one change at a time. Check the [runtime settings](../app/config.py)
and effective dashboard settings. Some saved values override environment
defaults. Recreate only the gateway to apply environment changes. Keep
each new network path restricted to its intended service. Verify success
and denial, then disable the feature or close its route if either fails.

### Edit credentials in Settings

Administrators see a mask for each configured SMTP password, SSO client
secret, internal AI key, audit storage key and integration passphrase.
Leave the mask in place to keep the value. Enter a replacement or empty
the field to clear the saved value, then choose **Save Settings**.
Only edited fields are sent. Refresh older tabs before editing.

**Check Nodes** excludes credentials. An incomplete comparison means the
gateway could not compare every non-secret field across all peers. Check
peer connectivity and software versions. Saved credentials still travel
through signed settings replication, so use trusted peers and verified TLS.

### Clients, automation and tools

| Integration | Enable and check |
| --- | --- |
| LMRH feedback | Set `LMRH_V2_ENABLED=true`. Verify `/.well-known/lmrh-config` advertises v2. Use a gateway key for `/lmrh/providers` and `/lmrh/quotes`. Review unauthenticated availability information at `/lmrh/public`. |
| Runs | Send `messages` and a future Unix timestamp in `deadline_ts` to `POST /v1/runs`. For retries within 24 hours, use the same gateway, API key and body’s `idempotency_key`. Read `GET /v1/runs/{id}` or its `/events` stream with the same API key. Use `POST` on `/tool_result` or `/cancel` below the Run. Check status before retrying a tool action. |
| Model Context Protocol | Allow Streamable HTTP on `/mcp/` only for authorized clients. Use a bearer gateway key. Set per-key tool permissions and token budget before access. An unset allowlist allows all tools unless denied. An empty list blocks all. Check the tool list and a denied invocation with a fixture. |
| Integration chat | Restrict `/api/integration/chat`. Configure `INTEGRATION_ENABLED`, a dedicated `INTEGRATION_PASSPHRASE`, `INTEGRATION_MODEL`, budget limits and a scoped `AI_PROVIDER_SUPERVISOR_INTERNAL_API_KEY`. Chat can issue keys. Review public `/announce` and check the applied and denied fields on key-authenticated `/api/integration/self-update`. |
| Webhooks | Set a separate `WEBHOOK_SIGNING_SECRET` before permitting `X-Webhook-URL`. Restrict outbound destinations. Verify `X-LLM-Proxy-Sig` against the exact delivered bytes using HMAC-SHA256. A queued reply does not confirm delivery. |
| Caller memory and cache | Review retention before enabling `CALLER_MEMORY_ENABLED` with client `X-Conversation-Id`. Semantic caching requires `REDIS_URL`, Redis search support, an embedding model and cache permissions. Enable `SEMANTIC_CACHE_ENABLED` only after testing key isolation. Embedding calls can send data upstream. |

### Dashboard, identity and voice

#### Email for password sign-in

Local passwords work without an address on first setup. To require email,
upgrade every peer first. Give two administrators working local passwords
and valid email addresses on every node. Check each sign-in from a new
browser session. Review accounts without addresses because they will lose
password access when you enable the rule. This setting checks for an
address on file. It does not verify ownership of a mailbox.

In **Settings → Email for password sign-in**, change the switch and
confirm with your current local password. A stale form must be refreshed.
To make email optional again, use the same control. **Show change history**
lists the administrator, time, originating node and both choices for
every change. The administrator-only API exposes the rule at
`GET /api/auth/local-email-policy` and its history at the same path
with `/history` appended. Pass the returned `next_before` as `before`
for older changes. Both the history and the rule are part of backups.

Check the delivery message. An unconfirmed peer may still enforce an
earlier rule. Check its version, administrator email, HTTPS connection
and signed sync. Refresh after the next sync and verify the rule on each
node before returning it to service. A normal health check cannot confirm
delivery. A peer added during confirmation needs its own check. If the
save result is uncertain, refresh the rule and history before retrying.
If another change superseded yours, review both entries before you act.

Account revocations still apply while email is required. If the card
warns that no administrator has a valid address, keep the current
administrator session open. Add a valid address in **Users** and verify
access in a second browser session. Check all nodes before signing out.
If no administrator can sign in, isolate the affected gateway and use
the [recovery procedure](deployment.md#backup-upgrade-and-recovery).

#### Integrations

- **Email.** For alerts and reset mail together, use a trusted,
  authenticated STARTTLS relay, typically on port 587. Set `SMTP_ENABLED`,
  `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM` and `SMTP_TO`. Supply `SMTP_USER`
  and `SMTP_PASS` through private startup configuration. Alerts skip
  delivery without these credentials. Port 465 selects implicit TLS for
  alerts, while reset mail always requests STARTTLS. Check saved overrides
  for reset mail. Verify [log handling](deployment.md#https-and-monitoring),
  then test alerts and a reset for a disposable account separately.
  Retain a second administrator.
- **OIDC.** Before enabling `SSO_ENABLED`, assign a unique full address
  to each existing account that should use single sign-on. The provider
  must return that address and a boolean `email_verified` value of
  `true`. A matching username alone cannot link an account. Restrict
  allowed domains and test duplicate addresses and wrong-domain denial
  in isolation.
  Set `SSO_ISSUER`, `SSO_CLIENT_ID`, `SSO_CLIENT_SECRET` and
  `SSO_REDIRECT_URI`. Register the exact HTTPS callback ending in
  `/llm-proxy/api/auth/sso/callback`. Keep auto-provisioning off and
  retain local recovery access. Leave SSO off if identities can overlap.
- **AIRI.** For administrator chat set `AIRI_ENABLED`, `AIRI_MODEL`
  and a restricted internal supervisor key. Internal Messages calls expect
  local HTTP on port 3000. Review access to chat history and keep automated
  actions off until suggestions have been evaluated.
- **Automated reviews.** Enable `AI_PROVIDER_SUPERVISOR_ENABLED`,
  `AI_RATE_LIMITER_ENABLED` or `AI_TOOL_PROBER_ENABLED` individually
  with their corresponding internal keys and a budget for model calls.
  Leave automatic application of changes disabled. Review the input and
  recommendations with generated traffic before wider use.
- **Voice.** Deploy a separately verified Whisper bridge on a private
  network. Configure `WHISPER_BRIDGE_TOKEN` there and a matching
  `AIRI_WHISPER_BRIDGE_TOKEN` on the gateway. Point
  `AIRI_WHISPER_BRIDGE_URL` at the service on port 9000. Test its
  `/health` and unauthorized transcription denial. Enable
  `AIRI_VOICE_ENABLED` for input or `AIRI_TTS_ENABLED` for output.
  Check microphone capture and actual playback over HTTPS.
  `AUDIO_FALLBACK_TO_WHISPER_BRIDGE` separately controls audio API fallback.

### Operations and peers

- **Monitoring.** Follow [the ingress checks](deployment.md#https-and-monitoring).
  Set `OTEL_EXPORTER_OTLP_ENDPOINT` for an authorized HTTP trace collector.
  Verify receipt with synthetic traffic. Keep credentials out of URLs.
  Treat model names, hints, logs and exports as sensitive. Restrict
  `AUDIT_EXPORT_DIR` and verify an administrator's `POST /api/audit/export`
  locally. S3 upload additionally requires an image with `boto3`, restricted
  storage access and `AUDIT_EXPORT_S3_BUCKET`. Check the destination.
- **Peer sync.** Follow [Adding a peer](deployment.md#adding-a-peer).
  Give each node its own volume, `CLUSTER_NODE_ID`,
  `CLUSTER_NODE_URL` and a common, private `CLUSTER_SYNC_SECRET`. Use
  verified HTTPS, including the mount in each node URL. Set
  `CLUSTER_ENABLED=true` and seed `CLUSTER_PEERS` with comma-separated
  `id:url` pairs for the other nodes. This seed applies only to an
  empty peer table. Manage later edits in **Settings → Cluster Peers**.
  Replication includes sensitive users, keys, providers and settings.
  Inspect admin `/cluster/health` and confirm changes and revocations
  reach both nodes. A heartbeat alone cannot establish convergence.
  Recheck tool permissions after upgrading older peers. For previously
  conflicting undated rules, save the intended rule again. Check the
  emergency stop and activity logging on each node. Spending totals
  from peers update on full sync, with a gap after each worker restart.
  Cross-node caps cannot reserve simultaneous requests in advance.
- **Usage summary.** If an authorized consumer needs external usage
  snapshots, configure a distinct `COORDINATOR_HMAC_KEY` at both ends.
  Keep `GET /api/admin/external-usage-summary` private. Use the
  [signed read contract](../app/auth/cluster_hmac.py), synchronized clocks
  and the application path after the proxy strips the mount.

### Routing in a cluster

- Keep each dashboard session and single sign-on callback on the node
  that started it. Users may need to sign in again on failover. Sign out
  separately on each node you used. Time zone and clock format are local.
- Send the reset request and confirmation to the same gateway. Use a
  trusted node-specific HTTPS origin for the whole flow. Test the link
  in a fresh browser without the original routing cookie. A link issued
  by a different node will fail.
- Keep Run creation, retries, status, events, tool replies and cancellation
  on the originating node. A peer may have a status snapshot without the
  messages, event history or retry record. Retrying on another node can
  create a second job. If the original node is unavailable, check its
  saved state and any external effects before resubmitting the work.

## Troubleshooting

| Symptom | First checks |
| --- | --- |
| Login loops or a deep link fails | Check HTTPS, the trusted proxy, the mount, secure cookie scope and the loaded dashboard version. For a lost password use configured email recovery or another administrator in Users. |
| Key creation returns 503 | Verify the intended `SECRET_KEY` is supplied. Preserve the original setting for existing data. See [saved credentials](../README.md#protecting-saved-credentials). |
| 401 or 403 | Verify the credential type, key status, role and allowed paths. Check whether ingress denied the request before it reached the gateway. |
| 429 or 503 during inference | Respect `Retry-After`. Check budgets, queue capacity, model availability, breaker state and upstream health. A half-open breaker still needs successful trials. |
| Incorrect model or empty catalog | Confirm provider ownership, enablement, exact model, policy and discovery results. Inspect the resolved model header and routing warnings. |
| Unexpected activity | Restrict ingress and outbound traffic, disable the affected key or route, check peers and preserve restricted audit evidence. Review pending Runs before restarting. |
| Storage errors | Stop admitting writes and check the mount, service ownership, locks and free space. Follow [recovery](deployment.md#backup-upgrade-and-recovery). |

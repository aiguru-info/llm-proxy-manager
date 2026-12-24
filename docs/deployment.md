# Deploy LLM Proxy Manager

Start with one gateway. The image includes the dashboard and runs one
Uvicorn worker on port 3000 as UID/GID `640:640`. This version supports
**SQLite only**, with one local database per node. No external database,
host login from the gateway, model service or cluster is needed for setup.

## Standalone Docker installation

1. Use Docker with Compose and a reviewed image already on the host.
   Prefer a verified digest. To build locally from a clean, reviewed source
   revision, run `make build GATEWAY_IMAGE=llm-proxy:local` from the
   repository root. Use `make test-gateway-container GATEWAY_IMAGE=llm-proxy:local`
   to compare application source and exercise offline startup and replacement
   on disposable volumes. Build dependencies require access to their sources.
2. Choose a new, restricted directory outside the source and build context.
   Supply `LLM_PROXY_IMAGE` and `LLM_PROXY_SECRET_KEY` there through private
   Compose configuration. For the local build the image is `llm-proxy:local`.
   Generate a stable random secret with your secret manager. Restrict access
   to configuration, the Docker daemon, volumes, logs and recovery material.
   Keep values out of shell arguments, rendered configuration and reports.
3. Save this as `compose.yaml`. The isolated network prevents ordinary
   outbound access. No host port is published. Use fresh local volumes
   with SQLite locking support and space for the write-ahead log and backups.

```yaml
services:
  llm-proxy2:
    image: ${LLM_PROXY_IMAGE:?Set a verified gateway image}
    pull_policy: never
    restart: unless-stopped
    command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "3000", "--workers", "1", "--no-access-log"]
    environment:
      SECRET_KEY: ${LLM_PROXY_SECRET_KEY:?Set a stable private secret}
      MODEL_COST_MAP_ENABLED: "false"
      KEEPALIVE_PROBE_INTERVAL_SEC: "0"
      SEMANTIC_CACHE_ENABLED: "false"
      AUDIO_FALLBACK_TO_WHISPER_BRIDGE: "false"
      ACTIVITY_LOG_CAPTURE_PREVIEWS: "false"
      ACTIVITY_LOG_CAPTURE_BODIES: "false"
      ACTIVITY_LOG_BODY_SAMPLE_RATE_4XX: "0"
    volumes:
      - gateway-data:/app/data
      - gateway-logs:/app/logs
    networks: [gateway]
networks:
  gateway:
    internal: true
volumes:
  gateway-data:
  gateway-logs:
```

4. From that directory, run the following commands. Wait for Docker to
   report healthy. Startup initializes `/app/data/llmproxy.db` and applies
   schema updates. There are no Alembic revisions to apply.

```bash
docker compose config --quiet
docker compose up -d --no-deps llm-proxy2
docker compose ps llm-proxy2
```

5. Check an **empty installation** from inside the container. This makes
   no inference request. Compare the printed version to the selected
   revision. Expect zero providers and
   `degraded` because there is no route. An HTTP 200 heartbeat only proves
   the gateway responded. The three protected requests must return 401.

```bash
docker compose exec -T llm-proxy2 python - <<'PY'
import json
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener
from app.__version__ import __version__

base = "http://127.0.0.1:3000"
client = build_opener(ProxyHandler({}))
with client.open(base + "/health", timeout=5) as response:
    health = json.load(response)
if health != dict(status="degraded", version=__version__,
                  totalProviders=0, healthyProviders=0):
    raise SystemExit("Unexpected first-start state")
for path in ("/v1/models", "/api/users", "/cluster/health"):
    try:
        with client.open(base + path, timeout=5):
            raise SystemExit("Anonymous access allowed at " + path)
    except HTTPError as error:
        if error.code != 401:
            raise SystemExit(f"Unexpected HTTP {error.code} at {path}")
print("Fresh gateway checks passed", __version__)
PY
```

6. **Only on a standalone gateway or the first node of a new cluster**,
   run `docker compose exec llm-proxy2 python -m app.auth.bootstrap`
   interactively. At the hidden prompt enter a unique password of 12 to
   72 UTF-8 bytes for `admin`. Any existing user, including a deleted one,
   blocks bootstrap. If this is unexpected, verify the volume and project
   identity before proceeding. Never empty the users table to regain access.
   To join an existing cluster, skip steps 6 and 7 and follow
   [Adding a peer](#adding-a-peer).
7. Start the gateway again with `docker compose restart llm-proxy2` and
   check readiness. Subsequent starts use the same volumes and settings
   unattended. Sign in over the protected HTTPS path below. Create a
   separate administrator for recovery and an ordinary test account.
   Verify both roles before connecting a provider.

## HTTPS and monitoring

Attach the trusted reverse proxy to the private `gateway` network.
Keep the gateway port unpublished. A private TLS listener is sufficient.
Use a dedicated HTTPS origin and a certificate trusted by clients. Keep
secure cookies enabled. The following nginx fragment belongs **inside
an existing operator-only TLS server** that authenticates administrators
at the edge, for example with client certificates. Use a dedicated server
block without competing locations or rewrites. Give ordinary users and
applications separate access rules. Reject unknown hosts and strip
untrusted forwarding headers. Use an explicit trusted proxy address for
Uvicorn's `FORWARDED_ALLOW_IPS` so it recognizes the HTTPS scheme.

```nginx
access_log off;
merge_slashes on;
location = /metrics { return 403; }
location ^~ /metrics/ { return 403; }
location = /llm-proxy/metrics { return 403; }
location ^~ /llm-proxy/metrics/ { return 403; }
location / { return 404; }

location = /llm-proxy { return 308 /llm-proxy/; }
location /llm-proxy/ {
    proxy_pass http://llm-proxy2:3000/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-Prefix /llm-proxy;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Internal-Source "";
    proxy_buffering off;
    proxy_cache off;
}
```

The trailing slash on `proxy_pass` removes the mount once. A request for
`/llm-proxy/v1/models` reaches `/v1/models` internally. Check login,
a nested dashboard reload, a streamed response and any generated reset
link. Set suitable upload limits and read timeouts for your workloads.
Recheck upstream name resolution after replacing a container.

- Keep other listeners closed by default. Allow only required client paths.
  Deny anonymous access to **both** `/metrics` and `/llm-proxy/metrics`,
  including trailing slashes and any alternate mounts. Protect monitoring
  APIs, admin tools, cluster traffic and API documentation separately.
  Set `CORS_ALLOW_ORIGINS` to approved browser origins.
  Disable caching of authenticated responses. Reset links and sign-in
  callbacks carry sensitive query parameters. The examples disable
  request-line logging in Uvicorn and nginx. The image alone still
  logs request lines by default. If you need access records, use a
  restricted log format that omits query strings, headers, cookies and
  bodies. Check every proxy, server and log collector with a harmless
  query marker before enabling password resets or single sign-on.
  Keep error logs private. Check activity capture settings separately.
- nginx matches normalized paths. The exact and prefix rules deny direct
  access to both metrics paths, including encoded characters and repeated
  slashes. They apply to all content types. To view dashboard charts,
  sign in as an administrator at `/llm-proxy/` and select **Metrics**
  within the dashboard. It uses the administrator monitoring API.
  A bookmark or reload of the Metrics page returns 403 in this setup.
- The application itself serves HTML for `Accept: text/html` on `/metrics`
  and can return Prometheus data **without application authentication**
  for other requests. Allow only an authorized collector to scrape
  `http://llm-proxy2:3000/metrics` with `Accept: text/plain` on a restricted
  internal network. Verify it receives 200 and metric text. If the
  collector requires an intermediary, use a separate private authenticated
  monitoring listener. Keep the dashboard listener's deny rules in place.
- Test the rules from a permitted operator connection and then from
  outside the trusted boundary without credentials. Set `ORIGIN` to the
  HTTPS origin without a path or trailing slash. Expect 403 from these
  locations. An outer access control may deny anonymous requests earlier.
  Confirm that denial independently. A failed connection alone cannot
  verify the path rules. Check any other listener or mount separately.

```bash
for path in /metrics /metrics/ /%6Detrics /llm-proxy/metrics \
  /llm-proxy/metrics/ /llm-proxy//metrics /llm-proxy/%6Detrics \
  /llm-proxy%2Fmetrics /llm-proxy/metrics%2F; do
  for kind in text/plain text/html; do
    printf '%s %s ' "$path" "$kind"
    curl -q -sS --path-as-is -o /dev/null -w '%{http_code}\n' \
      --max-time 10 -H "Accept: $kind" "${ORIGIN:?Set the HTTPS origin}$path"
  done
done
```

For hosted models or other remote services, configure restricted outbound
connectivity to the required destinations first. A local backend can share
a dedicated private network. Review the [operator guide](operator-help.md)
before enabling any route.

## Native Windows

Use Python 3.13 in a virtual environment and run
`python -m pip install -r requirements-dev.txt`. In `frontend/` use Node.js
22, `npm ci` and `npm run build`. Supply `SECRET_KEY` privately in both
terminals. Apply the same outbound and capture settings as above.
From the repository root, with paths to a trusted localhost certificate
and its protected key in PowerShell variables, run

```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 3000 --no-access-log --ssl-certfile $certPath --ssl-keyfile $keyPath
```

Startup creates `%USERPROFILE%/.llm-proxy/llmproxy.db`. If overriding
`DATABASE_URL`, create the writable parent first and use the same full
SQLite URL in both terminals. Once `https://localhost:3000/health`
responds, run `python -m app.auth.bootstrap` from the same directory and
environment. Sign in at `https://localhost:3000/login`. This direct
loopback setup uses root paths. Use a trusted single-user host because
local processes can reach the exporter. Keep access local, even during
setup. Use password sign-in here and leave SSO and email recovery off.
Use the mounted HTTPS setup for shared access, SSO and password reset
links. Pending OIDC sign-ins are short lived and process local. Keep the
callback on the initiating node and repeat sign-in after a restart.

## Adding a peer

Each gateway has its own SQLite database. A signed sync copies selected
records. It cannot turn independent databases into one shared database.

1. Back up the working node. Confirm that its users, restrictions and
   revoked keys are correct. Keep ordinary traffic off the new node.
   Give it fresh, separate volumes and the same reviewed software version.
   Perform the empty installation checks in steps 1–5. Leave its users
   table empty. Running bootstrap twice can leave two different passwords
   for the same administrator name, even after repeated syncs.
2. Configure [peer sync](operator-help.md#operations-and-peers) on both
   nodes. Connect the isolated network only to the required trusted
   destinations. Verify signed delivery over HTTPS in both directions.
   Let the existing gateway send the users to the new one. If delivery
   fails, check node IDs, clocks, trust, URLs and the saved peer list
   before retrying. Keep the peer isolated from clients throughout.
3. Sign in directly on each node. Verify administrator and ordinary roles,
   the password policy and its history, a denied action and a revoked
   test key. Confirm [which requests must return to the same node](operator-help.md#routing-in-a-cluster)
   before admitting clients. If checks fail, remove the new node from
   routing, pause replication and keep both databases for review.

If administrators already initialized both nodes independently, first
verify the account owners and compare roles. For the same confirmed
administrator, preserve a separate recovery login, set a new password
on one node and verify that both nodes reject the old sign-ins and
accept the new one. This changes the password and leaves existing user
IDs in place. Reconcile any identity differences before admitting traffic.

## Backup, upgrade and recovery

1. Record the current image identity, trusted configuration source, volume
   identities and access decisions. Keep an independent restricted copy of
   each node's database using the SQLite online backup API. A main-file
   copy can lose committed changes in the WAL. Verify the capture digest,
   `PRAGMA integrity_check` and `PRAGMA foreign_key_check`. Retain the
   original `SECRET_KEY` recovery procedure with authorized custodians.
2. Rehearse restore on a fresh writable volume with the matching image,
   original settings, no peers, no published ports and no external access.
   Verify ownership, version, access restrictions and persistent state
   through two starts. Test the candidate there before upgrading.
   Preserve the complete sign-in policy history. Verify its latest
   revision and earlier entries against the pre-upgrade record. Test
   accounts with and without email, and confirm administrator recovery.
   For a mixed-version upgrade, stop issuing reset links on older
   nodes. If their revocation history or clocks are uncertain, allow
   the full 30-minute link lifetime to expire before reopening resets.
   Treat pending links as private. Never test a restored link.
3. Drain requests and pending Runs. Pause replication and writers, keep
   the old volume and take a final consistent snapshot. Select the verified
   replacement image in private configuration. Recreate only the gateway
   with `docker compose up -d --no-deps --force-recreate llm-proxy2`.
   Recheck health, login, role boundaries, client authentication and
   monitoring before admitting traffic. Upgrade one peer at a time.
   Check emergency stop, activity logging, per-key tool permissions
   and spending limits independently on every node. Re-save the intended
   tool policy if older changes have no reliable order. Confirm fresh
   complete cost snapshots after each restart. An older receiver can
   acknowledge a sync without applying these controls.
4. On failure, isolate the node. Preserve the failed state. Restore the
   prior image with its compatible data in a fresh volume. Never overwrite
   an open database or reuse stale WAL files. Reconcile writes since
   capture, especially revoked keys, role changes, password resets and
   invalidated sessions, before reconnecting traffic or peers. Keep the
   node isolated if access state is uncertain. Older versions may ignore
   the email requirement or apply different single sign-on rules. Do not
   reopen sign-in until the intended controls are enforced and every
   later policy change has been reconciled. Keep the later audit records
   in restricted storage. Peer sync cannot replace a backup.

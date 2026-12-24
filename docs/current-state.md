# Integration key permissions (5.23.81 candidate)

Integration chat now writes the tool list directly to the JSON column.
Older keys can contain a list encoded as text. The gateway reads those
lists without updating the saved records and accepts them in a peer
delivery. Test an empty list and a restricted list on each gateway.
Verify that the administrator can read the policy and that repeated
syncs keep the expected peer spending total. An older gateway may still
reject a legacy list or fail to display it after rollback.

# Account edit ordering (5.23.80 candidate)

Each new sign-in records the account revision it authenticated. Keep
clocks synchronized. After updating every gateway, verify a fresh
sign-in, an account edit on a peer and denial of the old session after
sync. Check both password and single sign-on when configured. With
mixed versions, older binaries still use their original session rules.
The dashboard lockfile update leaves a transitive voice dependency
under review. See [release readiness](release-readiness.md).

# Peer enforcement (5.23.79 candidate)

Upgrade all peers and confirm restrictions with disposable identities
before returning traffic. On older databases, re-save the intended
per-key tool policy where peers disagree and no edit time establishes
which decision is newest. Check both operator switches on each node.
After a restart, wait for a complete fresh cost snapshot from every
other node before admitting budget-controlled traffic. Read the
[upgrade checks](deployment.md#backup-upgrade-and-recovery) for reset
links, policy history and older peers.

# Cluster password sign-in policy (5.23.78 candidate)

Email remains optional for local passwords until an administrator turns
on the requirement in Settings. Verify the same rule and complete history
on all nodes before relying on it. A disconnected node keeps its last
committed rule. Keep a recovery administrator with an assigned address on
every node. Single sign-on always needs a verified address.

# Private settings views (5.23.77 candidate)

Refresh open Settings tabs after upgrading. The dashboard saves edited
fields only. **Check Nodes** compares non-secret settings and reports an
incomplete comparison if peers or fields are missing. Update every peer
before relying on the new comparison behavior. Older versions can return
credentials in settings views and comparisons, including after rollback.
This change leaves saved credentials and functional replication intact.

# Single sign-on by verified email (5.23.76 candidate)

For an existing account, an administrator must record the full email
address verified by the identity provider. If two active accounts share
the address, correct their email assignments before retrying. A deleted
account or a reserved username can block automatic provisioning. Review
the existing account before restoring or relinking it. Automatic
provisioning remains off by default. Local passwords follow the separate
sign-in policy. This change leaves stored accounts untouched.

# Provider ownership on edit (5.23.75 candidate)

Saving a provider form without `owned_by_key_id` preserves its current
owner. Older versions can clear that restriction on save. Review any
provider intended for a single key after earlier edits. This change
cannot reconstruct a previously cleared owner.

# Codex image input (5.23.74 candidate)

Chat Completions and Responses clients can send user images alone or
interleaved with text to a vision-capable Codex route. Earlier versions
can drop images or entire image-only messages. Offline fixtures cover
translation and the routing decision to strip images. Upstream image
acceptance still depends on the selected model.

# Ordinary dashboard navigation (5.23.73 candidate)

Ordinary accounts see Dashboard, Routing / LMRH, My Compliance and Settings.
They can save their own display preferences. The routing page shows the guide
without administrator data. Bookmarks for administrator pages return these
accounts to Dashboard. Refresh an existing tab to pick up the navigation.
API permissions and administrator controls are unchanged.

# Provider availability during fallback (5.23.72 candidate)

The router checks removal and local session state before considering
capacity. When no eligible provider remains, selection stops. A fully
booked eligible provider can still handle a request under the existing
fallback policy. Private batch requests keep their stricter rules.
Provider details and edits return 404 after a removal. An administrator
with an older form must refresh the list. This leaves the removal in place
and does not repair stored records or change peer conflict handling. Older releases may reconsider a provider without confirmed
local readiness.

# Dashboard home for ordinary accounts (5.23.71 candidate)

Ordinary accounts see the existing provider health count and a link to
My Compliance. If the health check fails, the page shows that the count
is unavailable. The administrator view keeps the charts, provider list
and manual override banner. API permissions and navigation are unchanged.
Refresh an older dashboard to stop its rejected requests.

# Local model load timeouts (5.23.70 candidate)

If a managed Ollama load times out, the gateway still reports the failure.
A later successful probe that sees the requested model alone can restore
availability for new requests. This never replays the failed request or
sends another load command. After a failed eviction or a rejected load,
check the backend before using the administrator residency control.
Older releases can keep reporting an error after a confirmed late load.

# Request budget periods (5.23.69 candidate)

A successful request counts toward the UTC hour and day when it entered
the gateway. A slow reply always adds to lifetime usage. If the next hour
has opened, the previous request does not reduce the new hourly allowance.
The same rule applies independently to the daily allowance. Key details
show only active periods even when a new request has yet to reset them.

This does not reserve funds, rebuild closed periods or change provider
monitoring timestamps. Older versions can add late completions to a newer
period. Review active work before changing versions.

# Price and output limit selection (5.23.68 candidate)

Use the full catalog name to select a specific model. A valid saved price
of zero counts as free. Without an exact entry, matching aliases must
agree on both token rates. Conflicting rates use the normal bundled
estimate, which can be zero for an unknown model. A conflicting output
limit is unknown and does not filter providers. Limits and prices are
resolved independently. Earlier versions may use the first matching row
and may charge for free entries. No stored history is recalculated.

# Pricing refresh (5.23.67 candidate)

The gateway fetches the public price catalog at startup and every 24 hours
by default. LiteLLM uses its bundled data without a separate import fetch.

- Set MODEL_COST_MAP_ENABLED=false in private runtime configuration for
  installations that should make no pricing requests.
- To choose a mirror, set MODEL_COST_MAP_URL to a complete HTTPS file URL
  such as https://catalog.example.invalid/prices.json. Use a trusted server
  with a valid certificate. Omit credentials, query strings and fragments.
- Apply the same policy to every gateway and restart it to read the settings.
  An empty or invalid override stops the worker. Redirects and failed
  refreshes never switch sources. The saved catalog remains available.
  Remove the override to return to the public source.

Older versions can still contact the public catalog, including after rollback.
Review outbound access before reverting in a restricted environment.

# Retired model defaults (5.23.66 candidate)

A known replacement can be tried once when retries remain. A saved
default stays in place until an administrator edits it. Provider tests
and model scans still show retirement advice. Review earlier changes
on every peer before upgrading. Older nodes may still rewrite defaults
at startup or on a missing model. No previous value is reconstructed.

# Reported latency (5.23.65 candidate)

The dashboard weights provider latency by request volume. Each provider
summary includes latency_samples so the dashboard can skip missing times.
Older summaries fall back to the request count. Costs cover
the same rolling 24-hour interval as the request count. These display
changes leave routing scores and charge accounting unchanged.

# Dashboard response caching (5.23.64 candidate)

Session, account, provider and monitoring responses tell HTTP caches to
store no copies. Their authorization requirements are unchanged.

# Dashboard account changes (5.23.63 candidate)

The dashboard gives each signed-in identity and role a fresh query cache.
Sign-in and sign-out tell other open tabs to check their session again.
Browsers without BroadcastChannel check on focus. Reload each open tab
after an upgrade to use the updated dashboard.

# Provider metrics (5.23.62 candidate)

Simultaneous completions increment the same five-minute provider row.
Older duplicates remain readable and the oldest row receives new samples.
This change preserves history without recalculating earlier counts.

# Concurrent budget resets (5.23.61 candidate)

The first checks of a UTC hour or day can overlap. Each reset now
preserves costs already recorded in the new interval and evaluates
limits against the returned totals. This change does not reserve a
budget in advance for concurrent requests.

# Usage accounting (5.23.60 candidate)

Successful requests save hourly, daily and lifetime usage together.
The activity log can remain off. A failed or skipped log write does
not remove a saved charge. Prior usage is not recalculated. Check
existing totals against trusted records when comparing versions.

# Pricing refresh (5.23.59 candidate)

Refreshes preserve manual prices, output limits and ownership. Check
earlier overrides against trusted records before relying on estimates.
Older workers can overwrite them again. Invalid rates no longer prevent
reading later entries. This change does not revise historical estimates
or change where the gateway fetches prices.

# Provider edit times during sync (5.23.58 candidate)

When a gateway accepts a peer update, it preserves the edit times
used to compare later changes. This includes matching or absent edit
times. The receiver rechecks for concurrent edits before writing.
Review earlier disagreements against intended settings on both
gateways. An older receiver can still assign a new edit time.

# Routing discovery errors (5.23.57 candidate)

LMRH v2 rejects invalid, unavailable or rate-limited requests with
private, non-storable responses. Status codes and retry times stay
the same. The public protocol description remains available and
the discovery feature still defaults to off.

# Background priority ordering (5.23.56 candidate)

Startup and peer synchronization still repair priority ties for active
providers. A repair leaves the edit times unchanged. Existing rows
keep their stored timestamps. Confirm any earlier conflicting settings
on both peers before relying on them.

# Model lookup retries (5.23.55 candidate)

A request that cannot retry keeps its original lookup error. Local
batch requests with zero retries make one attempt. A failed final
lookup leaves all saved defaults unchanged. This change preserves
the startup migration and replacement behavior when retries remain.

# Completed Run listeners (5.23.54 candidate)

A finished Run releases its event channel when the final listener
leaves. To reconnect, send Last-Event-ID with the original API key
to the Run owner. Saved events remain available until normal retention
removes them. No retention or authentication settings change.

# Run failure descriptions (5.23.53 candidate)

Callers can still use the error kind, retry flag and status to handle a
failure. The text is a display description. A provider failure, a timeout
and a billing rejection have separate descriptions. The gateway filters
older records when serving them and leaves the original history intact.
Older installations still use their previous display behavior.

# Run rate limits (5.23.52 candidate)

A throttled Run can record a delay and wait without holding its
conversation read open. The rate and retry interval are unchanged.
After a wait, a cancelled, transferred or expired Run cannot announce
a new call from its old worker.

# Run creation retries (5.23.51 candidate)

For retries of POST /v1/runs, use the same API key, idempotency_key
and gateway. For 24 hours from the original creation time a retry returns
the original Run and its current status. The request ID becomes reusable
after 24 hours. The original Run remains available under its own ID.
Different gateways with independent databases need consistent routing.

# Run stream resume (5.23.50 candidate)

A Run may finish while a caller is reading earlier events. The gateway
registers the listener before replaying the in-memory history. If an
event queue overflows, reconnect with Last-Event-ID set to the last
processed sequence number. The authenticated endpoint reads committed
events from the database. No configuration change is required.

# Run progress and recovery events (5.23.49 candidate)

A failed write no longer announces progress or closes a local job stream
with an outcome missing from the database. After a disconnect, resume
with the last event ID. The gateway can replay the committed events.
This change requires no configuration or schema update.

# Run worker transitions (5.23.48 candidate)

A queued or active worker discards its pending write if another request
cancelled the Run, changed ownership or advanced the step. The worker
then reads the current state. A failed transition commit leaves listeners
and peers at the prior state. A peer can still lag when delivery fails.
No configuration or schema change is required. Older gateways retain
the previous write behavior.

# Run tool replies (5.23.47 candidate)

If a tool reply times out, check the Run on its current owner before
retrying. The matching pending step accepts one reply. A changed step or
owner returns 409. A cancelled job returns 410. An expired job returns
its expired state and discards the output. The gateway rechecks the
credential and the reply path before committing. No schema change is
required. Earlier gateways can still resume a cancelled job on a late
reply.

# Local accelerator durations (5.23.46 candidate)

The administrator metrics endpoint has a separate timing switch for
a gateway already using the local accelerator. Set `LOCAL_ACCEL_TIMINGS_ENABLED`
in restricted runtime configuration only when measuring a trial. The default
is false. Restart to change the setting or clear the measurements. Rolling
back removes these histograms. Neither the general scrape nor SQLite
write timing changes.

# Run cancellation (5.23.45 candidate)

An active Run records one cancellation when multiple clients try to
cancel it at once. Live listeners receive the same event as polling
clients. Retry on the current owner if the Run changes ownership during
the request. This change requires no schema or configuration updates.
Older versions can still duplicate cancellation events.

# Local queue provider selection (5.23.44 candidate)

The queue can select a matching default from the final eligible providers
on the same endpoint with the same ownership. Provider credentials, aliases,
explicit provider pins and cross-family fallback disable this alternative.
Admission still checks resource limits and the worker checks the resulting
pin twice. There is no change to the default settings.

# Subscription reset estimates (5.23.43 candidate)

The dashboard and provider attention panel show administrators a reset
estimate when a subscription probe supplies two consistent times. The
gateway still uses its configured retry schedule. With default settings
the delay increases from 10 minutes to 20 and then 30. Other health
checks and routing rules can affect the actual retry.

Estimates are local to one gateway. The display clears on a new probe
without a usable estimate, a successful request, reset or restart.
After rollback the earlier dashboard and diagnostic behavior return.

# My Compliance (5.23.42 candidate)

My Compliance requests a separate summary for ordinary users. Only an
administrator can read notes, operator IDs and fleet totals. Users with
an older tab may need a refresh. A new tab on an older gateway reports
that the summary is unavailable. Upgrade both gateways before relying on
these limits. Rolling back reinstates the previous access rules.

A key retains its own policy and usage counts. Its last change includes
only the time of a system or matching key policy edit, including removal.
Provider edits, maintenance and proposed changes do not advance that date.

# Local policy transactions (5.23.41 candidate)

A failed audit insertion rolls back the setting or key edit, including
creation of a restricted key. A multi-setting save commits all audit
rows together. Verify a change on each gateway before relying on it.
A clustered audit entry says `unverified` at write time. A standalone
entry says `local_only`. Earlier rows remain unchanged. If a client loses
the response after a commit, check the saved record before retrying.

The administrator history reports evidence at edit time. The key filter
covers company and tool policies. An older peer can ignore the filter,
so the dashboard hides unrelated rows in older responses. To see older
changes beyond the returned page, use the updated API. History sorts by
recorded time, then local insertion order for ties. A synchronized whole
second and its local representation count as the same instant.

# Policy preflight (5.23.40 candidate)

The administrator preflight reports observed peer heartbeats. It cannot
tell whether policies match across nodes or whether requests are still
running. Verify both directly before maintenance. API clients must handle
null activity counts and null policy consistency. Local policy edits and
automatic sync are unchanged.

Reload dashboard tabs after an upgrade. Older tabs can report a load
failure until refreshed. If an intermediary removes both the fetch
metadata and the page referrer, an old tab may fail to render null
counts. Use the updated dashboard on each gateway.

# Public routing directory (5.23.39 candidate)

Both registry reads omit `owner_app`, `owner_key_id` and
`registered_by_node`. Clients using these fields should switch to the
canonical name returned at registration. Descriptions and examples stay
public. Review existing entries for private details before exposing a
directory. Older peers or a rollback can still return attribution.
Private proposal responses carry `Cache-Control: private, no-store`.
Existing log entries and cached responses are unaffected.

# Optional traffic review (5.23.38 candidate)

Review and automatic actions both default to off. Check these settings
before upgrading. A worker that previously stopped before classification
can now issue model requests if it is enabled and configured. Those
requests use the configured internal key and can incur provider charges.

The reviewer receives counts and temporary source labels. Administrators
can still see the address suggested for a block. Automatic actions leave
removed addresses alone. Before rollback, keep review disabled on both
gateways. Older versions lack these data limits.

# IP block reviews (5.23.37 candidate)

An administrator can approve a new review after this gateway has received
the removal. Automatic reviews leave a removed address alone. A conflicting
apply or undo returns HTTP 409. Check the current block list before acting.

Startup adds a nullable column. Keep automatic reviews off during upgrades
and rollback. Older gateways do not enforce review ownership. Verify the
block list on each gateway and manage older blocks directly. This change
does not enable the optional review worker.

# API key setup (5.23.36 candidate)

Blank and development-default settings block new API keys with HTTP 503.
Existing credentials and startup keep working. The administrator sees
setup instructions. Integration callers can continue chatting after a
refused key request. See [saved credentials](../README.md#protecting-saved-credentials)
before changing an installation that already has data.

# Breaker settings and retry times (5.23.35 candidate)

The provider card and form use the current gateway defaults when a
provider inherits its settings. With an older gateway the label reads
“Global setting” and omits the number. A missing diagnostic report
leaves the breaker status unavailable.

A retry delay is a snapshot of how long the breaker must stay open.
A longer provider hold, the minimum open timeout or a separate rate
limit can delay the next check. The half-open window field is retained
for compatibility. Successful checks govern recovery. This change
leaves routing and saved settings unchanged.

# Local queue eligibility (5.23.34 candidate)

On a gateway with the local accelerator queue enabled, a cold request
for a different model or a provider with credentials now gets an
immediate retry response. It creates no Run. For queued text, select a
provider configured for that model on a dedicated keyless backend.
Keep credentials on any backend that requires them. Synchronous traffic,
existing Run replays and the disabled default are unchanged.

# Policy changes after sync (5.23.33 candidate)

The effective blocklist combines current system restrictions with the
key's cached restrictions. A receiving gateway discards the affected
key entries after commit. An earlier read that finishes late cannot
repopulate those entries. Check the effective policy on each node.
An audit acknowledgment alone does not establish convergence.

# Queued Run recovery (5.23.32 candidate)

After a restart, ordinary queued Runs with time left and current
permission can start under their original IDs. Review outstanding jobs
before upgrading. Expired jobs finish without a model call. A retry with
the original idempotency key within the replay window returns the same
Run. Local accelerator requests still expire on restart.

# Run worker permissions (5.23.31 candidate)

A background Run checks that its key still permits `/v1/runs` before
dispatch. Recovery uses the same check. A missing, disabled or retired
key cancels the job. Removing access to the path also cancels it. A
request already sent upstream can finish there. The gateway checks
again before accepting a late answer.

# Concurrent accelerator checks (5.23.30 candidate)

When accelerator monitoring is enabled, simultaneous readers in one
event loop can share a fresh check. The default two-second cache window
starts when the check begins. Forced checks and changes to the loaded
model still require new observations. The feature stays off by default.

# First-use warning (5.23.29 candidate)

The gateway checks `SECRET_KEY` before database initialization. Empty,
whitespace-only and default values produce a warning. Deployment wrappers
must map their own setting to the process variable. Startup, key issuance
and saved copies work as before. Check the original recovery configuration
before changing an existing installation.

# Dashboard key visibility (5.23.28 candidate)

Administrators can reveal individual keys or choose Show keys for the
current list. Hide works while a reply is pending. The bulk choice lasts
during signed-in navigation. A new page load, sign-out, session expiry
or change of user or role returns to prefixes. Key recovery and server
authorization are unchanged.

# Credential responses (5.23.27 candidate)

Key management, integration chat, passphrase rotation and the administrator
handoff send `Cache-Control: private, no-store`. Public discovery and
access requirements stay the same. If provisioning fails, an administrator
should check the key list before retrying. If a saved copy is unavailable,
check the original recovery configuration before replacing the key.

# Queue responses (5.23.26 candidate)

A local queue receipt, idempotent replay or refusal identifies the
backend as `local`. Device selection and the administrator's placement
checks are unchanged. The CPU batch limit continues to report a queue
depth of zero. Run event streams request immediate forwarding through
nginx. Response status, retry delay and polling links stay the same.

# Run responses (5.23.25 candidate)

Use the same API key to create a run, read its result and follow its
events. The gateway checks key status, path access and current ownership
before each saved or live event. Losing access ends the stream. A client
with access can reconnect with `Last-Event-ID`. Connecting counts as
one request. Individual events do not consume additional requests.

Run responses and queue receipts use `Cache-Control: private, no-store`.
Keep intermediary caching disabled for these routes.

# Memory inventory (5.23.24 candidate)

The administrator inventory reports RAM and swap sizes in MiB.
Unavailable swap readings appear as `null`. A missing swap measurement
does not erase valid RAM. If neither RAM source provides a reliable pair,
the existing RAM admission check still refuses new work. Linux paging
rate checks use their separate traffic counters.

# Linux swap activity (5.23.23 candidate)

The default `LOCAL_ACCEL_SWAP_ALERT_PAGES_SEC=0` disables the extra
observation. A positive value sets a threshold in pages per second on
the gateway host. Choose it for the host running local inference. Check
the host scope before using a container or a separate backend machine.

With local probes and admission enabled, a measured rate above the limit
returns `503 host_swapping` with a 60-second retry for new local requests.
Work already dispatched can finish. The first reading, an unavailable
source or a Windows host leaves the rate unknown. Existing RAM and VRAM
checks still apply. An administrator can inspect `host.swap_rate_known`
and `host.swap_rate_pages_sec` on the private inventory. Set the limit
back to zero and restart the gateway to disable the check.

# Warm requests during a model change (5.23.22 candidate)

A request requiring a warm model can receive `503 residency_not_warm`
with a 30-second retry delay while that gateway loads or unloads a model.
All other hard requirements must match. Asking for asynchronous processing
does not turn a warm-only request into a queued load.

Accelerator refusals return the current waiting count in both the header
and body. Separate CPU batch requests do not report the accelerator queue.

# Custom routing registrations (5.23.21 candidate)

Retries keep the same assigned name for an application and key. Reusing
a retired name starts a new registration. Existing duplicate records and
older long names stay in place. The service allocates new names of at most
64 characters. A full suffix range returns 409.

Startup adds the nullable `lmrh_dims.renewed_after` column through
`init_db()`. Older gateways ignore it and retain their old merge behavior.
During a rolling change or rollback, pause registration and deletion of
custom dimensions until all peers run the same version. Let peer updates
settle and check the registry on each node before reopening changes.
For rollback keep the column and the pre-upgrade recovery point. If the
registries disagree, reconcile them before allowing new registrations.
The lock is local to a worker. Independent peers can still choose the
same name concurrently. The losing caller can retry after synchronization.

# Routing hint discovery (5.23.20 candidate)

Clients can discover `accelerator` and `residency` in the well-known
configuration. Use a quote to check a specific route when v2 is enabled.
The `refuse-tolerance` preference is built in. If an older registration
used that name, an administrator can still retire the stored record.
The built-in continues to work.

# Local admission metrics (5.23.19 candidate)

Collection defaults off. An operator who needs counts on a gateway
already running local admission can enable
`LOCAL_ACCEL_ADMISSION_METRICS_ENABLED` in restricted runtime settings.
Read `GET /api/local/accelerators/metrics` with a current administrator
session. A disabled feed returns 404 to an administrator. Keep operator
credentials out of scrape URLs and shared collector configuration.
The general `/metrics` response gains no new series.

# Model discovery (5.23.18 candidate)

Both model listing modes respect provider ownership. With LMRH v2
enabled, anonymous discovery shows a summary of shared models. A change
of owner hides the old record immediately on the node that received
the change. The new owner may need to wait for the next metrics refresh.
Refresh client inventories after a change and discard old cached results.
Operators can still inspect resident models on the administrator page.

# Local conversation affinity (5.23.17 candidate)

With model switching controls enabled, an initial cold load now counts
toward conversation affinity after the reply. Direct requests use the
key and optional conversation ID. Queued plain-text requests use the key.
The gateway checks observed residency before applying the preference.
No change to the default settings or the request formats.

# Local provider connections (5.23.16 candidate)

Check the gateway process environment before using a local provider.
If a proxy applies, confirm that the operator permits a direct route
and configure exact host exclusions for both model and discovery
requests. An incomplete exclusion can leave the provider ineligible.
See [local connections](5.23-local-accelerator-orchestration-backpressure-design.md#local-connections).
No provider is enabled automatically.

# Internal gateway requests (5.23.15 candidate)

The internal Messages client expects the gateway on port 3000 of the
same network namespace. It uses IPv4 loopback regardless of proxy
settings. When a self-call fails, consult the HTTP status or exception
type. Failed tool probes no longer save response excerpts. Existing
records are unchanged. No optional worker is enabled by this change.

# Local queue time limits (5.23.14 candidate)

The local wait limit includes saving the Run. A timeout while waiting to
create a Run returns HTTP 503. If the gateway has already saved the Run,
poll its result for `queue_timeout` and zero calls. Reusing the idempotency
key retrieves that same result. This queue stays off by default.

# Local accelerator observations (5.23.13 candidate)

Use the administrator response's `ollama.models` for the backend inventory.
A card lists a resident model only when the gateway can identify the
device. A configured VRAM total alone leaves the device unobserved. The
displayed URL includes only the backend origin. Missing VRAM samples drop
out of the next successful scrape after a probe. Unavailable host RAM is
NaN. A measured zero remains zero. The probe stays off by default.

# Peer API key deletion (5.23.11 candidate)

Use the same receiver version on both peers. Review the key section on
a partial sync, correct invalid records at the source and repeat delivery.
Verify deletions against an independent record during recovery. Ordinary
sync updates cannot restore deleted keys. No new settings, schema or wire
fields are required. Rolling back restores the preceding receiver logic
and keeps existing deletion records.

# Peer IP block ordering (5.23.10 candidate)

A delayed block or removal no longer overrides a newer action. Both
peers need the updated receiver for consistent ordering. The wire format
and schema are unchanged. Check existing disagreements against the
operator record. A previously lost update may need to be reapplied.
Returning to the prior image restores the old merge behavior.

# Peer review synchronization (5.23.9 candidate)

Incoming API key and provider review histories use batched lookups. Each
worker orders concurrent deliveries for the same review table through
commit. No new setting, table or protocol field is needed. Existing peers
can continue sending their usual history. To roll back, restore the prior
gateway image. Check sync responses and retry any incomplete delivery.

# Local retry timing (5.23.8 candidate)

A model switch can be delayed by dwell time, cooldown, conversation
affinity or the hourly switch limit. A fresh 90-second delay now reports
90 seconds even on a fractional clock. A positive fraction left at the end
still requires a one-second retry. No configuration change is needed.

# One-slot batch servers (5.23.7 candidate)

For an explicit local batch provider, set `extra_config.local_batch_single_slot`
to the boolean `true` in its private configuration to allow one request at
a time. It defaults to false. Apply it to every entry for the same endpoint
and direct all clients through one gateway process. Other workers, peer
nodes, opted-out entries and direct callers cannot see the reservation.

A competing request receives `503 accelerator_busy` with a 15-second retry
time. It creates no queued job and never starts an upstream attempt. The
`local` label makes no claim about GPU placement. To restore the previous
behavior, clear the setting after active work drains.

# API key concurrency (5.23.6 candidate)

A free-tier key can have two active HTTP requests per gateway process.
Streams count until the response finishes. Additional overlapping requests
receive 429 with `Retry-After: 5` and do not use minute or daily quota.
Other keys retain their own capacity. Unlimited keys have no tier cap.
This limit does not coordinate multiple workers or reserve a model server.

# Warm model requests (5.23.5 candidate)

With local accelerator telemetry enabled, a request that requires a warm
model can return `503 residency_not_warm` during routing. Honor the
`Retry-After` header. A retry may still find the model cold because this
request never starts a load. Unknown residency, incompatible routing hints
and quotes keep the existing routing error.

If a switch delay is already known when an otherwise eligible long load
requests asynchronous service, the gateway returns `503 thrash_guard`
with a retry time. This refusal creates no Run. A request waiting for
capacity can still encounter a new restriction when the worker rechecks it.

# Metrics dashboard availability (5.23.4 candidate)

The dashboard route returns 503 if the page is missing. Check the frontend
bundle before bringing a replacement into service. A monitoring request
can still succeed while the page is unavailable. Verify both responses
independently and keep monitoring access restricted at the gateway.

# Combined key and tier limits (5.23.3 candidate)

When a key has both a tier and a custom minute limit, the lower limit
applies. For example, a key on the free tier with a limit of four requests
per minute can use four slots on one node or two per node with two active
nodes. A minute-limit rejection no longer consumes a daily slot.
If verification hits a database lock after a rate check, the attempt still
counts toward the rate limit. A retry can return 429. Honor the current
response's Retry-After header.

# Accelerator inventory validation (5.23.2 candidate)

An unreadable GPU row makes the inventory unreliable. The gateway discards
the entire reading so a partial list cannot look like a single device.
A model reporting more video memory than the observed card has can still
match generic local routing. It cannot satisfy a required device hint.

# SQLite write diagnostics (5.23.1 candidate)

Set `SQLITE_WRITE_TIMINGS_ENABLED=true` in restricted deployment configuration
and restart the selected process to collect timings. The default is off.
With SQLite, a signed-in administrator can inspect `sqliteWriteTimings` in
`GET /cluster/health`. The public heartbeat and metrics remain unchanged.
Each row counts one operation, phase and elapsed-time bucket. Counts are
local to the process and reset on restart. Remove the setting and restart
to disable collection. No database migration is required.

# Local accelerator development (5.23.0)

A configured Ollama endpoint can serve local CPU requests. A named GPU
request also needs a single observed device and positive model VRAM use
on the same host. Recheck placement at dispatch. Use a generic local hint
for cold loading or when placement is unknown.

This review builds on 5.22.81. Residency control requires explicit opt-in.
Keep it off on shared or multi-worker backends. A native Windows CI check
covers the probe and model binding. Physical accelerator validation remains
outstanding. After a cancelled or expired load, the gateway can admit new
requests when a fresh probe confirms only the requested model is resident.
See the [accelerator design](5.23-local-accelerator-orchestration-backpressure-design.md).

Linux operators testing a dedicated local Ollama process can select one
AMDGPU card for read-only VRAM telemetry. The new setting defaults to unset.
No physical AMD hardware has been qualified by the automated tests.

# Gateway 5.22.81 candidate

A temporary SQLite lock during API key verification returns a retryable
503. Clients should honor the retry delay and use bounded retries. The
response does not guarantee that the competing writer will release its lock
within a second. Investigate persistent contention separately.

# Gateway 5.22.80 candidate

The Ollama metadata fix uses LiteLLM 1.108.33. Upgrade the Python dependencies
with the application. The default provider configuration and access rules
are unchanged. Keep the previous application image with its matching
dependencies for rollback.

New native Ollama streams contribute to key and provider totals even when
the client omits usage reporting. Earlier records are unchanged.

# Gateway status (2026-12-19)

Grok bridge 1.3.6 distinguishes a message from a sibling button label. A timeout log includes the last completed observation and counts of completed and failed reads. If all reads failed, the log cannot identify the last visible message.

Grok bridge 1.3.5 requires the dedicated chat submit button and a single visible editor. If the chat changes or the controls are ambiguous, check the browser for an unsent draft before trying again. The bridge never clicks a generic submit button as a fallback.

Grok bridge 1.3.4 adds a final observation to the local timeout log. For example, `no_reply` means the last detected sequence ended with a user message, and `ambiguous` means more than one new user message appeared. The last observation alone cannot establish whether the provider processed the request. Check chat history before retrying. No new endpoint or access permission is required.

The Grok bridge 1.3.3 candidate lets a signed-in administrator create a chat by sending one short greeting from an empty composer. It requires a new conversation URL on the expected site. An occupied browser or draft prevents creation. A timeout can mean a chat already exists. Check history before trying again. The editor still requires an explicit save. The browser may need a fresh login, and changes to the website can prevent confirmation.

An OpenAI service-wide incident can appear on the dashboard while the API
remains reachable. The monitor sends one advisory per configured API provider
until the feed clears. Ordinary API failures and recovery probes still apply.

Gateway 5.22.79 adds an Unavailable badge when the external status poll fails.
This concerns the status feed itself. Use the provider checks to assess actual
availability. A failed poll cannot open or close a circuit. Vertex providers
recognize active Vertex AI and Vertex AI Online Prediction incidents.

The 5.22.78 candidate batches profile queries in provider selection. It uses the existing tables and indexes. It requires no migration.

The 5.22.77 gateway marks automatic Grok checks so bridge 1.3.1 can defer them while the browser is busy. Both upgrades are required for deferral. Earlier versions keep their previous behavior. A deferred check waits for the next scheduled sweep and leaves routing unchanged.

The 5.22.77 candidate asks the Grok browser for a fresh short answer on each scheduled or manual check. A mismatched response leaves the provider unconfirmed. Extra prose or formatting can fail the check even when a model answered. No reply body is included in a mismatch error. A valid first trial after a prolonged pause allows the next ordinary check to confirm recovery. The gateway cannot repair a missing browser reply or establish why the browser returned unexpected text.

Version 5.22.76 classifies the Grok bridge 1.2 missing-reply deadline as a timeout. A failed probe temporarily marks that bridge unavailable. The next successful probe clears the state. No timeout settings change.

The attention panel distinguishes recent local Grok timeouts from connection failures. A gateway without local bridge controls can still use a shared bridge. Open Grok settings on the gateway hosting the bridge for browser controls.

The 5.22.75 dashboard warns about unconfirmed account changes until dismissed or the Users page is closed. Local model enrollment and activation remain on hold.

Version 5.22.74 keeps public liveness and peer heartbeats on `/health`.
Before a rollout, migrate diagnostic consumers to `/cluster/health` using a
current administrator session. Recheck dashboard health polling, peer sends
and recovery on each node. A successful public heartbeat alone cannot
confirm synchronization. Keep metrics access controls under separate review.

Check the admin response for `pending_user_sync_peers`
after account changes. A nonzero count means the local change succeeded and
another peer may still accept an old session. Verify sync and retry delivery
through the cluster controls. A half-open breaker counts as recovering.
Browser keepalive probes now have a 120-second deadline. User request
timeouts are unchanged.

5.22.72 adds streamed Responses, dashboard session and API-key policy fixes, explicit first-install administrator provisioning, and per-peer transport settings.

In Settings → Cluster Peers, leave **Require verified HTTPS** checked on both ends of a trusted pair. Enter the DNS name on the peer certificate. A container-local DNS mapping can route it over the private network. For older external software, clear the checkbox on its outgoing peer entry. The exception is local to this node and address. Each signed request still requires the cluster HMAC. See [peer replication tests](testing.md#peer-replication-transport-and-acknowledgment).

New installations provision their first administrator with `python -m app.auth.bootstrap` inside the gateway container after schema initialization. Changing a dashboard account invalidates earlier sessions for that account.

## Local coding model (disabled)

The [provider template](examples/local-qwen.json) is disabled. It creates no
rows on startup. For an approved installation, add the private server's
`base_url` ending in `/v1` to a private copy, leave the upstream key empty
and use the existing admin provider API. Set `owned_by_key_id` to restrict
use to an internal client. Install the routing change on every peer before
enabling the row. Older versions ignore the `local_batch` restriction.
Confirm the provider and model on each peer before sending any work.

Request `qwen3-coder-30b-a3b` directly through `/v1/chat/completions`.
The server processes one request at a time. Its context window is 32,768
tokens. Allow for a long wait before the first token. A client or intermediate
HTTP timeout can still end a request before the 900-second upstream timeout.
Disable the provider before rolling back to a version without this restriction.

# Dashboard URL (2026-12-16)

The primary and backup serve the dashboard and API at `/llm-proxy/`. The old dashboard and admin paths return HTTP 410 Gone. Existing clients using `/llm-proxy2/v1/` reach the same authenticated API as `/llm-proxy/v1/` through an internal nginx rewrite. Clients should use `/llm-proxy/v1/` for new configurations. The application container is still named `llm-proxy2`.

# Earlier deployment notes (5.22.68 through 5.22.70)

- **Dashboard rollout:** The first 5.22.70 backup trial rolled back when a direct POST to `/admin/api/auth/login` returned 405. A follow-up candidate forwards this legacy request to the canonical login endpoint.
- **v5.22.70 candidate:** repairs AI Integration rotation, dashboard sign-in after a nested page reload, and page contrast. The login form includes a password visibility control.
- **v5.22.69:** UID/GID 640:640 candidate under preparation; not deployed.
  See `docs/service-uid-migration.md` for the general migration procedure;
  environment-specific rehearsal and backup evidence is maintained privately.
- **v5.22.68:** both gateways and their mounted storage now use 640:640 via
  a Compose runtime override. Both passed their node-specific health checks. Grok bridge sign-in resets the
  breaker and clears the keepalive chronic gate; the attention row says
  "click Connect Grok".
- **v5.22.67:** breaker resets (passing Test, Needs-attention re-test, admin reset) now
  reach every node via HMAC `POST /cluster/circuit-breaker-reset` (`app/cluster/breaker_reset.py`).
- **v5.22.66:** frontend-only "Duplicate" on provider cards (pre-filled Add form,
  credentials stripped, OAuth sign-in note; models/aliases not copied).
- **v5.22.65:** a passing card Test clears the breaker (was: "Test OK" with a 6 h hold left in place).
- **nginx (ops, 2026-11-18):** the `nginx` container had been reading a stale
  `nginx.conf` inode (single-file bind mount; a host-side rename on Nov 17 replaced the
  file). Edits since then were never live, which caused the Grok VNC 502 / black screen.
  Host config validated inside the container, then `docker restart nginx`. After any
  nginx.conf edit, check `docker exec nginx grep <marker> /etc/nginx/nginx.conf`.
- Grok-Web-Devin stays down until the bridge is signed in to grok.com (operator action).

# Previously — 2026-11-18 (v5.22.64, both nodes)

**v5.22.64 deployed to tmrwww01 + tmrwww02.** Contents: PR #28 (merge `14322d0`), Grok
"Create new" shows a sign-in hint when the bridge is signed out. Rollback tag:
`llm-proxy2:rollback-5.22.63-pre64`. DB backups:
`/home/dblagbro/backups/llmproxy-www{1,2}-pre64-*.db`.

**Ops changes outside the repo (grok bridge):**
- Grok bridge compose now sets `BRIDGE_PUBLIC_ORIGIN=https://www.voipguru.org` and
  `BRIDGE_AUTH_URL`.
- nginx: `/grok-bridge/vnc/websockify` now proxies to the bridge app on 8443 (websockify
  itself is loopback-only), and `/grok-bridge/` redirects to `/grok-bridge/login`.

---

# ✅ Live now — 2026-11-18 (v5.22.63, both nodes)

**v5.22.63 deployed to tmrwww01 + tmrwww02** (rolling, tmrwww01 first; image copied
with `docker save | docker load`; each node healthy, 7/7, `/health` 5.22.63).
Contents: the August local-provider PRs #2/#3/#4 rebased via PR #26 (Ollama cold-load
defaults; read-only accelerator probe `GET /api/local/accelerators`, off by default;
admission 429/503 skeleton, not wired). Fixes found while testing: Dockerfile now
`chmod -R a+rX` on copied source (NFS-created `app/resources/` was 0774 and unreadable
by appuser), and `app/api/providers.py` split (schemas -> `_provider_schemas.py`) to stay
under the 800-LOC guard. Tested: CI green; full unit suite inside the py3.13 image
4209 passed / 4 environment-only failures (same 4 as v5.22.62).
Rollback tags: `llm-proxy2:rollback-5.22.62-pre63`. DB backups:
`/home/dblagbro/backups/llmproxy-www{1,2}-pre63-*.db`.

---

# ✅ Live now — 2026-11-18 (v5.22.62, both nodes)

**v5.22.62 deployed to tmrwww01 + tmrwww02** (rolling, tmrwww01 first; image built
on tmrwww01 and copied to tmrwww02 with `docker save | docker load`; each node
verified `/health` 5.22.62, healthy, 7/7 providers right after the recreate).
Contents: PR #23 provider "Needs attention" panel (`/api/provider-attention`,
admin-only, per-node) and PR #22 non-blocking Grok release snapshot storage warning.
Tested: CI green; inside the py3.13 image, focused tests 49 passed, full unit
suite 4154 passed / 4 failed (environment-only: read-only mount, host backup copy,
no playwright in the prod image); grok release tests 87 passed.
Rollback tags per node: `llm-proxy2:rollback-5.22.61-pre62`. Pre-deploy DB backups:
`/home/dblagbro/backups/llmproxy-www{1,2}-pre62-20261117T171747.db`.

**Also changed 2026-11-17 (ops, not code):**
- `USAGE_RESET_ADVISOR_ENABLED=true`, `USAGE_RESET_ADVISOR_FABLE_MIN_PP=20` in both
  nodes' compose (advisor worker reports ok).
- Grok bridge rebuilt from main (incl. PR #17) on tmrwww01; `.env` BRIDGE_TOKEN aligned
  to the token already in use (no rotation). Bridge needs an operator grok.com login.
- nginx (both nodes): off-LAN browsers hard-refreshing `/llm-proxy2/metrics` now get the
  SPA page instead of 403; Prometheus text stays LAN-only.
- tmrwww02 compose: dormant `llm-proxy2-smoke` service removed (volumes kept).

---

# ✅ Live now — 2026-11-13 (v5.22.61, both nodes)

**v5.22.61 deployed to tmrwww01 + tmrwww02** (rolling, peer-first; each node
verified `/health` version + healthy, RestartCount=0). Releases since the
2026-11-11 banner below: v5.22.57 (PR #16, per-key `metered_allowed` guard +
fallback error attribution), v5.22.60 (PR #18), v5.22.61 (PR #19). Rollback tags
per node: `llm-proxy2:rollback-5.22.57-pre60`, `llm-proxy2:rollback-5.22.60-pre61`.
Pre-deploy DB backups: `/home/dblagbro/backups/tmrwww0{1,2}-pre-5.22.60-20261113-215525.db`.

**What changed and what was verified live (2026-11-13/14 UTC):**
- **OpenAI spend-cap retry storm fixed.** The capped OpenAI project answers 429
  "enforced spend limit"; it was retried 8 times (~20 s) on every coordinator-hub
  `gpt-4o` request, ~2,700 `openai_client_retry` rows/day. v5.22.60 classifies it
  as billing (fail on first attempt); v5.22.61 opens the breaker when the failure
  is absorbed by a successful fallback. Soak on tmrwww01: first request after
  deploy made 2 SDK retries and opened the breaker (6 h hold); the next `gpt-4o`
  request went straight to Cohere with 0 retries. The breaker is in-memory per
  node: it re-probes after 6 h and re-trips until the cap is raised.
- **grok-web:** fallback no longer sends it through litellm to api.x.ai; probe
  timeout is 60 s for grok-web; provider-test rows no longer log "ok" on failure
  (all provider types). **Grok is still down:** the bridge is logged out of
  grok.com, and the RUNNING bridge image (built 2026-10-29) predates PRs #13/#14,
  so the merged bridge access-control and the new logged-out checks are not in
  force until the bridge is rebuilt. Rebuild + operator login pending.
- **Usage reset advisor** (see section below): shipped OFF
  (`USAGE_RESET_ADVISOR_ENABLED` unset). Advisory only; never redeems.
- **Per-key metered guard:** `tax-ai-analyzer` key has `metered_allowed=0`
  (subscription providers only). No real tax-ai request has exercised it: the app
  has sent only its 6-hourly `GET /v1/models` health check since 2026-11-09 11:58 UTC.

**Ops changes outside the repo (2026-11-13):**
- **nginx docs/metrics lockdown now actually in force.** `/llm-proxy2/{docs,redoc,
  openapi.json,metrics}` are allow-listed to private networks INLINE in
  `nginx.conf` on both nodes. The 2026-11-11 edit to
  `projects-locations.d/llm-proxy2.conf` never took effect: that directory is
  flattened into `nginx.conf` and no longer included. **Edit `nginx.conf`, not
  `projects-locations.d/`.** Not yet confirmed with a 403 from an outside address.
- **`llm-proxy2-smoke` torn down on tmrwww01** (compose service, nginx routes,
  container, image). Volumes `docker_llm-proxy2-smoke-data` / `-logs` kept.
  tmrwww02's compose file still carries a dormant smoke service definition.

**Provider fleet (2026-11-14 03:41 UTC):** 6 of 7 healthy; OpenAI held open by the
billing breaker (expected). OpenRouter key still invalid (priority 20, last
resort). Codex, both Max accounts and Cohere carry the load.

Older banners (2026-11-11 and earlier) moved to `docs/recovery/2026-history.md`.

---

# Current state: llm-proxy-v2

> Brief live status. Keep it short and current. Detail lives in `architecture.md`,
> `CHANGELOG.md` and `docs/recovery/`. Dated log material from before 2026-11-13 (older
> banners, the August to October state sections, incident and backlog notes) was moved
> verbatim to [`recovery/2026-history.md`](recovery/2026-history.md) on 2026-11-18.
> Last updated: 2026-11-19.

## Stage & objective
**Production, stable maintenance.** The node-degradation causes are fixed and have stayed
fixed: the DB connection-hold leak (v5.22.4), the aiosqlite thread leak (v5.22.5) and the
`_next_route` loop (v5.22.6). Details are in the history file under "Resolved".

## Branch / version
- **Repo: https://github.com/dblagbro/llm-proxy-manager**, default branch **`main`**.
- **v5.22.68 is live on the gateway cluster.** It matches the
  `app/__version__.py` pin on `main`.
- Canonical deploy stack: `/home/dblagbro/docker/` (not the repo).
- `c1conversations-avaya-01-s23` is dropped and off limits; GCP is out of scope. Neither is
  part of this cluster.
- The `llm-proxy2-smoke` instance is gone: torn down on tmrwww01 on 2026-11-13, dormant
  compose service removed from tmrwww02 on 2026-11-17. Its volumes are kept.

## Working directories
| Path | Role |
|---|---|
| `/mnt/s/code/llm-proxy-v2` | **Source of truth.** Git worktree of `/mnt/s/code/llm-proxy`, branch `main`, on the `/mnt/s` NFS share that both nodes mount. |
| `/home/dblagbro/docker/build/llm-proxy-v2` | tmrwww01 build staging. Disposable rsync, overwritten by `stage-build.sh`. Never edit. |
| `/home/dblagbro/llm-proxy-v2` | Pre-move copy. Do not use. |

Build on tmrwww01: `/home/dblagbro/docker/scripts/stage-build.sh llm-proxy-v2 --build`
(rsync to local disk, then compose build). Current practice for tmrwww02: the image is built
on tmrwww01 and copied over with `docker save | docker load`, then the container is recreated
there.

## What works
- Both nodes serve v5.22.68 (see the banners at the top for what was verified per release;
  the v5.22.63 recreate was checked at `/health` 200, `healthy`, 7/7 providers).
- CI is green and blocking: full unit suite, hermeticity guard, secret scan, ephemeral
  integration suite, Playwright UI suite. See `docs/testing.md`.
- `tests/known_failures.txt` is empty. Inside the production image the unit suite showed 4
  environment-only failures at v5.22.63; they are described in that file.

## Known gaps
- **Grok-web is down until the operator signs in to grok.com on the bridge.** The bridge
  was rebuilt from `main` on tmrwww01 on 2026-11-17.
- **OpenAI API project is spend-capped.** The billing breaker holds it open (6 h hold, then
  re-probe) and requests fall back to other providers.
- **OpenRouter key is invalid.** The provider is enabled at priority 20 (last resort).
- **`make migrate` / `make migrate-new` refuse.** Alembic has no revisions; the schema comes
  from `create_all` plus in-place `ALTER TABLE` in `init_db()`.
- **Usage-reset advisor cannot redeem.** It alerts only; the redemption request has not been
  captured (see the section below).
- Both ephemeral test jobs run without per-test deselections. Duplicate requests
  with a default key must return the cache bypass header on both replies.
- Older gap notes that were not re-verified for this rewrite (nginx log growth on the NFS
  share, tmrwww02 whole-stack compose error) are in the history file under "Other known gaps".

## Next actions
1. **Operator: sign in to grok.com on the bridge** so grok-web serves again.
2. **Operator: set the OpenAI API project spend limit**, or route GPT traffic through the
   ChatGPT-plan provider instead of the metered API project.
3. **Operator: replace the OpenRouter key.**
4. **Capture the claude.ai "Reset for free" request** from a real click, so the advisor's
   redemption step can be implemented.
5. **Parked:** v5.23 local-accelerator issues #1 and #5 to #10, pending a local model host.
   Spec: `docs/5.23-local-accelerator-orchestration-backpressure-design.md`.

## Resume commands
- Orient: read `AGENTS.md` + this file; `git -C /mnt/s/code/llm-proxy-v2 status -sb`.
- Health (per node): `curl -s https://www.voipguru.org/llm-proxy/health` and
  `https://www2.voipguru.org/llm-proxy/health`; check `status`, `version`, `healthyProviders`.
- Stage + build (tmrwww01): `/home/dblagbro/docker/scripts/stage-build.sh llm-proxy-v2 --build`
- Deploy (per node, needs approval): `cd /home/dblagbro/docker && sudo docker compose up -d --force-recreate --no-deps llm-proxy2 && sudo docker exec nginx nginx -s reload`
- Pool trace: `sudo docker kill --signal=SIGUSR2 llm-proxy2` then `docker logs --since 8s llm-proxy2`.
- Before any destructive action on a "remote" host, compare `hostname` and `/etc/machine-id`
  with the local values (2026-08-10 incident; see the history file).


## Voice-sidecar security candidate — 2026-11-09

Whisper4.3.1 is independently versioned in `whisper_bridge/VERSION`. Its pinned
asset/runtime recipe and offline speech checks are separate from the gateway
release. Gateway application and frontend code are unchanged. The tested candidate
is not yet deployed. The owner approved the Whisper-only scoped gates and
independent version exception on 2026-11-09 at 16:16:04 UTC. The 3,244
inherited gateway lint findings remain explicit debt; all final-head CI and
scoped checks must pass before release. Gateway 5.22.53 remains unchanged.
See [candidate evidence, limits and recovery](whisper-4.3.1-security.md).

## Usage-reset advisor (v5.22.59) - enabled on both nodes 2026-11-17

Advisory watcher for Anthropic Fable-only limit resets (`app/monitoring/usage_reset_advisor.py`,
flag `USAGE_RESET_ADVISOR_ENABLED`, default false; set true in both nodes' compose on
2026-11-17 with `USAGE_RESET_ADVISOR_FABLE_MIN_PP=20`). Emails the operator when weekly >= 95% and
Fable >= 30 pp of it, unless the weekly window resets within 2 h; once per window per account
(marker in `usage_reset_advisor_state`, not cluster-synced). Needs SMTP enabled to alert. Second
watcher: `scripts/usage_reset_advisor_cron.py` (no crontab installed). Redemption is NOT
implemented (`redeem_fable_reset()` raises; the endpoint must be captured from a real click). The
live `/usage` response exposes no "resets available" count, so that input is always None.
The existing 4-hourly scraper writes `external_usage_snapshot` and IS running (fresh rows);
the stale 2026-05-06 table is `provider_usage_windows`, a different (proxy-internal) table.

## Grok bridge 1.3.0 candidate

The separate bridge candidate retires both shared-browser diagnostics. Remove
dependencies on capture and input probes before rollout. Use synthetic browser
fixtures for troubleshooting. The bridge reports reply appearance, the start
of the stable interval and total wait in milliseconds. A timeout identifies
the phase without exposing chat text. Validate a private rehearsal and retained
rollback image before changing any running bridge. The gateway version is unchanged.

### Grok browser 1.3.2 candidate

The browser associates a reply with the submitted user message even when the page evicts previous messages. A missing pair, an ambiguous repeat, a busy response or an occupied composer fails closed. The browser does not retry an uncertain submit. A shared conversation may still carry earlier context. Use dedicated fictional test accounts and keep private workloads separate.

Run `grok_bridge/testing/browser/reply_acceptance.py` through Python in the exact candidate image with an empty profile and networking disabled. The fixture intercepts navigation locally. Before rollout verify the actual browser layout and recovery process. Retain the previous image and profile for rollback.

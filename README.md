# LLM Proxy Manager

Self-host a gateway for Anthropic Messages, OpenAI Chat Completions and
OpenAI Responses clients. Choose local or hosted models, set policies and
budgets for each application, and inspect routing and usage in the dashboard.

Current version: **v5.23.79** (source candidate). Check the running version
at `/health`. An image must be verified separately before installation.

## Start here

- [Deploy one gateway](docs/deployment.md) with Docker Compose, an empty
  SQLite volume and no provider. Test it locally before opening access.
- [Set up providers and clients](docs/operator-help.md), choose a model,
  and diagnose rejected requests.
- [Connect optional services](docs/operator-help.md#optional-integrations),
  including local acceleration, identity, voice, monitoring and peer sync.
- [Back up, upgrade or recover](docs/deployment.md#backup-upgrade-and-recovery).
- [Review the candidate and rollout checks](docs/release-readiness.md)
  before replacing a running gateway.

The first administrator is created from a private terminal. Keep the
application port private. Serve the dashboard at `/llm-proxy/` over HTTPS
and point OpenAI-compatible clients at `/llm-proxy/v1`. Protect the
metrics route at ingress even when the dashboard requires login.

### Protecting saved credentials

The installation maps `LLM_PROXY_SECRET_KEY` to the gateway's `SECRET_KEY`.
Keep this setting stable and recoverable. A blank or development default
allows startup and existing key checks but blocks new key issuance and
copies with HTTP 503. Replacing the secret can make saved keys unreadable.
Verify the original configuration and recovery before changing it.

### Native Windows startup

Use the [Windows instructions](docs/deployment.md#native-windows) for
loopback HTTPS, the local database and first sign-in.

## Client reference

Paths below are relative to the gateway mount. Use a gateway API key
for authenticated inference requests. Upstream credentials stay with
the operator.

| Task | Method and path |
| --- | --- |
| Check status, version and provider counts | `GET /health` |
| List models visible to a key | `GET /v1/models` |
| Send a message | `POST /v1/messages` |
| Chat or request a response | `POST /v1/chat/completions`, `POST /v1/responses` |
| Embed text or generate an image | `POST /v1/embeddings`, `POST /v1/images/generations` |
| Synthesize or transcribe speech | `POST /v1/audio/speech`, `POST /v1/audio/transcriptions` |
| Start a Run | `POST /v1/runs` |
| Discover routing hints | `GET /.well-known/lmrh-config`, `GET /lmrh/registry` |

The gateway translates request formats. Feature support depends on the
selected model and provider. Responses clients should send conversation
history with each request. The gateway does not resume a conversation
from `previous_response_id`.

## Development

Use Python 3.13 and an isolated environment. Run `make install`,
`make lint`, `make test` and `python -c "import app.main"` with disposable
settings. The React dashboard builds with Node.js 22 and `npm ci` followed
by `npm run build` in `frontend/`.

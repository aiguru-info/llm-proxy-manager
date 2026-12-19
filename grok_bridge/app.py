"""
grok-bridge — Playwright-backed sidecar for llm-proxy2 grok-web provider.

Architecture:
    [llm-proxy2 grok-web dispatcher] → POST /api/chat → [bridge]
        → if cookies fresh: HTTP replay against grok.com
        → if 401/403:        Playwright page.reload() → wait → retry once
        → return OpenAI-shape JSON

Boot:
    Xvfb + x11vnc + noVNC come up via supervisord (start.sh).
    FastAPI launches Chromium with launch_persistent_context() pointed at
    /data/playwright-state — survives container restarts. Operator signs
    in once via /vnc/ noVNC tab; from then on cookies refresh passively
    every time the background loop touches a grok.com page.

Endpoints:
    GET  /healthz           — alive check (no auth)
    GET  /api/status        — login state, cookie freshness, last refresh
    POST /api/login/start   — navigates the Playwright tab to grok.com so
                              the operator's noVNC session sees a login form
    POST /api/login/save    — persists the current state to state.json
    POST /api/chat          — bridge-as-proxy: takes an OpenAI-shape body,
                              executes against grok.com, returns response.
                              Authenticated via X-Bridge-Token header.
    /vnc/                   — proxies to websockify@6080; serves the live
                              noVNC viewer for the running Chromium
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from playwright.async_api import (
    BrowserContext,
    JSHandle,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)


from bridge_security import BRIDGE_VERSION, install_security, require_token

logger = logging.getLogger("grok-bridge")
# Log level is env-tunable so the operator can raise verbosity on a running
# node without a rebuild (2026-08-18). Previously hardcoded INFO, which meant
# every "turn up logging to debug this" required a full image build + deploy.
_LOG_LEVEL = os.environ.get("BRIDGE_LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

STATE_DIR = Path(os.environ.get("BRIDGE_STATE_DIR", "/data/playwright-state"))
BRIDGE_TOKEN = os.environ.get("BRIDGE_TOKEN", "").strip()
# When the bridge is reached through nginx at e.g. /grok-bridge/, set this
# to ``/grok-bridge`` so the /login HTML emits absolute URLs that nginx
# will route correctly. Empty for direct-port deployments.
BRIDGE_PUBLIC_PATH = os.environ.get("BRIDGE_PUBLIC_PATH", "").rstrip("/")
GROK_BASE = "https://grok.com"
NOVNC_PORT = 6080
COOKIE_REFRESH_INTERVAL_SEC = 25 * 60   # well under __cf_bm's 30-min lifetime
INFERENCE_RETRY_AFTER_REFRESH = True
DEFAULT_MODE_ID = "fast"

# v3.3.3 (bridge): cool-off after a 429 from grok.com. When grok.com
# rate-limits us, hammering again within seconds just guarantees more
# 429s and burns the proxy's outer timeout budget. Cache the timestamp;
# subsequent /api/chat calls within the cool-off window short-circuit
# with a synthetic 429 instead of round-tripping. Affects both probes
# and real user calls — if grok-side is throttling NOW, the user
# request is going to 429 anyway, and falling through to the next
# provider via the proxy router is faster than waiting for grok.com
# to refuse us a second time.
GROK_429_COOLDOWN_SEC = int(os.environ.get("GROK_429_COOLDOWN_SEC", "60"))


# ── Globals — single live Chromium per container ────────────────────────
_playwright: Optional[Playwright] = None
_context: Optional[BrowserContext] = None
_page: Optional[Page] = None
_lock = asyncio.Lock()
_last_refresh_at: float = 0.0
_last_refresh_status: str = "never"
_last_login_url: str = ""
# v3.3.3: 429 cool-off state. Set when _post_to_grok observes 429 in
# grok.com's HTTP status; cleared by elapsed time. Read by /api/chat
# before issuing a new request.
_last_429_at: float = 0.0
_last_429_body: str = ""
# v5.0.19 — last VALID statsig-id captured from ANY page/tab in the
# BrowserContext. Populated by the context-level request listener
# installed during lifespan startup; consumed by chat() so we never
# send a request with a broken/stale statsig nonce. Whenever the
# operator types in noVNC OR any automated probe fires a real SPA
# request, the cache updates.
_last_valid_statsig: Optional[str] = None
_last_valid_statsig_at: float = 0.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Boot Playwright on startup; close cleanly on shutdown."""
    global _playwright, _context, _page
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("starting playwright with state_dir=%s", STATE_DIR)
    _playwright = await async_playwright().start()
    # launch_persistent_context keeps cookies + localStorage on disk so a
    # container restart doesn't lose the login. Headed mode + Xvfb display
    # so the operator's noVNC tab sees the actual browser.
    _context = await _playwright.chromium.launch_persistent_context(
        user_data_dir=str(STATE_DIR),
        headless=False,
        args=[
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",  # less obvious
            "--disable-dev-shm-usage",
            "--start-maximized",
            # Force the window to fill the Xvfb display so the operator's
            # noVNC view shows the full grok.com layout (sign-in buttons
            # live on the right edge — viewport-truncation hides them).
            "--window-position=0,0",
            "--window-size=1920,1080",
        ],
        # No fixed viewport: let the window size match the Xvfb display
        # (1920x1080). Playwright defaults to 1280x720 if viewport is
        # explicit, which causes right-side clipping on wide layouts.
        no_viewport=True,
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/147.0.0.0 Safari/537.36"
        ),
    )
    # Reuse the first page that the persistent context spawns; if none,
    # open a fresh blank one.
    pages = _context.pages
    _page = pages[0] if pages else await _context.new_page()
    # Boot directly to grok.com so the operator's noVNC view shows
    # something useful immediately. The persistent state under
    # /data/playwright-state preserves the signed-in session across
    # container restarts; landing on grok.com causes Cloudflare to
    # validate cookies passively (refreshing them if near expiry).
    try:
        await _page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=20_000)
    except Exception as e:
        logger.warning("startup navigation to grok.com failed: %s", e)
    # v5.0.19 — install a CONTEXT-level request listener so we catch
    # statsig-id headers fired from ANY page/tab/frame in the browser,
    # not just from the tracked _page. This is what makes the operator's
    # manual noVNC chats automatically feed our cache: when they send a
    # message, the SPA's fetch fires on whatever tab they're on, and
    # the context-level listener catches it regardless of which tab.
    def _on_context_request(req):
        global _last_valid_statsig, _last_valid_statsig_at
        try:
            if "grok.com" not in req.url:
                return
            sid = req.headers.get("x-statsig-id")
            if sid and _statsig_id_looks_valid(sid):
                _last_valid_statsig = sid
                _last_valid_statsig_at = time.time()
        except Exception:
            pass
    _context.on("request", _on_context_request)
    logger.info("context-level statsig listener installed")

    # Kick off the cookie-refresh background task.
    refresh_task = asyncio.create_task(_cookie_refresh_loop())
    logger.info("playwright ready; bridge listening")
    try:
        yield
    finally:
        refresh_task.cancel()
        try:
            await refresh_task
        except asyncio.CancelledError:
            pass
        # v5.0.22 / remediation Batch 2 (BUG-065): explicitly remove
        # the context-level statsig listener before tearing down the
        # context. Harmless on _context.close() in current Playwright,
        # but eliminates the latent leak risk if the bridge ever runs
        # multiple contexts or hot-reloads.
        if _context:
            try:
                _context.remove_listener("request", _on_context_request)
            except Exception:
                pass
            await _context.close()
        if _playwright:
            await _playwright.stop()


app = FastAPI(title="grok-bridge", version=BRIDGE_VERSION, lifespan=lifespan)


# ── Auth dependency ─────────────────────────────────────────────────────
def require_bridge_token(x_bridge_token: Optional[str] = Header(default=None)) -> None:
    """Reject missing configuration and compare service tokens in constant time."""
    require_token(BRIDGE_TOKEN, x_bridge_token)


def _cookies_logged_in(cookies) -> bool:
    """True when the session cookies grok.com sets on login are present.

    Accepts either a name->value dict or a Playwright cookie list. Same
    criterion as /api/status (``sso`` and ``x-userid``). Values are never
    inspected beyond presence and are never logged.
    """
    if isinstance(cookies, dict):
        names = set(cookies)
    else:
        names = {c.get("name") for c in (cookies or [])}
    return "sso" in names and "x-userid" in names


# ── Cookie / header capture ──────────────────────────────────────────────
async def _cookies_dict() -> dict[str, str]:
    """Snapshot the live BrowserContext cookies as a name→value map.

    Only covers cookies for grok.com hosts so we don't leak unrelated
    cookies from any other tab the operator may have open.
    """
    if _context is None:
        return {}
    cookies = await _context.cookies(["https://grok.com", "https://www.grok.com"])
    out: dict[str, str] = {}
    for c in cookies:
        name = c.get("name")
        val = c.get("value")
        if name and val is not None:
            out[name] = val
    return out


def _statsig_id_looks_valid(sid: Optional[str]) -> bool:
    """v5.0.19 — sanity-check a candidate ``x-statsig-id`` value.

    When the Statsig SDK throws during ID generation (which it does
    when the DOM isn't ready — common during page navigation), it
    falls back to base64-encoding the error message AS the statsig-id
    header. The result looks like a valid b64 string but decodes to
    something like ``x0:TypeError: Cannot read properties...``.

    Grok's anti-bot validates the statsig-id cryptographically and
    rejects garbage values with HTTP 403 'Request rejected by
    anti-bot rules' — which is exactly the failure mode the operator
    saw all afternoon.

    Real Statsig IDs are random-looking base64; broken ones contain
    readable error keywords. Check for both substrings + the
    decoded fallback marker.
    """
    if not sid or not isinstance(sid, str) or len(sid) < 20:
        return False
    import base64 as _b64
    try:
        decoded = _b64.b64decode(sid + "==", validate=False).decode("utf-8", errors="ignore")
    except Exception:
        return True  # not valid b64 → not the fallback error format
    # v5.0.25 / Batch 5 (BUG-059) — tighten to ONLY the specific
    # SDK-error prefixes that appeared in the observed fallback values.
    # Previously we rejected any decoded string containing "error" or
    # "Error" — including bare substrings — which produced ~0.016%
    # false-positive rate against legit random base64 payloads (the
    # 5-byte sequence "error" appears in random bytes at probability
    # ~1/256^5 per position, and a real statsig decodes to ~60 random
    # bytes). Real Statsig SDK error fallbacks ALWAYS prefix with
    # "x0:<ErrorClassName>"; checking those exact prefixes drops the
    # false-positive rate to effectively zero while still catching the
    # actual failure mode (TypeError: Cannot read properties of
    # undefined (reading 'childNodes') from 2026-06-05).
    bad_prefixes = (
        "x0:TypeError",
        "x0:ReferenceError",
        "x0:SyntaxError",
        "x0:RangeError",
        "x0:Error:",
    )
    # Also reject if the very first bytes match — the b64-decoded value
    # may have leading whitespace or framing, so check both lstripped
    # and original.
    stripped = decoded.lstrip()
    return not any(
        stripped.startswith(p) or decoded.startswith(p)
        for p in bad_prefixes
    )


def invalidate_statsig_cache(reason: str = "") -> None:
    """v5.0.25 / Batch 5 (BUG-060) — force the next ``chat()`` call to
    re-capture a fresh statsig instead of reusing the cached one.

    Call this when we observe a 403 from grok.com — the cached value
    is the most likely cause of an "anti-bot rules" rejection AND we
    have no other way to know the statsig has rotated. Cheaper than
    polling for the rotation period or maintaining an empirical TTL.
    """
    global _last_valid_statsig, _last_valid_statsig_at
    if _last_valid_statsig is not None:
        logger.info("statsig cache invalidated (reason=%s)", reason or "n/a")
    _last_valid_statsig = None
    _last_valid_statsig_at = 0.0


# ── Background cookie refresh ───────────────────────────────────────────
async def _cookie_refresh_loop():
    """Periodically poke grok.com so __cf_bm and cf_clearance stay fresh.

    We don't care about the response — visiting any grok.com page makes
    Cloudflare reissue the cookies if they're nearing expiry. Runs every
    25 minutes (under __cf_bm's 30-min lifetime).
    """
    global _last_refresh_at, _last_refresh_status
    while True:
        try:
            await asyncio.sleep(COOKIE_REFRESH_INTERVAL_SEC)
            if _page is None:
                continue
            # v5.0.22 / remediation Batch 2 (BUG-055): the refresh
            # tick navigates the SAME _page that /api/chat is using.
            # Without serialization, a tick mid-chat navigates away
            # from /c/<conv_id> → chat returns "no usable textarea
            # found". Hold _lock for the navigation so an in-flight
            # chat completes before the refresh starts (and vice
            # versa). The sleep above stays OUTSIDE the lock so we
            # never block chats during the 25-min idle window.
            try:
                async with _lock:
                    await _page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=20_000)
                    _last_refresh_at = time.time()
                    # v1.1.2: page.goto loading says nothing about login. A
                    # logged-out session used to log "ok" here forever.
                    if _cookies_logged_in(await _cookies_dict()):
                        _last_refresh_status = "ok"
                    else:
                        _last_refresh_status = "logged out"
                if _last_refresh_status == "ok":
                    logger.info("cookie-refresh tick: %s", _last_refresh_status)
                else:
                    logger.warning(
                        "cookie-refresh tick: logged out (sso/x-userid cookie missing) "
                        "- re-login via the bridge /login page"
                    )
            except Exception as e:
                _last_refresh_status = f"error: {e}"
                logger.warning("cookie-refresh failed: %s", e)
        except asyncio.CancelledError:
            return


async def _force_refresh() -> bool:
    """On 401/403 we kick the page to re-up Cloudflare cookies. Returns
    True if the refresh succeeded (page navigated, no exception)."""
    global _last_refresh_at, _last_refresh_status
    if _page is None:
        return False
    try:
        await _page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=20_000)
        _last_refresh_at = time.time()
        _last_refresh_status = "force-refresh-ok"
        return True
    except Exception as e:
        _last_refresh_status = f"force-refresh-error: {e}"
        logger.warning("force refresh failed: %s", e)
        return False


# ── Health + status ──────────────────────────────────────────────────────
@app.get("/healthz")
async def healthz(response: Response):
    """Liveness INCLUDING the Playwright browser.

    v1.1.1 — this used to return a static ``{"status": "ok"}`` that never
    touched Chromium. On 2026-08-11 the browser context had been dead for
    five days (``TargetClosedError: ... browser has been closed``) while
    Docker still reported the container ``healthy``: /api/status 500'd, the
    noVNC view was blank and every button was inert, with nothing anywhere
    saying the sidecar was broken.

    Now a dead context yields 503, so ``docker ps`` shows ``unhealthy`` and
    the fault is visible. Note Docker does NOT auto-restart on unhealthy —
    recovery is still ``docker restart llm-proxy2-grok-bridge``.
    """
    browser_ok = False
    logged_in = False
    detail = "no context"
    if _context is not None:
        try:
            # Cheap call that fails fast if the target is gone.
            _cookies = await _context.cookies(["https://grok.com"])
            logged_in = _cookies_logged_in(_cookies)
            browser_ok = True
            detail = "ok"
        except Exception as exc:
            detail = f"{type(exc).__name__}: {str(exc)[:120]}"
            logger.warning("healthz.browser_dead %s", detail)

    if not browser_ok:
        response.status_code = 503
    return {
        "status": "ok" if browser_ok else "degraded",
        "browser": detail,
        # Informational only: never changes the HTTP status, so the container
        # healthcheck keeps passing and the operator can reach /login to fix it.
        "logged_in": logged_in,
        "version": BRIDGE_VERSION,
        "ts": int(time.time()),
    }


_CHAT_HOME = re.compile(r"https://(?:www\.)?grok\.com/?")
_CHAT_URL = re.compile(
    r"https://(?:www\.)?grok\.com/c/"
    r"([0-9a-f]{32}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})/?(?:[?#].*)?"
)


def _conv_id_from_url(url: Optional[str]) -> Optional[str]:
    """Accept only a conversation path on the expected HTTPS origin."""
    match = _CHAT_URL.fullmatch(url or "")
    return match.group(1) if match else None


@app.get("/api/status")
async def status():
    """Operator status; protected by admin-session or service-token authentication."""
    cookies = await _cookies_dict()
    needed = ["cf_clearance", "__cf_bm", "sso", "x-userid"]
    present = {k: (k in cookies) for k in needed}
    cur_url = _page.url if _page is not None else None
    # v3.3.3: surface the 429 cool-off state so the operator can see at
    # a glance whether the bridge is currently short-circuiting due to
    # grok.com rate-limit pressure (vs e.g. genuinely down).
    cooldown_remaining = 0
    if GROK_429_COOLDOWN_SEC > 0 and _last_429_at > 0:
        elapsed = time.time() - _last_429_at
        if elapsed < GROK_429_COOLDOWN_SEC:
            cooldown_remaining = int(GROK_429_COOLDOWN_SEC - elapsed)
    return {
        "logged_in": all(present[k] for k in ("sso", "x-userid")),
        "cookies_present": present,
        "cookie_count": len(cookies),
        "last_refresh_at": _last_refresh_at,
        "last_refresh_status": _last_refresh_status,
        "url": cur_url,
        "current_conversation_id": _conv_id_from_url(cur_url),
        # v1.1.1 — must honour BRIDGE_PUBLIC_PATH, exactly like the /login page
        # builder below. This was hardcoded root-relative, so behind the
        # /grok-bridge/ nginx prefix noVNC resolved ``path=vnc/websockify``
        # against the HOST ROOT and opened wss://<host>/vnc/websockify → 404,
        # "Failed to connect to server", blank screen. The page path was wrong
        # for the same reason.
        "vnc_url": (
            f"{BRIDGE_PUBLIC_PATH}/vnc/vnc.html"
            f"?path={(BRIDGE_PUBLIC_PATH[1:] + '/') if BRIDGE_PUBLIC_PATH else ''}vnc/websockify"
            "&autoconnect=true&resize=remote"
        ),
        "rate_limit_429": {
            "last_429_at": _last_429_at if _last_429_at > 0 else None,
            "cooldown_remaining_sec": cooldown_remaining,
            "cooldown_active": cooldown_remaining > 0,
        },
        # v5.0.19 — exposes whether the context-level listener has
        # caught a usable statsig recently. ``warm`` means we have a
        # valid nonce younger than 10 min that chat() can reuse.
        "statsig_cache": {
            "warm": _last_valid_statsig is not None
                    and (time.time() - _last_valid_statsig_at) < 600,
            "age_sec": int(time.time() - _last_valid_statsig_at)
                       if _last_valid_statsig else None,
            "last_at": _last_valid_statsig_at if _last_valid_statsig else None,
        },
    }


@app.post("/api/diagnostic/capture_next_send")
@app.post("/api/diagnostic/probe_input")
async def retired_browser_diagnostic(_: None = Depends(require_bridge_token)):
    """The shared chat browser must never be used as a diagnostic recorder."""
    raise HTTPException(410, "Shared browser diagnostics retired")


def _creation_failed(status: int, hint: str) -> JSONResponse:
    return JSONResponse({"conversation_id": None, "hint": hint}, status_code=status)


@app.post("/api/conversation/new")
async def create_new_conversation():
    """Create one chat in the administrator's browser, without saving provider settings."""
    page = _page
    if page is None:
        return _creation_failed(503, "The browser is starting.")
    if _lock.locked():
        return _creation_failed(409, "The browser is busy. Wait for the current request to finish.")

    async with _lock:
        phase = "session"
        try:
            if not _cookies_logged_in(await _cookies_dict()):
                return _creation_failed(409, "Sign in to Grok before creating a chat.")
            prior = _conv_id_from_url(page.url)
            phase = "navigation"
            await page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=20_000)
            phase = "composer"
            editor = page.locator('div[contenteditable="true"]:visible, textarea:visible')
            await editor.wait_for(state="visible", timeout=15_000)
            read_text = "e => (e.value ?? e.innerText ?? '').trim()"
            if not _CHAT_HOME.fullmatch(page.url) or await editor.evaluate(read_text):
                return _creation_failed(409, "Open an empty new chat first. No message sent.")

            await editor.press_sequentially("hi", timeout=5_000)
            submit = page.locator('button[data-testid="chat-submit"]:visible:enabled')
            await submit.wait_for(state="visible", timeout=5_000)
            if await editor.evaluate(read_text) != "hi" or not _CHAT_HOME.fullmatch(page.url):
                return _creation_failed(409, "The chat changed before submission. Check the browser.")

            # Even a click timeout can mean the site received the message.
            phase = "submission"
            await submit.click(timeout=5_000)
            phase = "confirmation"
            await page.wait_for_url(_CHAT_URL, wait_until="commit", timeout=25_000)
            cid = _conv_id_from_url(page.url)
            if cid and cid != prior:
                return {"conversation_id": cid, "method": "ui_send"}
        except Exception:
            # Browser exceptions may contain URLs, document text or input values.
            logger.warning("Chat creation failed during %s", phase)
        return _creation_failed(502, "New chat unconfirmed. Check your Grok history before retrying.")


# ── Login flow ───────────────────────────────────────────────────────────
@app.post("/api/login/start")
async def login_start():
    # The operator's existing administrator cookie is verified by middleware.
    # No bridge token is embedded in the browser-facing login page.
    """Navigate the Playwright tab to grok.com's login flow so the
    operator (watching via noVNC) can sign in via Google OAuth.
    """
    if _page is None:
        raise HTTPException(503, "playwright not ready")
    async with _lock:
        try:
            await _page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=30_000)
        except PlaywrightTimeout:
            pass
    return {"status": "navigated", "url": _page.url}


def _normalize_cookie(c: dict) -> Optional[dict]:
    """Map one browser-extension cookie (Cookie-Editor / EditThisCookie
    export shape) onto Playwright's ``add_cookies`` schema. Returns None
    for anything missing a name/value/domain (Playwright needs domain+path
    or a url). v5.22.47 (BUG-113 workaround) — lets the operator import a
    grok.com session captured in a REAL browser, since Google SSO and
    Cloudflare's interactive challenge both refuse the bridge's automated
    Chromium."""
    name = c.get("name")
    value = c.get("value")
    domain = c.get("domain")
    if not (name and value is not None and domain):
        return None
    out: dict = {
        "name": name,
        "value": value,
        "domain": domain,
        "path": c.get("path") or "/",
    }
    # expirationDate (float secs) → expires; absent/-1 ⇒ session cookie.
    exp = c.get("expirationDate", c.get("expires"))
    if isinstance(exp, (int, float)) and exp > 0:
        out["expires"] = float(exp)
    out["httpOnly"] = bool(c.get("httpOnly", False))
    secure = bool(c.get("secure", False))
    # sameSite: extensions emit no_restriction/lax/strict/unspecified;
    # Playwright accepts only Strict/Lax/None.
    ss = str(c.get("sameSite", "")).lower()
    ss_map = {"no_restriction": "None", "none": "None",
              "lax": "Lax", "strict": "Strict"}
    if ss in ss_map:
        out["sameSite"] = ss_map[ss]
        if out["sameSite"] == "None":
            secure = True  # Playwright rejects SameSite=None without Secure
    out["secure"] = secure
    return out


@app.post("/api/login/import-cookies")
async def import_cookies(req: Request, _: None = Depends(require_bridge_token)):
    """Inject a grok.com session captured in the operator's own browser.

    Body: a JSON array of cookies, or ``{"cookies": [...]}`` — the export
    shape from Cookie-Editor / "Get cookies.txt LOCALLY" (JSON). We map
    each onto Playwright's schema, ``add_cookies`` them into the live
    persistent context (which flushes to ``/data/playwright-state`` so the
    session survives restarts), reload grok.com to validate, and report
    the resulting login state. No cookie values are logged."""
    if _context is None:
        raise HTTPException(503, "playwright not ready")
    body = await req.json()
    raw = body.get("cookies") if isinstance(body, dict) else body
    if not isinstance(raw, list):
        raise HTTPException(400, "expected a JSON array of cookies or {cookies:[...]}")
    normalized = [n for n in (_normalize_cookie(c) for c in raw if isinstance(c, dict)) if n]
    if not normalized:
        raise HTTPException(400, "no importable cookies (need name/value/domain)")
    async with _lock:
        await _context.add_cookies(normalized)
        try:
            await _page.goto(GROK_BASE + "/", wait_until="domcontentloaded", timeout=30_000)
        except PlaywrightTimeout:
            pass
    cookies = await _cookies_dict()
    present = {k: (k in cookies) for k in ("cf_clearance", "__cf_bm", "sso", "x-userid")}
    logged_in = all(present[k] for k in ("sso", "x-userid"))
    logger.info(
        "import-cookies: added=%d present_sso=%s present_xuserid=%s logged_in=%s",
        len(normalized), present["sso"], present["x-userid"], logged_in,
    )
    return {
        "imported": len(normalized),
        "skipped": len(raw) - len(normalized),
        "cookies_present": present,
        "logged_in": logged_in,
    }


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    """Tiny landing page that frames the noVNC viewer. Operator opens
    this in their llm-proxy2 admin tab; sees a live Chromium they can
    drive to sign in to grok.com.

    All URLs are emitted as ``{BRIDGE_PUBLIC_PATH}/...`` so nginx routing
    under /grok-bridge/ resolves correctly. Local-port deployments just
    set BRIDGE_PUBLIC_PATH="" and the URLs become root-relative.
    """
    p = BRIDGE_PUBLIC_PATH  # "" or "/grok-bridge"
    vnc_path = f"{p}/vnc/vnc.html"
    vnc_ws_path = f"{p[1:]}/vnc/websockify" if p else "vnc/websockify"
    api_status = f"{p}/api/status"
    api_login_start = f"{p}/api/login/start"
    return f"""<!doctype html>
<html><head>
  <meta charset="utf-8">
  <title>Connect Grok — llm-proxy2</title>
  <style>
    html,body {{ margin:0; padding:0; height:100%; background:#0f0f10; color:#e6e6e6;
                 font: 14px/1.5 -apple-system, system-ui, sans-serif; }}
    header {{ padding: 10px 16px; background:#191920; display:flex; align-items:center; gap:12px; }}
    header h1 {{ font-size:14px; margin:0; font-weight:600; }}
    header .actions {{ margin-left:auto; display:flex; gap:8px; }}
    button {{ background:#3b82f6; color:white; border:0; border-radius:4px;
              padding:6px 12px; cursor:pointer; font-size:12px; }}
    button.secondary {{ background:#374151; }}
    iframe {{ width:100%; height:calc(100vh - 44px); border:0; background:#000; }}
    #status {{ font-size:12px; color:#9ca3af; }}
  </style>
</head><body>
  <header>
    <h1>Grok bridge — sign in via Google OAuth, then click "Done"</h1>
    <span id="status">checking session…</span>
    <div class="actions">
      <button class="secondary" onclick="goGrok()">Open grok.com</button>
      <button onclick="checkStatus()">Refresh</button>
      <button onclick="markDone()">Done</button>
    </div>
  </header>
  <iframe src="{vnc_path}?path={vnc_ws_path}&autoconnect=true&resize=scale&view_only=false"></iframe>
  <script>
    const STATUS_URL = "{api_status}";
    const LOGIN_START_URL = "{api_login_start}";
    async function checkStatus() {{
      const r = await fetch(STATUS_URL);
      const j = await r.json();
      document.getElementById('status').textContent =
        (j.logged_in ? 'signed in' : 'not signed in')
        + ' · ' + j.cookie_count + ' cookies · last refresh ' +
        (j.last_refresh_at ? new Date(j.last_refresh_at*1000).toLocaleTimeString() : 'never');
    }}
    async function goGrok() {{
      await fetch(LOGIN_START_URL, {{ method:'POST' }});
      setTimeout(checkStatus, 1500);
    }}
    async function markDone() {{
      const r = await fetch(STATUS_URL);
      const j = await r.json();
      if (!j.logged_in) {{
        alert('Not signed in yet. Sign in to grok.com via Google OAuth in the embedded browser, then click Done.');
        return;
      }}
      alert('Signed in. Bridge will keep cookies fresh automatically.');
      window.close();
    }}
    checkStatus();
    setInterval(checkStatus, 5000);
  </script>
</body></html>"""


# ── Inference: bridge-as-proxy ───────────────────────────────────────────
def _model_to_mode_id(model: str) -> str:
    if not model:
        return "fast"
    m = model.lower()
    if "grok-4" in m:
        return "expert"
    return "fast"


def _flatten_messages(messages: list[dict]) -> str:
    """Same flattening as llm-proxy2's grok_web._flatten_messages_to_prompt."""
    parts: list[str] = []
    last_user: Optional[str] = None
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, list):
            chunks = []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text":
                    chunks.append(b.get("text", ""))
                elif isinstance(b, dict):
                    chunks.append(json.dumps(b))
                else:
                    chunks.append(str(b))
            text = "\n".join(c for c in chunks if c)
        else:
            text = str(content)
        if role == "system":
            parts.append(f"[System]\n{text}")
        elif role == "user":
            last_user = text
            parts.append(f"[User]\n{text}")
        elif role == "assistant":
            parts.append(f"[Assistant]\n{text}")
        else:
            parts.append(text)
    if len(parts) == 1 and last_user:
        return last_user
    return "\n\n".join(parts)


def _build_grok_body(message: str, mode_id: str) -> dict:
    """Body shape for POST /responses on an existing conversation.
    Kept as-is — chat() has been confirmed to return 200 with this
    shape for the routing hot path."""
    return {
        "message": message,
        "parentResponseId": "",
        "disableSearch": False,
        "enableImageGeneration": False,
        "imageAttachments": [],
        "returnImageBytes": False,
        "returnRawGrokInXaiRequest": False,
        "fileAttachments": [],
        "enableImageStreaming": False,
        "imageGenerationCount": 0,
        "forceConcise": True,
        "enableSideBySide": False,
        "sendFinalMetadata": True,
        "metadata": {"request_metadata": {}},
        "disableTextFollowUps": True,
        "isFromGrokFiles": False,
        "disableMemory": False,
        "forceSideBySide": False,
        "isAsyncChat": False,
        "skipCancelCurrentInflightRequests": False,
        "isRegenRequest": False,
        "disableSelfHarmShortCircuit": False,
        "collectionIds": [],
        "disabledConnectorIds": [],
        "deviceEnvInfo": {
            "darkModeEnabled": False,
            "devicePixelRatio": 1.0,
            "screenWidth": 1280,
            "screenHeight": 800,
            "viewportWidth": 999,
            "viewportHeight": 800,
        },
        "modeId": mode_id,
    }


async def _send_via_spa_ui(conv_id: str, message: str) -> tuple[int, str]:
    """Submit once under the caller's lock. Only accept a new, stable reply."""
    if _page is None:
        return 599, "playwright not ready"

    # Never use a query string or a partial path as proof of the target chat.
    if not isinstance(conv_id, str) or not conv_id or _conv_id_from_url(
        f"{GROK_BASE}/c/{conv_id}"
    ) != conv_id:
        return 599, "SPA-UI: invalid conversation"
    if _conv_id_from_url(_page.url) != conv_id:
        try:
            await _page.goto(f"{GROK_BASE}/c/{conv_id}",
                             wait_until="domcontentloaded", timeout=20_000)
        except Exception as e:
            logger.warning("SPA-UI: navigation failed (%s)", type(e).__name__)
            return 599, "SPA-UI: navigation failed"
    # Whether we just navigated or were already here, the SPA may
    # be mid-stream from a previous chat — the textarea is hidden
    # while a response is generating. Wait for network to settle so
    # the textarea returns to its visible/editable state.
    try:
        # grok streams telemetry constantly so networkidle rarely fires;
        # a short ceiling keeps steady-state latency low (we scrape the
        # rendered reply, so we don't depend on a fully-idle network).
        await _page.wait_for_load_state("networkidle", timeout=4_000)
    except PlaywrightTimeout:
        pass
    await asyncio.sleep(0.5)

    if _conv_id_from_url(_page.url) != conv_id:
        return 599, "SPA-UI: conversation changed"

    # Require a single visible composer under one deadline. Never append a
    # request to an existing draft or retry after a partial typing failure.
    editor = _page.locator(
        'div[contenteditable="true"]:visible, textarea:visible'
    )
    try:
        await editor.wait_for(state="visible", timeout=15_000)
        if await editor.evaluate("e => (e.value ?? e.innerText ?? '').trim() !== ''"):
            return 599, "SPA-UI: composer already occupied"
        if _conv_id_from_url(_page.url) != conv_id:
            return 599, "SPA-UI: conversation changed"
        await editor.click(timeout=5_000)
        if _conv_id_from_url(_page.url) != conv_id:
            return 599, "SPA-UI: conversation changed"
        await editor.press_sequentially(message, delay=25)
    except Exception:
        return 599, "SPA-UI: no usable composer"

    # A page-wide list of submit selectors matches in document order. An
    # unrelated form can navigate away and invalidate the reply tracker.
    submit = _page.locator('button[data-testid="chat-submit"]:visible:enabled')
    try:
        await submit.wait_for(state="visible", timeout=5_000)
        if _conv_id_from_url(_page.url) != conv_id:
            return 599, "SPA-UI: conversation changed"
    except Exception:
        return 599, "SPA-UI: no unique chat submit control"

    try:
        turn = await _page.evaluate_handle(_REPLY_TRACKER, message)
    except Exception:
        return 599, "SPA-UI: could not establish reply baseline"
    try:
        try:
            await submit.click(timeout=5_000)
        except Exception:
            # A click timeout is ambiguous. Retrying can send a second copy.
            return 599, "SPA-UI: submit could not be confirmed"
        return await _wait_for_reply(_page, turn)
    finally:
        with suppress(Exception):
            await turn.dispose()


# Keep the baseline and comparisons inside the page. A sliding message
# window can evict an old pair as it renders a new one. Merely counting
# assistant messages can also mistake a late answer for this request.
_REPLY_TRACKER = """message => {
    const selector = '[data-testid="user-message"], [data-testid="assistant-message"]';
    const text = el => (el.innerText || '').trim().replaceAll('\\r\\n', '\\n');
    // Keep the entire visible body. Never search for the expected string
    // inside a larger message, another candidate body or a button label.
    const userText = row => {
        if (row.matches('button')) return null;
        if (!row.querySelector('button')) return text(row);
        const bodies = [...row.childNodes].filter(node =>
            node.nodeType === Node.TEXT_NODE ? node.textContent.trim() :
            node.nodeType === Node.ELEMENT_NODE && !node.matches('button'));
        if (bodies.length !== 1) return null;
        const body = bodies[0];
        if (body.nodeType === Node.TEXT_NODE) return body.textContent.trim();
        if (body.querySelector('button') ||
            !body.checkVisibility({opacityProperty: true, visibilityProperty: true})) return null;
        return text(body);
    };
    const isUser = el => el.dataset.testid === 'user-message';
    const expected = message.trim().replaceAll('\\r\\n', '\\n');
    const path = location.pathname;
    let changed = false;
    const old = [...document.querySelectorAll(selector)];
    const baseline = new WeakSet(old);
    const repeats = old.filter(el => isUser(el) && (text(el) === expected || userText(el) === expected));
    return () => {
        const nodes = [...document.querySelectorAll(selector)];
        const reply = nodes.at(-1), user = nodes.at(-2);
        const reject = reason => [false, "", true, reason];
        if (location.pathname !== path) changed = true;
        if (changed) return reject("chat_changed");
        if (!nodes.length) return reject("no_messages");
        if (isUser(reply)) return reject("no_reply");
        if (!user || !isUser(user)) return reject("no_user");
        if (!expected || baseline.has(user) || baseline.has(reply)) return reject("not_new");
        if (!user.getClientRects().length || !reply.getClientRects().length)
            return reject("hidden");
        if (!user.checkVisibility({opacityProperty: true, visibilityProperty: true}))
            return reject("hidden");
        const rendered = userText(user);
        if (rendered === null) return reject("ambiguous_body");
        if (rendered !== expected) return reject("different_user_text");
        if (repeats.some(el => !el.isConnected)) return reject("repeat_evicted");
        const fresh = nodes.filter(el => !baseline.has(el));
        if (fresh.filter(isUser).length !== 1) return reject("ambiguous");
        return [true, (reply.innerText || '').trim(),
                !!reply.closest('[aria-busy="true"]'), "paired"];
    };
}"""


# Only these constants may cross from a rejected page observation into logs.
_REJECTED_TURN = (
    "no_messages", "no_reply", "no_user", "not_new", "hidden",
    "different_user_text", "repeat_evicted", "ambiguous", "chat_changed", "ambiguous_body",
)


async def _wait_for_reply(page: Page, turn: JSHandle) -> tuple[int, str]:
    """Return only a stable reply paired with the submitted user message."""
    start = time.monotonic()
    appear_limit = float(os.environ.get("BRIDGE_APPEAR_TIMEOUT_SEC", "45"))
    settle_limit = float(os.environ.get("BRIDGE_SETTLE_MAX_SEC", "50"))
    deadline = start + appear_limit
    first = stable_since = None
    last_text = ""
    observation = last_read = "no_read"
    reads = failures = 0
    while time.monotonic() < deadline:
        try:
            matched, text, busy, reason = await asyncio.wait_for(
                page.evaluate("read => read()", turn),
                timeout=max(0, deadline - time.monotonic()),
            )
            if matched is True and reason == "paired" and isinstance(text, str) and type(busy) is bool:
                observation = "empty" if not text else "busy" if busy else "unstable"
            else:
                observation = reason if reason in _REJECTED_TURN else "unrecognized"
                matched, text, busy = False, "", True
            last_read = observation
            reads += 1
        except Exception:
            failures += 1
            observation = "read_failed"
            # A missing observation cannot count toward an uninterrupted stable interval.
            matched, text, busy = False, "", True
        now = time.monotonic()
        if now >= deadline:
            break
        if matched and text and first is None:
            first = now
            deadline = now + settle_limit
        if not matched or not text or busy:
            stable_since = None
        elif text != last_text or stable_since is None:
            last_text = text
            stable_since = now
        elif now - stable_since >= 2:
            logger.info(
                "SPA-UI: reply settled first_ms=%d stable_after_ms=%d total_ms=%d",
                (first - start) * 1000, (stable_since - start) * 1000, (now - start) * 1000,
            )
            return 200, json.dumps(
                {"result": {"token": text, "messageTag": "final"}}
            )
        await asyncio.sleep(min(0.5, max(0, deadline - time.monotonic())))

    phase = "appearance" if first is None else "settling"
    logger.warning(
        "SPA-UI: reply timeout phase=%s observation=%s total_ms=%d "
        "last_read=%s reads=%d failures=%d",
        phase, observation, (time.monotonic() - start) * 1000,
        last_read, reads, failures,
    )
    return 599, f"SPA-UI: reply {phase} timed out"


async def _post_to_grok(conv_id: str, body: dict, statsig_id: Optional[str]) -> tuple[int, str]:
    """Single POST to grok.com /responses. Returns (status, text).

    v5.0.20 (2026-06-05): now delegates to ``_send_via_spa_ui`` —
    Playwright drives the SPA's Send button so grok's anti-bot sees a
    real React-handler-initiated request with a fresh single-use
    statsig nonce. The earlier page.evaluate(fetch()) approach failed
    because cached/replayed statsigs are rejected. The ``body`` arg
    here is shadowed by the SPA's own body builder (we only need the
    plain-text user message), and ``statsig_id`` is ignored for the
    same reason.

    The httpx + page.evaluate(fetch()) path is preserved in git
    history (commit 5bfa56f) for when grok ever decides to accept
    bridge-side POSTs again.
    """
    # ``body`` is the bridge-built _build_grok_body() dict; extract
    # the user-visible message field to feed the SPA UI.
    message = (body or {}).get("message") or ""
    if not message:
        return 599, "SPA-UI: empty message in build_grok_body"
    return await _send_via_spa_ui(conv_id, message)


@app.post("/api/chat")
async def chat(req: Request, _: None = Depends(require_bridge_token)):
    """OpenAI-shape input. Body keys:
       - messages:        list[dict]  required
       - model:           str         optional (grok-3|grok-4 etc, defaults grok-3)
       - conversation_id: str         required (operator's grok.com conv UUID)
       - statsig_id:      str         optional (ignored by the SPA)
       - stream:          bool        optional (NDJSON pass-through if True)
    """
    payload = await req.json()
    messages = payload.get("messages") or []
    model = payload.get("model") or "grok-3"
    conv_id = payload.get("conversation_id") or ""
    statsig_id = payload.get("statsig_id")
    stream = bool(payload.get("stream"))
    if not conv_id:
        raise HTTPException(400, "conversation_id is required")
    if not messages:
        raise HTTPException(400, "messages is required")

    # Fail fast when the grok.com session is logged out, before any browser
    # interaction (cookie read only) or lock acquisition.
    if not _cookies_logged_in(await _cookies_dict()):
        return JSONResponse(
            status_code=401,
            content={"error": "grok session logged out"},
        )

    # v3.3.3: short-circuit if we've recently been 429'd by grok.com.
    # Cuts grok-side load by ~half during throttle windows + lets the
    # proxy router fall through to OpenRouter / next provider faster
    # than waiting for grok.com to refuse us a second time.
    if GROK_429_COOLDOWN_SEC > 0:
        elapsed = time.time() - _last_429_at
        if 0 < elapsed < GROK_429_COOLDOWN_SEC:
            remaining = int(GROK_429_COOLDOWN_SEC - elapsed)
            logger.info(
                "grok.com 429 cool-off active — short-circuit (remaining %ds)",
                remaining,
            )
            raise HTTPException(
                429,
                f"grok.com 429 (cached, cool-off {remaining}s remaining): "
                f"{_last_429_body[:200]}",
                headers={"Retry-After": str(remaining)},
            )

    mode_id = _model_to_mode_id(model)
    prompt = _flatten_messages(messages)
    body = _build_grok_body(prompt, mode_id)

    # The browser handles its own request metadata. A preflight capture
    # would touch the shared page and wait up to eight seconds for unused data.
    # A background check can wait for the next sweep. Queueing behind a
    # long chat can outlive its caller and occupy the browser a second time.
    if payload.get("skip_if_busy") is True and _lock.locked():
        return JSONResponse(
            status_code=409,
            content={"detail": "bridge_busy"},
            headers={"Cache-Control": "no-store"},
        )
    async with _lock:
        # First attempt
        status, text = await _post_to_grok(conv_id, body, statsig_id)

        if status in (401, 403) and INFERENCE_RETRY_AFTER_REFRESH:
            logger.warning("grok.com %s — refreshing playwright page and retrying", status)
            # v5.0.25 / Batch 5 (BUG-060) — invalidate the statsig
            # cache so the retry path captures a fresh nonce rather
            # than reusing the same stale value that just produced
            # the 403. The captured statsig will populate via the
            # context-level listener observing the next SPA traffic.
            invalidate_statsig_cache(reason=f"chat.{status}")
            await _force_refresh()
            status, text = await _post_to_grok(conv_id, body, statsig_id)

    if status != 200:
        raise HTTPException(status if 400 <= status < 600 else 502, f"grok.com {status}: {text[:300]}")

    if stream:
        # Pass-through NDJSON — caller (llm-proxy2) translates to SSE.
        return StreamingResponse(
            iter([text.encode()]),  # text already buffered (httpx non-streaming);
                                     # streaming end-to-end can come in v1.1.
            media_type="application/x-ndjson",
        )

    # Non-streaming: parse out final tokens, return OpenAI shape.
    full_text = ""
    upstream_model = "grok-3" if mode_id == "fast" else "grok-4"
    response_id: Optional[str] = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        result = obj.get("result") or {}
        if result.get("token") and result.get("messageTag") == "final":
            full_text += result["token"]
        mr = result.get("modelResponse")
        if mr:
            response_id = mr.get("responseId")
            if mr.get("model"):
                upstream_model = mr["model"]
    prompt_tokens = max(1, len(prompt) // 4)
    completion_tokens = max(1, len(full_text) // 4)
    return JSONResponse({
        "id": response_id or f"chatcmpl-bridge-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": upstream_model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": full_text},
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    })


# HTTP operator routes and the loopback VNC proxy share one access boundary.
install_security(app, BRIDGE_PUBLIC_PATH)

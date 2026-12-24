"""v5.20.4 — Model cost-map sync worker.

Ports the ccflare/LiteLLM pattern from the 2026-06-30 peer-comparison
roadmap: ingest LiteLLM's ``model_prices_and_context_window.json`` on
a cron so day-zero-released models have accurate pricing in the
proxy's cost calculations, even when the installed ``litellm`` Python
package is on an older version.

Design:

- Daily fetch (default 24h) from
  ``https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json``
- Upsert into ``model_pricing_catalog`` — keyed on model name
- ``pricing.estimate_cost_split`` checks the catalog BEFORE calling
  ``litellm.cost_per_token`` so a new model in litellm@main lands in
  the proxy without a package upgrade
- Fetch failures are non-fatal: worker logs, sleeps until next tick,
  the existing lookup path (litellm.cost_per_token + local overrides)
  continues to work

LiteLLM uses its bundled prices without a separate network fetch. The gateway
worker may use one HTTPS mirror or be disabled by deployment configuration.
"""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.monitoring._catalog_values import token_limit, token_price, valid_text

logger = logging.getLogger(__name__)


DEFAULT_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
DEFAULT_INTERVAL_SEC = 86400  # 24h
_HTTPX_TIMEOUT_SEC = 30

_TASK: asyncio.Task | None = None


# HTTPX includes destination URLs in its INFO messages. Suppress only
# requests from this task while fetching prices. Other callers keep their logs.
_fetching = ContextVar("fetching_prices", default=False)
logging.getLogger("httpx").addFilter(lambda record: not _fetching.get())


def _catalog_url() -> str | None:
    """An explicit, unusable URL stops refresh without selecting a different host."""
    from app.config import settings

    if not settings.model_cost_map_enabled:
        return None
    raw = settings.model_cost_map_url
    if raw is None:
        return DEFAULT_URL
    try:
        parsed = urlsplit(raw)
        url = httpx.URL(raw)
        if (
            raw.lower().startswith("https://")
            and parsed.hostname
            and parsed.hostname == url.host
            and "%" not in parsed.netloc
            and not parsed.netloc.endswith(":")
            and url.is_absolute_url
            and url.scheme == "https"
            and (url.port is None or 0 < url.port <= 65535)
            and not url.userinfo
            and not any(c in raw for c in "@?#\\")
            and raw.isprintable()
            and not any(c.isspace() for c in raw)
        ):
            return raw
    except (httpx.InvalidURL, ValueError):
        pass
    logger.warning("model_cost_map.invalid_url Check MODEL_COST_MAP_URL or disable refresh")
    return None


def _parse_entry(name: str, entry: dict) -> dict | None:
    """Ignore metadata, examples and malformed entries without losing their neighbors."""
    if not valid_text(name, 256) or name == "sample_spec" or not isinstance(entry, dict):
        return None
    provider = entry.get("litellm_provider")
    if provider is not None and not valid_text(provider, 64):
        return None
    input_c = entry.get("input_cost_per_token")
    output_c = entry.get("output_cost_per_token")
    if input_c is None and output_c is None:
        return None
    try:
        max_in = token_limit(entry.get("max_input_tokens"))
        return {
            "model_key": name,
            "input_cost_per_token": token_price(0 if input_c is None else input_c),
            "output_cost_per_token": token_price(0 if output_c is None else output_c),
            "max_input_tokens": max_in or token_limit(entry.get("max_tokens")),
            "max_output_tokens": token_limit(entry.get("max_output_tokens")),
            "provider_family": provider,
        }
    except ValueError:
        return None


async def _save_catalog(payload: dict) -> tuple[int, int, int]:
    """Only the upstream source belongs to the worker. Recheck ownership at write time."""
    from sqlalchemy import bindparam, select
    from sqlalchemy.dialects.sqlite import insert

    from app.models.database import AsyncSessionLocal
    from app.models.db_model_pricing import ModelPricingEntry

    table = ModelPricingEntry.__table__
    now = datetime.now(UTC).replace(tzinfo=None)
    upstream = "litellm_upstream"
    new = []
    changes = []
    async with AsyncSessionLocal() as db:
        rows = await db.execute(select(table))
        existing = {row["model_key"]: row for row in rows.mappings()}
        for name, entry in payload.items():
            values = _parse_entry(name, entry)
            if values is None:
                continue
            row = existing.get(name)
            if row is None:
                new.append(dict(values, source=upstream, synced_at=now))
            elif row["source"] == upstream and any(row[k] != v for k, v in values.items()):
                values.pop("model_key")
                changes.append(dict(values, lookup_key=name, synced_at=now))

        added = updated = 0
        if new:
            create = insert(table).on_conflict_do_nothing(index_elements=[table.c.model_key])
            added = (await db.execute(create, new)).rowcount
        if changes:
            change = table.update().where(
                table.c.model_key == bindparam("lookup_key"), table.c.source == upstream
            )
            updated = (await db.execute(change, changes)).rowcount
        await db.commit()

    return added, updated, len(payload) - added - updated


async def _fetch_and_upsert() -> tuple[int, int, int]:
    """Fetch the JSON + upsert into ``model_pricing_catalog``.

    Returns ``(added, updated, skipped)`` counts. Raises on network /
    parse failure so the caller can log + back off.
    """
    url = _catalog_url()
    if url is None:
        return 0, 0, 0
    token = _fetching.set(True)
    try:
        async with httpx.AsyncClient(timeout=_HTTPX_TIMEOUT_SEC, follow_redirects=False) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            payload = resp.json()
    finally:
        _fetching.reset(token)

    if not isinstance(payload, dict):
        raise ValueError(f"unexpected root type: {type(payload).__name__}")

    counts = await _save_catalog(payload)

    # v5.20.4 — invalidate the in-process pricing cache so subsequent
    # cost lookups pick up the fresh values without a proxy restart.
    try:
        from app.monitoring.pricing import invalidate_catalog_cache

        invalidate_catalog_cache()
    except Exception:
        pass

    return counts


async def _sync_worker_loop(interval_sec: int) -> None:
    from app.models.database import AsyncSessionLocal
    from app.models.db import ActivityLog

    while True:
        try:
            added, updated, skipped = await _fetch_and_upsert()
            logger.info(
                "model_cost_map.synced added=%d updated=%d skipped=%d",
                added,
                updated,
                skipped,
            )
            try:
                async with AsyncSessionLocal() as db:
                    db.add(
                        ActivityLog(
                            created_at=datetime.now(UTC).replace(tzinfo=None),
                            severity="info",
                            event_type="model_cost_map.synced",
                            message=(
                                f"Model cost-map synced: added={added} "
                                f"updated={updated} skipped={skipped}"
                            ),
                            event_meta={
                                "added": added,
                                "updated": updated,
                                "skipped": skipped,
                                "interval_sec": interval_sec,
                            },
                        )
                    )
                    await db.commit()
            except Exception:
                # activity_log write failure is non-fatal
                pass
        except Exception:
            logger.warning("model_cost_map.sync_failed")
        await asyncio.sleep(interval_sec)


def start(interval_sec: int | None = None) -> None:
    """Kick off the sync loop as a background task. Idempotent — if the
    task is already running, returns without re-scheduling."""
    global _TASK
    if _TASK is not None and not _TASK.done():
        return
    if _catalog_url() is None:
        return
    _TASK = asyncio.create_task(
        _sync_worker_loop(interval_sec or DEFAULT_INTERVAL_SEC),
        name="model-cost-map-sync",
    )
    logger.info(
        "model_cost_map.started interval_sec=%d",
        interval_sec or DEFAULT_INTERVAL_SEC,
    )

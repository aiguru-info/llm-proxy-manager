"""
Cost estimation per request.

Lookup order (v5.20.6):
  1. DB ``model_pricing_catalog`` (fresh, ingested daily from
     LiteLLM upstream by ``model_cost_map_worker``).
  2. ``litellm.cost_per_token`` (whatever ships with the installed
     ``litellm`` package).
  3. Zero (unknown/free/local model).

v5.20.6 removed the stale ``_OVERRIDES`` dict — the catalog covers
every model that was in it, with fresher prices from LiteLLM's ``main``
branch. Same-transaction DB check on 2026-07-08 confirmed all 8
override entries are in the catalog; two even differed from the
hardcodes (opus 3x, haiku 25%) — the catalog is more accurate.

If the catalog is empty AND litellm doesn't know the model, cost
returns zero — that's fine for the "free/local" case (e.g. an on-prem
llama.cpp sidecar). Not a regression versus the pre-v5.20.6 shape,
which would have also returned zero for the same input.
"""

import logging
import math

import litellm

from app.monitoring._catalog_values import token_limit, token_price, valid_text

logger = logging.getLogger(__name__)


# v5.20.4 — In-process cache of the DB catalog. Populated lazily on
# first lookup + refreshed by the sync worker (which calls
# ``invalidate_catalog_cache`` on successful upsert). Keyed on
# model name; value is (input_per_token, output_per_token).
_CATALOG_CACHE: dict[str, tuple[float, float]] = {}
# v5.22.13 — model_key -> max_output_tokens, same lifecycle as _CATALOG_CACHE.
_MAX_OUTPUT_CACHE: dict[str, int] = {}
# None denotes conflicting aliases. Prices and token limits can agree independently.
_PRICE_ALIASES: dict[str, tuple[float, float] | None] = {}
_LIMIT_ALIASES: dict[str, int | None] = {}
_CATALOG_LOADED = False


def invalidate_catalog_cache() -> None:
    """Called by the sync worker after upsert so the next lookup
    reloads from DB."""
    global _CATALOG_LOADED
    _CATALOG_CACHE.clear()
    _MAX_OUTPUT_CACHE.clear()
    _PRICE_ALIASES.clear()
    _LIMIT_ALIASES.clear()
    _CATALOG_LOADED = False


def _load_catalog_cache_sync() -> None:
    """Best-effort synchronous load — pricing lookups are on the
    request hot path, so we can't await here. We use a synchronous
    engine to hit the same SQLite DB. Failures leave the cache empty
    (which just falls through to the existing litellm/override lookup)."""
    global _CATALOG_LOADED
    if _CATALOG_LOADED:
        return
    _CATALOG_LOADED = True  # set FIRST so a load failure doesn't loop
    try:
        from sqlalchemy import create_engine, text

        # v5.22.13 BUGFIX: this used to be
        #     from app.models.database import DATABASE_URL
        # but app.models.database does NOT export that name. The ImportError
        # was swallowed by the broad ``except Exception: pass`` below, so
        # _CATALOG_CACHE stayed permanently EMPTY and every pricing lookup
        # silently fell through to the litellm built-in. The daily
        # model_cost_map_worker ingest (2,568 rows) was never read by anything.
        # Read the configured URL from settings, which is the real source.
        from app.config import settings

        # AsyncSessionLocal uses aiosqlite; swap to sync driver for
        # this cheap read.
        sync_url = settings.database_url.replace("sqlite+aiosqlite", "sqlite")
        engine = create_engine(sync_url)
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT model_key, input_cost_per_token, output_cost_per_token, "
                    "max_output_tokens FROM model_pricing_catalog"
                )
            ).fetchall()
        for key, input_c, output_c, cap in rows:
            if not valid_text(key, 256):
                continue
            # Older rows can contain invalid prices or caps. Treat each independently.
            try:
                _CATALOG_CACHE[key] = (token_price(input_c), token_price(output_c))
            except ValueError:
                pass
            try:
                limit = token_limit(cap)
            except ValueError:
                continue
            if limit is not None:
                _MAX_OUTPUT_CACHE[key] = limit
        _index_aliases(_CATALOG_CACHE, _PRICE_ALIASES)
        _index_aliases(_MAX_OUTPUT_CACHE, _LIMIT_ALIASES)
    except Exception:
        # Table may not exist yet on a fresh boot before init_db() —
        # that's fine, the cache stays empty and lookups fall through
        # to the litellm built-in.
        pass


def _index_aliases[T](values: dict[str, T], aliases: dict[str, T | None]) -> None:
    """Index every suffix once per refresh, keeping conflicts independent of row order."""
    aliases.clear()
    for name, value in values.items():
        while "/" in name:
            name = name.split("/", 1)[1]
            if not name or name in values:
                continue
            if name not in aliases:
                aliases[name] = value
            elif aliases[name] != value:
                aliases[name] = None


def _resolve[T](model: str, values: dict[str, T], aliases: dict[str, T | None]) -> T | None:
    if model in values:
        return values[model]
    # Removing one provider prefix and adding a prefix are both supported.
    bare = values.get(model.split("/", 1)[1]) if "/" in model else None
    if model not in aliases:
        return bare
    candidate = aliases[model]
    if bare is not None and candidate != bare:
        return None
    return candidate


def _catalog_lookup(model: str) -> tuple[float, float] | None:
    """Prefer exact prices. Alias matches must agree on both token rates."""
    _load_catalog_cache_sync()
    return _resolve(model, _CATALOG_CACHE, _PRICE_ALIASES)


def max_output_tokens_for(model: str) -> int | None:
    """Return the model's maximum OUTPUT tokens from the DB catalog, or
    ``None`` when unknown.

    v5.22.13. Mirrors ``_catalog_lookup``'s prefix-variant matching so
    ``cohere/command-r``, ``command-r`` and a bare alias all resolve.

    ``None`` means "not in the catalog" and callers MUST treat it as
    "do not filter" — the catalog covers ~90% of models, and silently
    excluding providers for the other 10% would be worse than the
    occasional upstream rejection this exists to prevent.
    """
    _load_catalog_cache_sync()
    return _resolve(model, _MAX_OUTPUT_CACHE, _LIMIT_ALIASES)


def estimate_cost_split(
    litellm_model: str,
    input_tokens: int,
    output_tokens: int,
) -> tuple[float, float]:
    """v3.4.0: returns ``(input_cost_usd, output_cost_usd)`` tuple.

    Splits the per-direction cost so callers (record_request, snapshot)
    can track / report input and output separately. ``estimate_cost()``
    sums the two for back-compat.

    v5.20.6 lookup order:
      1. DB ``model_pricing_catalog`` (fresh, LiteLLM ``main`` daily)
      2. ``litellm.cost_per_token`` (installed package)
      3. Zero (unknown/free/local)
    """
    # 1) DB catalog
    catalog_hit = _catalog_lookup(litellm_model)
    if catalog_hit is not None:
        in_per, out_per = catalog_hit
        costs = (input_tokens * in_per, output_tokens * out_per)
        if math.isfinite(sum(costs)):
            return costs

    # 2) litellm's built-in cost lookup
    try:
        in_cost, out_cost = litellm.cost_per_token(
            model=litellm_model,
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
        )
        in_cost_f = token_price(float(in_cost))
        out_cost_f = token_price(float(out_cost))
        if math.isfinite(in_cost_f + out_cost_f):
            return (in_cost_f, out_cost_f)
    except Exception:
        pass

    # Unknown model: return zeros (free/local)
    return (0.0, 0.0)


def estimate_cost(litellm_model: str, input_tokens: int, output_tokens: int) -> float:
    """Returns total estimated cost in USD (input + output combined).

    v3.0.2: previous version called ``litellm.completion_cost(prompt_tokens=...,
    completion_tokens=...)`` — that kwargs signature was rejected by current
    litellm with TypeError, so every call silently returned 0 and the proxy
    reported $0.00 for every request. Switched to ``litellm.cost_per_token``
    which returns ``(input_cost, output_cost)`` already scaled by the token
    counts (the values are the totals, not per-token rates).

    v3.4.0: thin wrapper around ``estimate_cost_split()``. Existing
    callers keep working unchanged.
    """
    in_cost, out_cost = estimate_cost_split(litellm_model, input_tokens, output_tokens)
    return in_cost + out_cost


def format_cost(usd: float) -> str:
    if usd == 0:
        return "$0.00"
    if usd < 0.000001:
        return f"${usd:.8f}"
    if usd < 0.01:
        return f"${usd:.6f}"
    return f"${usd:.4f}"

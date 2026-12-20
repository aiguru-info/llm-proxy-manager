"""
External provider status page monitor.
Polls official status pages every 5 minutes and auto-degrades circuit
breakers on current incidents. Aggregate OpenAI reports are advisory.
"""

import asyncio
import logging
import time

import httpx

from app.routing.circuit_breaker import CBState as CBState
from app.routing.circuit_breaker import force_close as force_close
from app.routing.circuit_breaker import force_open, get_all_states

logger = logging.getLogger(__name__)

# Status page URLs mapped to provider_type strings.
# Most AI providers use Atlassian Statuspage (status.json schema).
# Google is special — published incidents feed; we flag degraded when any recent
# incident mentions Vertex/AI/Gemini.
STATUS_PAGES: dict[str, str] = {
    "anthropic": "https://status.anthropic.com/api/v2/status.json",
    "openai": "https://status.openai.com/api/v2/status.json",
    "google": "https://status.cloud.google.com/incidents.json",
    "vertex": "https://status.cloud.google.com/incidents.json",
    "groq": "https://groqstatus.com/api/v2/status.json",
    "grok": "https://status.x.ai/api/v2/status.json",
    "cohere": "https://status.cohere.com/api/v2/status.json",
    "mistral": "https://status.mistral.ai/api/v2/status.json",
    "together": "https://status.together.ai/api/v2/status.json",
    "fireworks": "https://status.fireworks.ai/api/v2/status.json",
    "perplexity": "https://status.perplexity.com/api/v2/status.json",
    "deepseek": "https://status.deepseek.com/api/v2/status.json",
    "replicate": "https://replicatestatus.com/api/v2/status.json",
}

_cache: dict[str, dict] = {}
_POLL_INTERVAL = 300  # 5 minutes
_task: asyncio.Task | None = None

# provider_id → provider_type mapping (populated at startup)
_provider_type_map: dict[str, str] = {}


def register_provider(
    provider_id: str, provider_type: str, hold_down_sec=None, failure_threshold=None
):
    _provider_type_map[provider_id] = provider_type
    from app.routing.circuit_breaker import set_provider_config

    set_provider_config(provider_id, hold_down_sec, failure_threshold)


def _is_degraded_statuspage(data: dict) -> bool:
    """Only a recognized incident indicator can affect a circuit."""
    indicator = data["status"]["indicator"]
    if indicator not in ("none", "minor", "major", "critical"):
        raise ValueError("Unknown status indicator")
    return indicator in ("major", "critical")


async def _check_one(provider_type: str) -> tuple[bool | None, str]:
    """None means no current observation. It must never trip a circuit."""
    url = STATUS_PAGES.get(provider_type)
    if not url:
        return False, ""
    now = time.time()
    cached = _cache.get(provider_type)
    if cached and now - cached["ts"] < _POLL_INTERVAL:
        return cached["degraded"], cached["desc"]

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()

        if provider_type in ("google", "vertex"):
            # Google uses a different format — array of active incidents.
            # v5.7.9 fix: the previous code flagged degraded on ANY active
            # GCP incident. status.cloud.google.com lists 100+ products
            # and most incidents have nothing to do with the LLM APIs we
            # consume (Vertex AI / Generative Language). Two issues
            # caused noisy false-positive circuit opens:
            #   1. ``external-desc`` (hyphen) was read instead of
            #      ``external_desc`` (Google's snake-case field) — every
            #      warning logged an empty description.
            #   2. No filter on affected_products → a network incident
            #      in Delhi/Mumbai with affected products ["Hybrid
            #      Connectivity","Media CDN","VPC"] tripped our Vertex
            #      and Gemini circuits.
            # Filter to incidents whose ``affected_products`` mentions a
            # product we actually depend on.
            if not isinstance(data, list):
                raise ValueError("Expected incident list")
            active = [i for i in data if not i.get("end")]
            relevant_titles = {
                "Vertex AI",
                "Vertex AI Online Prediction",
                "Google Cloud Generative AI App Builder",
                "Generative Language API",
                "Gemini API",
                "Gemini",
                "AI Platform",
            }

            if provider_type == "vertex":
                relevant_titles = {
                    title for title in relevant_titles if title.startswith("Vertex AI")
                }

            def _touches_llm(inc: dict) -> bool:
                for p in inc.get("affected_products") or []:
                    title = (p.get("title") or "").strip()
                    if title in relevant_titles:
                        return True
                # Fallback: if affected_products absent but service_name
                # is one of the relevant ones (older incidents).
                return (
                    not inc.get("affected_products") and inc.get("service_name") in relevant_titles
                )

            relevant = [i for i in active if _touches_llm(i)]
            degraded = len(relevant) > 0
            desc = relevant[0].get("external_desc", "") if relevant else ""
        else:
            degraded = _is_degraded_statuspage(data)
            desc = data.get("status", {}).get("description", "")

    except Exception as exc:
        logger.debug("Status check failed for %s (%s)", provider_type, type(exc).__name__)
        degraded, desc = None, ""

    # Cache an unavailable observation too. One failed refresh must not trigger
    # repeated requests per provider or replay a previous incident.
    _cache[provider_type] = {"ts": now, "degraded": degraded, "desc": desc}
    return degraded, desc


async def _monitor_loop(notify_fn=None):
    advised: set[str] = set()
    while True:
        await asyncio.sleep(_POLL_INTERVAL)
        for provider_id, provider_type in list(_provider_type_map.items()):
            degraded, desc = await _check_one(provider_type)
            if provider_type == "openai":
                # The aggregate feed also covers non-API products. Only actual
                # API failures may trip this circuit. An unavailable poll is
                # not a recovery and must not re-arm duplicate notifications.
                if degraded is False:
                    advised.discard(provider_id)
                elif degraded and provider_id not in advised:
                    advised.add(provider_id)
                    message = "OpenAI incident reported. API routing follows local health checks."
                    logger.warning("%s Provider %s", message, provider_id)
                    if notify_fn:
                        await notify_fn("warning", message, provider_id)
                continue
            states = get_all_states()
            current = states.get(provider_id, {}).get("state", "closed")
            if degraded and current == "closed":
                await force_open(provider_id)
                logger.warning(
                    f"Status monitor: {provider_type} degraded — {desc}; "
                    f"opening circuit for {provider_id}"
                )
                if notify_fn:
                    await notify_fn(
                        "warning",
                        f"Provider {provider_type} status page reports incident: {desc}",
                        provider_id,
                    )
            # Only the ordinary half-open mechanism can recover a circuit.


def start_monitor(notify_fn=None):
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_monitor_loop(notify_fn))
        logger.info("External status monitor started")


async def get_status_summary() -> dict[str, dict]:
    result = {}
    for ptype in STATUS_PAGES:
        degraded, desc = await _check_one(ptype)
        result[ptype] = {
            "available": degraded is not None,
            "degraded": degraded is True,
            "description": desc,
        }
    return result

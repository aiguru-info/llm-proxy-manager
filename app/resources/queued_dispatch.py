"""Local-only dispatch for an admitted asynchronous text request.

Pins are built from the router's selected provider. No credentials, proxy
environment variables, redirects, peer delegation, or model fallback are used.
"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

import httpx

from app.auth.keys import check_key_budget
from app.compliance.policy import evaluate_policy, get_effective_policy
from app.compliance.ua_detect import detect_client_company
from app.config import settings
from app.models.db import ApiKey, Provider, SystemSetting
from app.monitoring.llm_emergency_stop import SETTING_KEY
from app.providers.ollama_endpoint import ollama_endpoint
from app.resources.admission import admission_enabled
from app.resources.residency import model_tag


class DispatchDenied(Exception):
    """The original authorization, provider or local endpoint changed."""


_LOCAL_NETWORKS = tuple(
    ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def local_origin(base: str) -> bool:
    try:
        parts = urlsplit(base)
        if (
            parts.scheme not in {"http", "https"}
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.path not in {"", "/"}
            or parts.port == 0
        ):
            return False
        if parts.hostname == "localhost":
            return True
        ip = ip_address(parts.hostname or "")
        return ip.is_loopback or any(ip in network for network in _LOCAL_NETWORKS)
    except ValueError:
        return False


@dataclass(frozen=True)
class Pin:
    node: str
    key_id: str
    provider_id: str
    base: str
    model: str
    path: str
    user_agent: str


async def authorize(db, pin: Pin, hint, messages: list, max_tokens: int | None):
    from app.routing.router import select_provider

    if not (
        admission_enabled()
        and settings.local_accel_async_enabled
        and settings.local_accel_backend == "ollama"
        and settings.local_accel_max_in_flight == 1
        and pin.base == settings.local_accel_ollama_url.rstrip("/")
        and local_origin(pin.base)
        and pin.node == (settings.cluster_node_id or "local")
    ):
        raise DispatchDenied
    key = await db.get(ApiKey, pin.key_id)
    provider = await db.get(Provider, pin.provider_id)
    if (
        key is None
        or not key.enabled
        or key.deleted_at
        or key.key_type != "standard"
        or key.allowed_paths is not None
        or provider is None
        or not provider.enabled
        or provider.deleted_at
        or provider.owned_by_key_id not in (None, key.id)
        or provider.provider_type != "ollama"
        or ollama_endpoint(provider) != pin.base
        or model_tag(provider.default_model or "") != model_tag(pin.model)
        or provider.api_key
    ):
        raise DispatchDenied
    stop = await db.get(SystemSetting, SETTING_KEY)
    if stop and stop.value.strip().lower() not in {"0", "false", "no", "off"}:
        raise DispatchDenied
    await check_key_budget(db, key)
    policy = await get_effective_policy(db, key.id, strict=True)
    if not evaluate_policy(policy, provider, pin.model)[0]:
        raise DispatchDenied
    client = detect_client_company(pin.user_agent)
    if settings.compliance_ua_block_enabled and client and client[0] in policy.blocked_companies:
        raise DispatchDenied
    route = await select_provider(
        db,
        hint,
        key_type=key.key_type,
        pinned_provider_id=provider.id,
        model_override=pin.model,
        api_key_id=key.id,
        est_input_tokens=sum(len(m["content"]) for m in messages) // 4 or None,
        requested_max_tokens=max_tokens,
    )
    if (
        route.provider.id != pin.provider_id
        or route.litellm_model != f"ollama/{pin.model}"
        or route.cot_engaged
        or route.tool_emulation_engaged
        or route.native_thinking_params
    ):
        raise DispatchDenied


async def infer(pin: Pin, messages: list, max_tokens: int | None):
    options = {"num_predict": max_tokens} if max_tokens is not None else {}
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=240) as client:
        response = await client.post(
            f"{pin.base}/api/chat",
            json={"model": pin.model, "messages": messages, "stream": False, "options": options},
        )
        response.raise_for_status()
        data = response.json()
    if model_tag(data["model"]) != model_tag(pin.model) or data.get("done") is not True:
        raise DispatchDenied
    content = data["message"]["content"]
    if not isinstance(content, str) or data["message"].get("tool_calls"):
        raise DispatchDenied
    usage = (data.get("prompt_eval_count", 0), data.get("eval_count", 0))
    if any(type(tokens) is not int or tokens < 0 for tokens in usage):
        raise DispatchDenied
    return content, *usage

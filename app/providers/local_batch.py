"""Keyless LAN batch providers. Only an explicit model request may use one."""

from ipaddress import IPv4Address, IPv4Network
from urllib.parse import urlsplit

_LAN = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def is_local_batch(provider) -> bool:
    return (getattr(provider, "extra_config", None) or {}).get("local_batch") is True


def validate_local_batch(provider) -> None:
    """Check both admin input and replicated rows before binding an upstream."""
    if (
        provider.provider_type != "compatible"
        or provider.extra_config.get("self_hosted") is not True
    ):
        raise ValueError("Local batch requires a self-hosted compatible provider")
    if not (provider.default_model or "").strip() or provider.api_key:
        raise ValueError("Local batch requires a model name and no upstream key")
    if (provider.timeout_sec or 0) < 600:
        raise ValueError("Local batch requires a timeout of at least 600 seconds")
    if not isinstance(provider.extra_config.get("local_batch_single_slot", False), bool):
        raise ValueError("local_batch_single_slot must be a boolean")
    context = provider.extra_config.get("context_length")
    if type(context) is not int or context <= 0:
        raise ValueError("Local batch requires a positive context_length")
    url = urlsplit(provider.base_url or "")
    try:
        address = IPv4Address(url.hostname or "")
    except ValueError as exc:
        raise ValueError("Local batch requires a private IPv4 address") from exc
    if (
        url.scheme not in ("http", "https")
        or url.username is not None
        or url.query
        or url.fragment
        or url.path.rstrip("/") != "/v1"
        or url.port == 0
        or not any(address in network for network in _LAN)
    ):
        raise ValueError("Local batch requires a private IPv4 base URL ending in /v1")

"""Check system proxy routing before sending local model traffic."""

import os
from contextlib import AsyncExitStack, contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx

from app.config import settings
from app.providers.local_batch import is_local_batch
from app.providers.ollama_endpoint import ollama_endpoint


def direct_local_url(endpoint: str, *, ollama_metadata: bool = False) -> bool:
    """Require unambiguous exclusions across SDKs without editing the environment."""
    try:
        proxies = getproxies()
        if not any(proxies.get(key) for key in ("http", "https", "all")):
            return True
        excluded = {item.strip().lower() for item in proxies.get("no", "").split(",")}
        destinations = [endpoint]
        if ollama_metadata:
            # An SDK model-info lookup can use the default server independently
            # of the explicit inference api_base.
            destinations.append(os.getenv("OLLAMA_API_BASE") or "http://localhost:11434")
        for url in destinations:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                return False
            if (
                (proxies.get(parts.scheme) or proxies.get("all"))
                and "*" not in excluded
                and parts.hostname not in excluded
            ):
                return False
    except (ValueError, OSError):
        return False
    return True


def managed_ollama(provider) -> bool:
    return bool(
        settings.local_accel_enabled
        and provider.provider_type == "ollama"
        and ollama_endpoint(provider) == settings.local_accel_ollama_url.rstrip("/")
    )


def local_transport_ready(provider, *, required: bool = False) -> bool:
    """Protect explicit local requests, batch rows and the managed Ollama endpoint."""
    if not (required or is_local_batch(provider) or managed_ollama(provider)):
        return True
    native = provider.provider_type == "ollama"
    base = ollama_endpoint(provider) if native else provider.base_url
    return direct_local_url(base or "", ollama_metadata=native)


def bind_direct_client(model: str, kwargs: dict, stack: AsyncExitStack) -> None:
    """Keep the selected endpoint through the last streamed byte."""
    base = kwargs.get("api_base")
    if not base:
        raise ValueError("A local request requires a fixed model endpoint")
    origin = httpx.URL(base)

    async def check_target(request):
        target = request.url
        if (target.scheme, target.host, target.port) != (origin.scheme, origin.host, origin.port):
            raise ValueError("Local model endpoint changed")
        # A local adapter must not inherit the hosted account's organization.
        for header in ("openai-organization", "openai-project"):
            request.headers.pop(header, None)

    timeout = kwargs.get("timeout", 240)
    session = httpx.AsyncClient(
        timeout=timeout,
        verify=httpx.create_ssl_context() if origin.scheme == "https" else True,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [check_target]},
    )
    stack.push_async_callback(session.aclose)
    if model.startswith("ollama/"):
        from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

        kwargs["client"] = AsyncHTTPHandler(client=session, follow_redirects=False)
    else:
        from openai import AsyncOpenAI

        kwargs["client"] = AsyncOpenAI(
            api_key=kwargs.get("api_key") or "unused",
            base_url=base,
            http_client=session,
            max_retries=0,
            timeout=timeout,
        )


def _reject_metadata_redirect(response) -> None:
    """The SDK uses a separate synchronous client for Ollama model lookups."""
    if (
        _native_target.get() is not None
        and response.request.url.path.endswith("/api/show")
        and response.has_redirect_location
    ):
        raise ValueError("Local model discovery cannot follow a redirect")


def _check_metadata_target(request) -> None:
    target = _native_target.get()
    if target is None or not request.url.path.endswith("/api/show"):
        return
    if _origin(target) != _origin(request.url):
        raise ValueError("Local model discovery requires the selected backend")
    # The SDK may pick up a hosted account key for an implicit lookup.
    request.headers.pop("authorization", None)


def _origin(url):
    host = "127.0.0.1" if url.host == "localhost" else url.host
    return url.scheme, host, url.port


_native_target: ContextVar[httpx.URL | None] = ContextVar("native_target", default=None)


@contextmanager
def restrict_metadata(base: str | None):
    if not base:
        yield
        return
    from litellm import module_level_client

    # These hooks carry no per-request configuration. Only this call's
    # context may constrain its own lookup, including work on SDK threads.
    hooks = module_level_client.client.event_hooks
    if _check_metadata_target not in hooks["request"]:
        hooks["request"].append(_check_metadata_target)
    if _reject_metadata_redirect not in hooks["response"]:
        hooks["response"].append(_reject_metadata_redirect)
    token = _native_target.set(httpx.URL(base))
    try:
        yield
    finally:
        _native_target.reset(token)


async def probe_completion(complete, provider, *, model: str, **kwargs):
    """The same direct transport for a manual test or a non-streaming health probe."""
    native = managed_ollama(provider)
    if not (native or is_local_batch(provider)):
        return await complete(model=model, **kwargs)
    if not local_transport_ready(provider):
        raise ValueError("Local model probes require a direct connection. Check NO_PROXY.")
    if native:
        model = "ollama/" + model.removeprefix("ollama/")
        kwargs["api_base"] = ollama_endpoint(provider)
    async with AsyncExitStack() as stack:
        bind_direct_client(model, kwargs, stack)
        with restrict_metadata(kwargs["api_base"] if native else None):
            return await complete(model=model, **kwargs)

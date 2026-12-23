"""Request-scoped destination constraints shared by primary and secondary routing."""

from contextlib import AsyncExitStack
from contextvars import ContextVar
from enum import Enum

from sqlalchemy import select

from app.config import settings
from app.models.db import Provider
from app.providers.local_batch import is_local_batch
from app.providers.local_transport import bind_direct_client, local_transport_ready
from app.providers.ollama_endpoint import ollama_endpoint
from app.resources.batch_capacity import batch_request
from app.routing.aliases import (
    SELF_HOSTED_PROVIDER_TYPES,
    is_logical_alias,
    is_self_hosted_provider,
)
from app.routing.model_slug import is_auto_model


class LocalEgress(Enum):
    BATCH = "local-batch"
    SELF_HOSTED = "self-hosted"
    ACCELERATOR = "configured-ollama"

    def permits(self, provider) -> bool:
        # Hosted adapters can ignore an operator-supplied api_base. Only
        # accept rows whose adapter is known to bind the configured endpoint.
        base = (provider.base_url or "").rstrip("/")
        if provider.provider_type == "ollama" and settings.local_accel_enabled:
            base = ollama_endpoint(provider).rstrip("/")
        if not base or not local_transport_ready(provider, required=True):
            return False
        if self is LocalEgress.BATCH:
            return is_local_batch(provider)
        if self is LocalEgress.ACCELERATOR:
            return provider.provider_type == "ollama" and base == (
                settings.local_accel_ollama_url.rstrip("/")
            )
        return (
            provider.provider_type in SELF_HOSTED_PROVIDER_TYPES | COMPATIBLE_ADAPTERS
            and is_self_hosted_provider(provider)
        )


COMPATIBLE_ADAPTERS = {"openai", "openai-compatible", "compatible", "custom"}
local_egress: ContextVar[LocalEgress | None] = ContextVar("local_egress", default=None)


def requested_local_egress(model, hint) -> LocalEgress | None:
    for dim in hint.dimensions if hint else ():
        if dim.required and (
            (
                dim.key == "accelerator"
                and (dim.value == "local" or dim.value.startswith("local-gpu-"))
            )
            or (dim.key == "residency" and dim.value == "warm")
        ):
            return LocalEgress.ACCELERATOR
    return LocalEgress.SELF_HOSTED if model == "coordinator-local" else None


async def resolve_local_egress(db, model, alias, hint):
    """Resolve the caller's intent before classifiers, tools or other optional calls."""
    resolved = alias.model_id if alias else model
    restriction = requested_local_egress(model, hint) or requested_local_egress(resolved, hint)
    if restriction or is_auto_model(model) or (is_logical_alias(model) and alias is None):
        return restriction

    # A disabled batch row still reserves its explicit model name. Both sides
    # of a database alias must be protected until the router rejects such pins.
    configs = await db.scalars(
        select(Provider.extra_config).where(Provider.default_model.in_({model, resolved}))
    )
    if any(config and config.get("local_batch") is True for config in configs):
        return LocalEgress.BATCH
    return None


_clients: ContextVar[AsyncExitStack | None] = ContextVar("local_clients", default=None)


def bind_request_client(model: str, kwargs: dict) -> str | None:
    stack = _clients.get()
    managed = (
        settings.local_accel_enabled
        and model.startswith("ollama/")
        and kwargs.get("api_base") == settings.local_accel_ollama_url.rstrip("/")
    )
    if stack is not None and (managed or local_egress.get() is not None):
        bind_direct_client(model, kwargs, stack)
        if model.startswith("ollama/"):
            return kwargs["api_base"]
    return None


async def local_egress_scope():
    """Scope secondary selection and callbacks through the final streaming byte."""
    async with AsyncExitStack() as stack:
        token = local_egress.set(None)
        clients = _clients.set(stack)
        try:
            with batch_request():
                yield
        finally:
            _clients.reset(clients)
            local_egress.reset(token)

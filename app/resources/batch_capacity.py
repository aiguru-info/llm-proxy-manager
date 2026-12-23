"""Optional one-request limit for explicitly routed local batch endpoints."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.resources.errors import resource_unavailable


@dataclass
class _Slot:
    endpoint: tuple[str, int] | None = None
    active: bool = True


_current: ContextVar[_Slot | None] = ContextVar("local_batch_slot", default=None)
_occupied: set[tuple[str, int]] = set()


@contextmanager
def batch_request():
    slot = _Slot()
    token = _current.set(slot)
    try:
        yield
    finally:
        slot.active = False
        if slot.endpoint is not None:
            _occupied.discard(slot.endpoint)
        _current.reset(token)


def admit_batch(provider) -> None:
    """Reserve a validated LAN address and port within this gateway process."""
    if provider.extra_config.get("local_batch_single_slot") is not True:
        return

    url = urlsplit(provider.base_url)
    endpoint = (url.hostname, url.port or (443 if url.scheme == "https" else 80))
    slot = _current.get()
    if slot is not None and slot.active:
        if slot.endpoint == endpoint:
            return
        # Check and reserve in one event-loop turn, before dispatch.
        if slot.endpoint is None and endpoint not in _occupied:
            _occupied.add(endpoint)
            slot.endpoint = endpoint
            return
    raise resource_unavailable(
        "accelerator_busy", "Local batch capacity is unavailable.", batch_capacity=True
    )

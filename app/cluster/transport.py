"""HTTPX transport settings for a single configured peer."""

import httpx


def peer_http_options(peer):
    base = httpx.URL(peer.url)
    legacy = getattr(peer, "legacy_transport_url", None) == peer.url
    if base.scheme != "https" and not (legacy and base.scheme == "http"):
        raise ValueError("Cluster peer connections require HTTPS")

    async def check_destination(request: httpx.Request) -> None:
        target = request.url
        if (target.scheme, target.host, target.port) != (base.scheme, base.host, base.port):
            raise ValueError("Cluster request destination differs from configured peer")

    return {"verify": not legacy, "event_hooks": {"request": [check_destination]}}

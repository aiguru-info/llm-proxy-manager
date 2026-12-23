"""Send messages back to this gateway without forwarding an internal key."""

import httpx


async def post_internal_messages(
    *, timeout: float | httpx.Timeout, json: dict, headers: dict[str, str]
) -> httpx.Response:
    """Keep the destination fixed even when hosted providers use an HTTP proxy."""
    async with httpx.AsyncClient(
        timeout=timeout, trust_env=False, follow_redirects=False
    ) as client:
        return await client.post("http://127.0.0.1:3000/v1/messages", json=json, headers=headers)

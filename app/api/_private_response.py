"""Response policy for endpoints returning private material."""

from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send


class PrivateResponseRoute(APIRoute):
    """Set cache policy once for JSON, redirects, errors and streamed events."""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await super().handle(scope, receive, send_private)

"""Start a test gateway or its bootstrap command in an isolated interpreter."""

from __future__ import annotations

import ipaddress
import os
import runpy
import sys
from pathlib import Path


def _local(host: object) -> bool:
    if host == "localhost":
        return True
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_destination(event: str, args: tuple) -> None:
    """Reject external Python socket calls, including lookups before connect."""
    if event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        host = args[0]
    elif event == "socket.getnameinfo":
        host = args[0][0]
    elif event in {"socket.bind", "socket.connect", "socket.sendto", "socket.sendmsg"}:
        address = args[1]
        if not isinstance(address, tuple):
            return  # Local socket pair.
        host = address[0]
    else:
        return
    if not _local(host):
        raise PermissionError("Disposable gateway requires a loopback address")


def main() -> None:
    if not sys.flags.isolated or os.environ.get("LLMPROXY_EPHEMERAL") != "1":
        raise SystemExit("Use the disposable test launcher")
    sys.addaudithook(_check_destination)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if sys.argv[1:] == ["bootstrap"]:
        runpy.run_module("app.auth.bootstrap", run_name="__main__")
        return
    if len(sys.argv) != 5 or sys.argv[1:4] != ["serve", "--host", "127.0.0.1"]:
        raise SystemExit("Invalid disposable test command")
    import httpx
    import uvicorn

    from app.integration import chat

    # The packaged service uses a fixed internal port. In this test process the
    # management request must go back to this particular disposable gateway.
    port = int(sys.argv[4])

    async def local_messages(*, timeout, json, headers):
        async with httpx.AsyncClient(
            timeout=timeout, trust_env=False, follow_redirects=False
        ) as client:
            return await client.post(
                f"http://127.0.0.1:{port}/v1/messages", json=json, headers=headers
            )

    chat.post_internal_messages = local_messages
    uvicorn.run("app.main:app", host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()

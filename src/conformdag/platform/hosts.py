"""Which ``Host`` headers the platform server answers."""

from __future__ import annotations

import re
from collections.abc import Collection
from ipaddress import IPv4Address, IPv6Address

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

ALLOWED_HOSTS_VARIABLE = "CONFORMDAG_PLATFORM_ALLOWED_HOSTS"

_NAME = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?"
_HEADER = re.compile(rf"(?:\[(?P<ipv6>[0-9A-Fa-f:.]+)\]|(?P<name>{_NAME}))(?::[0-9]+)?")
_REFUSAL = f"host not allowed; add the name used to reach this server to {ALLOWED_HOSTS_VARIABLE}"


def _comparable(name: str) -> str:
    return name.lower().removesuffix(".")


def _is_address(address_type: type[IPv4Address | IPv6Address], text: str) -> bool:
    try:
        address_type(text)
    except ValueError:
        return False
    return True


def parse_allowed_host(entry: str) -> str:
    """Return one configured host name in the form that request hosts are compared in."""
    if re.fullmatch(_NAME, entry) is None:
        raise ValueError(
            f"invalid allowed host {entry!r}: give a host name without scheme, port, path or wildcard"
            " (IP addresses are always allowed)"
        )
    return _comparable(entry)


def is_allowed_host(header: str | None, allowed_hosts: Collection[str]) -> bool:
    """Return whether a request with this ``Host`` header is answered.

    IP addresses, ``localhost`` names and requests without the header always are. ``allowed_hosts``
    holds the other names, as ``parse_allowed_host`` returns them.
    """
    if header is None:
        return True
    match = _HEADER.fullmatch(header)
    if match is None:
        return False
    if match["ipv6"] is not None:
        return _is_address(IPv6Address, match["ipv6"])
    name = _comparable(match["name"])
    return name == "localhost" or name.endswith(".localhost") or name in allowed_hosts or _is_address(IPv4Address, name)


class HostCheckMiddleware:
    """Refuse a request or handshake whose ``Host`` header is not allowed."""

    def __init__(self, app: ASGIApp, allowed_hosts: Collection[str]) -> None:
        self.app = app
        self.allowed_hosts = frozenset(allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            # Repeated headers join into a value that does not parse, so they are refused.
            values = Headers(scope=scope).getlist("host")
            if not is_allowed_host(", ".join(values) if values else None, self.allowed_hosts):
                refusal = (
                    WebSocketClose(code=1008)
                    if scope["type"] == "websocket"
                    else JSONResponse({"detail": _REFUSAL}, status_code=400)
                )
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)

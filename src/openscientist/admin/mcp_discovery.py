"""Bounded, anonymous MCP metadata discovery from the admin web service."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from openscientist.admin_settings import current_admin_settings

_TIMEOUT = 12.0
_MAX_BYTES = 2 * 1024 * 1024
_MAX_PAGES = 32
_MAX_TOOLS = 1024
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


@dataclass(frozen=True)
class Inventory:
    status: str
    identity: str = ""
    tools: tuple[str, ...] = ()


class ProbeError(ValueError):
    pass


async def _public_addresses(url: httpx.URL) -> tuple[str, ...]:
    if url.scheme not in ("http", "https") or not url.host or url.userinfo or url.fragment:
        raise ProbeError("Destination blocked")
    records = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host.decode("ascii"),
        url.port or (443 if url.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    )
    addresses = [ipaddress.ip_address(item[4][0]) for item in records]
    for address in addresses:
        if not address.is_global or address.is_multicast:
            raise ProbeError("Destination blocked")
        if isinstance(address, ipaddress.IPv6Address) and (
            address not in ipaddress.IPv6Network("2000::/3") or address.sixtofour or address.teredo
        ):
            raise ProbeError("Destination blocked")
    if not addresses:
        raise ProbeError("Connection failed")
    return tuple(dict.fromkeys(str(address) for address in addresses))


class _BudgetedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, probe: _ProbeTransport):
        self.stream = stream
        self.probe = probe

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self.stream:
            self.probe.remaining -= len(chunk)
            if self.probe.remaining < 0:
                self.probe.failure = "Discovery limit exceeded"
                raise ProbeError(self.probe.failure)
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


class _ProbeTransport(httpx.AsyncHTTPTransport):
    """Keep the registered HTTP Host and TLS identity while dialing the checked IP."""

    def __init__(self, endpoint: httpx.URL, address: str):
        super().__init__(trust_env=False)
        self.endpoint = endpoint
        self.address = address
        self.remaining = _MAX_BYTES
        self.failure = ""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url != self.endpoint:
            self.failure = "Destination blocked"
            raise ProbeError(self.failure)
        request = httpx.Request(
            request.method,
            request.url.copy_with(host=self.address),
            headers=request.headers,
            stream=request.stream,
            extensions=dict(request.extensions),
        )
        request.extensions["sni_hostname"] = self.endpoint.raw_host.decode("ascii")
        request.headers.pop("cookie", None)
        try:
            response = await super().handle_async_request(request)
        except httpx.TimeoutException:
            self.failure = "Timed out"
            raise
        except httpx.NetworkError:
            self.failure = "Connection failed"
            raise
        if response.is_redirect:
            self.failure = "Redirect refused"
        elif response.status_code in (401, 403) and request.method == "POST":
            self.failure = "Authentication required"
        elif response.headers.get("content-encoding", "identity").lower() != "identity":
            self.failure = "Unsupported response encoding"
        if self.failure:
            await response.aclose()
            raise ProbeError(self.failure)
        assert isinstance(response.stream, httpx.AsyncByteStream)
        response.stream = _BudgetedStream(response.stream, self)
        return response


async def _inventory_at(endpoint: httpx.URL, address: str, timeout: float = _TIMEOUT) -> Inventory:
    transport = _ProbeTransport(endpoint, address)
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=transport,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
                headers={"Accept-Encoding": "identity"},
            ) as client,
            streamable_http_client(str(endpoint), http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            server = await session.initialize()
            identity = f"{server.serverInfo.name} {server.serverInfo.version}".strip()[:256]
            names: set[str] = set()
            cursors: set[str] = set()
            cursor: str | None = None
            if server.capabilities.tools is None:
                return Inventory("Connected", identity)
            for _page in range(_MAX_PAGES):
                page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
                for tool in page.tools:
                    if not _TOOL_NAME.fullmatch(tool.name) or tool.name in names:
                        return Inventory("Invalid MCP response")
                    names.add(tool.name)
                    if len(names) > _MAX_TOOLS:
                        return Inventory("Discovery limit exceeded")
                cursor = page.nextCursor
                if cursor is None:
                    return Inventory("Connected", identity, tuple(sorted(names)))
                if cursor in cursors:
                    return Inventory("Invalid MCP response")
                cursors.add(cursor)
            return Inventory("Discovery limit exceeded")
    except TimeoutError:
        return Inventory(transport.failure or "Timed out")
    except Exception:
        # The MCP SDK can wrap transport exceptions in nested task-group errors.
        return Inventory(transport.failure or "Invalid MCP response")


async def discover_tools(url: str) -> Inventory:
    if (await current_admin_settings()).airgapped:
        return Inventory("Blocked by air-gap policy")
    endpoint = httpx.URL(url)
    deadline = asyncio.get_running_loop().time() + _TIMEOUT
    try:
        async with asyncio.timeout_at(deadline):
            addresses = await _public_addresses(endpoint)
        for address in addresses:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return Inventory("Timed out")
            result = await _inventory_at(endpoint, address, remaining)
            if result.status != "Connection failed":
                return result
        return Inventory("Connection failed")
    except TimeoutError:
        return Inventory("Timed out")
    except ProbeError as exc:
        return Inventory(str(exc))
    except OSError:
        return Inventory("Connection failed")

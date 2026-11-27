"""Real Streamable HTTP exchanges over a local socket. The production resolver rejects loopback."""

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from openscientist.admin.mcp_discovery import (
    Inventory,
    ProbeError,
    _inventory_at,
    _public_addresses,
)


@pytest.fixture
def mcp_endpoint() -> Iterator[tuple[str, list[str]]]:
    methods: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request["method"]
            methods.append(method)
            assert self.headers["Host"].startswith("catalog.invalid:")
            if self.path == "/auth":
                self.send_error(401)
                return
            if self.path == "/oversize":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b" " * (2 * 1024 * 1024 + 1))
                return
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/other")
                self.end_headers()
                return
            if self.path == "/slow":
                time.sleep(1)
                return
            if method == "initialize":
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "Fixture", "version": "1.2"},
                }
            elif method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            elif method == "tools/list":
                result = {"tools": []}
                if self.path != "/empty":
                    first = not request.get("params", {}).get("cursor")
                    result["tools"] = [
                        {
                            "name": "inventory" if first else "summary",
                            "inputSchema": {"type": "object"},
                        }
                    ]
                    if first or self.path == "/cycle":
                        result["nextCursor"] = "page2"
            else:
                self.send_error(400)
                return
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            sse = self.path == "/sse"
            if sse:
                body = b"event: message\ndata: " + body + b"\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://catalog.invalid:{server.server_port}", methods
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["pages", "sse", "empty"])
async def test_lists_every_page_without_invoking_tools(
    mcp_endpoint: tuple[str, list[str]], path: str
) -> None:
    base, methods = mcp_endpoint
    result = await _inventory_at(httpx.URL(f"{base}/{path}"), "127.0.0.1", 2)
    names = () if path == "empty" else ("inventory", "summary")
    assert result == Inventory("Connected", "Fixture 1.2", names)
    assert methods == ["initialize", "notifications/initialized", "tools/list"] + (
        [] if not names else ["tools/list"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("auth", "Authentication required"),
        ("slow", "Timed out"),
        ("redirect", "Redirect refused"),
        ("cycle", "Invalid MCP response"),
        ("oversize", "Discovery limit exceeded"),
    ],
)
async def test_reports_distinct_failures(
    mcp_endpoint: tuple[str, list[str]], path: str, expected: str
) -> None:
    base, _ = mcp_endpoint
    assert await _inventory_at(
        httpx.URL(f"{base}/{path}"), "127.0.0.1", 0.4 if path == "slow" else 2
    ) == Inventory(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.1", "169.254.1.1", "100.64.0.1", "[::1]", "224.0.0.1"]
)
async def test_job_restricted_destinations_are_refused(address: str) -> None:
    with pytest.raises(ProbeError, match="Destination blocked"):
        await _public_addresses(httpx.URL(f"http://{address}/mcp"))


@pytest.mark.asyncio
async def test_airgap_blocks_discovery_before_contacting_the_endpoint(
    web_login: None, monkeypatch: pytest.MonkeyPatch, mcp_endpoint: tuple[str, list[str]]
) -> None:
    from openscientist.admin.mcp_discovery import discover_tools
    from openscientist.settings import clear_settings_cache

    base, methods = mcp_endpoint
    monkeypatch.setenv("OPENSCIENTIST_AIRGAPPED", "true")
    clear_settings_cache()
    try:
        assert await discover_tools(base) == Inventory("Blocked by air-gap policy")
        assert methods == []
    finally:
        clear_settings_cache()

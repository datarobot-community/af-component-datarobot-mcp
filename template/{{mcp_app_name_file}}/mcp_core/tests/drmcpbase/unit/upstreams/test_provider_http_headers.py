# Copyright 2026 DataRobot, Inc. and its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The caller's credentials never reach an upstream, checked over real MCP-over-HTTP.

Both hops are HTTP (ASGI transports, no sockets): FastMCP forwards inbound headers from the
real HTTP request, so a test that patches the provider's own header reader can't see a leak.
"""

from typing import Any

import httpx2
import pytest
from fastmcp import Client
from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamProvider
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamSpec

CALLER_HEADERS = {
    "authorization": "Bearer CALLER-BEARER",
    "x-datarobot-api-key": "CALLER-API-KEY",
    "x-datarobot-api-token": "CALLER-API-TOKEN",
    "x-datarobot-external-access-token": "CALLER-IDP-TOKEN",
    "x-datarobot-authorization": "Bearer CALLER-GENAI",
    "cookie": "session=CALLER-SESSION",
}


async def _headers_the_upstream_sees(outbound_auth: str) -> list[dict[str, str]]:
    seen: list[dict[str, str]] = []
    upstream = FastMCP("upstream")

    @upstream.tool
    def ping() -> str:
        return "pong"

    upstream_app = upstream.http_app(path="/mcp")

    class Record(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            seen.append({name.lower(): value for name, value in request.headers.items()})
            return await call_next(request)

    upstream_app.add_middleware(Record)

    spec: dict[str, Any] = {
        "id": "docs",
        "kind": "remote_mcp",
        "target": "https://docs.example.com/mcp",
        "namespace": "docs",
        "outbound_auth": outbound_auth,
        "tool_snapshot": [{"name": "ping"}],
    }
    environ = {}
    if outbound_auth == "static":
        spec["credential_env"] = "TEAM_KEY"
        environ = {"TEAM_KEY": "TEAM-SECRET"}
    provider = UpstreamProvider(
        [UpstreamSpec.model_validate(spec)],
        transport_factory=lambda _spec: httpx2.ASGITransport(app=upstream_app),
        environ=environ,
    )
    proxy = FastMCP("proxy")
    proxy.add_provider(provider)
    proxy_app = proxy.http_app(path="/mcp", stateless_http=True)

    def client_factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.pop("follow_redirects", None)
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=proxy_app), **kwargs)

    async with (
        upstream_app.router.lifespan_context(upstream_app),
        proxy_app.router.lifespan_context(proxy_app),
    ):
        transport = StreamableHttpTransport(
            "http://proxy.local/mcp", headers=CALLER_HEADERS, httpx_client_factory=client_factory
        )
        async with Client(transport) as client:
            result = await client.call_tool("docs__ping", {}, raise_on_error=False)
    assert not result.is_error, result.content
    assert seen, "the upstream was never called"
    return seen


@pytest.mark.parametrize("outbound_auth", ["none", "static"])
async def test_no_caller_credential_reaches_the_upstream(outbound_auth: str) -> None:
    seen = await _headers_the_upstream_sees(outbound_auth)

    leaked = {
        name: value for headers in seen for name, value in headers.items() if "CALLER" in value
    }
    assert leaked == {}


async def test_a_static_credential_is_what_the_upstream_gets() -> None:
    seen = await _headers_the_upstream_sees("static")

    assert {headers.get("authorization") for headers in seen} == {"Bearer TEAM-SECRET"}


async def test_without_outbound_auth_the_upstream_gets_no_authorization() -> None:
    seen = await _headers_the_upstream_sees("none")

    assert {headers.get("authorization") for headers in seen} == {None}

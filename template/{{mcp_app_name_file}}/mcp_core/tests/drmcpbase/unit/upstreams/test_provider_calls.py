# Copyright 2026 DataRobot, Inc.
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

"""``UpstreamProvider`` calling real (in-process) MCP servers over HTTP."""

import time
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
import httpx2
import pytest
from fastmcp import Client
from fastmcp import Context
from fastmcp import FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.middleware import Middleware

from datarobot_genai_mcp.drmcpbase.upstreams import ProxyLoopGuard
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamPools
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamProvider
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamSpec
from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.token_broker import CachingTokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import MintedToken
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError
from datarobot_genai_mcp.drmcputils.token_broker import Principal
from datarobot_genai_mcp.drmcputils.token_broker import RoutingTokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import TokenTarget
from datarobot_genai_mcp.drmcputils.token_broker import use_principal

from .conftest import serve

INBOUND = {
    "authorization": "Bearer caller-hydra-token",
    "x-datarobot-api-key": "caller-api-key",
    "x-datarobot-external-access-token": "caller-okta-token",
    "x-datarobot-authorization": "Bearer caller-genai-key",
    "x-datarobot-mcp-tools": "everything",
    "cookie": "session=caller",
    "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
    "x-request-id": "req-42",
}
PROVIDER_HEADERS = "datarobot_genai_mcp.drmcpbase.upstreams.provider.get_http_headers"
GUARD_HEADERS = "datarobot_genai_mcp.drmcpbase.upstreams.loop_guard.get_http_headers"
PRINCIPAL = Principal(
    tenant_id="t-1", org_id="o-1", user_id="u-1", subject_token=None, source="api_key"
)


def upstream_server() -> FastMCP:
    mcp = FastMCP("docs")

    @mcp.tool
    def search(query: str, ctx: Context) -> dict[str, Any]:
        """Search the docs."""
        meta = ctx.request_context.meta if ctx.request_context else None
        # MCP SDK 2.x hands _meta over as a dict; 1.x as a model.
        dumped = (
            meta
            if isinstance(meta, dict)
            else (meta.model_dump(by_alias=True, exclude_none=True) if meta else {})
        )
        return {
            "query": query,
            "via": dumped.get("com.datarobot/via"),
            "deadline": dumped.get("com.datarobot/deadline"),
        }

    @mcp.tool
    def fail() -> str:
        """Fail every time."""
        raise ValueError("boom")

    return mcp


def docs_spec(**overrides: Any) -> UpstreamSpec:
    return UpstreamSpec.model_validate(
        {
            "id": "docs",
            "kind": "remote_mcp",
            "target": "https://docs.example.com/mcp",
            "namespace": "docs",
            "outbound_auth": "minted",
            "tool_snapshot": [
                {
                    "name": "search",
                    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
                },
                {"name": "fail"},
            ],
            **overrides,
        }
    )


class Broker:
    """Mints token-1, token-2, ... and records each request."""

    def __init__(self, refuse: Exception | None = None) -> None:
        self.calls: list[tuple[Principal, TokenTarget]] = []
        self.refuse = refuse

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        self.calls.append((principal, target))
        if self.refuse is not None:
            raise self.refuse
        return MintedToken.from_expires_in(f"token-{len(self.calls)}", 300)


class ActAs(Middleware):
    """Sets the request's principal, as a real server's auth middleware does."""

    def __init__(self, principal: Principal | None) -> None:
        self.principal = principal

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        with use_principal(self.principal):
            return await call_next(context)


def proxy_server(
    provider: UpstreamProvider,
    *,
    principal: Principal | None = PRINCIPAL,
    self_id: str = "team-mcp",
) -> FastMCP:
    mcp = FastMCP("proxy")
    mcp.add_middleware(ProxyLoopGuard(self_id=self_id))
    mcp.add_middleware(ActAs(principal))
    mcp.add_provider(provider)
    return mcp


@pytest.fixture
def inbound() -> Iterator[None]:
    with (
        patch(PROVIDER_HEADERS, return_value=dict(INBOUND)),
        patch(GUARD_HEADERS, return_value=dict(INBOUND)),
    ):
        yield


@pytest.mark.usefixtures("inbound")
class TestMinted:
    async def test_the_upstream_gets_a_minted_token_and_none_of_the_callers_headers(self) -> None:
        broker = Broker()
        async with serve(upstream_server(), accepted_tokens={"token-1"}) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=broker, transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                result = await client.call_tool("docs__search", {"query": "loops"})
        assert result.structured_content["query"] == "loops"  # type: ignore[index]
        assert set(up.authorizations) == {"Bearer token-1"}
        for seen in up.headers:
            leaked = {
                k for k in seen if k.startswith("x-datarobot-") and k != "x-datarobot-mcp-via"
            }
            assert not leaked, leaked
            assert "cookie" not in seen
            assert seen["x-datarobot-mcp-via"] == "team-mcp"
        assert {h.get("traceparent") for h in up.headers} == {INBOUND["traceparent"]}
        assert {h.get("x-request-id") for h in up.headers} == {"req-42"}
        principal, target = broker.calls[0]
        assert principal == PRINCIPAL
        assert target == TokenTarget.for_mcp_server(
            "https://docs.example.com/mcp", resource="https://docs.example.com/mcp"
        )

    async def test_the_chain_and_deadline_travel_in_meta(self) -> None:
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=Broker(), transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                before = datetime.now(UTC)
                result = await client.call_tool(
                    "docs__search", {"query": "x"}, meta={"com.datarobot/via": ["globalmcp/proxy"]}
                )
        body = result.structured_content
        assert body["via"] == ["globalmcp/proxy", "team-mcp"]  # type: ignore[index]
        deadline = proxy_chain.parse_deadline(body["deadline"])  # type: ignore[index]
        assert deadline is not None and before < deadline <= before + timedelta(seconds=61)
        assert up.headers[-1]["x-datarobot-mcp-via"] == "globalmcp/proxy,team-mcp"

    async def test_a_rejected_token_is_minted_again_once(self) -> None:
        inner = Broker()
        broker = CachingTokenBroker(inner)
        async with serve(upstream_server(), accepted_tokens={"token-2"}) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=broker, transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                result = await client.call_tool("docs__search", {"query": "x"})
                assert result.structured_content["query"] == "x"  # type: ignore[index]
                # Still valid and cached: the next call doesn't mint.
                await client.call_tool("docs__search", {"query": "y"})
        assert len(inner.calls) == 2
        assert up.authorizations[0] == "Bearer token-1"
        assert set(up.authorizations[1:]) == {"Bearer token-2"}

    async def test_a_token_rejected_twice_is_upstream_unavailable(self) -> None:
        async with serve(upstream_server(), accepted_tokens=set()) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=Broker(), transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                result = await client.call_tool(
                    "docs__search", {"query": "x"}, raise_on_error=False
                )
        assert result.is_error
        assert result.structured_content == {
            "error": "upstream_unavailable",
            "message": "docs could not complete the call (HTTP 401).",
            "upstream": "docs",
        }

    async def test_a_refused_mint_never_reaches_the_upstream(self) -> None:
        refusal = ConsentRequiredError(
            "connection_required", "https://app.example.com/c/1", provider="docs"
        )
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [docs_spec()],
                token_broker=Broker(refuse=refusal),
                transport_factory=lambda s: up.transport,
            )
            async with Client(proxy_server(provider)) as client:
                result = await client.call_tool(
                    "docs__search", {"query": "x"}, raise_on_error=False
                )
        assert up.headers == []
        body = result.structured_content
        assert body["error"] == "needs_connection"  # type: ignore[index]
        assert body["consentUrl"] == "https://app.example.com/c/1"  # type: ignore[index]
        assert body["reason"] == "connection_required"  # type: ignore[index]

    async def test_no_principal_means_no_token(self) -> None:
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=Broker(), transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider, principal=None)) as client:
                result = await client.call_tool(
                    "docs__search", {"query": "x"}, raise_on_error=False
                )
        assert up.headers == []
        assert result.structured_content["error"] == "not_granted"  # type: ignore[index]
        assert result.structured_content["reason"] == "no_principal"  # type: ignore[index]

    async def test_the_upstreams_own_tool_error_comes_back_as_is(self) -> None:
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=Broker(), transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                result = await client.call_tool("docs__fail", {}, raise_on_error=False)
        assert result.is_error
        assert "boom" in result.content[0].text  # type: ignore[union-attr]

    async def test_an_unreachable_upstream(self) -> None:
        def refuse(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("refused", request=request)

        provider = UpstreamProvider(
            [docs_spec()],
            token_broker=Broker(),
            transport_factory=lambda s: httpx2.MockTransport(refuse),
        )
        async with Client(proxy_server(provider)) as client:
            result = await client.call_tool("docs__search", {"query": "x"}, raise_on_error=False)
        assert result.structured_content["error"] == "upstream_unavailable"  # type: ignore[index]


@pytest.mark.usefixtures("inbound")
class TestRefusedBeforeCalling:
    async def call(
        self, meta: dict[str, Any], spec: UpstreamSpec | None = None
    ) -> tuple[Any, list[dict[str, str]]]:
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [spec or docs_spec()],
                token_broker=Broker(),
                transport_factory=lambda s: up.transport,
            )
            async with Client(proxy_server(provider, self_id="mcp-deployment/aaaa")) as client:
                result = await client.call_tool(
                    "docs__search", {"query": "x"}, meta=meta, raise_on_error=False
                )
        return result, up.headers

    async def test_an_upstream_already_on_the_path(self) -> None:
        result, seen = await self.call({"com.datarobot/via": ["https://docs.example.com/mcp"]})
        assert seen == []
        assert result.structured_content["error"] == "loop_detected"  # type: ignore[index]
        assert result.structured_content["path"] == [  # type: ignore[index]
            "https://docs.example.com/mcp",
            "mcp-deployment/aaaa",
            "https://docs.example.com/mcp",
        ]

    async def test_a_path_at_the_limit_goes_no_further(self) -> None:
        result, seen = await self.call({"com.datarobot/via": ["a", "b", "c"]})
        assert seen == []
        assert result.structured_content["error"] == "too_many_hops"  # type: ignore[index]

    async def test_an_expired_deadline_never_calls_out(self) -> None:
        soon = proxy_chain.format_deadline(datetime.now(UTC) + timedelta(milliseconds=300))
        async with serve(upstream_server()) as up:
            provider = UpstreamProvider(
                [docs_spec()], token_broker=Broker(), transport_factory=lambda s: up.transport
            )
            async with Client(proxy_server(provider)) as client:
                await anyio.sleep(0.4)
                result = await client.call_tool(
                    "docs__search",
                    {"query": "x"},
                    meta={"com.datarobot/deadline": soon},
                    raise_on_error=False,
                )
        assert up.headers == []
        assert result.structured_content["error"] == "deadline_exceeded"  # type: ignore[index]


class TestStaticAndLive:
    async def test_static_sends_the_team_credential(self) -> None:
        spec = docs_spec(outbound_auth="static", credential_env="DOCS_TOKEN", tool_snapshot=None)
        with patch(PROVIDER_HEADERS, return_value={}), patch(GUARD_HEADERS, return_value={}):
            async with serve(upstream_server(), accepted_tokens={"team-secret"}) as up:
                provider = UpstreamProvider(
                    [spec],
                    transport_factory=lambda s: up.transport,
                    environ={"DOCS_TOKEN": "team-secret"},
                )
                async with Client(proxy_server(provider, principal=None)) as client:
                    names = sorted(t.name for t in await client.list_tools())
                    requests_after_listing = len(up.headers)
                    await client.list_tools()
                    requests_after_second_listing = len(up.headers)
                    result = await client.call_tool("docs__search", {"query": "x"})
        assert names == ["docs__fail", "docs__search"]
        assert result.structured_content["query"] == "x"  # type: ignore[index]
        assert set(up.authorizations) == {"Bearer team-secret"}
        # The live listing is reused: listing again makes no new request.
        assert requests_after_second_listing == requests_after_listing

    def test_static_without_its_variable_fails_at_startup(self) -> None:
        spec = docs_spec(outbound_auth="static", credential_env="DOCS_TOKEN", tool_snapshot=None)
        with pytest.raises(ValueError, match="DOCS_TOKEN, which is not set"):
            UpstreamProvider([spec], environ={})

    async def test_an_upstream_that_cant_list_serves_nothing_for_now(self) -> None:
        def refuse(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("refused", request=request)

        spec = docs_spec(outbound_auth="none", tool_snapshot=None)
        with patch(PROVIDER_HEADERS, return_value={}), patch(GUARD_HEADERS, return_value={}):
            provider = UpstreamProvider(
                [spec], transport_factory=lambda s: httpx2.MockTransport(refuse)
            )
            async with Client(proxy_server(provider)) as client:
                assert await client.list_tools() == []


def http_client(url: str, transport: httpx2.AsyncBaseTransport) -> Client[Any]:
    """Build a FastMCP client that reaches an in-process server over HTTP."""

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.pop("follow_redirects", None)
        return httpx2.AsyncClient(transport=transport, follow_redirects=True, **kwargs)

    return Client(StreamableHttpTransport(url, httpx_client_factory=factory))


class TestLoopBetweenTwoServers:
    A_URL, B_URL = "https://a.example.com/mcp", "https://b.example.com/mcp"

    def servers(
        self, *, snapshots: bool
    ) -> tuple[FastMCP, FastMCP, dict[str, httpx2.AsyncBaseTransport]]:
        transports: dict[str, httpx2.AsyncBaseTransport] = {}

        def spec(name: str, url: str, tools: list[str]) -> UpstreamSpec:
            return UpstreamSpec.model_validate(
                {
                    "id": name,
                    "kind": "remote_mcp",
                    "target": url,
                    "namespace": name,
                    "outbound_auth": "none",
                    "tool_snapshot": [{"name": t} for t in tools] if snapshots else None,
                }
            )

        server_a = FastMCP("a")
        server_a.add_middleware(ProxyLoopGuard(self_id=self.A_URL))
        server_a.add_provider(
            UpstreamProvider(
                [spec("b", self.B_URL, ["a__ping"])], transport_factory=lambda s: transports["b"]
            )
        )

        @server_a.tool
        def ping() -> str:
            """Answer pong."""
            return "pong"

        server_b = FastMCP("b")
        server_b.add_middleware(ProxyLoopGuard(self_id=self.B_URL))
        server_b.add_provider(
            UpstreamProvider(
                [spec("a", self.A_URL, ["ping"])], transport_factory=lambda s: transports["a"]
            )
        )
        return server_a, server_b, transports

    async def test_a_calls_b_calls_a_fails_fast(self) -> None:
        """Two MCP servers that proxy each other: the second visit is refused."""
        server_a, server_b, transports = self.servers(snapshots=True)
        async with serve(server_a) as up_a, serve(server_b) as up_b:
            transports["a"], transports["b"] = up_a.transport, up_b.transport
            started = time.monotonic()
            async with http_client(self.A_URL, up_a.transport) as client:
                assert "b__a__ping" in {t.name for t in await client.list_tools()}
                result = await client.call_tool("b__a__ping", {}, raise_on_error=False)
            elapsed = time.monotonic() - started
        assert result.is_error
        assert result.structured_content["error"] == "loop_detected"  # type: ignore[index]
        assert result.structured_content["path"] == [self.A_URL, self.B_URL, self.A_URL]  # type: ignore[index]
        assert elapsed < 1.0

    async def test_without_snapshots_the_loop_is_cut_when_listing(self) -> None:
        """Listed live, A's tools never come back to A through B."""
        server_a, server_b, transports = self.servers(snapshots=False)
        async with serve(server_a) as up_a, serve(server_b) as up_b:
            transports["a"], transports["b"] = up_a.transport, up_b.transport
            async with http_client(self.A_URL, up_a.transport) as client:
                names = {t.name for t in await client.list_tools()}
        assert names == {"ping"}


STDIO_SERVER = """
from fastmcp import FastMCP

mcp = FastMCP("child")


@mcp.tool
def hello(name: str) -> str:
    return f"hello {name}"


mcp.run()
"""


class TestStdioPackage:
    async def test_one_kept_alive_child_and_a_clean_shutdown(self, tmp_path: Path) -> None:
        """FastMCP 3.4.6 closes provider lifespans in a shielded cancel scope; the child's
        session lives in its own task, so closing there works.
        """
        script = tmp_path / "child_server.py"
        script.write_text(STDIO_SERVER)
        spec = UpstreamSpec.model_validate(
            {
                "id": "child",
                "kind": "stdio_package",
                "target": "child-server",
                "namespace": "child",
                "outbound_auth": "none",
                # "python" is the server's own interpreter, which has fastmcp.
                "command": ["python", str(script)],
            }
        )
        provider = UpstreamProvider([spec])
        with patch(PROVIDER_HEADERS, return_value={}), patch(GUARD_HEADERS, return_value={}):
            async with Client(proxy_server(provider, principal=None)) as client:
                assert {t.name for t in await client.list_tools()} == {"child__hello"}
                first = await client.call_tool("child__hello", {"name": "a"})
                second = await client.call_tool("child__hello", {"name": "b"})
        assert (first.data, second.data) == ("hello a", "hello b")
        with anyio.CancelScope(shield=True):
            await provider.aclose()
        assert provider._stdio_clients == {}


class CountingTransport(httpx2.AsyncBaseTransport):
    """Wraps a transport and counts closes."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner, self.closed = inner, 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        self.closed += 1


@pytest.mark.usefixtures("inbound")
class TestSharedPools:
    async def test_providers_built_per_request_share_one_pool(self) -> None:
        async with serve(upstream_server()) as up:
            made: list[CountingTransport] = []

            def factory(spec: UpstreamSpec) -> httpx2.AsyncBaseTransport:
                made.append(CountingTransport(up.transport))
                return made[-1]

            pools = UpstreamPools(factory)
            for _ in range(3):  # one provider per "request", as /proxy/mcp builds them
                provider = UpstreamProvider([docs_spec()], token_broker=Broker(), pools=pools)
                async with Client(proxy_server(provider)) as client:
                    await client.call_tool("docs__search", {"query": "x"})
                await provider.aclose()  # a borrower never closes the shared pool
            assert len(made) == 1 and made[0].closed == 0
            await pools.aclose()
            assert made[0].closed == 1


class TestProviderTokens:
    def test_a_vendor_mcp_gets_a_token_for_its_provider(self) -> None:
        spec = docs_spec(provider="github", scopes=["repo"], tool_snapshot=[{"name": "search"}])
        provider = UpstreamProvider([spec], token_broker=Broker())
        assert provider.token_target(spec) == TokenTarget.for_provider("github", scopes=["repo"])

    def test_provider_is_for_minted_only(self) -> None:
        with pytest.raises(ValueError, match="minted sign-in only"):
            docs_spec(provider="github", outbound_auth="none")

    async def test_routing_by_target_kind(self) -> None:
        platform, connect = Broker(), Broker()
        router = RoutingTokenBroker(
            {"mcp_server": CachingTokenBroker(platform), "provider": connect}
        )
        await router.get_token(PRINCIPAL, TokenTarget.for_mcp_server("https://d.example.com/mcp"))
        await router.get_token(PRINCIPAL, TokenTarget.for_provider("github"))
        assert (len(platform.calls), len(connect.calls)) == (1, 1)
        router.invalidate(PRINCIPAL, TokenTarget.for_mcp_server("https://d.example.com/mcp"))
        await router.get_token(PRINCIPAL, TokenTarget.for_mcp_server("https://d.example.com/mcp"))
        assert len(platform.calls) == 2
        with pytest.raises(NotGrantedError) as exc:
            await RoutingTokenBroker({}).get_token(PRINCIPAL, TokenTarget.for_provider("github"))
        assert exc.value.code == "no_broker"

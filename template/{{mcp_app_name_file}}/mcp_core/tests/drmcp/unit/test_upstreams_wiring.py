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

"""``create_mcp_server(upstreams=, token_broker=)``: a team's server as a client."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from fastmcp import Client
from starlette.requests import Request

from datarobot_genai_mcp.drmcp.core import drtools_registry
from datarobot_genai_mcp.drmcp.core.auth.principal import PrincipalMiddleware
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP
from datarobot_genai_mcp.drmcp.core.mcp_instance import add_dr_tool
from datarobot_genai_mcp.drmcpbase.dynamic_tools.enums import DataRobotMCPToolCategory
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms import set_default_filter_headers
from datarobot_genai_mcp.drmcpbase.upstreams import ProxyLoopGuard
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamConfigError
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamSpec
from datarobot_genai_mcp.drmcpbase.upstreams.consent import TokenRefusalMiddleware
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import PublishedMetadata
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import PublishedUpstream
from datarobot_genai_mcp.drmcputils.auth import process_datarobot_token
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import StaticBroker
from datarobot_genai_mcp.drmcputils.token_broker import install_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import installed_token_broker

_SERVER = "datarobot_genai_mcp.drmcp.core.dr_mcp_server"
SELF = "6710f0c2a1b2c3d4e5f6aaaa"
OTHER = "6710f0c2a1b2c3d4e5f6bbbb"


@pytest.fixture(autouse=True)
def isolated() -> Iterator[None]:
    with (
        patch(f"{_SERVER}.MCPLogging"),
        patch.object(drtools_registry, "_static_account_flag_enabled", return_value=True),
    ):
        yield
    set_default_filter_headers({})
    install_token_broker(None)


def docs(**overrides: Any) -> UpstreamSpec:
    return UpstreamSpec.model_validate(
        {
            "id": "docs",
            "kind": "remote_mcp",
            "target": "https://docs.example.com/mcp",
            "namespace": "docs",
            "outbound_auth": "none",
            "tool_snapshot": [{"name": "search", "description": "Search the docs."}],
            **overrides,
        }
    )


def tool_names(server: DataRobotMCP) -> set[str]:
    return {t.name for t in asyncio.run(server.list_tools(run_middleware=False))}


def middleware_types(server: DataRobotMCP) -> list[type]:
    return [type(m) for m in server.middleware]


class TestWiring:
    def test_upstreams_are_served_with_the_guards(self) -> None:
        server = DataRobotMCP(name="client")
        DataRobotMCPServer(server, upstreams=[docs()])
        assert "docs__search" in tool_names(server)
        kinds = middleware_types(server)
        assert kinds.count(ProxyLoopGuard) == 1
        assert kinds.count(TokenRefusalMiddleware) == 1
        assert PrincipalMiddleware not in kinds
        assert installed_token_broker() is None

    def test_a_broker_is_installed_and_the_principal_set(self) -> None:
        broker = StaticBroker("x")
        server = DataRobotMCP(name="client")
        DataRobotMCPServer(server, token_broker=broker)
        assert installed_token_broker() is broker
        assert middleware_types(server).count(PrincipalMiddleware) == 1

    def test_building_twice_adds_each_middleware_once(self) -> None:
        server = DataRobotMCP(name="client")
        DataRobotMCPServer(server, token_broker=StaticBroker("x"))
        DataRobotMCPServer(server, token_broker=StaticBroker("y"))
        kinds = middleware_types(server)
        for kind in (ProxyLoopGuard, TokenRefusalMiddleware, PrincipalMiddleware):
            assert kinds.count(kind) == 1, kind

    def test_metadata_publishes_the_upstreams(self) -> None:
        server = DataRobotMCP(name="client")
        DataRobotMCPServer(server, upstreams=[docs()])
        route = next(
            r for r in server._additional_http_routes if getattr(r, "path", "") == "/metadata"
        )
        request = Request({"type": "http", "method": "GET", "path": "/metadata", "headers": []})
        body = json.loads(asyncio.run(route.endpoint(request)).body)
        assert body["upstreams"] == [
            {"id": "docs", "kind": "remote_mcp", "target": "https://docs.example.com/mcp"}
        ]
        search = next(t for t in body["tools"]["items"] if t["name"] == "docs__search")
        assert (search["toolCategory"], search["description"]) == (
            "PROXIED_MCP",
            "Search the docs.",
        )

    def test_a_clash_with_the_servers_own_tools_stops_startup(self) -> None:
        server = DataRobotMCP(name="client")

        @server.tool(name="docs__search")
        def mine() -> str:
            return "mine"

        with pytest.raises(UpstreamConfigError, match="docs__search"):
            DataRobotMCPServer(server, upstreams=[docs()])

    def test_a_minted_upstream_without_a_broker_stops_startup(self) -> None:
        with pytest.raises(UpstreamConfigError, match="no token broker"):
            DataRobotMCPServer(
                DataRobotMCP(name="client"), upstreams=[docs(outbound_auth="minted")]
            )


class TestConsentFromADrTool:
    async def test_a_refusal_in_a_dr_mcp_tool_becomes_needs_connection(self) -> None:
        server = DataRobotMCP(name="client")

        async def jira_search(query: str) -> str:
            """Search Jira."""
            raise ConsentRequiredError(
                "connection_required", "https://app.example.com/c/1/page/", provider="atlassian"
            )

        add_dr_tool(server, jira_search, DataRobotMCPToolCategory.USER_TOOL)
        DataRobotMCPServer(server)
        async with Client(server) as client:
            result = await client.call_tool("jira_search", {"query": "x"}, raise_on_error=False)
        assert result.is_error
        assert result.structured_content["error"] == "needs_connection"  # type: ignore[index]
        assert result.structured_content["consentUrl"] == "https://app.example.com/c/1/page/"  # type: ignore[index]


class TestStartupLoopCheck:
    def built(
        self, monkeypatch: pytest.MonkeyPatch, published: PublishedMetadata | None
    ) -> tuple[DataRobotMCPServer, AsyncMock]:
        monkeypatch.setenv("MLOPS_DEPLOYMENT_ID", SELF)
        spec = UpstreamSpec.model_validate(
            {
                "id": "analytics",
                "kind": "dr_mcp_deployment",
                "target": OTHER,
                "namespace": "analytics",
                "outbound_auth": "none",
            }
        )
        built = DataRobotMCPServer(DataRobotMCP(name="client"), upstreams=[spec])
        reader = AsyncMock(return_value=published)
        return built, reader

    def test_an_upstream_that_leads_back_stops_startup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        back = PublishedMetadata(
            tools=(),
            upstreams=(
                PublishedUpstream(id="me", kind=UpstreamKind.DR_MCP_DEPLOYMENT, target=SELF),
            ),
        )
        built, reader = self.built(monkeypatch, back)
        with (
            patch(f"{_SERVER}.read_published_metadata", reader),
            pytest.raises(UpstreamConfigError) as exc,
        ):
            asyncio.run(built._check_upstream_loops())
        assert f"mcp-deployment/{SELF} -> mcp-deployment/{OTHER} -> mcp-deployment/{SELF}" in str(
            exc.value
        )
        url = reader.call_args.args[0]
        assert url.endswith(f"/deployments/{OTHER}/directAccess/mcp")
        # The server reads with its own credential, never a caller's.
        own = process_datarobot_token()
        assert own is not None
        assert reader.call_args.kwargs["authorization"] == f"Bearer {own}"

    @pytest.mark.parametrize("published", [None, PublishedMetadata(tools=(), upstreams=())])
    def test_otherwise_it_starts(
        self, monkeypatch: pytest.MonkeyPatch, published: PublishedMetadata | None
    ) -> None:
        built, reader = self.built(monkeypatch, published)
        with patch(f"{_SERVER}.read_published_metadata", reader):
            asyncio.run(built._check_upstream_loops())

    def test_a_server_with_no_id_skips_the_walk(self, monkeypatch: pytest.MonkeyPatch) -> None:
        built, reader = self.built(monkeypatch, None)
        monkeypatch.delenv("MLOPS_DEPLOYMENT_ID")
        with patch(f"{_SERVER}.read_published_metadata", reader):
            asyncio.run(built._check_upstream_loops())
        reader.assert_not_called()

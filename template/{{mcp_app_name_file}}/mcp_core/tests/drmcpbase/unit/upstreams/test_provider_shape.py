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

"""Contract C-2: ``UpstreamProvider`` lists from snapshots and routes by namespace."""

from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from fastmcp import Client
from fastmcp import FastMCP

from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamConfigError
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamProvider
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamSpec
from datarobot_genai_mcp.drmcpbase.upstreams import deployment_mcp_url
from datarobot_genai_mcp.drmcputils.token_broker import StaticBroker

DEP = "6710f0c2a1b2c3d4e5f60718"


def docs(**overrides: Any) -> UpstreamSpec:
    return UpstreamSpec.model_validate(
        {
            "id": "docs",
            "kind": "remote_mcp",
            "target": "https://docs.example.com/mcp",
            "namespace": "docs",
            "outbound_auth": "none",
            "tool_snapshot": [
                {"name": "search", "description": "Search the docs.", "readOnly": True},
                {"name": "delete_page", "description": "Delete a page."},
            ],
            **overrides,
        }
    )


def analytics(**overrides: Any) -> UpstreamSpec:
    return UpstreamSpec.model_validate(
        {
            "id": "analytics",
            "kind": "dr_mcp_deployment",
            "target": DEP,
            "namespace": "analytics",
            "outbound_auth": "minted",
            "tool_snapshot": [{"name": "run_query"}],
            **overrides,
        }
    )


def provider(*specs: UpstreamSpec, **kwargs: Any) -> UpstreamProvider:
    kwargs.setdefault("environ", {"DATAROBOT_ENDPOINT": "https://app.example.com/api/v2"})
    return UpstreamProvider(list(specs), **kwargs)


class TestConfiguration:
    def test_minted_needs_a_broker(self) -> None:
        with pytest.raises(UpstreamConfigError, match="no token broker"):
            provider(analytics())
        assert provider(analytics(), token_broker=StaticBroker("x")).upstreams[0].id == "analytics"

    def test_deployment_needs_the_datarobot_endpoint(self) -> None:
        with pytest.raises(UpstreamConfigError, match="DATAROBOT_ENDPOINT"):
            provider(analytics(), token_broker=StaticBroker("x"), environ={})

    def test_refuses_itself(self) -> None:
        with pytest.raises(UpstreamConfigError, match="itself"):
            provider(analytics(), token_broker=StaticBroker("x"), self_node=f"mcp-deployment/{DEP}")

    def test_urls_and_published_upstreams(self) -> None:
        p = provider(docs(), analytics(), token_broker=StaticBroker("x"))
        assert (
            p.mcp_url(p.upstreams[1])
            == f"https://app.example.com/api/v2/deployments/{DEP}/directAccess/mcp"
        )
        assert (
            deployment_mcp_url("https://h/api/v2/", "d")
            == "https://h/api/v2/deployments/d/directAccess/mcp"
        )
        assert p.published_upstreams() == [
            {"id": "docs", "kind": "remote_mcp", "target": "https://docs.example.com/mcp"},
            {"id": "analytics", "kind": "dr_mcp_deployment", "target": DEP},
        ]

    def test_routing_is_by_namespace(self) -> None:
        p = provider(docs(), analytics(), token_broker=StaticBroker("x"))
        assert p.upstream_for_tool("docs__search").id == "docs"  # type: ignore[union-attr]
        assert p.upstream_for_tool("analytics__run_query").id == "analytics"  # type: ignore[union-attr]
        assert p.upstream_for_tool("search") is None
        assert p.upstream_for_tool("other__search") is None


class TestListing:
    async def test_lists_snapshots_without_any_network_call(self) -> None:
        server = FastMCP("t")
        server.add_provider(
            provider(docs(tools_deny=["delete_page"]), analytics(), token_broker=StaticBroker("x"))
        )
        with patch.object(httpx2.AsyncClient, "send", side_effect=AssertionError("no network")):
            async with Client(server) as client:
                tools = {t.name: t for t in await client.list_tools()}
        assert set(tools) == {"docs__search", "analytics__run_query"}
        search = tools["docs__search"]
        assert search.description == "Search the docs."
        assert search.annotations is not None and search.annotations.readOnlyHint is True
        assert search.meta is not None
        assert (search.meta["tool_category"], search.meta["upstream"]) == ("PROXIED_MCP", "docs")

    async def test_gate_header_hides_proxied_tools(self) -> None:
        server = FastMCP("t")
        server.add_provider(provider(docs()))
        with patch(
            "datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils.get_fast_mcp_http_headers",
            return_value={"x-datarobot-mcp-enable-proxy": "false"},
        ):
            async with Client(server) as client:
                assert await client.list_tools() == []

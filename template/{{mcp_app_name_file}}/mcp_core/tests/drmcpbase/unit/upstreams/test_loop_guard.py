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

"""Contract C-2: ``ProxyLoopGuard`` refuses loops, long chains and passed deadlines."""

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp import FastMCP

from datarobot_genai_mcp.drmcpbase.upstreams import ProxyLoopGuard
from datarobot_genai_mcp.drmcputils import proxy_chain

HEADERS = "datarobot_genai_mcp.drmcpbase.upstreams.loop_guard.get_http_headers"


@pytest.fixture
def server() -> FastMCP:
    mcp = FastMCP("guarded")
    mcp.add_middleware(ProxyLoopGuard(self_id="mcp-deployment/me", max_hops=3))

    @mcp.tool
    def outbound() -> dict[str, object]:
        """Report what this server would send on."""
        return {"headers": proxy_chain.outbound_headers(), "meta": proxy_chain.outbound_meta()}

    return mcp


@pytest.fixture
def no_headers() -> Iterator[None]:
    with patch(HEADERS, return_value={}):
        yield


@pytest.mark.usefixtures("no_headers")
class TestCall:
    async def test_an_ordinary_call_passes_and_extends_the_chain(self, server: FastMCP) -> None:
        async with Client(server) as client:
            result = await client.call_tool(
                "outbound", meta={"com.datarobot/via": ["globalmcp/proxy"]}
            )
        assert result.structured_content == {
            "headers": {"x-datarobot-mcp-via": "globalmcp/proxy,mcp-deployment/me"},
            "meta": {"com.datarobot/via": ["globalmcp/proxy", "mcp-deployment/me"]},
        }
        # Outside the request, nothing is left behind.
        assert proxy_chain.current_chain().via == ()

    async def test_own_id_in_meta_is_refused(self, server: FastMCP) -> None:
        async with Client(server) as client:
            result = await client.call_tool(
                "outbound",
                meta={"com.datarobot/via": ["mcp-deployment/me", "globalmcp/proxy"]},
                raise_on_error=False,
            )
        assert result.is_error
        assert result.structured_content == {
            "error": "loop_detected",
            "message": "This request already came through this server: "
            "mcp-deployment/me -> globalmcp/proxy -> mcp-deployment/me",
            "path": ["mcp-deployment/me", "globalmcp/proxy", "mcp-deployment/me"],
        }

    async def test_four_hops_are_refused(self, server: FastMCP) -> None:
        async with Client(server) as client:
            result = await client.call_tool(
                "outbound", meta={"com.datarobot/via": ["a", "b", "c", "d"]}, raise_on_error=False
            )
        assert result.is_error
        assert result.structured_content["error"] == "too_many_hops"  # type: ignore[index]

    async def test_a_passed_deadline_is_refused(self, server: FastMCP) -> None:
        past = proxy_chain.format_deadline(datetime.now(UTC) - timedelta(seconds=1))
        async with Client(server) as client:
            result = await client.call_tool(
                "outbound", meta={"com.datarobot/deadline": past}, raise_on_error=False
            )
        assert result.structured_content["error"] == "deadline_exceeded"  # type: ignore[index]


class TestHeader:
    async def test_the_header_counts_too(self, server: FastMCP) -> None:
        with patch(HEADERS, return_value={"x-datarobot-mcp-via": "x,mcp-deployment/me"}):
            async with Client(server) as client:
                result = await client.call_tool("outbound", raise_on_error=False)
        assert result.structured_content["error"] == "loop_detected"  # type: ignore[index]

    async def test_a_refused_listing_has_no_tools(self, server: FastMCP) -> None:
        with patch(HEADERS, return_value={"x-datarobot-mcp-via": "mcp-deployment/me"}):
            async with Client(server) as client:
                assert await client.list_tools() == []

    async def test_listing_passes_otherwise(self, server: FastMCP) -> None:
        with patch(HEADERS, return_value={}):
            async with Client(server) as client:
                assert [t.name for t in await client.list_tools()] == ["outbound"]

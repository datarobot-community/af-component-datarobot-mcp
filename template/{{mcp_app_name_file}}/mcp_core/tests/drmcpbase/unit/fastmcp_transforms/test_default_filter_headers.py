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

"""Server-level defaults for the x-datarobot-mcp-* filter headers; a request still wins."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastmcp import FastMCP

from datarobot_genai_mcp.drmcpbase.dynamic_tools.enums import DataRobotMCPToolCategory
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms import register_mcp_catalog_transform
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms import set_default_filter_headers
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import MCP_ENABLE_DYNAMIC_TOOLS_HEADER
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import MCP_MODE_HEADER
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import MCP_TOOLS_HEADER
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import MCPRequestMode
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import _request_context_cache
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import get_default_filter_headers
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import get_request_context
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import unfiltered_catalog_provider

_UTILS = "datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils"


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    set_default_filter_headers({})
    _request_context_cache.set(None)
    yield
    set_default_filter_headers({})
    _request_context_cache.set(None)


def _context(request_headers: dict[str, str]):  # type: ignore[no-untyped-def]
    _request_context_cache.set(None)
    with patch(f"{_UTILS}.get_fast_mcp_http_headers", return_value=request_headers):
        return get_request_context()


def test_no_defaults_change_nothing() -> None:
    ctx = _context({})

    assert ctx.mode is MCPRequestMode.TOOLS
    assert ctx.tool_allowlist is None


def test_defaults_apply_when_the_request_sends_none() -> None:
    # GIVEN a server configured with DATAROBOT_MCP_MODE=search, DATAROBOT_MCP_TOOLS=a,b
    set_default_filter_headers({MCP_MODE_HEADER: "search", MCP_TOOLS_HEADER: "a,b"})

    # WHEN a request (or a stdio call, which has no headers) arrives without filters
    ctx = _context({})

    # THEN the server's defaults are the filters
    assert ctx.mode is MCPRequestMode.SEARCH
    assert ctx.tool_allowlist is not None
    assert ctx.tool_allowlist.explicit == frozenset({"a", "b"})


def test_a_request_header_wins() -> None:
    set_default_filter_headers({MCP_MODE_HEADER: "search", MCP_TOOLS_HEADER: "a,b"})

    ctx = _context({MCP_MODE_HEADER: "tools", "X-DataRobot-MCP-Tools": "c"})

    assert ctx.mode is MCPRequestMode.TOOLS
    assert ctx.tool_allowlist is not None
    assert ctx.tool_allowlist.explicit == frozenset({"c"})


def test_a_gate_default_can_be_overridden_per_request() -> None:
    set_default_filter_headers({MCP_ENABLE_DYNAMIC_TOOLS_HEADER: "false"})

    assert DataRobotMCPToolCategory.USER_TOOL_DEPLOYMENT.name in _context({}).disabled_categories
    assert _context({MCP_ENABLE_DYNAMIC_TOOLS_HEADER: "true"}).disabled_categories == frozenset()


def test_blank_defaults_are_dropped_and_names_lower_cased() -> None:
    set_default_filter_headers({"X-DataRobot-MCP-Mode": "search", MCP_TOOLS_HEADER: "  "})

    assert get_default_filter_headers() == {MCP_MODE_HEADER: "search"}


@pytest.mark.asyncio
async def test_listing_follows_the_defaults_but_describe_routes_do_not() -> None:
    # GIVEN a server with three tools and a default allowlist of one
    mcp = FastMCP("defaults")
    for name in ("alpha", "beta", "gamma"):
        mcp.tool(name=name)(lambda: None)
    register_mcp_catalog_transform(mcp)
    set_default_filter_headers({MCP_TOOLS_HEADER: "alpha"})

    # WHEN tools are listed for a request without filter headers
    with patch(f"{_UTILS}.get_fast_mcp_http_headers", return_value={}):
        listed = [tool.name for tool in await mcp.list_tools()]
        _request_context_cache.set(None)
        described = [tool.name for tool in await unfiltered_catalog_provider(mcp)()]

    # THEN the listing is narrowed, while the server's own description is not
    assert listed == ["alpha"]
    assert sorted(described) == ["alpha", "beta", "gamma"]

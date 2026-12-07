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

"""An MCP server as a client of other MCP servers (plan 2, contract C-2)."""

from datarobot_genai_mcp.drmcpbase.upstreams.consent import TokenRefusalMiddleware
from datarobot_genai_mcp.drmcpbase.upstreams.loop_guard import ProxyLoopGuard
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import PublishedMetadata
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import PublishedUpstream
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import find_loop
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import metadata_url
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import read_published_metadata
from datarobot_genai_mcp.drmcpbase.upstreams.provider import UpstreamPools
from datarobot_genai_mcp.drmcpbase.upstreams.provider import UpstreamProvider
from datarobot_genai_mcp.drmcpbase.upstreams.provider import UpstreamTool
from datarobot_genai_mcp.drmcpbase.upstreams.provider import deployment_mcp_url
from datarobot_genai_mcp.drmcpbase.upstreams.results import tool_error_result
from datarobot_genai_mcp.drmcpbase.upstreams.spec import OutboundAuth
from datarobot_genai_mcp.drmcpbase.upstreams.spec import ToolSnapshotEntry
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamConfigError
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamSpec
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamTimeouts
from datarobot_genai_mcp.drmcpbase.upstreams.spec import load_upstreams
from datarobot_genai_mcp.drmcpbase.upstreams.spec import proxy_tool_name
from datarobot_genai_mcp.drmcpbase.upstreams.spec import validate_upstreams

__all__ = [
    "OutboundAuth",
    "ProxyLoopGuard",
    "PublishedMetadata",
    "PublishedUpstream",
    "TokenRefusalMiddleware",
    "ToolSnapshotEntry",
    "UpstreamConfigError",
    "UpstreamKind",
    "UpstreamPools",
    "UpstreamProvider",
    "UpstreamSpec",
    "UpstreamTimeouts",
    "UpstreamTool",
    "deployment_mcp_url",
    "find_loop",
    "load_upstreams",
    "metadata_url",
    "proxy_tool_name",
    "read_published_metadata",
    "tool_error_result",
    "validate_upstreams",
]

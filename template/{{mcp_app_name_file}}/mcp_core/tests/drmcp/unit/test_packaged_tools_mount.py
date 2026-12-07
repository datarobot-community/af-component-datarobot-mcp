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

"""A team's server serving DataRobot's packaged tools, mounted in-process."""

import base64
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import responses
from fastmcp import Client
from fastmcp.exceptions import ToolError

from datarobot_genai_mcp.drmcp import DatarobotPackagedTools
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP
from datarobot_genai_mcp.drmcp.core.mcp_instance import add_dr_tool
from datarobot_genai_mcp.drmcp.packaged_server import run_sync
from datarobot_genai_mcp.drmcpbase.dynamic_tools.enums import DataRobotMCPToolCategory
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms import set_default_filter_headers
from datarobot_genai_mcp.drmcputils.credentials import AuthResolutionStrategy
from datarobot_genai_mcp.drmcputils.credentials import DataRobotCredentials
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials

_SERVER = "datarobot_genai_mcp.drmcp.core.dr_mcp_server"
ENDPOINT = "https://dr.example/api/v2"
KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"


def _jwt() -> str:
    def segment(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{segment({'alg': 'RS256'})}.{segment({'sub': '00u1'})}.c2ln"


OKTA = _jwt()


@pytest.fixture(autouse=True)
def keep_pytest_log_capture() -> Iterator[None]:
    """MCPLogging replaces the root handlers, which would drop pytest's capture handler."""
    with patch(f"{_SERVER}.MCPLogging"):
        yield
    set_default_filter_headers({})


def _team_server(*tool_names: str) -> DataRobotMCP:
    """Build a team's server with its own tools, named as given."""
    server = DataRobotMCP(name="team")
    for name in tool_names:

        async def team_tool() -> str:
            return "team"

        add_dr_tool(server, team_tool, DataRobotMCPToolCategory.USER_TOOL, name=name)
    return server


def _names(server: DataRobotMCP) -> set[str]:
    return {tool.name for tool in run_sync(server.list_tools())}


def _call(server: DataRobotMCP, name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool the way an MCP client does, through a session (in memory)."""

    async def call() -> Any:
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return run_sync(call())


class TestMount:
    def test_serves_the_team_tools_and_the_packaged_ones(self) -> None:
        # GIVEN a team server with one tool of its own
        server = _team_server("summarise_tickets")

        # WHEN it serves DataRobot's use-case tools too
        DataRobotMCPServer(
            server,
            transport="stdio",
            packaged_tools=DatarobotPackagedTools(tools="dr_use_cases"),
        )

        # THEN both are listed, under their own names, the packaged ones as built-ins
        tools = {tool.name: tool for tool in run_sync(server.list_tools())}
        assert set(tools) == {
            "summarise_tickets",
            "datarobot_usecases_list",
            "usecases_list_assets",
        }
        assert tools["datarobot_usecases_list"].meta["tool_category"] == "BUILT_IN_TOOL"
        assert tools["summarise_tickets"].meta["tool_category"] == "USER_TOOL"

    def test_a_name_clash_stops_startup_naming_the_tool(self) -> None:
        server = _team_server("datarobot_usecases_list")

        with pytest.raises(ValueError, match="datarobot_usecases_list.*namespace"):
            DataRobotMCPServer(
                server,
                transport="stdio",
                packaged_tools=DatarobotPackagedTools(tools="dr_use_cases"),
            )

    def test_a_namespace_resolves_the_clash(self) -> None:
        server = _team_server("datarobot_usecases_list")

        DataRobotMCPServer(
            server,
            transport="stdio",
            packaged_tools=DatarobotPackagedTools(tools="dr_use_cases", namespace="dr"),
        )

        assert _names(server) == {
            "datarobot_usecases_list",
            "dr_datarobot_usecases_list",
            "dr_usecases_list_assets",
        }


class TestFiltersRunOnceInTheParent:
    def test_the_allowlist_covers_team_and_packaged_tools(self) -> None:
        # GIVEN DATAROBOT_MCP_TOOLS=dr_use_cases on a team server serving every packaged tool
        server = _team_server("summarise_tickets")
        with patch(f"{_SERVER}.get_config") as get_config:
            get_config.return_value.app_log_level = "INFO"
            get_config.return_value.datarobot_mcp_mode = None
            get_config.return_value.datarobot_mcp_tools = "dr_use_cases"
            get_config.return_value.datarobot_mcp_enable_dynamic_tools = None
            DataRobotMCPServer(server, transport="stdio", packaged_tools=DatarobotPackagedTools())

        # THEN only the two use-case tools are listed, and any other tool can't be called
        assert _names(server) == {"datarobot_usecases_list", "usecases_list_assets"}
        with pytest.raises(ToolError, match="vdb_get"):
            _call(server, "vdb_get", {"deployment_id": "x"})

    def test_search_mode_hides_the_packaged_tools_behind_one_search(self) -> None:
        server = _team_server("summarise_tickets")
        with patch(f"{_SERVER}.get_config") as get_config:
            get_config.return_value.app_log_level = "INFO"
            get_config.return_value.datarobot_mcp_mode = "search"
            get_config.return_value.datarobot_mcp_tools = None
            get_config.return_value.datarobot_mcp_enable_dynamic_tools = None
            DataRobotMCPServer(server, transport="stdio", packaged_tools=DatarobotPackagedTools())

        # One search pair for everything: the mounted server adds no search of its own
        names = _names(server)
        assert names == {"tool_search", "call_tool"}


def test_each_caller_reaches_datarobot_with_their_own_credential() -> None:
    """Two callers in a row, an API key and an Okta token, through the same mounted tool."""
    # GIVEN a team server serving the use-case tools, with the http strategy
    server = _team_server()
    DataRobotMCPServer(
        server, transport="stdio", packaged_tools=DatarobotPackagedTools(tools="dr_use_cases")
    )
    credentials = ToolsAuthCredentials(
        _env_file=None,
        auth_resolution_strategy=AuthResolutionStrategy.HTTP,
        datarobot=DataRobotCredentials(_env_file=None, datarobot_endpoint=ENDPOINT),
    )
    callers = [{"x-datarobot-api-key": KEY}, {"x-datarobot-external-access-token": OKTA}]

    with (
        responses.RequestsMock() as api,
        patch("datarobot_genai_mcp.drmcputils.auth.get_credentials", return_value=credentials),
        patch(
            "datarobot_genai_mcp.drmcputils.clients.datarobot.get_credentials",
            return_value=credentials,
        ),
    ):
        api.add(responses.GET, f"{ENDPOINT}/version/", json={"versionString": "2.99"})
        api.add(responses.GET, f"{ENDPOINT}/useCases/", json={"data": []})

        # WHEN each caller calls the mounted tool; the parent's middleware reads their headers
        for headers in callers:
            with patch(
                "datarobot_genai_mcp.drmcpbase.middleware.get_http_headers", return_value=headers
            ):
                _call(server, "datarobot_usecases_list", {})

        sent = [
            call.request.headers["Authorization"]
            for call in api.calls
            if "/useCases/" in call.request.url
        ]

    # THEN DataRobot saw each caller's own credential, with the scheme it accepts
    assert sent == [f"Bearer {KEY}", f"Bearer {OKTA}"]

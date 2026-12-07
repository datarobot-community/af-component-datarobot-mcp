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

"""create_mcp_server switches: names, defaults, and what each one does."""

import asyncio
import inspect
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from fastmcp import FastMCP

from datarobot_genai_mcp.drmcp import DatarobotPackagedTools
from datarobot_genai_mcp.drmcp import create_mcp_server
from datarobot_genai_mcp.drmcp.core import drtools_registry
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP
from datarobot_genai_mcp.drmcp.core.tool_config import ToolType
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms import set_default_filter_headers
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import get_default_filter_headers

_SERVER = "datarobot_genai_mcp.drmcp.core.dr_mcp_server"

SWITCH_DEFAULTS: dict[str, Any] = {
    "native_tool_types": None,
    "enable_dynamic_tools": True,
    "enable_dynamic_prompts": True,
    "enable_lineage_sync": True,
    "packaged_tools": None,
    # plan 2, contract C-2
    "upstreams": None,
    "token_broker": None,
    # the project's own HTTP middleware
    "http_middleware": None,
}


@pytest.fixture(autouse=True)
def keep_pytest_log_capture() -> Iterator[None]:
    """MCPLogging replaces the root handlers, which would drop pytest's capture handler."""
    with patch(f"{_SERVER}.MCPLogging"):
        yield
    set_default_filter_headers({})


@pytest.fixture(autouse=True)
def no_feature_flag_calls() -> Iterator[None]:
    with patch.object(drtools_registry, "_static_account_flag_enabled", return_value=True):
        yield


@pytest.fixture
def mock_mcp() -> MagicMock:
    mock = MagicMock(spec=FastMCP)
    mock.experimental_capabilities = {}
    mock.list_tools = AsyncMock(return_value=[])
    mock.list_prompts = AsyncMock(return_value=[])
    mock.list_resources = AsyncMock(return_value=[])
    mock._mcp_server = MagicMock()
    return mock


def _tool_names(server: FastMCP) -> set[str]:
    return {tool.name for tool in asyncio.run(server.list_tools(run_middleware=False))}


def _route_paths(server: FastMCP) -> set[str]:
    return {getattr(route, "path", "") for route in server._additional_http_routes}


class TestSignature:
    @pytest.mark.parametrize("factory", [create_mcp_server, DataRobotMCPServer.__init__])
    def test_switches_are_keyword_only_with_todays_defaults(self, factory: Any) -> None:
        parameters = inspect.signature(factory).parameters

        for name, default in SWITCH_DEFAULTS.items():
            assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, name
            assert parameters[name].default == default, name

    def test_existing_arguments_keep_their_positions(self) -> None:
        names = list(inspect.signature(create_mcp_server).parameters)

        assert names[:6] == [
            "config_factory",
            "credentials_factory",
            "lifecycle",
            "additional_module_paths",
            "transport",
            "load_native_mcp_tools",
        ]

    def test_create_mcp_server_passes_every_switch_through(self) -> None:
        switches = {
            "native_tool_types": ["predictive"],
            "enable_dynamic_tools": False,
            "enable_dynamic_prompts": False,
            "enable_lineage_sync": False,
            "packaged_tools": DatarobotPackagedTools(tools="dr_predictive"),
        }

        with patch(f"{_SERVER}.DataRobotMCPServer") as server_class:
            create_mcp_server(transport="stdio", **switches)

        kwargs = server_class.call_args.kwargs
        assert {name: kwargs[name] for name in switches} == switches

    def test_newer_arguments_follow_the_older_ones(self) -> None:
        names = list(inspect.signature(create_mcp_server).parameters)

        assert names[-4:] == ["packaged_tools", "upstreams", "token_broker", "http_middleware"]


class TestNativeToolTypes:
    def test_loads_exactly_those_families(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # GIVEN connector flags switched on, which native_tool_types must ignore
        monkeypatch.setenv("ENABLE_TAVILY_TOOLS", "true")
        server = DataRobotMCP(name="switches")

        # WHEN the server is asked for exactly the use-case family
        built = DataRobotMCPServer(
            server, transport="stdio", load_native_mcp_tools=True, native_tool_types=["use_case"]
        )

        # THEN it serves those tools and nothing else
        assert _tool_names(server) == {"datarobot_usecases_list", "usecases_list_assets"}
        assert built._loaded_tool_types == [ToolType.USE_CASE]

    def test_an_empty_list_loads_nothing(self) -> None:
        server = DataRobotMCP(name="switches")

        DataRobotMCPServer(
            server, transport="stdio", load_native_mcp_tools=True, native_tool_types=[]
        )

        assert _tool_names(server) == set()

    def test_a_family_that_cant_load_raises(self) -> None:
        with patch.object(
            drtools_registry.importlib, "import_module", side_effect=ImportError("polars")
        ):
            with pytest.raises(ImportError, match=r"datarobot-genai-mcp\[drmcp-builtin\]"):
                DataRobotMCPServer(
                    DataRobotMCP(name="switches"),
                    transport="stdio",
                    native_tool_types=["predictive"],
                )

    @pytest.mark.parametrize(
        ("value", "error", "match"),
        [
            ("predictive", TypeError, "list of tool family names"),
            (["predictive", "nope"], ValueError, "Unknown tool family 'nope'"),
            (["code_execution"], ValueError, "has no tools to load"),
        ],
    )
    def test_bad_values_are_rejected(
        self, mock_mcp: MagicMock, value: Any, error: type[Exception], match: str
    ) -> None:
        with pytest.raises(error, match=match):
            DataRobotMCPServer(mock_mcp, transport="stdio", native_tool_types=value)


class TestDynamicSwitches:
    def test_off_switches_drop_their_routes(self) -> None:
        # GIVEN a server built with both dynamic switches off
        server = DataRobotMCP(name="switches")
        DataRobotMCPServer(server, enable_dynamic_tools=False, enable_dynamic_prompts=False)

        # THEN the shared routes are served and the dynamic ones are not
        paths = _route_paths(server)
        assert {"/", "/metadata"} <= paths
        assert not [
            p for p in paths if p.startswith(("/registeredDeployments", "/registeredPrompts"))
        ]

    def test_defaults_keep_the_dynamic_routes(self) -> None:
        server = DataRobotMCP(name="switches")
        DataRobotMCPServer(server)

        paths = _route_paths(server)
        assert "/registeredDeployments" in paths
        assert "/registeredPrompts" in paths

    def test_off_switches_skip_startup_registration(self, mock_mcp: MagicMock) -> None:
        # GIVEN the env flags ask for startup registration
        config = MagicMock(
            app_log_level="INFO",
            mcp_server_register_dynamic_tools_on_startup=True,
            mcp_server_register_dynamic_prompts_on_startup=True,
            mcp_lineage_enabled=False,
        )
        credentials = MagicMock()
        credentials.has_datarobot_credentials.return_value = True
        with (
            patch(f"{_SERVER}.get_config", return_value=config),
            patch(f"{_SERVER}.get_credentials", return_value=credentials),
            patch(f"{_SERVER}.asyncio"),
            patch.object(DataRobotMCPServer, "_run_startup_step") as step,
        ):
            # WHEN the code switches them off
            DataRobotMCPServer(
                mock_mcp,
                transport="stdio",
                enable_dynamic_tools=False,
                enable_dynamic_prompts=False,
            ).run()

        # THEN nothing is registered
        step.assert_not_called()


class TestFilterDefaults:
    def test_settings_become_header_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = MagicMock(
            app_log_level="INFO",
            datarobot_mcp_mode="Search",
            datarobot_mcp_tools="dr_use_cases",
            datarobot_mcp_enable_dynamic_tools=False,
        )
        with patch(f"{_SERVER}.get_config", return_value=config):
            DataRobotMCPServer(DataRobotMCP(name="switches"), transport="stdio")

        assert get_default_filter_headers() == {
            "x-datarobot-mcp-mode": "search",
            "x-datarobot-mcp-tools": "dr_use_cases",
            "x-datarobot-mcp-enable-dynamic-tools": "false",
        }

    def test_unset_settings_clear_the_defaults(self) -> None:
        set_default_filter_headers({"x-datarobot-mcp-mode": "search"})
        config = MagicMock(
            app_log_level="INFO",
            datarobot_mcp_mode=None,
            datarobot_mcp_tools=None,
            datarobot_mcp_enable_dynamic_tools=None,
        )
        with patch(f"{_SERVER}.get_config", return_value=config):
            DataRobotMCPServer(DataRobotMCP(name="switches"), transport="stdio")

        assert get_default_filter_headers() == {}

    @pytest.mark.parametrize("mode", ["code", "everything"])
    def test_a_mode_other_than_tools_or_search_fails_startup(self, mode: str) -> None:
        config = MagicMock(app_log_level="INFO", datarobot_mcp_mode=mode)
        with patch(f"{_SERVER}.get_config", return_value=config):
            with pytest.raises(ValueError, match="DATAROBOT_MCP_MODE must be 'tools' or 'search'"):
                DataRobotMCPServer(DataRobotMCP(name="switches"), transport="stdio")

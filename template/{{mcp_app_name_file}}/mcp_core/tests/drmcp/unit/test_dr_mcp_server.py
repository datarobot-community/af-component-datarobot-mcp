# Copyright 2025 DataRobot, Inc.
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
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from datarobot.errors import ClientError
from fastmcp import FastMCP
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from datarobot_genai_mcp.drmcp.core.clients import RequestHeadersMiddleware
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import get_ordered_list_of_starlette_middlewares
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP
from datarobot_genai_mcp.drmcp.core.mcp_instance import mcp
from datarobot_genai_mcp.drmcp.core.middleware import GeneralOAuthClaimValidationMiddleware
from datarobot_genai_mcp.drmcp.core.middleware import OAuthJWTTokenHandlerMiddleware
from datarobot_genai_mcp.drmcp.core.middleware import OAuthMCPToolCallScopeValidationMiddleware
from datarobot_genai_mcp.drmcp.core.routes_utils import MountPathOptional
from datarobot_genai_mcp.drmcp.core.telemetry import OtelASGIMiddleware
from datarobot_genai_mcp.drmcpbase.dynamic_tools.deployment.adapters.default import Metadata
from datarobot_genai_mcp.drmcputils.routes import TrailingSlashNormalizer


@pytest.fixture
def mock_mcp() -> MagicMock:
    """Create a mock FastMCP instance."""
    mock = MagicMock(spec=FastMCP)
    mock_tool1 = MagicMock()
    mock_tool1.name = "tool1"
    mock_tool2 = MagicMock()
    mock_tool2.name = "tool2"
    mock.list_tools = AsyncMock(return_value=[mock_tool1, mock_tool2])
    mock.list_prompts = AsyncMock(return_value=[])
    mock.list_resources = AsyncMock(return_value=[])
    # What _configure_mcp_capabilities() sets
    mock._mcp_server = MagicMock()
    mock._mcp_server.notification_options = MagicMock()
    mock.experimental_capabilities = {}
    return mock


@pytest.fixture
def mock_config() -> MagicMock:
    """Create a mock configuration."""
    mock = MagicMock()
    mock.has.return_value = True
    mock.mcp_server_register_dynamic_tools_on_startup = False
    mock.app_log_level = "INFO"
    return mock


@pytest.fixture
def metadata_factory():
    def _factory(name, description):
        return Metadata(
            {
                "name": name,
                "description": description,
                "method": "POST",
                "endpoint": "/predict",
                "headers": {},
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "json": {
                            "type": "object",
                            "properties": {"foo": {"type": "string"}},
                            "required": ["foo"],
                        }
                    },
                    "required": ["json"],
                },
                "tags": {"deployment", "datarobot"},
            }
        )

    return _factory


class TestDataRobotMCPServer:
    """Test suite for DataRobotMCPServer class."""

    def test_initialization(self, mock_mcp: MagicMock) -> None:
        """Test server initialization with default transport."""
        server = DataRobotMCPServer(mock_mcp)
        assert server._mcp == mock_mcp
        assert server._mcp_transport == "streamable-http"

    def test_release_version_comes_from_the_project_beside_the_module_folders(
        self, mock_mcp: MagicMock, tmp_path: Path
    ) -> None:
        (tmp_path / "app" / "tools").mkdir(parents=True)
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nversion = "11.14.0"\n', encoding="utf-8"
        )

        server = DataRobotMCPServer(
            mock_mcp,
            transport="stdio",
            additional_module_paths=[(str(tmp_path / "app" / "tools"), "app.tools")],
        )

        assert server.release_version == "11.14.0"

    def test_no_module_folders_means_no_release_version(self, mock_mcp: MagicMock) -> None:
        assert DataRobotMCPServer(mock_mcp, transport="stdio").release_version is None

    def test_initialization_stdio_transport(self, mock_mcp: MagicMock) -> None:
        """Test server initialization with stdio transport."""
        server = DataRobotMCPServer(mock_mcp, transport="stdio")
        assert server._mcp == mock_mcp
        assert server._mcp_transport == "stdio"

    def test_http_transport_validates_the_published_metadata_at_startup(
        self, mock_mcp: MagicMock
    ) -> None:
        """Building the metadata is what validates it — a partial XAA block must
        warn in the boot log, not on the first discovery request.
        """
        with patch(
            "datarobot_genai_mcp.drmcp.core.dr_mcp_server.build_protected_resource_metadata_config"
        ) as build:
            DataRobotMCPServer(mock_mcp)

        build.assert_called_once_with()

    def test_stdio_transport_serves_no_metadata_and_skips_the_check(
        self, mock_mcp: MagicMock
    ) -> None:
        with patch(
            "datarobot_genai_mcp.drmcp.core.dr_mcp_server.build_protected_resource_metadata_config"
        ) as build:
            DataRobotMCPServer(mock_mcp, transport="stdio")

        build.assert_not_called()

    @pytest.mark.usefixtures(
        "mock_lineage_manager_init",
        "mock_sync_mcp_tools",
        "mock_sync_mcp_prompts",
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch(
        "datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.register.get_datarobot_tool_deployments"
    )
    @patch("datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.register.dr.Deployment.get")
    @patch("datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.config.request_user_dr_client")
    @patch("datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.config.get_mcp_tool_metadata")
    def test_run_with_dynamic_tool_registration(
        self,
        mock_get_mcp_tool_metadata,
        mock_request_user_dr_client,
        mock_deployment_get,
        mock_get_mcp_tool_deployments,
        mock_get_config,
        mock_config,
        mock_mcp,
        metadata_factory,
    ):
        # setup config mock
        mock_config.mcp_server_register_dynamic_tools_on_startup = True
        mock_config.mcp_server_register_dynamic_prompts_on_startup = False
        mock_get_config.return_value = mock_config
        mock_request_user_dr_client.return_value.__enter__.return_value = MagicMock(
            endpoint="https://test.datarobot.com/api/v2/",
            token="fake-test-token",
        )
        mock_request_user_dr_client.return_value.__exit__.return_value = False

        # setup mock deployment objects
        mock_deployment1 = MagicMock(
            id="id1",
            label="tool3",
            description="foo - tool",
            prediction_environment={"platform": "datarobotServerless"},
        )
        mock_deployment2 = MagicMock(
            id="id2",
            label="tool4",
            description="foo bar baz - tool",
            default_prediction_server={
                "url": "https://test.datarobot.com/predApi/v1/",
                "datarobot-key": "fake-test-datarobot-key",
            },
        )

        mock_get_mcp_tool_deployments.return_value = ["id1", "id2"]
        mock_deployment_get.side_effect = [mock_deployment1, mock_deployment2]
        mock_get_mcp_tool_metadata.side_effect = [
            metadata_factory("tool3", "foo - tool"),
            metadata_factory("tool4", "foo bar baz - tool"),
        ]

        server = DataRobotMCPServer(mock_mcp, transport="stdio")
        server.run()

        registered_tools = asyncio.run(mcp.get_tools())

        assert "tool3" in registered_tools, f"tool3 missing in tools: {registered_tools}"
        assert "tool4" in registered_tools, f"tool4 missing in tools: {registered_tools}"
        # Assert mocks called as expected
        mock_deployment_get.assert_any_call("id1")
        mock_deployment_get.assert_any_call("id2")
        assert mock_get_mcp_tool_metadata.call_count == 2

    @patch(
        "datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_prompts_from_datarobot_prompt_management"
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_tools_of_datarobot_deployments")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.LineageManager")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_credentials")
    def test_run_missing_credentials_skips_registration(
        self,
        mock_get_credentials: MagicMock,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_lineage_manager: MagicMock,
        mock_register_tools: MagicMock,
        mock_register_prompts: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        """Server should still start when credentials are missing, skipping dynamic registration."""
        mock_config.mcp_server_register_dynamic_tools_on_startup = True
        mock_config.mcp_server_register_dynamic_prompts_on_startup = True
        mock_get_config.return_value = mock_config
        mock_creds = MagicMock()
        mock_creds.has_datarobot_credentials.return_value = False
        mock_get_credentials.return_value = mock_creds

        mock_loop = MagicMock()
        mock_asyncio.new_event_loop.return_value = mock_loop

        server = DataRobotMCPServer(mock_mcp, transport="stdio")
        # Should not raise even though credentials are missing.
        server.run()

        # Credential-dependent steps must be skipped.
        mock_register_tools.assert_not_called()
        mock_register_prompts.assert_not_called()
        mock_lineage_manager.assert_not_called()

        # Server should still have been started.
        mock_asyncio.new_event_loop.assert_called_once()

    @pytest.mark.parametrize(
        ("failing_step", "status_code"),
        [
            ("dynamic tool registration", 401),
            ("dynamic prompt registration", 401),
            ("MCP lineage sync", 401),
            ("MCP lineage sync", 403),
            ("MCP lineage sync", 404),
        ],
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.LineageManager")
    @patch(
        "datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_prompts_from_datarobot_prompt_management",
        new_callable=MagicMock,
    )
    @patch(
        "datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_tools_of_datarobot_deployments",
        new_callable=MagicMock,
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    def test_run_when_startup_call_to_datarobot_fails(
        self,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_register_tools: MagicMock,
        mock_register_prompts: MagicMock,
        mock_lineage_manager: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
        failing_step: str,
        status_code: int,
    ) -> None:
        # GIVEN a startup call to DataRobot that fails with the SDK's error
        mock_config.mcp_server_register_dynamic_tools_on_startup = True
        mock_config.mcp_server_register_dynamic_prompts_on_startup = True
        mock_get_config.return_value = mock_config
        steps = {
            "dynamic tool registration": mock_register_tools,
            "dynamic prompt registration": mock_register_prompts,
            "MCP lineage sync": mock_lineage_manager,
        }
        steps[failing_step].side_effect = ClientError(
            'the provided token of "builder-key"', status_code
        )
        server = DataRobotMCPServer(mock_mcp, transport="stdio")

        # WHEN the server runs
        with patch.object(server._logger, "warning") as mock_warning:
            server.run()

        # THEN it starts whatever the status, still runs the other steps, and logs the
        # failure once, by type and status, without the key
        assert mock_asyncio.new_event_loop.called
        assert mock_lineage_manager.called
        (warning,) = [c for c in mock_warning.call_args_list if "failed" in c.args[0]]
        message = warning.args[0] % warning.args[1:]
        assert message.lower().startswith(failing_step.lower())
        assert f"HTTP {status_code}" in message
        assert "builder-key" not in message

    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_credentials")
    def test_run_success(
        self,
        mock_get_credentials: MagicMock,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
        mock_lineage_manager_init: Mock,
        mock_sync_mcp_prompts: AsyncMock,
        mock_sync_mcp_tools: AsyncMock,
    ) -> None:
        """Test successful server run."""
        mock_get_config.return_value = mock_config
        mock_creds = MagicMock()
        mock_creds.has_datarobot_credentials.return_value = True
        mock_get_credentials.return_value = mock_creds

        # Mock asyncio methods
        mock_loop = MagicMock()
        mock_asyncio.new_event_loop.return_value = mock_loop
        mock_mcp.run_streamable_http_async = AsyncMock()

        server = DataRobotMCPServer(mock_mcp, transport="stdio")
        server.run()

        # Verify event loop was created and used
        mock_asyncio.new_event_loop.assert_called_once()
        mock_asyncio.set_event_loop.assert_called_once_with(mock_loop)
        # Should be called twice: once for run_server, once for pre_server_shutdown
        assert mock_loop.run_until_complete.call_count == 2
        mock_loop.set_exception_handler.assert_not_called()

    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_credentials")
    def test_run_gives_the_serving_loop_the_callers_exception_handler(
        self,
        mock_get_credentials: MagicMock,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
        mock_lineage_manager_init: Mock,
        mock_sync_mcp_prompts: AsyncMock,
        mock_sync_mcp_tools: AsyncMock,
    ) -> None:
        mock_get_config.return_value = mock_config
        mock_get_credentials.return_value = MagicMock()
        mock_loop = MagicMock()
        mock_asyncio.new_event_loop.return_value = mock_loop
        mock_mcp.run_streamable_http_async = AsyncMock()
        handler = MagicMock()

        DataRobotMCPServer(mock_mcp, transport="stdio").run(loop_exception_handler=handler)

        mock_loop.set_exception_handler.assert_called_once_with(handler)

        # Verify tools were listed
        mock_mcp.list_tools.assert_called_once()

        # Check MCP lineage
        mock_lineage_manager_init.assert_called_once_with(mock_mcp)
        mock_sync_mcp_prompts.assert_called_once_with()
        mock_sync_mcp_tools.assert_called_once_with()

    @pytest.mark.usefixtures(
        "mock_lineage_manager_init",
        "mock_sync_mcp_tools",
        "mock_sync_mcp_prompts",
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_credentials")
    def test_run_server_error(
        self,
        mock_get_credentials: MagicMock,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        """Test server run with MCP error."""
        mock_get_config.return_value = mock_config
        mock_creds = MagicMock()
        mock_creds.has_datarobot_credentials.return_value = True
        mock_get_credentials.return_value = mock_creds

        # Mock asyncio methods
        mock_loop = MagicMock()
        mock_asyncio.new_event_loop.return_value = mock_loop

        # Set up the loop.run_until_complete to raise the exception
        mock_loop.run_until_complete.side_effect = Exception("Server failed to start")

        server = DataRobotMCPServer(mock_mcp)
        with pytest.raises(Exception, match="Server failed to start"):
            server.run()

    @pytest.mark.usefixtures(
        "mock_lineage_manager_init",
        "mock_sync_mcp_tools",
        "mock_sync_mcp_prompts",
    )
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_config")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.asyncio")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.get_credentials")
    @patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_tools_of_datarobot_deployments")
    @patch(
        "datarobot_genai_mcp.drmcp.core.dr_mcp_server.register_prompts_from_datarobot_prompt_management"
    )
    def test_run_lists_tools(
        self,
        mock_register_prompts: AsyncMock,
        mock_register_tools: AsyncMock,
        mock_get_credentials: MagicMock,
        mock_asyncio: MagicMock,
        mock_get_config: MagicMock,
        mock_mcp: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        """Test that tools are listed before server start."""
        mock_get_config.return_value = mock_config
        mock_creds = MagicMock()
        mock_creds.has_datarobot_credentials.return_value = True
        mock_get_credentials.return_value = mock_creds

        # Mock async functions to return completed coroutines
        mock_register_tools.return_value = None
        mock_register_prompts.return_value = None

        # Mock asyncio methods
        mock_loop = MagicMock()
        mock_asyncio.new_event_loop.return_value = mock_loop
        mock_mcp.run_stdio_async = AsyncMock()
        mock_mcp.list_prompts = AsyncMock(return_value=[])
        mock_mcp.list_resources = AsyncMock(return_value=[])

        mock_tool1 = MagicMock()
        mock_tool1.name = "tool1"
        mock_tool2 = MagicMock()
        mock_tool2.name = "tool2"
        mock_tools = [mock_tool1, mock_tool2]
        mock_mcp.list_tools = AsyncMock(return_value=mock_tools)

        # Mock lifecycle methods
        mock_lifecycle = MagicMock()
        mock_lifecycle.pre_server_start = AsyncMock(return_value=None)
        mock_lifecycle.post_server_start = AsyncMock(return_value=None)
        mock_lifecycle.pre_server_shutdown = AsyncMock(return_value=None)

        server = DataRobotMCPServer(mock_mcp, transport="stdio", lifecycle=mock_lifecycle)

        # Mock asyncio.run to properly execute coroutines
        def mock_asyncio_run(coro):
            if hasattr(coro, "__await__") or isinstance(
                coro, type(mock_register_tools.return_value)
            ):
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    result = loop.run_until_complete(coro)
                    loop.close()
                    return result
                except Exception:
                    return None
            return None

        mock_asyncio.run.side_effect = mock_asyncio_run

        # Mock run_until_complete to handle async functions
        def mock_run_until_complete(coro):
            if hasattr(coro, "__await__"):
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    result = loop.run_until_complete(coro)
                    loop.close()
                    return result
                except Exception:
                    return None
            return None

        mock_loop.run_until_complete.side_effect = mock_run_until_complete

        server.run()

        # Verify tools were listed before server start
        mock_mcp.list_tools.assert_called_once()
        # Should be called twice: once for run_server, once for pre_server_shutdown
        assert mock_loop.run_until_complete.call_count == 2

    @pytest.mark.asyncio
    async def test_get_tools(self, mock_mcp: MagicMock) -> None:
        dr_mcp_server = DataRobotMCPServer(mock_mcp)
        result = await dr_mcp_server.get_tools()
        assert isinstance(result, dict)
        assert len(result) == 2
        assert "tool1" in result
        assert "tool2" in result

    @pytest.mark.asyncio
    async def test_get_prompts(self, mock_mcp: MagicMock) -> None:
        dr_mcp_server = DataRobotMCPServer(mock_mcp)
        result = await dr_mcp_server.get_prompts()
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_get_resources(self, mock_mcp: MagicMock) -> None:
        dr_mcp_server = DataRobotMCPServer(mock_mcp)
        result = await dr_mcp_server.get_resources()
        assert isinstance(result, dict)

    def test_get_ordered_list_of_starlette_middlewares(self) -> None:
        output = get_ordered_list_of_starlette_middlewares()
        expected_middleware_classes_in_order = [
            MountPathOptional,
            TrailingSlashNormalizer,
            OAuthJWTTokenHandlerMiddleware,
            GeneralOAuthClaimValidationMiddleware,
            OAuthMCPToolCallScopeValidationMiddleware,
            RequestHeadersMiddleware,
            OtelASGIMiddleware,
        ]
        assert [middleware.cls for middleware in output] == expected_middleware_classes_in_order


def test_mcp_server_capabilities():
    """Server should declare required MCP capabilities."""
    mcp = DataRobotMCP()
    DataRobotMCPServer(mcp)

    opts = mcp._mcp_server.create_initialization_options()

    assert opts.capabilities.prompts.list_changed is True
    assert opts.capabilities.experimental == {"dynamic_prompts": {"enabled": True}}


def test_mcp_server_capabilities_on_discover():
    """Clients on the newer protocol read capabilities from server/discover.

    That handler calls get_capabilities directly, never create_initialization_options.
    """
    mcp = DataRobotMCP()
    DataRobotMCPServer(mcp)

    for protocol_version in MODERN_PROTOCOL_VERSIONS:
        capabilities = mcp._mcp_server.get_capabilities(protocol_version=protocol_version)
        assert capabilities.experimental == {"dynamic_prompts": {"enabled": True}}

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

"""Startup without a working DataRobot key.

Lineage and dynamic registration never stop it, and the key never reaches the logs.
"""

import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import responses
from datarobot.errors import ClientError
from fastmcp import FastMCP

from datarobot_genai_mcp.drmcp.core.config import MCPServerConfig
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials

_SERVER = "datarobot_genai_mcp.drmcp.core.dr_mcp_server"
KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"
ENDPOINT = "https://dr.example/api/v2"


def _rejected_token_error() -> ClientError:
    """Build what the DataRobot SDK raises for a revoked key: its message quotes the key."""
    return ClientError(
        f'Unable to authenticate to the server - are you sure the provided token of "{KEY}" '
        f'and endpoint of "{ENDPOINT}" are correct?',
        status_code=401,
    )


def _config(**overrides: Any) -> MagicMock:
    config = MagicMock()
    config.app_log_level = "INFO"
    config.mcp_server_register_dynamic_tools_on_startup = False
    config.mcp_server_register_dynamic_prompts_on_startup = False
    config.mcp_lineage_enabled = True
    for name, value in overrides.items():
        setattr(config, name, value)
    return config


def _credentials(has_key: bool = True) -> MagicMock:
    credentials = MagicMock()
    credentials.has_datarobot_credentials.return_value = has_key
    return credentials


@pytest.fixture(autouse=True)
def keep_pytest_log_capture() -> Iterator[None]:
    """MCPLogging replaces the root handlers, which would drop pytest's capture handler."""
    with patch(f"{_SERVER}.MCPLogging"):
        yield


@pytest.fixture
def mock_mcp() -> MagicMock:
    mock = MagicMock(spec=FastMCP)
    mock.list_tools = AsyncMock(return_value=[])
    mock.list_prompts = AsyncMock(return_value=[])
    mock.list_resources = AsyncMock(return_value=[])
    mock._mcp_server = MagicMock()
    mock.experimental_capabilities = {}
    return mock


@pytest.fixture
def mock_asyncio() -> Iterator[MagicMock]:
    """Run the startup path without starting a real event loop or transport."""
    with patch(f"{_SERVER}.asyncio") as mock:
        mock.new_event_loop.return_value = MagicMock()
        yield mock


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.usefixtures("mock_asyncio")
class TestLineageNeverStopsStartup:
    def test_a_revoked_key_is_one_warning(
        self, mock_mcp: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # GIVEN a container key the DataRobot API rejects
        with (
            patch(f"{_SERVER}.get_config", return_value=_config()),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            patch(f"{_SERVER}.LineageManager", side_effect=_rejected_token_error()),
            caplog.at_level(logging.INFO),
        ):
            server = DataRobotMCPServer(mock_mcp, transport="stdio")

            # WHEN the server starts
            server.run()

        # THEN it starts anyway, with one warning that names the failure but not the key
        assert _warnings(caplog) == [
            "MCP lineage sync failed (ClientError, HTTP 401); the server starts without it. "
            "Set MCP_LINEAGE_ENABLED=false to turn it off."
        ]
        assert all(KEY not in r.getMessage() for r in caplog.records)

    def test_any_other_failure_is_one_warning_too(
        self, mock_mcp: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        lineage = MagicMock()
        lineage.return_value.sync_mcp_tools.side_effect = ConnectionError("unreachable")
        with (
            patch(f"{_SERVER}.get_config", return_value=_config()),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            patch(f"{_SERVER}.LineageManager", lineage),
            caplog.at_level(logging.INFO),
        ):
            DataRobotMCPServer(mock_mcp, transport="stdio")._sync_lineage()

        assert _warnings(caplog) == [
            "MCP lineage sync failed (ConnectionError); the server starts without it. "
            "Set MCP_LINEAGE_ENABLED=false to turn it off."
        ]

    def test_mcp_lineage_enabled_false_skips_it(
        self, mock_mcp: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # GIVEN MCP_LINEAGE_ENABLED=false and nothing else needing the server's key
        with (
            patch(f"{_SERVER}.get_config", return_value=_config(mcp_lineage_enabled=False)),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            patch(f"{_SERVER}.LineageManager") as lineage,
            caplog.at_level(logging.INFO),
        ):
            DataRobotMCPServer(mock_mcp, transport="stdio").run()

        # THEN no lineage call is made, and nothing is warned about
        lineage.assert_not_called()
        assert _warnings(caplog) == []

    def test_enable_lineage_sync_false_skips_it(self, mock_mcp: MagicMock) -> None:
        with (
            patch(f"{_SERVER}.get_config", return_value=_config()),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            patch(f"{_SERVER}.LineageManager") as lineage,
        ):
            DataRobotMCPServer(mock_mcp, transport="stdio", enable_lineage_sync=False).run()

        lineage.assert_not_called()

    def test_no_key_and_nothing_to_sync_is_quiet(
        self, mock_mcp: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # GIVEN no key, lineage off, no dynamic registration: nothing needs a key
        with (
            patch(f"{_SERVER}.get_config", return_value=_config(mcp_lineage_enabled=False)),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials(has_key=False)),
            caplog.at_level(logging.INFO),
        ):
            DataRobotMCPServer(mock_mcp, transport="stdio").run()

        # THEN there is no "credentials not configured" warning
        assert _warnings(caplog) == []


class TestDynamicRegistrationNeverStopsStartup:
    def test_a_failing_step_is_one_warning(
        self, mock_mcp: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        # GIVEN an opt-in registration that fails on a revoked key
        async def register() -> None:
            raise _rejected_token_error()

        with (
            patch(f"{_SERVER}.get_config", return_value=_config()),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            caplog.at_level(logging.INFO),
        ):
            server = DataRobotMCPServer(mock_mcp, transport="stdio")

            # WHEN it runs as a startup step
            server._run_startup_step("Dynamic tool registration", register)

        # THEN it is skipped with one warning, and the key is not logged
        assert _warnings(caplog) == [
            "Dynamic tool registration failed (ClientError, HTTP 401); "
            "the server starts without it."
        ]
        assert all(KEY not in r.getMessage() for r in caplog.records)

    @pytest.mark.usefixtures("mock_asyncio")
    def test_run_uses_the_best_effort_step(self, mock_mcp: MagicMock) -> None:
        config = _config(
            mcp_server_register_dynamic_tools_on_startup=True,
            mcp_server_register_dynamic_prompts_on_startup=True,
            mcp_lineage_enabled=False,
        )
        with (
            patch(f"{_SERVER}.get_config", return_value=config),
            patch(f"{_SERVER}.get_credentials", return_value=_credentials()),
            patch(f"{_SERVER}.register_tools_of_datarobot_deployments") as register_tools,
            patch(
                f"{_SERVER}.register_prompts_from_datarobot_prompt_management"
            ) as register_prompts,
            patch.object(DataRobotMCPServer, "_run_startup_step") as step,
        ):
            DataRobotMCPServer(mock_mcp, transport="stdio").run()

        assert [c.args for c in step.call_args_list] == [
            ("Dynamic tool registration", register_tools),
            ("Dynamic prompt registration", register_prompts),
        ]


@pytest.mark.usefixtures("mock_asyncio")
def test_the_key_never_reaches_the_logs(
    mock_mcp: MagicMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A log scan over a real startup: real config, real lineage client, a revoked key."""
    # GIVEN a deployed server whose key the API now rejects, with telemetry headers
    # built from that key (the config default)
    monkeypatch.setenv("DATAROBOT_API_TOKEN", KEY)
    monkeypatch.setenv("DATAROBOT_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("OTEL_ENTITY_ID", "6513f86cd799439011abcdef")
    monkeypatch.setenv("OTEL_ENABLED", "false")
    monkeypatch.setenv("MLOPS_DEPLOYMENT_ID", "6513f86cd799439011abcdef")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
    config = MCPServerConfig(_env_file=None)
    credentials = ToolsAuthCredentials(_env_file=None)
    assert KEY in config.otel_exporter_otlp_headers
    user_config = MagicMock(__str__=lambda self: "user_name='team' api_key='Sup3r-S3cret-42'")

    with (
        responses.RequestsMock() as api,
        patch(f"{_SERVER}.get_config", return_value=config),
        patch(f"{_SERVER}.get_credentials", return_value=credentials),
        patch("datarobot_genai_mcp.drmcp.core.clients.get_credentials", return_value=credentials),
        caplog.at_level(logging.DEBUG),
    ):
        api.add(responses.GET, f"{ENDPOINT}/version/", status=401, json={"message": "Invalid"})

        # WHEN the server is built and started
        server = DataRobotMCPServer(mock_mcp, transport="stdio", config_factory=lambda: user_config)
        server.run()

    # THEN the startup was logged, the lineage failure was reported...
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("Config initialized:") for m in messages)
    assert any(m.startswith("MCP lineage sync failed (ClientError, HTTP 401)") for m in messages)
    # ...and no record, message or traceback, holds the key or the user's secret
    logged = "\n".join(f"{m}\n{r.exc_text or ''}" for m, r in zip(messages, caplog.records))
    assert KEY not in logged
    assert "Sup3r-S3cret-42" not in logged

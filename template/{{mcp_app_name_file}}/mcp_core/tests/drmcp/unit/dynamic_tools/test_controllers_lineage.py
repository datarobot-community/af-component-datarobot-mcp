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
"""Deployment tool controllers still succeed when lineage env vars are missing."""

import logging
from collections.abc import Iterator
from contextlib import nullcontext
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import datarobot as dr
import pytest

from datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment import controllers
from datarobot_genai_mcp.drmcp.core.lineage.enums import LRSEnvVarIsNotSetError

MODULE = "datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.controllers"


@pytest.fixture
def mcp() -> Iterator[AsyncMock]:
    with (
        patch(f"{MODULE}.mcp", new_callable=AsyncMock) as fake_mcp,
        patch(f"{MODULE}.LineageManager", side_effect=LRSEnvVarIsNotSetError("no MLOPS id")),
    ):
        yield fake_mcp


async def test_register_tool_warns_when_lineage_env_missing(
    mcp: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    deployment = Mock(id="dep1")
    with (
        patch(f"{MODULE}.request_user_dr_sdk", return_value=nullcontext()) as sdk,
        patch.object(dr.Deployment, "get", return_value=deployment) as get,
        patch(
            f"{MODULE}.register_tool_of_datarobot_deployment", new_callable=AsyncMock
        ) as register,
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        tool = await controllers.register_tool_for_deployment_id("dep1")

    sdk.assert_called_once_with(headers_auth_only=True)
    get.assert_called_once_with("dep1")
    register.assert_awaited_once_with(deployment)
    assert tool is register.return_value
    assert "MCP item metadata is not sync. no MLOPS id" in caplog.text


async def test_get_registered_tool_deployments_returns_mapping(mcp: AsyncMock) -> None:
    mcp.get_deployment_mapping.return_value = {"dep1": "tool_one"}
    assert await controllers.get_registered_tool_deployments() == {"dep1": "tool_one"}


async def test_delete_unknown_deployment_returns_false(mcp: AsyncMock) -> None:
    mcp.get_deployment_mapping.return_value = {}
    assert await controllers.delete_registered_tool_deployment("dep1") is False
    mcp.remove_deployment_mapping.assert_not_awaited()


async def test_delete_warns_when_lineage_env_missing(
    mcp: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    mcp.get_deployment_mapping.return_value = {"dep1": "tool_one"}
    with caplog.at_level(logging.WARNING, logger=MODULE):
        assert await controllers.delete_registered_tool_deployment("dep1") is True
    mcp.remove_deployment_mapping.assert_awaited_once_with("dep1")
    assert "MCP item metadata is not sync" in caplog.text

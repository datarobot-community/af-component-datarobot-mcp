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
"""LineageManager keeps going when DataRobot rejects one lineage record."""

import logging
from collections.abc import Iterator
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from datarobot.errors import ClientError
from datarobot.models.user_mcp_server_deployment import PromptInUserMCPServerDeployment
from datarobot.models.user_mcp_server_deployment import ResourceInUserMCPServerDeployment
from datarobot.models.user_mcp_server_deployment import ToolInUserMCPServerDeployment

from datarobot_genai_mcp.drmcp.core.lineage.manager import LineageManager

MODULE = "datarobot_genai_mcp.drmcp.core.lineage.manager"


@pytest.fixture
def manager() -> Iterator[LineageManager]:
    with (
        patch(f"{MODULE}.setup_and_return_dr_api_client_with_static_config_in_container"),
        patch(f"{MODULE}.LRSEnvVars") as env,
    ):
        env.MLOPS_DEPLOYMENT_ID.get_os_env_value.return_value = "mcp-dep-1"
        yield LineageManager(Mock())


def _item(name: str, item_type: str, uri: str = "") -> Mock:
    item = Mock(type=item_type, uri=uri)
    item.name = name
    return item


def _api_error() -> ClientError:
    return ClientError("conflict", 409)


@pytest.mark.parametrize(
    ("model_cls", "method", "item_type"),
    [
        (ToolInUserMCPServerDeployment, "associate_mcp_tools_with_mcp_server_deployment", "TOOL"),
        (
            PromptInUserMCPServerDeployment,
            "associate_mcp_prompts_with_mcp_server_deployment",
            "USER_PROMPT_TEMPLATE",
        ),
        (
            ResourceInUserMCPServerDeployment,
            "associate_mcp_resources_with_mcp_server_deployment",
            "USER_RESOURCE",
        ),
    ],
)
async def test_associate_logs_and_continues_on_api_error(
    manager: LineageManager,
    caplog: pytest.LogCaptureFixture,
    model_cls: type,
    method: str,
    item_type: str,
) -> None:
    items = [_item("first", item_type, "dr://a"), _item("second", item_type, "dr://b")]
    with (
        patch.object(model_cls, "create", side_effect=[_api_error(), Mock()]) as create,
        patch(f"{MODULE}.TypeOfToolInUserMCPServerDeployment"),
        patch(f"{MODULE}.TypeOfPromptInUserMCPServerDeployment"),
        patch(f"{MODULE}.TypeOfResourceInUserMCPServerDeployment"),
        caplog.at_level(logging.ERROR, logger=MODULE),
    ):
        await getattr(manager, method)(items)

    assert create.call_count == 2
    assert [c.kwargs["name"] for c in create.call_args_list] == ["first", "second"]
    assert all(c.kwargs["mcp_server_deployment_id"] == "mcp-dep-1" for c in create.call_args_list)
    assert "name: first" in caplog.text
    assert "mcp-dep-1" in caplog.text
    assert "name: second" not in caplog.text


@pytest.mark.parametrize(
    "method",
    [
        "dissociate_mcp_tools_from_mcp_server_deployment",
        "dissociate_mcp_prompts_from_mcp_server_deployment",
        "dissociate_mcp_resources_from_mcp_server_deployment",
    ],
)
async def test_dissociate_logs_and_continues_on_api_error(
    caplog: pytest.LogCaptureFixture, method: str
) -> None:
    failing = Mock(id="rec-1", mcp_server_deployment_id="mcp-dep-1")
    failing.delete.side_effect = _api_error()
    ok = Mock(id="rec-2", mcp_server_deployment_id="mcp-dep-1")
    metadatas = [
        Mock(**{"to_datarobot_mcp_server_deployment_item.return_value": failing}),
        Mock(**{"to_datarobot_mcp_server_deployment_item.return_value": ok}),
    ]
    with caplog.at_level(logging.ERROR, logger=MODULE):
        await getattr(LineageManager, method)(metadatas)

    failing.delete.assert_called_once_with()
    ok.delete.assert_called_once_with()
    assert "ID: rec-1" in caplog.text
    assert "ID: rec-2" not in caplog.text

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
"""Edge cases of the dynamic prompt controllers: missing data and lineage sync errors."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcp.core.dynamic_prompts import controllers
from datarobot_genai_mcp.drmcp.core.exceptions import DynamicPromptRegistrationError
from datarobot_genai_mcp.drmcp.core.lineage.enums import LRSEnvVarIsNotSetError

MODULE = "datarobot_genai_mcp.drmcp.core.dynamic_prompts.controllers"


@dataclass
class Mocks:
    mcp: AsyncMock
    register: AsyncMock
    lineage: Mock
    get_template: Mock
    get_version: Mock
    list_templates: Mock
    list_versions: Mock


@pytest.fixture
def mocks() -> Iterator[Mocks]:
    with (
        patch(f"{MODULE}.mcp", new_callable=AsyncMock) as mcp,
        patch(
            f"{MODULE}.register_prompt_from_datarobot_prompt_management", new_callable=AsyncMock
        ) as register,
        patch(f"{MODULE}.LineageManager", side_effect=LRSEnvVarIsNotSetError("no MLOPS id")) as lm,
        patch(f"{MODULE}.get_datarobot_prompt_template") as get_template,
        patch(f"{MODULE}.get_datarobot_prompt_template_version") as get_version,
        patch(f"{MODULE}.get_datarobot_prompt_templates") as list_templates,
        patch(f"{MODULE}.get_datarobot_prompt_template_versions") as list_versions,
    ):
        yield Mocks(mcp, register, lm, get_template, get_version, list_templates, list_versions)


def _template(template_id: str) -> Mock:
    return Mock(id=template_id)


def _version(version_id: str, version: int) -> Mock:
    return Mock(id=version_id, version=version)


async def test_register_latest_warns_when_lineage_env_missing(
    mocks: Mocks, caplog: pytest.LogCaptureFixture
) -> None:
    template = _template("pt1")
    mocks.get_template.return_value = template
    with caplog.at_level(logging.WARNING, logger=MODULE):
        prompt = await controllers.register_prompt_from_prompt_template_id_and_version("pt1", None)
    assert prompt is mocks.register.return_value
    mocks.register.assert_awaited_once_with(prompt_template=template)
    mocks.get_version.assert_not_called()
    assert "MCP item metadata is not sync. no MLOPS id" in caplog.text


async def test_register_specific_version_warns_when_lineage_env_missing(
    mocks: Mocks, caplog: pytest.LogCaptureFixture
) -> None:
    template, version = _template("pt1"), _version("ptv1", 1)
    mocks.get_template.return_value = template
    mocks.get_version.return_value = version
    with caplog.at_level(logging.WARNING, logger=MODULE):
        prompt = await controllers.register_prompt_from_prompt_template_id_and_version(
            "pt1", "ptv1"
        )
    assert prompt is mocks.register.return_value
    mocks.get_version.assert_called_once_with("pt1", "ptv1")
    mocks.register.assert_awaited_once_with(
        prompt_template=template, prompt_template_version=version
    )
    assert "MCP item metadata is not sync" in caplog.text


async def test_register_unknown_version_raises(mocks: Mocks) -> None:
    mocks.get_template.return_value = _template("pt1")
    mocks.get_version.return_value = None
    with pytest.raises(
        DynamicPromptRegistrationError, match="Could not find prompt template version"
    ):
        await controllers.register_prompt_from_prompt_template_id_and_version("pt1", "missing")
    mocks.register.assert_not_awaited()


async def test_delete_unknown_prompt_template_returns_false(mocks: Mocks) -> None:
    mocks.mcp.get_prompt_mapping.return_value = {}
    assert await controllers.delete_registered_prompt_template("pt1") is False
    mocks.mcp.remove_prompt_mapping.assert_not_awaited()
    mocks.lineage.assert_not_called()


async def test_delete_warns_when_lineage_env_missing(
    mocks: Mocks, caplog: pytest.LogCaptureFixture
) -> None:
    mocks.mcp.get_prompt_mapping.return_value = {"pt1": ("ptv1", "greet")}
    with caplog.at_level(logging.WARNING, logger=MODULE):
        assert await controllers.delete_registered_prompt_template("pt1") is True
    mocks.mcp.remove_prompt_mapping.assert_awaited_once_with("pt1", "ptv1")
    assert "MCP item metadata is not sync" in caplog.text


async def test_refresh_adds_new_skips_versionless_and_removes_stale(
    mocks: Mocks, caplog: pytest.LogCaptureFixture
) -> None:
    new_tpl, empty_tpl = _template("new"), _template("empty")
    v1, v2 = _version("new-v1", 1), _version("new-v2", 2)
    mocks.list_templates.return_value = [new_tpl, empty_tpl]
    mocks.list_versions.return_value = {"new": [v2, v1], "empty": []}
    mocks.mcp.get_prompt_mapping.return_value = {"gone": ("gone-v1", "old prompt")}

    with caplog.at_level(logging.WARNING, logger=MODULE):
        await controllers.refresh_registered_prompt_template(headers_auth_only=True)

    assert mocks.list_versions.call_args.kwargs == {"headers_auth_only": True}
    assert sorted(mocks.list_versions.call_args.args[0]) == ["empty", "new"]
    # only the template with versions is registered, with its highest version
    mocks.register.assert_awaited_once_with(prompt_template=new_tpl, prompt_template_version=v2)
    mocks.mcp.remove_prompt_mapping.assert_awaited_once_with("gone", "gone-v1")
    assert "MCP item metadata is not sync" in caplog.text


async def test_refresh_leaves_an_up_to_date_template_alone(mocks: Mocks) -> None:
    """The mapping holds the version id; an unchanged template must not re-register."""
    tpl = _template("pt1")
    mocks.list_templates.return_value = [tpl]
    mocks.list_versions.return_value = {"pt1": [_version("ptv1", 1)]}
    mocks.mcp.get_prompt_mapping.return_value = {"pt1": ("ptv1", "my prompt")}

    await controllers.refresh_registered_prompt_template()

    mocks.register.assert_not_awaited()
    mocks.mcp.remove_prompt_mapping.assert_not_awaited()


async def test_refresh_registers_a_newer_version(mocks: Mocks) -> None:
    tpl = _template("pt1")
    v1, v2 = _version("ptv1", 1), _version("ptv2", 2)
    mocks.list_templates.return_value = [tpl]
    mocks.list_versions.return_value = {"pt1": [v1, v2]}
    mocks.mcp.get_prompt_mapping.return_value = {"pt1": ("ptv1", "my prompt")}

    await controllers.refresh_registered_prompt_template()

    mocks.register.assert_awaited_once_with(prompt_template=tpl, prompt_template_version=v2)

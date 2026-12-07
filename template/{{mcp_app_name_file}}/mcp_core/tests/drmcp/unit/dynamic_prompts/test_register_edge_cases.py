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
"""Failure paths of registering DataRobot prompt templates as MCP prompts."""

import logging
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import datarobot as dr
import pytest

from datarobot_genai_mcp.drmcp.core.dynamic_prompts.register import make_prompt_function
from datarobot_genai_mcp.drmcp.core.dynamic_prompts.register import (
    register_prompt_from_datarobot_prompt_management,
)
from datarobot_genai_mcp.drmcp.core.dynamic_prompts.register import (
    register_prompts_from_datarobot_prompt_management,
)
from datarobot_genai_mcp.drmcp.core.dynamic_prompts.register import to_valid_mcp_prompt_name
from datarobot_genai_mcp.drmcp.core.exceptions import DynamicPromptRegistrationError

MODULE = "datarobot_genai_mcp.drmcp.core.dynamic_prompts.register"


def _template(template_id: str = "pt1", name: str = "Greeting") -> dr.genai.PromptTemplate:
    return dr.genai.PromptTemplate(id=template_id, name=name, description="Say hi")


def _version(
    version_id: str, version: int, text: str = "Hi {{name}}"
) -> dr.genai.PromptTemplateVersion:
    return dr.genai.PromptTemplateVersion(
        id=version_id,
        prompt_template_id="pt1",
        version=version,
        prompt_text=text,
        variables=[{"name": "name", "description": "who", "type": "str"}],
    )


async def test_bulk_register_skips_templates_without_versions_and_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    no_versions, failing, ok = _template("a"), _template("b"), _template("c")
    v_b = _version("b1", 1)
    v_c1, v_c3 = _version("c1", 1), _version("c3", 3)
    with (
        patch(f"{MODULE}.get_datarobot_prompt_templates", return_value=[no_versions, failing, ok]),
        patch(
            f"{MODULE}.get_datarobot_prompt_template_versions",
            return_value={"b": [v_b], "c": [v_c1, v_c3]},
        ) as list_versions,
        patch(
            f"{MODULE}.register_prompt_from_datarobot_prompt_management",
            new_callable=AsyncMock,
            side_effect=[DynamicPromptRegistrationError(), Mock()],
        ) as register_one,
        caplog.at_level(logging.WARNING, logger=MODULE),
    ):
        await register_prompts_from_datarobot_prompt_management()

    assert sorted(list_versions.call_args.kwargs["prompt_template_ids"]) == ["a", "b", "c"]
    assert "Prompt template id a has no versions." in caplog.text
    assert [c.args for c in register_one.await_args_list] == [(failing, v_b), (ok, v_c3)]


async def test_register_uses_latest_version_when_none_given() -> None:
    template = _template()
    latest = _version("ptv9", 9)
    with (
        patch.object(dr.genai.PromptTemplate, "get_latest_version", return_value=latest),
        patch(f"{MODULE}.register_prompt", new_callable=AsyncMock) as register_prompt,
    ):
        result = await register_prompt_from_datarobot_prompt_management(template)

    assert result is register_prompt.return_value
    kwargs = register_prompt.await_args.kwargs
    assert kwargs["name"] == "Greeting"
    assert kwargs["meta"] == {"prompt_template_id": "pt1", "prompt_template_version_id": "ptv9"}
    assert kwargs["prompt_template"] == ("pt1", "ptv9")
    assert await kwargs["fn"](name="Ada") == "Hi Ada"


async def test_register_without_any_version_raises() -> None:
    with patch.object(dr.genai.PromptTemplate, "get_latest_version", return_value=None):
        with pytest.raises(DynamicPromptRegistrationError):
            await register_prompt_from_datarobot_prompt_management(_template())


async def test_register_with_unusable_name_raises() -> None:
    with patch(f"{MODULE}.register_prompt", new_callable=AsyncMock) as register_prompt:
        with pytest.raises(DynamicPromptRegistrationError):
            await register_prompt_from_datarobot_prompt_management(
                _template(name="!!!"), _version("v1", 1)
            )
    register_prompt.assert_not_awaited()


async def test_register_wraps_registration_failure(caplog: pytest.LogCaptureFixture) -> None:
    with (
        patch(f"{MODULE}.register_prompt", new_callable=AsyncMock, side_effect=RuntimeError("dup")),
        caplog.at_level(logging.ERROR, logger=MODULE),
    ):
        with pytest.raises(DynamicPromptRegistrationError, match="Could not create prompt") as exc:
            await register_prompt_from_datarobot_prompt_management(_template(), _version("v1", 1))
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert "Skipping prompt pt1. Registration failed: dup" in caplog.text


@pytest.mark.parametrize("name", ["!!!", "123_", "  "])
def test_to_valid_name_rejects_names_with_no_letters(name: str) -> None:
    with pytest.raises(ValueError, match="Cannot convert"):
        to_valid_mcp_prompt_name(name)


async def test_prompt_function_reports_missing_variable() -> None:
    fn = make_prompt_function(
        name="greet",
        description="d",
        prompt_text="Hi {{name}}, from {{team}}",
        variables=[dr.genai.Variable(name="name", description="who")],
    )
    with pytest.raises(ValueError, match="Missing variable team for prompt 'greet'"):
        await fn(name="Ada")

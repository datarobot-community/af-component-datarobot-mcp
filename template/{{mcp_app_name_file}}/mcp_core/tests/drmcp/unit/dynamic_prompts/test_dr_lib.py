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
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import datarobot as dr

from datarobot_genai_mcp.drmcp.core.dynamic_prompts import dr_lib

MODULE = "datarobot_genai_mcp.drmcp.core.dynamic_prompts.dr_lib"


def _version_payload(version_id: str, template_id: str, version: int) -> dict[str, Any]:
    return {
        "id": version_id,
        "promptTemplateId": template_id,
        "promptText": f"Hello {{{{name}}}} v{version}",
        "commitComment": f"commit {version}",
        "version": version,
        "variables": [{"name": "name", "description": "who", "type": "str"}],
        "creationDate": "2026-01-01T00:00:00Z",
        "creationUserId": "u1",
        "userName": "alice",
    }


def test_get_prompt_templates_returns_sdk_list() -> None:
    templates = [MagicMock(), MagicMock()]
    with patch.object(dr.genai.PromptTemplate, "list", return_value=templates):
        assert dr_lib.get_datarobot_prompt_templates() == templates


def test_get_prompt_templates_swallows_errors() -> None:
    with patch.object(dr.genai.PromptTemplate, "list", side_effect=RuntimeError("boom")):
        assert dr_lib.get_datarobot_prompt_templates() == []


def test_get_prompt_template_returns_sdk_object() -> None:
    template = MagicMock()
    with patch.object(dr.genai.PromptTemplate, "get", return_value=template) as get:
        assert dr_lib.get_datarobot_prompt_template("pt1") is template
    get.assert_called_once_with("pt1")


def test_get_prompt_template_returns_none_on_error() -> None:
    with patch.object(dr.genai.PromptTemplate, "get", side_effect=RuntimeError("404")):
        assert dr_lib.get_datarobot_prompt_template("missing") is None


def test_get_prompt_template_version_returns_sdk_object() -> None:
    version = MagicMock()
    with patch.object(dr.genai.PromptTemplateVersion, "get", return_value=version) as get:
        assert dr_lib.get_datarobot_prompt_template_version("pt1", "ptv1") is version
    get.assert_called_once_with("pt1", "ptv1")


def test_get_prompt_template_version_returns_none_on_error() -> None:
    with patch.object(dr.genai.PromptTemplateVersion, "get", side_effect=RuntimeError("404")):
        assert dr_lib.get_datarobot_prompt_template_version("pt1", "x") is None


def test_get_prompt_template_versions_groups_by_template() -> None:
    client = MagicMock(name="client")
    seen: dict[str, Any] = {}

    @contextmanager
    def fake_client(headers_auth_only: bool = False) -> Iterator[MagicMock]:
        seen["headers_auth_only"] = headers_auth_only
        yield client

    payload = [
        _version_payload("ptv1.1", "pt1", 1),
        _version_payload("ptv2.1", "pt2", 1),
        _version_payload("ptv1.2", "pt1", 2),
    ]
    with (
        patch(f"{MODULE}.request_user_dr_client", fake_client),
        patch.object(dr.utils.pagination, "unpaginate", return_value=iter(payload)) as unpag,
    ):
        result = dr_lib.get_datarobot_prompt_template_versions(
            ["pt1", "pt2"], headers_auth_only=True
        )

    assert seen["headers_auth_only"] is True
    unpag.assert_called_once_with(
        initial_url="genai/promptTemplates/versions/",
        initial_params={"promptTemplateIds": ["pt1", "pt2"]},
        client=client,
    )
    assert sorted(result) == ["pt1", "pt2"]
    assert [v.id for v in result["pt1"]] == ["ptv1.1", "ptv1.2"]
    assert [v.version for v in result["pt1"]] == [1, 2]
    first = result["pt1"][0]
    assert isinstance(first, dr.genai.PromptTemplateVersion)
    assert first.prompt_template_id == "pt1"
    assert first.prompt_text == "Hello {{name}} v1"
    assert first.commit_comment == "commit 1"
    assert [v.id for v in result["pt2"]] == ["ptv2.1"]


def test_get_prompt_template_versions_empty() -> None:
    @contextmanager
    def fake_client(headers_auth_only: bool = False) -> Iterator[MagicMock]:
        yield MagicMock()

    with (
        patch(f"{MODULE}.request_user_dr_client", fake_client),
        patch.object(dr.utils.pagination, "unpaginate", return_value=iter([])),
    ):
        assert dict(dr_lib.get_datarobot_prompt_template_versions(["pt1"])) == {}

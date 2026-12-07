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
from types import SimpleNamespace
from typing import Any

import pytest

from datarobot_genai_mcp.drmcpbase.dynamic_tools.deployment.adapters.default import Metadata
from datarobot_genai_mcp.drmcpbase.dynamic_tools.deployment.adapters.drum import DrumMetadataAdapter
from datarobot_genai_mcp.drmcpbase.dynamic_tools.deployment.metadata import (
    _is_datarobot_structured_prediction,
)
from datarobot_genai_mcp.drmcpbase.dynamic_tools.deployment.metadata import build_mcp_tool_metadata


def _deployment(model: dict[str, Any] | None, deployment_id: str = "dep1") -> Any:
    return SimpleNamespace(id=deployment_id, model=model)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ({"target_type": "Binary", "build_environment_type": "DataRobot"}, "binary"),
        ({"target_type": "Regression", "build_environment_type": "datarobot"}, "regression"),
        ({"target_type": "Binary", "build_environment_type": "Python"}, None),
        ({"target_type": "AgenticWorkflow", "build_environment_type": "DataRobot"}, None),
        ({"target_type": "Unstructured", "build_environment_type": "DataRobot"}, None),
        ({"target_type": "", "build_environment_type": "DataRobot"}, None),
        ({"target_type": "Binary"}, None),
        ({"target_type": None, "build_environment_type": None}, None),
        (None, None),
    ],
)
def test_is_datarobot_structured_prediction(
    model: dict[str, Any] | None, expected: str | None
) -> None:
    assert _is_datarobot_structured_prediction(_deployment(model)) == expected


def test_build_metadata_native_prediction_ignores_info_payload() -> None:
    dep = _deployment({"target_type": "Multiclass", "build_environment_type": "DataRobot"})
    adapter = build_mcp_tool_metadata(dep, None, supports_chat_api=True)
    assert isinstance(adapter, DrumMetadataAdapter)
    assert adapter.target_type == "multiclass"
    assert adapter.supports_chat_api is False


def test_build_metadata_requires_info_payload_for_custom_models() -> None:
    dep = _deployment({"target_type": "Unstructured", "build_environment_type": "Python"}, "abc")
    with pytest.raises(ValueError, match="info_payload is required for deployment abc"):
        build_mcp_tool_metadata(dep, None, supports_chat_api=False)


def test_build_metadata_drum_payload_gets_chat_flag_without_mutating_input() -> None:
    dep = _deployment({"target_type": "TextGeneration", "build_environment_type": "Python"})
    payload = {"drum_server": "flask", "drum_version": "1.16", "target_type": "textgeneration"}
    adapter = build_mcp_tool_metadata(dep, payload, supports_chat_api=True)
    assert isinstance(adapter, DrumMetadataAdapter)
    assert adapter.supports_chat_api is True
    assert adapter.endpoint == "/chat/completions"
    assert "supports_chat_api" not in payload


def test_build_metadata_non_drum_payload_uses_default_adapter() -> None:
    dep = _deployment(None)
    payload = {
        "name": "weather",
        "description": "Get the weather",
        "base_url": "https://example.test",
        "endpoint": "/weather",
        "input_schema": {"type": "object", "properties": {}},
    }
    adapter = build_mcp_tool_metadata(dep, payload, supports_chat_api=False)
    assert isinstance(adapter, Metadata)
    assert adapter.name == "weather"
    assert adapter.endpoint == "/weather"
    assert adapter.metadata["supports_chat_api"] is False

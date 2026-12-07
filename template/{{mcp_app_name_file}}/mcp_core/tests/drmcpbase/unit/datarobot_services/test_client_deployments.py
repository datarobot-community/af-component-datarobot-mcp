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
"""Deployment-related calls of the async DataRobot client, against a fake HTTP client."""

import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import datarobot as dr
import pytest

from datarobot_genai_mcp.drmcpbase.datarobot_services.client import DataRobotClientWithAsyncAPI
from datarobot_genai_mcp.drmcpbase.datarobot_services.client import TimeMeasurement
from datarobot_genai_mcp.drmcpbase.datarobot_services.client import get_connect_timeout_in_second
from datarobot_genai_mcp.drmcpbase.datarobot_services.client import get_read_timeout_in_second

MODULE = "datarobot_genai_mcp.drmcpbase.datarobot_services.client"
HOST = "https://app.example.test"


class FakeRetryClient:
    """Answers GETs from a URL -> JSON map, or raises a configured error."""

    def __init__(self, responses: dict[str, Any], error: Exception | None = None) -> None:
        self.responses = responses
        self.error = error
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.close = AsyncMock()

    def get(self, url: str, headers: dict[str, str]) -> Any:
        self.calls.append((url, headers))
        resp = MagicMock()
        if self.error is not None:
            resp.raise_for_status.side_effect = self.error
        resp.json = AsyncMock(return_value=self.responses.get(url))
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=resp)
        ctx.__aexit__ = AsyncMock(return_value=None)
        return ctx


@pytest.fixture
def fake_http() -> Iterator[FakeRetryClient]:
    fake = FakeRetryClient({})
    with (
        patch(f"{MODULE}.get_async_https_session"),
        patch(f"{MODULE}.get_async_https_retry_client", return_value=fake),
    ):
        yield fake


def _url(path: str) -> str:
    return DataRobotClientWithAsyncAPI.get_api_v2_endpoint(HOST, path)


def test_time_measurements() -> None:
    assert TimeMeasurement.HOUR.to_numeric_value_in_second() == 3600
    assert TimeMeasurement.MINUTE.to_numeric_value_in_second() == 60
    assert get_connect_timeout_in_second() == 30
    assert get_read_timeout_in_second() == 60


async def test_unpaginate_follows_next_links(fake_http: FakeRetryClient) -> None:
    fake_http.responses = {
        "p1": {"data": [1, 2], "next": "p2"},
        "p2": {"data": [3], "next": None},
    }
    client = DataRobotClientWithAsyncAPI(HOST)
    items = [item async for item in client._unpaginate("p1", {"Authorization": "Bearer t"})]
    assert items == [1, 2, 3]
    assert [url for url, _ in fake_http.calls] == ["p1", "p2"]


async def test_list_mcp_deployment_ids_filters_on_target_type(fake_http: FakeRetryClient) -> None:
    fake_http.responses = {
        _url("/deployments/"): {
            "data": [
                {"id": "d1", "model": {"targetType": "MCP"}},
                {"id": "d2", "model": {"targetType": "Binary"}},
                {"id": "d3", "model": None},
                {"id": "d4"},
            ],
            "next": None,
        }
    }
    client = DataRobotClientWithAsyncAPI(HOST)
    assert await client._list_mcp_deployment_ids("tok") == ["d1"]
    assert fake_http.calls[0][1] == {"Authorization": "Bearer tok"}


async def test_list_tool_deployment_ids_filters_on_tool_tag(fake_http: FakeRetryClient) -> None:
    url = _url("/deployments") + "?tagValues=tool&tagKeys=tool"
    fake_http.responses = {
        url: {
            "data": [
                {"id": "d1", "tags": [{"name": "tool", "value": "tool"}]},
                {"id": "d2", "tags": [{"name": "tool", "value": "other"}]},
                {"id": "d3"},
            ],
            "next": None,
        }
    }
    client = DataRobotClientWithAsyncAPI(HOST)
    assert await client._list_mcp_tool_custom_model_deployment_ids("tok") == ["d1"]


async def test_get_datarobot_deployment_builds_sdk_object(fake_http: FakeRetryClient) -> None:
    fake_http.responses = {_url("/deployments/d1/"): {"id": "d1", "label": "My deployment"}}
    client = DataRobotClientWithAsyncAPI(HOST)
    deployment = await client._get_datarobot_deployment("d1", "tok")
    assert isinstance(deployment, dr.Deployment)
    assert deployment.id == "d1"
    assert deployment.label == "My deployment"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"drumServer": "flask", "modelMetadata": {"name": "m"}},
            {"drum_server": "flask", "model_metadata": {"name": "m"}},
        ),
        ([{"drumVersion": "1.0"}, {"drumVersion": "2.0"}], {"drum_version": "1.0"}),
        ([], {}),
        ("unexpected", {}),
    ],
)
async def test_directaccess_info_is_normalised(
    fake_http: FakeRetryClient, payload: Any, expected: dict[str, Any]
) -> None:
    fake_http.responses = {_url("/deployments/d1/directAccess/info/"): payload}
    client = DataRobotClientWithAsyncAPI(HOST)
    assert await client._get_deployment_directaccess_info("d1", "tok") == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"data": [{"name": "supports_chat_api", "supported": True}]}, True),
        ({"data": [{"name": "supports_chat_api", "supported": False}]}, False),
        ({"data": ["junk", {"name": "supports_chat_api"}]}, False),
        ({"data": [{"name": "something_else", "supported": True}]}, False),
        ({"data": None}, False),
        (None, False),
    ],
)
async def test_supports_chat_api_reads_capabilities(
    fake_http: FakeRetryClient, payload: Any, expected: bool
) -> None:
    fake_http.responses = {_url("/deployments/d1/capabilities/"): payload}
    client = DataRobotClientWithAsyncAPI(HOST)
    assert await client._get_deployment_supports_chat_api("d1", "tok") is expected


async def test_supports_chat_api_defaults_false_on_http_error(
    fake_http: FakeRetryClient, caplog: pytest.LogCaptureFixture
) -> None:
    fake_http.error = RuntimeError("503")
    client = DataRobotClientWithAsyncAPI(HOST)
    with caplog.at_level(logging.WARNING, logger=MODULE):
        assert await client._get_deployment_supports_chat_api("d1", "tok") is False
    assert "Could not fetch capabilities for deployment d1" in caplog.text

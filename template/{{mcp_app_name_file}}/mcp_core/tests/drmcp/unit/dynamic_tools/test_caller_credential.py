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

"""A deployment tool calls as whoever calls it, not as whoever registered it."""

import inspect
from collections.abc import Iterator
from functools import partial
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from aioresponses import aioresponses
from yarl import URL

from datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.config import get_request_auth_headers
from datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.register import (
    register_tool_of_datarobot_deployment,
)
from datarobot_genai_mcp.drmcpbase.dynamic_tools.external_tool import ExternalToolRegistrationConfig
from datarobot_genai_mcp.drmcpbase.dynamic_tools.external_tool import (
    _external_tool_callable_factory,
)
from datarobot_genai_mcp.drmcputils.auth import set_request_headers
from datarobot_genai_mcp.drmcputils.credentials import AuthResolutionStrategy
from datarobot_genai_mcp.drmcputils.credentials import DataRobotCredentials
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials

ENDPOINT = "https://dr.example/api/v2"
PREDICT_URL = "https://dr.example/api/v2/deployments/6513f86cd799439011abcdef/predictions"
REGISTERING_KEY = "cmVnaXN0ZXJpbmcta2V5OmV4cGlyZWQ"  # the builder's key, frozen in the tool
CALLER_KEY = "Y2FsbGVyLWtleTphY3RpdmU"
OKTA = "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJodHRwczovL2V4YW1wbGUub2t0YS5jb20ifQ.c2ln"


@pytest.fixture(autouse=True)
def clear_request_headers() -> Iterator[None]:
    set_request_headers({})
    yield
    set_request_headers({})


def _use_strategy(strategy: AuthResolutionStrategy, process_key: str = REGISTERING_KEY) -> Any:
    credentials = ToolsAuthCredentials(
        _env_file=None,
        auth_resolution_strategy=strategy,
        datarobot=DataRobotCredentials(
            _env_file=None, datarobot_api_token=process_key, datarobot_endpoint=ENDPOINT
        ),
    )
    return patch("datarobot_genai_mcp.drmcputils.auth.get_credentials", return_value=credentials)


def _serverless_deployment() -> MagicMock:
    deployment = MagicMock(id="6513f86cd799439011abcdef")
    deployment.prediction_environment = {"platform": "datarobotServerless"}
    return deployment


def caller_authorization_header() -> dict[str, str]:
    """Return the per-call headers registration wires into a serverless deployment's tool."""
    return get_request_auth_headers(_serverless_deployment())


class TestCallerAuthorizationHeader:
    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            pytest.param({"x-datarobot-api-key": CALLER_KEY}, CALLER_KEY, id="api-key"),
            pytest.param({"authorization": f"Token {CALLER_KEY}"}, CALLER_KEY, id="authz-token"),
            pytest.param({"x-datarobot-external-access-token": OKTA}, OKTA, id="xaa-okta"),
        ],
    )
    def test_the_callers_credential_is_sent_as_bearer(
        self, headers: dict[str, str], expected: str
    ) -> None:
        set_request_headers(headers)
        with _use_strategy(AuthResolutionStrategy.HTTP):
            assert caller_authorization_header() == {"Authorization": f"Bearer {expected}"}

    def test_a_call_without_a_credential_keeps_the_registered_header(self) -> None:
        with _use_strategy(AuthResolutionStrategy.HTTP):
            assert caller_authorization_header() == {}

    def test_config_strategy_uses_the_servers_own_key(self) -> None:
        set_request_headers({"x-datarobot-api-key": CALLER_KEY})
        with _use_strategy(AuthResolutionStrategy.CONFIG, process_key="c2VydmVyLWtleQ"):
            assert caller_authorization_header() == {"Authorization": "Bearer c2VydmVyLWtleQ"}


def _deployment_tool() -> ExternalToolRegistrationConfig:
    """Build a deployment tool as registration does: the registering key frozen in its headers."""
    return ExternalToolRegistrationConfig(
        name="churn_model",
        method="POST",
        base_url="https://dr.example/api/v2/deployments/6513f86cd799439011abcdef/",
        endpoint="predictions",
        headers={"Authorization": f"Bearer {REGISTERING_KEY}", "datarobot-key": "pred-server"},
        input_schema={"type": "object", "properties": {"query_params": {"type": "object"}}},
    )


async def _call_and_capture_headers() -> dict[str, str]:
    callable_fn = _external_tool_callable_factory(
        _deployment_tool(), allow_empty=True, auth_headers=caller_authorization_header
    )
    inputs = inspect.signature(callable_fn).parameters["inputs"].annotation()
    with (
        patch(
            "datarobot_genai_mcp.drmcpbase.dynamic_tools.external_tool.get_http_headers",
            return_value={},
        ),
        aioresponses() as api,
    ):
        api.post(PREDICT_URL, status=200, payload={"data": []})
        await callable_fn(inputs)
        (request,) = api.requests[("POST", URL(PREDICT_URL))]
    return dict(request.kwargs["headers"])


class TestDeploymentToolCall:
    @pytest.mark.asyncio
    async def test_it_sends_the_callers_credential_not_the_registering_key(self) -> None:
        # GIVEN a tool registered with the builder's key, and a call with the caller's own
        set_request_headers({"x-datarobot-api-key": CALLER_KEY})
        with _use_strategy(AuthResolutionStrategy.HTTP):
            # WHEN the tool is called
            sent = await _call_and_capture_headers()

        # THEN the deployment sees the caller, and the prediction server key is kept
        assert sent["Authorization"] == f"Bearer {CALLER_KEY}"
        assert REGISTERING_KEY not in str(sent)
        assert sent["datarobot-key"] == "pred-server"

    @pytest.mark.asyncio
    async def test_without_a_caller_credential_it_sends_the_registered_one(self) -> None:
        with _use_strategy(AuthResolutionStrategy.HTTP):
            sent = await _call_and_capture_headers()

        assert sent["Authorization"] == f"Bearer {REGISTERING_KEY}"


@pytest.mark.asyncio
async def test_registration_wires_the_caller_credential() -> None:
    deployment = _serverless_deployment()
    module = "datarobot_genai_mcp.drmcp.core.dynamic_tools.deployment.register"
    with (
        patch(f"{module}.create_deployment_tool_config", return_value=_deployment_tool()),
        patch(f"{module}.register_external_tool", new_callable=AsyncMock) as register,
    ):
        await register_tool_of_datarobot_deployment(deployment)

    register.assert_awaited_once()
    wired = register.await_args.kwargs["auth_headers"]
    assert isinstance(wired, partial)
    assert wired.func is get_request_auth_headers
    assert wired.args == (deployment,)

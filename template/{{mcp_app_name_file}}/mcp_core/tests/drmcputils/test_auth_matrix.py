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

"""The auth matrix: every way a caller's credential arrives, and what reaches DataRobot.

Each row goes through ``request_user_dr_sdk()`` to a mock DataRobot API that judges
credentials the way the Envoy gateway does: a JWT only as ``Bearer``, an API key as
``Bearer`` or ``Token`` (api-gateway-ext ``auth_api_key.go`` / ``auth_jwt.go``).
"""

import base64
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import datarobot as dr
import pytest
import responses
from datarobot.errors import ClientError

from datarobot_genai_mcp.drmcputils.auth import set_request_headers
from datarobot_genai_mcp.drmcputils.clients.datarobot import request_user_dr_sdk
from datarobot_genai_mcp.drmcputils.credentials import AuthResolutionStrategy
from datarobot_genai_mcp.drmcputils.credentials import DataRobotCredentials
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials

ENDPOINT = "https://dr.example/api/v2"


def _jwt(claims: dict[str, str]) -> str:
    def segment(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{segment({'alg': 'RS256', 'typ': 'JWT'})}.{segment(claims)}.c2lnbmF0dXJl"


KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"  # a DataRobot API key
OKTA = _jwt({"iss": "https://example.okta.com/oauth2/default", "sub": "00u1"})  # XAA
HYDRA = _jwt({"iss": "https://dr.example/hydra", "sub": "user-1"})  # Envoy impersonation
JWT = _jwt({"iss": "https://dr.example", "sub": "user-2"})  # any other JWT, e.g. minted

# What the mock API knows about each credential it may be sent.
KINDS = {KEY: "key", OKTA: "jwt", HYDRA: "jwt", JWT: "jwt"}


def _envoy_like(request: Any) -> tuple[int, dict[str, str], str]:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    accepted = {"key": ("Bearer", "Token"), "jwt": ("Bearer",)}.get(KINDS.get(token, ""), ())
    if scheme in accepted:
        return 200, {}, json.dumps({"versionString": "2.99"})
    return 401, {}, json.dumps({"message": "Unauthorized"})


@pytest.fixture
def api() -> Iterator[responses.RequestsMock]:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        mock.add_callback(responses.GET, f"{ENDPOINT}/version/", callback=_envoy_like)
        yield mock


@pytest.fixture(autouse=True)
def clear_request_headers() -> Iterator[None]:
    set_request_headers({})
    yield
    set_request_headers({})


def _use_credentials(strategy: AuthResolutionStrategy, token: str = "") -> Any:
    credentials = ToolsAuthCredentials(
        _env_file=None,
        auth_resolution_strategy=strategy,
        datarobot=DataRobotCredentials(
            _env_file=None, datarobot_api_token=token, datarobot_endpoint=ENDPOINT
        ),
    )
    return patch.multiple(
        "datarobot_genai_mcp.drmcputils.auth", get_credentials=lambda: credentials
    ), patch.multiple(
        "datarobot_genai_mcp.drmcputils.clients.datarobot", get_credentials=lambda: credentials
    )


def _sent_authorization(api: responses.RequestsMock) -> str:
    with request_user_dr_sdk(headers_auth_only=True):
        pass
    return api.calls[-1].request.headers["Authorization"]


@pytest.mark.parametrize(
    ("headers", "sent"),
    [
        # DataRobot's hosted MCP server today: DataRobot's GenAI key
        pytest.param(
            {"x-datarobot-authorization": f"Bearer {KEY}"}, f"Bearer {KEY}", id="dr-authz-key"
        ),
        pytest.param(
            {"x-datarobot-authorization": f"Bearer {JWT}"}, f"Bearer {JWT}", id="dr-authz-jwt"
        ),
        # a workload agent without XAA adds its key
        pytest.param({"x-datarobot-api-key": KEY}, f"Bearer {KEY}", id="api-key-key"),
        pytest.param({"x-datarobot-api-key": JWT}, f"Bearer {JWT}", id="api-key-jwt"),
        # Okta over Cross-App Access: only the external token arrives
        pytest.param({"x-datarobot-external-access-token": OKTA}, f"Bearer {OKTA}", id="xaa-okta"),
        pytest.param({"x-datarobot-api-token": KEY}, f"Bearer {KEY}", id="api-token-key"),
        pytest.param({"x-datarobot-api-token": JWT}, f"Bearer {JWT}", id="api-token-jwt"),
        # a direct call with a key, either scheme
        pytest.param({"authorization": f"Bearer {KEY}"}, f"Bearer {KEY}", id="authz-bearer-key"),
        pytest.param({"authorization": f"Bearer {KEY}"}, f"Bearer {KEY}", id="authz-token-key"),
        # behind Envoy: a key caller arrives with a Hydra impersonation token
        pytest.param(
            {"authorization": f"Bearer {HYDRA}"}, f"Bearer {HYDRA}", id="envoy-key-caller"
        ),
        # behind Envoy, an Okta caller: the Okta token outranks the Hydra one (decision D1 = B)
        pytest.param(
            {"authorization": f"Bearer {HYDRA}", "x-datarobot-external-access-token": OKTA},
            f"Bearer {OKTA}",
            id="envoy-okta-caller",
        ),
    ],
)
def test_header_credentials(
    api: responses.RequestsMock, headers: dict[str, str], sent: str
) -> None:
    # GIVEN a caller's headers on an http-strategy server
    set_request_headers(headers)
    first, second = _use_credentials(AuthResolutionStrategy.HTTP, token=KEY)

    # WHEN a tool makes a DataRobot call for that caller
    with first, second:
        authorization = _sent_authorization(api)

    # THEN DataRobot receives the caller's credential, always as Bearer
    # (DataRobot accepts API keys that way too)
    assert authorization == sent


@pytest.mark.parametrize(
    ("token", "sent"),
    [
        pytest.param(KEY, f"Bearer {KEY}", id="config-key"),
        pytest.param(JWT, f"Bearer {JWT}", id="config-jwt"),
    ],
)
def test_config_credentials(api: responses.RequestsMock, token: str, sent: str) -> None:
    # GIVEN a single-user server (strategy config), and a caller header it must ignore
    set_request_headers({"authorization": f"Bearer {HYDRA}"})
    first, second = _use_credentials(AuthResolutionStrategy.CONFIG, token=token)

    with first, second:
        authorization = _sent_authorization(api)

    assert authorization == sent


def test_the_mock_api_rejects_a_jwt_sent_as_token(api: responses.RequestsMock) -> None:
    """The matrix means something only if the mock refuses what Envoy refuses."""
    with pytest.raises(ClientError) as excinfo:
        dr.Client(token=OKTA, endpoint=ENDPOINT)  # the SDK's default scheme is Token

    assert excinfo.value.status_code == 401

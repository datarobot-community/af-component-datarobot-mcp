# Copyright 2026 DataRobot, Inc. and its affiliates.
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

"""Third-party provider tokens come from the token broker, else the request header."""

from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcputils.auth import get_oauth_access_token_with_header_fallback
from datarobot_genai_mcp.drmcputils.auth import set_request_headers
from datarobot_genai_mcp.drmcputils.credentials import AuthResolutionStrategy
from datarobot_genai_mcp.drmcputils.credentials import DataRobotCredentials
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials
from datarobot_genai_mcp.drmcputils.exceptions import ToolError
from datarobot_genai_mcp.drmcputils.token_broker import BrokerUnavailableError
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import MintedToken
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError
from datarobot_genai_mcp.drmcputils.token_broker import Principal
from datarobot_genai_mcp.drmcputils.token_broker import TokenTarget
from datarobot_genai_mcp.drmcputils.token_broker import install_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import use_principal

_PRINCIPAL = Principal(
    tenant_id="t1", org_id=None, user_id="u1", subject_token=None, source="api_key"
)


class _Broker:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.asked: list[TokenTarget] = []

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        self.asked.append(target)
        if self.error:
            raise self.error
        return MintedToken("broker-token", datetime.now(UTC) + timedelta(minutes=5))


@pytest.fixture(autouse=True)
def clean_state() -> Iterator[None]:
    set_request_headers({})
    install_token_broker(None)
    yield
    set_request_headers({})
    install_token_broker(None)


def _strategy(strategy: AuthResolutionStrategy) -> object:
    credentials = ToolsAuthCredentials(
        _env_file=None,
        auth_resolution_strategy=strategy,
        datarobot=DataRobotCredentials(_env_file=None, datarobot_api_token="k"),
    )
    return patch("datarobot_genai_mcp.drmcputils.auth.get_credentials", return_value=credentials)


async def _jira() -> str | ToolError:
    return await get_oauth_access_token_with_header_fallback(
        "jira", display_name="Jira", access_token_header_segment="jira"
    )


async def test_without_a_broker_the_header_token_is_used() -> None:
    set_request_headers({"x-datarobot-jira-access-token": "Bearer header-token"})
    with _strategy(AuthResolutionStrategy.HTTP):
        assert await _jira() == "header-token"


async def test_without_a_broker_or_header_it_says_how_to_fix_it() -> None:
    with _strategy(AuthResolutionStrategy.HTTP):
        result = await _jira()
    assert isinstance(result, ToolError)
    assert "x-datarobot-jira-access-token" in str(result)


async def test_with_a_broker_its_token_wins_over_the_header() -> None:
    # GIVEN a broker that can mint, and a header token as well
    broker = _Broker()
    install_token_broker(broker)
    set_request_headers({"x-datarobot-jira-access-token": "header-token"})
    with _strategy(AuthResolutionStrategy.HTTP), use_principal(_PRINCIPAL):
        token = await _jira()
    assert token == "broker-token"
    assert [t.audience for t in broker.asked] == ["urn:datarobot:provider:jira"]


async def test_a_broker_without_a_user_leaves_it_to_the_header() -> None:
    # GIVEN a broker, but a request that names no user (no principal)
    broker = _Broker()
    install_token_broker(broker)
    set_request_headers({"x-datarobot-jira-access-token": "header-token"})
    with _strategy(AuthResolutionStrategy.HTTP):
        token = await _jira()
    # THEN the header is used and the broker is never asked
    assert token == "header-token"
    assert broker.asked == []


@pytest.mark.parametrize(
    "refusal",
    [
        NotGrantedError("not_connected", "connect jira in DataRobot"),
        ConsentRequiredError("connection_required", "https://c", provider="jira"),
        BrokerUnavailableError("unavailable", "the OAuth service failed"),
    ],
)
async def test_when_the_broker_cannot_mint_the_header_token_is_used(refusal: Exception) -> None:
    # GIVEN a broker that refuses, and the caller's own provider token in the header
    broker = _Broker(refusal)
    install_token_broker(broker)
    set_request_headers({"x-datarobot-jira-access-token": "Bearer header-token"})
    with _strategy(AuthResolutionStrategy.HTTP), use_principal(_PRINCIPAL):
        token = await _jira()
    # THEN the broker was asked first, and the header token is the fallback
    assert len(broker.asked) == 1
    assert token == "header-token"


async def test_a_broker_refusal_goes_out_unchanged_without_a_header() -> None:
    install_token_broker(
        _Broker(ConsentRequiredError("connection_required", "https://c", provider="jira"))
    )
    with (
        _strategy(AuthResolutionStrategy.HTTP),
        use_principal(_PRINCIPAL),
        pytest.raises(ConsentRequiredError),
    ):
        await _jira()


async def test_config_strategy_is_refused() -> None:
    with _strategy(AuthResolutionStrategy.CONFIG):
        result = await _jira()
    assert isinstance(result, ToolError)
    assert "auth_resolution_strategy=config" in str(result)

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

"""The process's own DataRobot token: an installed local token source wins over the key."""

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcputils.auth import process_datarobot_token
from datarobot_genai_mcp.drmcputils.auth import resolve_datarobot_token
from datarobot_genai_mcp.drmcputils.auth import set_request_headers
from datarobot_genai_mcp.drmcputils.clients.datarobot import get_datarobot_access_token
from datarobot_genai_mcp.drmcputils.credentials import AuthResolutionStrategy
from datarobot_genai_mcp.drmcputils.credentials import DataRobotCredentials
from datarobot_genai_mcp.drmcputils.credentials import ToolsAuthCredentials
from datarobot_genai_mcp.drmcputils.token_sources import install_local_token_source


class _Source:
    def __init__(self, token: str) -> None:
        self.token = token

    def get_token(self) -> str:
        return self.token


@pytest.fixture(autouse=True)
def clean_state() -> Iterator[None]:
    install_local_token_source(None)
    set_request_headers({})
    yield
    install_local_token_source(None)
    set_request_headers({})


def _credentials(strategy: AuthResolutionStrategy, key: str = "env-key") -> ToolsAuthCredentials:
    return ToolsAuthCredentials(
        _env_file=None,
        auth_resolution_strategy=strategy,
        datarobot=DataRobotCredentials(_env_file=None, datarobot_api_token=key),
    )


def test_without_a_source_it_is_the_configured_key() -> None:
    with patch(
        "datarobot_genai_mcp.drmcputils.auth.get_credentials",
        return_value=_credentials(AuthResolutionStrategy.CONFIG),
    ):
        assert process_datarobot_token() == "env-key"


def test_an_installed_source_wins_and_is_read_every_time() -> None:
    # GIVEN a refreshing token source installed by a single-user server (datarobot-mcp)
    source = _Source("first")
    install_local_token_source(source)
    with patch(
        "datarobot_genai_mcp.drmcputils.auth.get_credentials",
        return_value=_credentials(AuthResolutionStrategy.CONFIG),
    ):
        assert process_datarobot_token() == "first"
        source.token = "refreshed"
        # THEN the refreshed token is used, never the configured key
        assert resolve_datarobot_token() == "refreshed"


def test_an_empty_key_and_no_source_is_none() -> None:
    with patch(
        "datarobot_genai_mcp.drmcputils.auth.get_credentials",
        return_value=_credentials(AuthResolutionStrategy.CONFIG, key=""),
    ):
        assert process_datarobot_token() is None


def test_the_sdk_client_fallback_uses_the_installed_source() -> None:
    # GIVEN no caller headers, and startup work that may use the process's own token
    install_local_token_source(_Source("source-token"))
    with (
        patch(
            "datarobot_genai_mcp.drmcputils.auth.get_credentials",
            return_value=_credentials(AuthResolutionStrategy.HTTP),
        ),
        patch(
            "datarobot_genai_mcp.drmcputils.clients.datarobot.get_credentials",
            return_value=_credentials(AuthResolutionStrategy.HTTP),
        ),
    ):
        assert get_datarobot_access_token(headers_auth_only=False) == "source-token"

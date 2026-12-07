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

from unittest.mock import MagicMock
from unittest.mock import patch

import datarobot as dr
import pytest

from datarobot_genai_mcp.drmcputils.auth import set_request_headers
from datarobot_genai_mcp.drmcputils.clients.datarobot import request_user_dr_sdk
from datarobot_genai_mcp.drmcputils.exceptions import ToolError

_MODULE = "datarobot_genai_mcp.drmcputils.clients.datarobot"


class TestRequestUserDrSdk:
    @patch(f"{_MODULE}.client_configuration")
    @patch(f"{_MODULE}.get_credentials")
    def test_uses_token_from_authorization_header(
        self, mock_get_creds, mock_client_configuration
    ) -> None:
        set_request_headers({"authorization": "Bearer header-token"})
        mock_creds = MagicMock()
        mock_creds.datarobot.datarobot_endpoint = "https://test.datarobot.com/api/v2"
        mock_get_creds.return_value = mock_creds

        with request_user_dr_sdk(headers_auth_only=False) as sdk:
            assert sdk is dr

        mock_client_configuration.assert_called_once_with(
            token="header-token", endpoint="https://test.datarobot.com/api/v2", token_type="Bearer"
        )

    @patch(f"{_MODULE}.get_credentials")
    def test_raises_tool_error_when_no_token_in_headers(self, mock_get_creds) -> None:
        set_request_headers({})
        mock_creds = MagicMock()
        mock_creds.datarobot.datarobot_api_token = "credential-token"
        mock_get_creds.return_value = mock_creds

        with pytest.raises(ToolError, match="DataRobot API token not found"):
            with request_user_dr_sdk(headers_auth_only=True):
                pass

    @patch(f"{_MODULE}.client_configuration")
    @patch(f"{_MODULE}.get_credentials")
    def test_uses_datarobot_api_token_when_no_headers(
        self, mock_get_creds, mock_client_configuration
    ) -> None:
        set_request_headers({})
        mock_creds = MagicMock()
        mock_creds.datarobot.datarobot_api_token = "env-api-token"
        mock_creds.datarobot.datarobot_endpoint = "https://app.datarobot.com/api/v2"
        mock_get_creds.return_value = mock_creds

        with request_user_dr_sdk(headers_auth_only=False) as sdk:
            assert sdk is dr

        mock_client_configuration.assert_called_once_with(
            token="env-api-token", endpoint="https://app.datarobot.com/api/v2", token_type="Bearer"
        )

    @patch(f"{_MODULE}.client_configuration")
    @patch(f"{_MODULE}.get_credentials")
    @patch(f"{_MODULE}.DRContext")
    def test_resets_dr_context_use_case(
        self, mock_dr_context, mock_get_creds, mock_client_configuration
    ) -> None:
        with patch(f"{_MODULE}.resolve_datarobot_token", return_value="tok"):
            mock_creds = MagicMock()
            mock_creds.datarobot.datarobot_endpoint = "https://test.datarobot.com/api/v2"
            mock_get_creds.return_value = mock_creds
            mock_dr_context.use_case = "some-use-case"

            with request_user_dr_sdk():
                pass

            assert mock_dr_context.use_case is None

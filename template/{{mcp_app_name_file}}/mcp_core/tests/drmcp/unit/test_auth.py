# Copyright 2025 DataRobot, Inc. and its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from fastmcp.server.dependencies import get_http_headers

from datarobot_genai_mcp.drmcpbase.middleware import RequestHeadersMiddleware
from datarobot_genai_mcp.drmcpbase.middleware import read_http_headers


class TestReadHttpHeaders:
    """Test that middleware reads authorization headers via include_all=True."""

    def test_fastmcp_strips_auth_headers_by_default(self) -> None:
        """Confirm fastmcp 3.x strips authorization without include_all."""
        fake_request = MagicMock()
        fake_request.headers = MagicMock()
        fake_request.headers.items.return_value = [
            ("authorization", "Bearer token123"),
            ("x-datarobot-api-token", "dr-token-456"),
            ("x-custom", "keep-me"),
        ]

        with patch("fastmcp.server.dependencies.get_http_request", return_value=fake_request):
            default_headers = get_http_headers()
            all_headers = get_http_headers(include_all=True)

        assert "authorization" not in default_headers
        assert "x-custom" in default_headers
        assert "authorization" in all_headers
        assert all_headers["authorization"] == "Bearer token123"

    def test_middleware_read_http_headers_passes_include_all(self) -> None:
        """Verify middleware _read_http_headers passes include_all=True."""
        with patch("datarobot_genai_mcp.drmcpbase.middleware.get_http_headers") as mock_get_headers:
            mock_get_headers.return_value = {"authorization": "Bearer token123"}
            result = read_http_headers()

            mock_get_headers.assert_called_once_with(include_all=True)
            assert result == {"authorization": "Bearer token123"}


class TestRequestHeadersMiddleware:
    async def test_hands_each_tool_calls_headers_to_the_injector(self) -> None:
        # GIVEN the middleware wired to an injector
        injected: list[dict[str, str]] = []
        middleware = RequestHeadersMiddleware(injected.append)
        call_next = AsyncMock(return_value="result")
        headers = {"authorization": "Bearer caller-key", "x-custom": "v"}

        # WHEN a tool is called
        with patch(
            "datarobot_genai_mcp.drmcpbase.middleware.read_http_headers", return_value=headers
        ):
            result = await middleware.on_call_tool(MagicMock(), call_next)

        # THEN the injector saw the headers and the call went through unchanged
        assert injected == [headers]
        assert result == "result"

    async def test_unreadable_headers_inject_an_empty_dict(self) -> None:
        injected: list[dict[str, str]] = []
        middleware = RequestHeadersMiddleware(injected.append)

        with patch(
            "datarobot_genai_mcp.drmcpbase.middleware.read_http_headers",
            side_effect=RuntimeError("no request"),
        ):
            await middleware.on_call_tool(MagicMock(), AsyncMock())

        assert injected == [{}]

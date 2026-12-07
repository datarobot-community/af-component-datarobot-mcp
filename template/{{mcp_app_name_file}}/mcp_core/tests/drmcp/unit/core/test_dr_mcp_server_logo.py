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
import io
from contextlib import redirect_stderr
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from rich.console import Console

from datarobot_genai_mcp import __version__
from datarobot_genai_mcp.drmcp.core import dr_mcp_server_logo
from datarobot_genai_mcp.drmcp.core.dr_mcp_server_logo import _apply_green
from datarobot_genai_mcp.drmcp.core.dr_mcp_server_logo import log_server_custom_banner

GREEN = "\x1b[38;2;129;251;165m"
RESET = "\x1b[39m"


def test_apply_green_wraps_non_empty_lines_only() -> None:
    assert _apply_green("ab\n\ncd\n") == f"{GREEN}ab{RESET}\n\n{GREEN}cd{RESET}\n"


def test_logo_constant_is_green() -> None:
    assert dr_mcp_server_logo.DR_LOGO_ASCII.lstrip("\n").startswith(GREEN)


def _render(**kwargs: object) -> str:
    """Render the banner to a wide, plain-text console and return the output."""
    server = MagicMock()
    server.name = "my-server"
    buffer = io.StringIO()

    def console_factory(stderr: bool = False) -> Console:
        assert stderr is True
        return Console(file=buffer, width=200, color_system=None, force_terminal=False)

    with patch.object(dr_mcp_server_logo, "Console", side_effect=console_factory):
        log_server_custom_banner(server, **kwargs)  # type: ignore[arg-type]
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("transport", "label"),
    [("http", "HTTP"), ("streamable-http", "HTTP"), ("sse", "SSE")],
)
def test_banner_shows_http_details(transport: str, label: str) -> None:
    out = _render(
        transport=transport,
        host="127.0.0.1",
        port=8080,
        path="/mcp/",
        tools_count=5,
        prompts_count=2,
        resources_count=1,
    )
    assert "my-server" in out
    assert label in out
    assert f"DataRobot MCP Server {__version__}" in out
    assert "5 tools, 2 prompts, 1 resources" in out
    assert "http://127.0.0.1:8080/mcp/" in out
    assert "https://docs.datarobot.com" in out


def test_banner_url_without_path() -> None:
    out = _render(transport="http", host="localhost", port=9000)
    assert "http://localhost:9000" in out
    assert "http://localhost:9000/" not in out


def test_banner_stdio_has_no_server_url() -> None:
    out = _render(transport="stdio", tools_count=0, prompts_count=0, resources_count=0)
    assert "STDIO" in out
    assert "Server URL" not in out
    assert "0 tools, 0 prompts, 0 resources" in out


def test_banner_writes_to_stderr_by_default() -> None:
    server = MagicMock()
    server.name = "stderr-server"
    buffer = io.StringIO()
    with redirect_stderr(buffer):
        log_server_custom_banner(server, "stdio")
    assert "stderr-server" in buffer.getvalue()


def test_banner_shows_an_unknown_transport_as_given() -> None:
    out = _render(transport="websocket", tools_count=0, prompts_count=0, resources_count=0)

    assert "websocket" in out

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
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from rich.console import Console

from datarobot_genai_mcp import __version__
from datarobot_genai_mcp.drmcp.core import dr_mcp_server_logo
from datarobot_genai_mcp.drmcp.core.dr_mcp_server_logo import _apply_green
from datarobot_genai_mcp.drmcp.core.dr_mcp_server_logo import app_release_version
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


def test_banner_title_shows_the_release_and_the_code_version_is_a_row() -> None:
    out = _render(transport="stdio", release_version="11.14.0")

    assert "DataRobot MCP Server 11.14.0" in out
    assert f"Server code: {__version__}" in out


def test_banner_title_is_the_code_version_without_a_release() -> None:
    out = _render(transport="stdio", release_version=None)

    assert f"DataRobot MCP Server {__version__}" in out
    assert "Server code:" not in out


def _project(root: Path, project_file: str | None) -> list[tuple[str, str]]:
    """Make a project folder with an `app` package; return the folders `app/main.py` passes."""
    (root / "app" / "tools").mkdir(parents=True)
    if project_file is not None:
        (root / "pyproject.toml").write_text(project_file, encoding="utf-8")
    return [
        (str(root / "app" / "tools"), "app.tools"),
        (str(root / "app" / "routes"), "app.routes"),
    ]


def test_the_release_is_the_version_of_the_project_file_beside_the_app(tmp_path: Path) -> None:
    paths = _project(tmp_path, '[project]\nname = "a_project"\nversion = "11.14.0"\n')

    assert app_release_version(paths) == "11.14.0"


@pytest.mark.parametrize(
    "project_file",
    [
        None,
        "not = [valid toml",
        '[project]\nname = "a_project"\n',
        '[project]\nname = "a_project"\nversion = 11\n',
        '[project]\nname = "a_project"\nversion = ""\n',
        '[project]\nname = "a_project"\nversion = "0.0.0"\n',
    ],
    ids=["no-file", "unreadable", "no-version", "not-text", "empty", "placeholder"],
)
def test_no_usable_release_is_none_and_never_an_error(
    tmp_path: Path, project_file: str | None
) -> None:
    assert app_release_version(_project(tmp_path, project_file)) is None


@pytest.mark.parametrize("paths", [None, []], ids=["none", "empty"])
def test_a_server_without_project_folders_has_no_release(
    paths: list[tuple[str, str]] | None,
) -> None:
    assert app_release_version(paths) is None


def test_folders_that_do_not_match_their_package_have_no_release(tmp_path: Path) -> None:
    """The prefix says where the import root is; a folder that disagrees is not trusted."""
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "11.14.0"\n', encoding="utf-8")

    assert app_release_version([(str(tmp_path / "other"), "app.tools")]) is None
    assert app_release_version([(str(tmp_path / "app" / "tools"), "")]) is None

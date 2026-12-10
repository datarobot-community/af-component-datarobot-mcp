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

"""Build the server the way app/main.py does and talk to it through an MCP client.

This runs on this app's own lock, so a dependency bump that breaks server start,
tool loading, user extensions or tool calls fails here, before any deploy.
"""

import json
import os
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest
from datarobot_genai_mcp.drmcp import create_mcp_server
from datarobot_genai_mcp.drmcp.core import config as config_module
from fastmcp import Client
from fastmcp.exceptions import ToolError

from app.core.server_lifecycle import ServerLifecycle
from app.core.user_config import get_user_config
from app.core.user_credentials import get_user_credentials
from app.tools.user_tools import user_tool_example

APP_DIR = Path(__file__).resolve().parents[2]
# The tool catalog snapshot the MCP server code is tested against. A project that
# dropped that code's own tests has no snapshot, so the catalog test skips there.
CATALOG = (
    APP_DIR.parent / "mcp_core" / "tests" / "data" / "tool_catalog_genai_0.34.1.json"
)
FAMILIES = [
    "PREDICTIVE", "JIRA", "CONFLUENCE", "GDRIVE", "MICROSOFT_GRAPH", "PERPLEXITY",
    "TAVILY", "DR_DOCS", "USE_CASE", "CODE_EXECUTION", "OPTIMIZATION", "VDB",
    "WORKLOAD", "FILES_API",
]  # fmt: skip
PREDICTIVE_PREFIXES = ("catalog_", "deployment_", "modeling_", "models_", "predict_")


@pytest.fixture
def no_datarobot(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No credentials and no startup calls to DataRobot; every tool family off."""
    monkeypatch.delenv("DATAROBOT_API_TOKEN", raising=False)
    monkeypatch.delenv("MCP_CLI_CONFIGS", raising=False)
    monkeypatch.setenv("MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP", "false")
    monkeypatch.setenv("MCP_SERVER_REGISTER_DYNAMIC_PROMPTS_ON_STARTUP", "false")
    monkeypatch.setenv("OTEL_ENABLED", "false")
    for family in FAMILIES:
        monkeypatch.setenv(f"ENABLE_{family}_TOOLS", "false")
    monkeypatch.setattr(config_module, "_config", None)
    yield
    config_module._config = None


def _build_server(
    extra_tool_dir: Path | None = None,
) -> object:
    """The server exactly as app/main.py builds it, plus an optional tools folder."""
    module_paths = [
        (os.path.join(APP_DIR, "tools"), "app.tools"),
        (os.path.join(APP_DIR, "prompts"), "app.prompts"),
        (os.path.join(APP_DIR, "resources"), "app.resources"),
        (os.path.join(APP_DIR, "routes"), "app.routes"),
    ]
    if extra_tool_dir is not None:
        module_paths.append((str(extra_tool_dir), extra_tool_dir.name))
    return create_mcp_server(
        config_factory=get_user_config,
        credentials_factory=get_user_credentials,
        lifecycle=ServerLifecycle(),
        additional_module_paths=module_paths,
        transport="streamable-http",
        load_native_mcp_tools=True,
    )


async def _tool_names(server: object) -> set[str]:
    async with Client(server._mcp) as client:  # type: ignore[attr-defined]
        return {tool.name for tool in await client.list_tools()}


@pytest.mark.usefixtures("no_datarobot")
async def test_predictive_tools_are_served(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_PREDICTIVE_TOOLS", "true")

    names = await _tool_names(_build_server())

    predictive = {n for n in names if n.startswith(PREDICTIVE_PREFIXES)}
    assert len(predictive) == 34, sorted(predictive)
    assert {"deployment_get_list", "predict_score_inline_realtime"} <= predictive


@pytest.mark.skipif(
    not CATALOG.exists(), reason="the tool catalog comes with mcp_core's tests"
)
@pytest.mark.usefixtures("no_datarobot")
async def test_every_family_serves_the_package_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for family in FAMILIES:
        monkeypatch.setenv(f"ENABLE_{family}_TOOLS", "true")
    expected = set(json.loads(CATALOG.read_text()))

    names = await _tool_names(_build_server())

    assert sorted(expected - names) == [], (
        "tools the package catalog has but the app lost"
    )


@pytest.mark.usefixtures("no_datarobot")
async def test_a_user_tool_is_served_and_callable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The loader imports "<prefix>.<module>", as it does app.tools in the app.
    monkeypatch.syspath_prepend(str(tmp_path))
    tool_dir = tmp_path / "smoke_user_tools"
    tool_dir.mkdir()
    (tool_dir / "__init__.py").write_text("")
    (tool_dir / "echo_tool.py").write_text(
        textwrap.dedent(
            '''
            from datarobot_genai_mcp.drmcp import dr_mcp_tool


            @dr_mcp_tool(tags={"user", "smoke"})
            async def smoke_echo(text: str) -> str:
                """Return the text it was given."""
                return f"echo: {text}"
            '''
        )
    )

    server = _build_server(extra_tool_dir=tool_dir)
    async with Client(server._mcp) as client:  # type: ignore[attr-defined]
        names = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool("smoke_echo", {"text": "hello"})

    assert "smoke_echo" in names
    assert result.data == "echo: hello"


async def test_the_template_user_tool_validates_its_argument() -> None:
    with pytest.raises(ToolError, match="cannot be empty"):
        await user_tool_example("  ")

    result = await user_tool_example("value")

    assert result.structured_content == {"message": "user tool example"}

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

"""The builtin tool catalog is the one datarobot-genai 0.34.1 served.

``tests/data/tool_catalog_genai_0.34.1.json`` was dumped from a datarobot-genai[drmcp]
0.34.1 server with every tool family on: each tool's name, parameters and required
parameters. A tool that disappears, is renamed or changes its arguments fails here.
When a change is intended, update the snapshot in the same change.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from datarobot_genai_mcp.drmcp import create_mcp_server
from datarobot_genai_mcp.drmcp.core import config as config_module
from datarobot_genai_mcp.drmcpbase.dynamic_tools.enums import DataRobotMCPToolCategory

SNAPSHOT = Path(__file__).resolve().parents[2] / "data" / "tool_catalog_genai_0.34.1.json"
FAMILIES = [
    "PREDICTIVE", "JIRA", "CONFLUENCE", "GDRIVE", "MICROSOFT_GRAPH", "PERPLEXITY",
    "TAVILY", "DR_DOCS", "USE_CASE", "VDB", "WORKLOAD", "FILES_API",
]  # fmt: skip


@pytest.fixture
def every_family_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for family in FAMILIES:
        monkeypatch.setenv(f"ENABLE_{family}_TOOLS", "true")
    monkeypatch.setenv("MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP", "false")
    monkeypatch.setenv("MCP_SERVER_REGISTER_DYNAMIC_PROMPTS_ON_STARTUP", "false")
    monkeypatch.delenv("MCP_CLI_CONFIGS", raising=False)
    monkeypatch.setattr(config_module, "_config", None)


def _catalog(tools: list[Any]) -> dict[str, dict[str, list[str]]]:
    """Name, parameters and required parameters of each builtin tool.

    Only the package's BUILT_IN_TOOL entries: other tests register their own tools on the
    shared server.
    """
    catalog = {}
    for tool in tools:
        if (tool.meta or {}).get("tool_category") != DataRobotMCPToolCategory.BUILT_IN_TOOL.name:
            continue
        fn = getattr(tool, "fn", None)
        if fn is not None and getattr(fn, "__module__", "").startswith("tests."):
            continue  # a test-only tool another test module registered
        schema = tool.parameters or {}
        catalog[tool.name] = {
            "params": sorted(schema.get("properties", {})),
            "required": sorted(schema.get("required", [])),
        }
    return catalog


@pytest.mark.usefixtures("every_family_on")
async def test_the_builtin_tools_match_datarobot_genai_0_34_1() -> None:
    expected = json.loads(SNAPSHOT.read_text())
    server = create_mcp_server(transport="stdio", load_native_mcp_tools=True)

    actual = _catalog(await server._mcp.list_tools())

    assert sorted(set(expected) - set(actual)) == [], "tools no longer served"
    assert sorted(set(actual) - set(expected)) == [], "new tools: update the snapshot"
    changed = {n: (expected[n], actual[n]) for n in expected if expected[n] != actual[n]}
    assert changed == {}, "tool arguments changed"

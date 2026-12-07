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

"""DatarobotPackagedTools and build_packaged_server: the packaged DataRobot tools' contract."""

import dataclasses
import importlib.util
import inspect
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcp import DatarobotPackagedTools
from datarobot_genai_mcp.drmcp import build_packaged_server
from datarobot_genai_mcp.drmcp.core.config import MCPServerConfig
from datarobot_genai_mcp.drmcp.core.tool_config import DATAROBOT_TOOL_TYPES
from datarobot_genai_mcp.drmcp.packaged_server import run_sync


class TestDatarobotPackagedTools:
    def test_defaults_mount_every_tool_under_its_own_name(self) -> None:
        packaged = DatarobotPackagedTools()

        assert (packaged.tools, packaged.namespace) == (None, None)

    def test_is_frozen(self) -> None:
        with pytest.raises(dataclasses.FrozenInstanceError):
            DatarobotPackagedTools().tools = "dr_predictive"  # type: ignore[misc]

    @pytest.mark.parametrize("namespace", ["dr", "datarobot", "dr_tools_2", "a" * 20])
    def test_accepts_a_valid_namespace(self, namespace: str) -> None:
        assert DatarobotPackagedTools(namespace=namespace).namespace == namespace

    @pytest.mark.parametrize(
        "namespace",
        [
            pytest.param("", id="empty"),
            pytest.param("a" * 21, id="too-long"),
            pytest.param("DR", id="upper-case"),
            pytest.param("2dr", id="leading-digit"),
            pytest.param("dr__x", id="double-underscore"),
            pytest.param("dr_", id="trailing-underscore"),
            pytest.param("dr-tools", id="hyphen"),
        ],
    )
    def test_rejects_an_invalid_namespace(self, namespace: str) -> None:
        with pytest.raises(ValueError, match="Invalid packaged-tools namespace"):
            DatarobotPackagedTools(namespace=namespace)


class TestFromEnv:
    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_unset_or_blank_mounts_nothing(self, value: str | None) -> None:
        config = MagicMock(datarobot_packaged_tools=value)

        with patch("datarobot_genai_mcp.drmcp.packaged_server.get_config", return_value=config):
            assert DatarobotPackagedTools.from_env() is None

    def test_set_mounts_those_tools(self) -> None:
        config = MagicMock(datarobot_packaged_tools=" dr_predictive,dr_use_cases ")

        with patch("datarobot_genai_mcp.drmcp.packaged_server.get_config", return_value=config):
            packaged = DatarobotPackagedTools.from_env()

        assert packaged == DatarobotPackagedTools(tools="dr_predictive,dr_use_cases")

    def test_the_setting_reads_datarobot_packaged_tools(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATAROBOT_PACKAGED_TOOLS", "dr_predictive")

        assert MCPServerConfig().datarobot_packaged_tools == "dr_predictive"


class TestBuildPackagedServer:
    def test_takes_keywords_only(self) -> None:
        parameters = inspect.signature(build_packaged_server).parameters

        assert {name: (p.kind, p.default) for name, p in parameters.items()} == {
            "tools": (inspect.Parameter.KEYWORD_ONLY, None),
        }

    def test_serves_every_datarobot_tool_and_no_connector(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # GIVEN connector flags switched on, which the packaged server must ignore
        monkeypatch.setenv("ENABLE_TAVILY_TOOLS", "true")
        monkeypatch.setenv("ENABLE_JIRA_TOOLS", "true")

        # WHEN the packaged server is built
        tools = run_sync(build_packaged_server().list_tools(run_middleware=False))

        # THEN it holds tools from every DataRobot family and from no connector family,
        # all marked built-in (a tool registered with enabled=False stays hidden)
        names = {tool.name for tool in tools}
        datarobot, connectors = _taxonomy_tool_names()
        assert names <= datarobot
        assert not names & connectors
        families = {tool.fn.__module__.split(".")[2] for tool in tools}  # type: ignore[attr-defined]
        assert families == {tool_type.value for tool_type in DATAROBOT_TOOL_TYPES}
        assert {(tool.meta or {}).get("tool_category") for tool in tools} == {"BUILT_IN_TOOL"}

    def test_tool_names_fit_a_namespace(self) -> None:
        """At most 40 characters, so `<namespace ≤ 20>__<tool>` stays within 63."""
        tools = run_sync(build_packaged_server().list_tools(run_middleware=False))

        too_long = [tool.name for tool in tools if len(tool.name) > 40]
        assert too_long == []

    def test_tools_selects_by_category(self) -> None:
        server = build_packaged_server(tools="dr_use_cases")

        names = {tool.name for tool in run_sync(server.list_tools(run_middleware=False))}
        assert names == {"datarobot_usecases_list", "usecases_list_assets"}

    def test_tools_selects_by_name(self) -> None:
        server = build_packaged_server(tools="vdb_get, datarobot_usecases_list")

        names = {tool.name for tool in run_sync(server.list_tools(run_middleware=False))}
        assert names == {"vdb_get", "datarobot_usecases_list"}

    @pytest.mark.parametrize("tools", ["dr_connectors", "jira_get_issue", "no_such_tool"])
    def test_a_selection_with_no_packaged_tool_is_an_error(self, tools: str) -> None:
        with pytest.raises(ValueError, match="matches none of DataRobot's packaged tools"):
            build_packaged_server(tools=tools)

    def test_without_the_builtin_extra_it_says_what_to_install(self) -> None:
        real_find_spec = importlib.util.find_spec

        def find_spec(name: str, *args: object) -> object:
            return None if name == "polars" else real_find_spec(name, *args)

        with patch("datarobot_genai_mcp.drmcp.packaged_server.importlib.util.find_spec", find_spec):
            with pytest.raises(
                ImportError, match=r'pip install "datarobot-genai-mcp\[drmcp-builtin\]"'
            ):
                build_packaged_server()

    def test_builds_a_fresh_server_each_time(self) -> None:
        assert build_packaged_server(tools="dr_use_cases") is not build_packaged_server(
            tools="dr_use_cases"
        )


def _taxonomy_tool_names() -> tuple[set[str], set[str]]:
    """Tool names the static taxonomy lists: (DataRobot tools, connector tools)."""
    from datarobot_genai_mcp.drmcputils.categories import LEAF_CATEGORY_TOOLS

    datarobot: set[str] = set()
    connectors: set[str] = set()
    for leaf, tools in LEAF_CATEGORY_TOOLS.items():
        is_connector = str(leaf).startswith(("dr_connector_", "dr_web_search_"))
        (connectors if is_connector else datarobot).update(tools)
    return datarobot, connectors

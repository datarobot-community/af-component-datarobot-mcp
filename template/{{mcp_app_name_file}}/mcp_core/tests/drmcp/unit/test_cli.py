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

"""The datarobot-mcp command: settings precedence, refusals, and its exit codes."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests

from datarobot_genai_mcp.drmcp import cli
from datarobot_genai_mcp.drmcputils.token_sources import EnvTokenSource
from datarobot_genai_mcp.drmcputils.token_sources import install_local_token_source
from datarobot_genai_mcp.drmcputils.token_sources import installed_local_token_source

KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"


def _args(*argv: str) -> Any:
    return cli.build_parser().parse_args(list(argv))


@pytest.fixture
def environ(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    """Give main() a private os.environ with no credential set."""
    env: dict[str, str] = {}
    monkeypatch.setattr("os.environ", env)
    yield env
    install_local_token_source(None)


class TestApplySettings:
    def test_defaults(self) -> None:
        env: dict[str, str] = {}

        cli.apply_settings(_args(), env)

        # Tool deployments and prompts are opt-in: nothing switches them on.
        assert env == {
            "AUTH_RESOLUTION_STRATEGY": "config",
            "MCP_SERVER_NAME": "datarobot-mcp",
        }

    def test_dynamic_flags_switch_them_on(self) -> None:
        env: dict[str, str] = {}

        cli.apply_settings(_args("--dynamic-tools", "--dynamic-prompts"), env)

        assert env["MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP"] == "true"
        assert env["MCP_SERVER_REGISTER_DYNAMIC_PROMPTS_ON_STARTUP"] == "true"

    def test_flags_beat_the_environment_which_beats_the_env_file(self) -> None:
        # GIVEN a setting in all three places, and one only in the file
        env = {"DATAROBOT_MCP_TOOLS": "from-env", "DATAROBOT_ENDPOINT": "https://env/api/v2"}
        file_values = {
            "DATAROBOT_MCP_TOOLS": "from-file",
            "DATAROBOT_ENDPOINT": "https://file/api/v2",
            "DATAROBOT_MCP_MODE": "search",
        }

        # WHEN the flags are applied
        cli.apply_settings(_args("--tools", "from-flag"), env, file_values)

        # THEN flag > environment > file
        assert env["DATAROBOT_MCP_TOOLS"] == "from-flag"
        assert env["DATAROBOT_ENDPOINT"] == "https://env/api/v2"
        assert env["DATAROBOT_MCP_MODE"] == "search"

    def test_the_config_strategy_is_forced(self) -> None:
        env = {"AUTH_RESOLUTION_STRATEGY": "http"}

        cli.apply_settings(_args(), env)

        assert env["AUTH_RESOLUTION_STRATEGY"] == "config"

    def test_no_dynamic_flags_win_over_the_environment(self) -> None:
        env = {"MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP": "true"}

        cli.apply_settings(_args("--no-dynamic-tools", "--no-dynamic-prompts"), env)

        assert env["MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP"] == "false"
        assert env["MCP_SERVER_REGISTER_DYNAMIC_PROMPTS_ON_STARTUP"] == "false"

    def test_the_environment_can_switch_dynamic_tools_on(self) -> None:
        env = {"MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP": "true"}

        cli.apply_settings(_args(), env)

        assert env["MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP"] == "true"


class TestCheckSettings:
    @pytest.mark.parametrize(
        "tools",
        ["dr_connectors", "dr_connector_jira", "dr_web_search_tavily", "jira_get_issue"],
    )
    def test_rejects_connector_tools(self, tools: str) -> None:
        with pytest.raises(ValueError, match="connector tools"):
            cli.check_settings({"DATAROBOT_MCP_TOOLS": f"dr_use_cases,{tools}"})

    def test_names_only_the_connector_entries(self) -> None:
        assert cli.connector_tokens("dr_predictive, jira_get_issue ,dr_web_search") == [
            "jira_get_issue",
            "dr_web_search",
        ]

    @pytest.mark.parametrize("mode", ["code", "all"])
    def test_rejects_other_modes(self, mode: str) -> None:
        with pytest.raises(ValueError, match="must be 'tools' or 'search'"):
            cli.check_settings({"DATAROBOT_MCP_MODE": mode})

    def test_accepts_datarobot_tools_and_modes(self) -> None:
        cli.check_settings(
            {"DATAROBOT_MCP_TOOLS": "dr_predictive,vdb_get", "DATAROBOT_MCP_MODE": "Search"}
        )


class TestCheckDatarobot:
    source = EnvTokenSource(KEY)

    def _check(self, response: Any = None, error: Exception | None = None) -> str | None:
        with patch("requests.get", return_value=response, side_effect=error) as get:
            problem = cli.check_datarobot("https://dr.example/api/v2/", f"Token {KEY}", self.source)
        if error is None:
            assert get.call_args.args == ("https://dr.example/api/v2/version/",)
            assert get.call_args.kwargs["headers"] == {"Authorization": f"Token {KEY}"}
        return problem

    def test_a_working_credential(self) -> None:
        assert self._check(MagicMock(status_code=200, ok=True)) is None

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refused_credential_names_its_variable(self, status: int) -> None:
        problem = self._check(MagicMock(status_code=status, ok=False))

        assert problem is not None
        assert f"refused the credential from DATAROBOT_API_TOKEN (HTTP {status})" in problem
        assert KEY not in problem

    def test_an_unreachable_endpoint(self) -> None:
        problem = self._check(error=requests.ConnectionError("refused"))

        assert problem is not None
        assert "Can't reach DataRobot at https://dr.example/api/v2/" in problem

    def test_a_wrong_endpoint(self) -> None:
        problem = self._check(MagicMock(status_code=404, ok=False))

        assert problem is not None
        assert "answered HTTP 404" in problem
        assert "ends in /api/v2" in problem


class TestMain:
    def test_no_credential_exits_2_naming_all_three(
        self, environ: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli.main([]) == 2

        err = capsys.readouterr().err
        for name in ("DATAROBOT_TOKEN_COMMAND", "DATAROBOT_API_TOKEN_FILE", "DATAROBOT_API_TOKEN"):
            assert name in err

    def test_a_failing_token_command_exits_2(
        self, environ: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        environ["DATAROBOT_TOKEN_COMMAND"] = "no-such-dr-token-helper"

        assert cli.main([]) == 2
        assert "was not found" in capsys.readouterr().err

    def test_a_missing_env_file_exits_2(self, environ: dict[str, str], tmp_path: Path) -> None:
        assert cli.main(["--env-file", str(tmp_path / "missing.env")]) == 2

    def test_a_refused_credential_exits_1_before_serving(self, environ: dict[str, str]) -> None:
        environ["DATAROBOT_API_TOKEN"] = KEY
        with (
            patch.object(cli, "check_datarobot", return_value="refused") as check,
            patch("datarobot_genai_mcp.drmcp.create_mcp_server") as create,
        ):
            assert cli.main([]) == 1

        check.assert_called_once()
        create.assert_not_called()
        assert installed_local_token_source() is None

    def test_serves_the_packaged_tools_over_stdio(self, environ: dict[str, str]) -> None:
        # GIVEN a working key and a tools selection
        environ["DATAROBOT_API_TOKEN"] = KEY
        with (
            patch.object(cli, "check_datarobot", return_value=None),
            patch("datarobot_genai_mcp.drmcp.create_mcp_server") as create,
        ):
            # WHEN the command runs
            assert cli.main(["--tools", "dr_use_cases"]) == 0

        # THEN it serves exactly that selection over stdio, with no lineage, and the
        # selected source is the process credential
        kwargs = create.call_args.kwargs
        assert kwargs["transport"] == "stdio"
        assert kwargs["packaged_tools"].tools == "dr_use_cases"
        assert kwargs["enable_lineage_sync"] is False
        create.return_value.run.assert_called_once_with()
        source = installed_local_token_source()
        assert source is not None
        assert source.get_token() == KEY

    def test_a_server_that_cant_build_exits_1(
        self, environ: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        environ["DATAROBOT_API_TOKEN"] = KEY
        with (
            patch.object(cli, "check_datarobot", return_value=None),
            patch(
                "datarobot_genai_mcp.drmcp.create_mcp_server",
                side_effect=ImportError('pip install "datarobot-genai-mcp[drmcp-builtin]"'),
            ),
        ):
            assert cli.main([]) == 1

        assert "drmcp-builtin" in capsys.readouterr().err


def test_help_lists_the_credential_sources(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])

    out = capsys.readouterr().out
    for name in ("DATAROBOT_TOKEN_COMMAND", "DATAROBOT_API_TOKEN_FILE", "DATAROBOT_API_TOKEN"):
        assert name in out
    assert "never taken from the command line" in out

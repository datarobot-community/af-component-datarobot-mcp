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
"""The ``python -m`` entry points: ``drmcp/__main__.py`` and ``drmcp/server.py``."""

import runpy
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest


def test_dunder_main_exits_with_cli_return_code() -> None:
    with patch("datarobot_genai_mcp.drmcp.cli.main", return_value=3) as cli_main:
        with pytest.raises(SystemExit) as exc:
            runpy.run_module("datarobot_genai_mcp.drmcp.__main__", run_name="__main__")
    assert exc.value.code == 3
    cli_main.assert_called_once_with()


def test_dunder_main_does_nothing_when_imported() -> None:
    with patch("datarobot_genai_mcp.drmcp.cli.main") as cli_main:
        runpy.run_module("datarobot_genai_mcp.drmcp.__main__", run_name="not_main")
    cli_main.assert_not_called()


def test_server_module_builds_server_with_native_tools_and_runs_it() -> None:
    server = MagicMock()
    with patch(
        "datarobot_genai_mcp.drmcp.create_mcp_server", return_value=server, create=True
    ) as create:
        runpy.run_module("datarobot_genai_mcp.drmcp.server", run_name="__main__")
    create.assert_called_once_with(load_native_mcp_tools=True)
    server.run.assert_called_once_with(show_banner=True)

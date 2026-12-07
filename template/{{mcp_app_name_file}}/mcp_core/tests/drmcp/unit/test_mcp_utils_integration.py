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

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import datarobot_genai_mcp
from datarobot_genai_mcp.drmcp.test_utils import integration_mcp_server
from datarobot_genai_mcp.drmcp.test_utils.mcp_utils_integration import (
    integration_test_mcp_server_params,
)
from datarobot_genai_mcp.drmcp.test_utils.mcp_utils_integration import (
    integration_test_server_params_with_env,
)

SOURCE_ROOT = Path(datarobot_genai_mcp.__file__).resolve().parents[1]
LIBRARY_ROOT = SOURCE_ROOT.parent
SERVER_SCRIPT = (
    SOURCE_ROOT / "datarobot_genai_mcp" / "drmcp" / "test_utils" / "integration_mcp_server.py"
)


def test_the_test_server_runs_on_the_interpreter_running_the_tests() -> None:
    """`uv run` picks the project of the current folder, which need not be this one."""
    params = integration_test_mcp_server_params()

    assert params.command == sys.executable
    assert params.args == [str(SERVER_SCRIPT)]
    assert params.env is not None
    assert params.env["PYTHONPATH"] == str(SOURCE_ROOT)


def test_extra_environment_keeps_the_same_launch_command() -> None:
    params = integration_test_server_params_with_env({"ENABLE_USE_CASE_TOOLS": "true"})

    assert params.command == sys.executable
    assert params.env is not None
    assert params.env["ENABLE_USE_CASE_TOOLS"] == "true"


def test_a_run_from_inside_this_code_folder_is_not_a_project_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The folder sits inside the template app, whose `app/core` is one level up.

    The folder's own tests must still get the server with every builtin tool and the
    test tools, not the template app's server.
    """
    if not (LIBRARY_ROOT.parent / "app" / "core").is_dir():
        pytest.skip("this code is not inside a template app here")
    monkeypatch.chdir(LIBRARY_ROOT)
    assert integration_mcp_server.detect_user_modules() is None

    monkeypatch.chdir(LIBRARY_ROOT / "tests")
    assert integration_mcp_server.detect_user_modules() is None


def test_a_run_from_a_project_folder_finds_its_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "app" / "core").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(integration_mcp_server, "ServerLifecycle", MagicMock, raising=False)
    monkeypatch.setattr(integration_mcp_server, "get_user_config", MagicMock(), raising=False)
    monkeypatch.setattr(integration_mcp_server, "get_user_credentials", MagicMock(), raising=False)

    found = integration_mcp_server.detect_user_modules()

    assert found is not None
    assert found[3][0] == (str(tmp_path / "app" / "tools"), "app.tools")


def _module_in(root: Path) -> Path:
    module = root / "datarobot_genai_mcp" / "drmcp" / "test_utils" / "integration_mcp_server.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    return module


def test_the_code_folder_is_the_source_layout_with_its_project_file(tmp_path: Path) -> None:
    module = _module_in(tmp_path / "mcp_core" / "src")
    (tmp_path / "mcp_core" / "pyproject.toml").write_text("", encoding="utf-8")

    assert integration_mcp_server.own_code_folder(module) == (tmp_path / "mcp_core").resolve()
    assert integration_mcp_server.CODE_FOLDER == LIBRARY_ROOT


@pytest.mark.parametrize(
    "layout", ["project/vendor", "project", "venv/lib/python3.13/site-packages", "x/src"]
)
def test_an_installed_copy_has_no_folder_of_its_own(tmp_path: Path, layout: str) -> None:
    """Vendored or installed, every run is a project's: nothing is taken for a library run."""
    module = _module_in(tmp_path / layout)

    assert integration_mcp_server.own_code_folder(module) is None

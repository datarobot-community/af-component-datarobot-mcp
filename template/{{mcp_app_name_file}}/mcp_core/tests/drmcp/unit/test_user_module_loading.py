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

"""Loading a project's own tool, prompt and resource modules.

A project written for an earlier template imports names that have moved. Such a module
can never load. Skipping it with a warning would give a server that starts healthy and
serves none of the project's tools, so that case stops the start and says what to change.
"""

import logging
import sys
from pathlib import Path

import pytest

from datarobot_genai_mcp.drmcp.core.dr_mcp_server import _import_modules_from_dir
from datarobot_genai_mcp.drmcp.core.exceptions import MovedImportError


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an importable package for the test and forget it again afterwards."""
    package = tmp_path / f"userpkg_{tmp_path.name.replace('-', '_')}"
    (package / "tools").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "tools" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield package
    for name in [name for name in sys.modules if name.startswith(package.name)]:
        del sys.modules[name]


def _load(project: Path) -> None:
    _import_modules_from_dir(str(project / "tools"), f"{project.name}.tools")


def test_an_import_of_the_old_library_stops_the_start_with_the_fix(project: Path) -> None:
    (project / "tools" / "my_tools.py").write_text(
        "from datarobot_genai.drmcp import dr_mcp_tool\n", encoding="utf-8"
    )

    with pytest.raises(MovedImportError) as error:
        _load(project)

    message = str(error.value)
    assert f"{project.name}.tools.my_tools" in message
    assert "from datarobot_genai_mcp.drmcp import" in message


@pytest.mark.parametrize(
    ("old_import", "fix"),
    [
        ("from fastmcp.tools.tool import ToolResult", "from fastmcp.tools import ToolResult"),
        ("from fastmcp.prompts.prompt import Prompt", "from fastmcp.prompts import"),
        ("from fastmcp.resources.resource import Resource", "from fastmcp.resources import"),
        ("from mcp.server.fastmcp import FastMCP", "from fastmcp import FastMCP"),
    ],
)
def test_an_older_fastmcp_or_sdk_path_stops_the_start_with_the_fix(
    project: Path, old_import: str, fix: str
) -> None:
    (project / "tools" / "my_tools.py").write_text(f"{old_import}\n", encoding="utf-8")

    with pytest.raises(MovedImportError) as error:
        _load(project)

    assert fix in str(error.value)


def test_another_missing_import_is_still_skipped_with_a_warning(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (project / "tools" / "optional_tool.py").write_text(
        "import a_package_this_environment_does_not_have\n", encoding="utf-8"
    )
    (project / "tools" / "good_tool.py").write_text("LOADED = True\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        _load(project)

    assert f"{project.name}.tools.good_tool" in sys.modules
    assert "a_package_this_environment_does_not_have" in caplog.text

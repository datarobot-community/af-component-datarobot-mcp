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

"""The code knows its own version, installed or not.

A deployment never installs this package: it imports the source from the bundle. A
version read from installed metadata would be unknown there.
"""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import datarobot_genai_mcp

SOURCE_ROOT = Path(datarobot_genai_mcp.__file__).resolve().parents[1]
PROJECT_FILE = SOURCE_ROOT.parent / "pyproject.toml"


def test_the_version_is_the_one_the_package_is_published_under() -> None:
    if not PROJECT_FILE.is_file():
        pytest.skip("the code is installed as a package: there is no project file beside it")
    published = tomllib.loads(PROJECT_FILE.read_text(encoding="utf-8"))["project"]["version"]

    assert datarobot_genai_mcp.__version__ == published, (
        "Raise the version in both places: pyproject.toml and src/datarobot_genai_mcp/_version.py"
    )


def test_the_version_is_known_when_the_package_is_not_installed() -> None:
    """The source on the import path and nothing else, as in a deployment."""
    code = "import datarobot_genai_mcp; print(datarobot_genai_mcp.__version__)"

    result = subprocess.run(
        [sys.executable, "-S", "-c", code],
        env={"PYTHONPATH": str(SOURCE_ROOT)},
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == datarobot_genai_mcp.__version__ != "0.0.0"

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

"""Importing datarobot_genai_mcp.drmcp loads nothing until a name is used."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from datarobot_genai_mcp import drmcp

_PROBE = """
import json, os, sys
import datarobot_genai_mcp.drmcp
print(json.dumps({
    "modules": sorted(
        m for m in sys.modules if m.startswith(("datarobot_genai_mcp", "openai", "dotenv"))
    ),
    "env": os.environ.get("PROBE_FROM_DOTENV"),
}))
"""


def _import_in_a_fresh_interpreter(cwd: Path) -> dict[str, object]:
    out = subprocess.run(
        [sys.executable, "-c", _PROBE], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out.strip().splitlines()[-1])


def test_import_loads_no_server_code_and_no_dotenv(tmp_path: Path) -> None:
    # GIVEN a project .env, which an MCP client's own environment must win over
    (tmp_path / ".env").write_text("PROBE_FROM_DOTENV=from-the-file\n")

    # WHEN the package alone is imported
    probe = _import_in_a_fresh_interpreter(tmp_path)

    # THEN nothing but the package itself is loaded: no config, no test utilities,
    # no openai, and the .env was not read into the environment
    modules = probe["modules"]
    assert isinstance(modules, list)
    assert "datarobot_genai_mcp.drmcp.core.config" not in modules
    assert not [m for m in modules if m.startswith("datarobot_genai_mcp.drmcp.test_utils")]
    assert "openai" not in modules
    assert probe["env"] is None


@pytest.mark.parametrize("name", drmcp.__all__)
def test_every_public_name_resolves(name: str) -> None:
    assert getattr(drmcp, name) is not None


def test_an_unknown_name_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no attribute 'not_a_name'"):
        drmcp.not_a_name  # noqa: B018


def test_dir_lists_the_public_names() -> None:
    assert set(drmcp.__all__) <= set(dir(drmcp))

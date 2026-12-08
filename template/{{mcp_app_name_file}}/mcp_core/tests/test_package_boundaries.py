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

"""Who may import whom inside this code.

``drmcp`` is the template's server and only the template runs it. ``drmcpbase``,
``drmcputils`` and ``drtools`` are also run by DataRobot's hosted MCP server, which installs
them as a package. A shared package that imported ``drmcp`` would pull the template's server
into the hosted server, and every change to that server would become a change to the shared
code.
"""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import datarobot_genai_mcp

PACKAGE_ROOT = Path(datarobot_genai_mcp.__file__).resolve().parent
ROOT_NAME = "datarobot_genai_mcp"
SERVER_PACKAGE = f"{ROOT_NAME}.drmcp"
# Every package beside the template's server is shared: a new one is covered at once.
SHARED_PACKAGES = tuple(
    sorted(
        path.name
        for path in PACKAGE_ROOT.iterdir()
        if (path / "__init__.py").is_file() and path.name != "drmcp"
    )
)
# Imports every shared module in a fresh interpreter and names those that pulled in the
# template's server. This sees what the reading of import statements cannot: a module
# imported by name at run time (importlib.import_module, __import__).
IMPORT_EVERY_SHARED_MODULE = """
import importlib, pkgutil, sys
import datarobot_genai_mcp
for package in sys.argv[1:]:
    root = importlib.import_module(f"datarobot_genai_mcp.{package}")
    for module in pkgutil.walk_packages(root.__path__, root.__name__ + "."):
        importlib.import_module(module.name)
        loaded = sorted(n for n in sys.modules if n.startswith("datarobot_genai_mcp.drmcp."))
        if loaded:
            sys.exit(f"{module.name} loaded {loaded[0]}")
print("imported", sum(1 for n in sys.modules if n.startswith("datarobot_genai_mcp.")))
"""


def _imports_in(source: str, package_parts: list[str]) -> set[str]:
    """Every module the source imports, as a full dotted name; imports inside functions too."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[: len(package_parts) - (node.level - 1)]
                target = ".".join([*base, *([node.module] if node.module else [])])
            else:
                target = node.module or ""
            found.add(target)
            found.update(f"{target}.{alias.name}" for alias in node.names)
    return found


def _server_imports(source: str, package_parts: list[str]) -> set[str]:
    return {
        name
        for name in _imports_in(source, package_parts)
        if name == SERVER_PACKAGE or name.startswith(f"{SERVER_PACKAGE}.")
    }


@pytest.mark.parametrize("package", SHARED_PACKAGES)
def test_shared_code_never_imports_the_template_server(package: str) -> None:
    offenders = sorted(
        f"{path.relative_to(PACKAGE_ROOT)} imports {name}"
        for path in (PACKAGE_ROOT / package).rglob("*.py")
        for name in _server_imports(
            path.read_text(encoding="utf-8"),
            [ROOT_NAME, *path.relative_to(PACKAGE_ROOT).parent.parts],
        )
    )

    assert not offenders, (
        "Shared code must not import drmcp. Move what both need into drmcpbase or "
        "drmcputils:\n" + "\n".join(offenders)
    )


def test_the_check_sees_relative_imports_and_imports_inside_functions() -> None:
    source = "from ...drmcp import config\n\ndef f():\n    import datarobot_genai_mcp.drmcp.core\n"

    found = _server_imports(source, [ROOT_NAME, "drmcpbase", "routes"])

    assert found == {
        "datarobot_genai_mcp.drmcp",
        "datarobot_genai_mcp.drmcp.config",
        "datarobot_genai_mcp.drmcp.core",
    }


def test_the_shared_packages_are_the_three_global_mcp_installs() -> None:
    assert SHARED_PACKAGES == ("drmcpbase", "drmcputils", "drtools")


def test_importing_every_shared_module_never_loads_the_template_server() -> None:
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EVERY_SHARED_MODULE, *SHARED_PACKAGES],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert int(result.stdout.split()[-1]) > 100

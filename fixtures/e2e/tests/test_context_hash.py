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
"""The deploy e2e's image reuse key covers what the image is built from, and only that."""

from pathlib import Path

import context_hash
import pytest

# The app folder as the template holds it; the deploy e2e hashes its rendered copy.
REAL_DOCKERIGNORE = (
    Path(__file__).resolve().parents[3]
    / "template"
    / "{{mcp_app_name_file}}"
    / ".dockerignore"
)

# Files the image is built from (the Dockerfile copies the whole context).
IMAGE_FILES = (
    ".dockerignore",
    "Dockerfile",
    "fips/fips_guard.py",
    "fips/fix-openssl-cnf.sh",
    "fips/sitecustomize.py",
    "pyproject.toml",
    "start_server.sh",
    "uv.lock",
)
# Files the image does not hold: the server code travels with the model files, the
# rest is ignored by .dockerignore.
OTHER_FILES = (
    "mcp_core/src/datarobot_genai_mcp/server.py",
    "app/tools/my_tool.py",
    "dev_tools/lineage/mcp_item_metadata/mcp_tools.yaml",
    "tests/test_app.py",
    "AGENTS.md",
    ".env",
    ".venv/lib/site.py",
    "__pycache__/x.cpython-313.pyc",
)


@pytest.fixture
def app_dir(tmp_path: Path) -> Path:
    """A copy of the app folder's shape, with the repository's real .dockerignore."""
    (tmp_path / ".dockerignore").write_bytes(REAL_DOCKERIGNORE.read_bytes())
    for relative in IMAGE_FILES[1:] + OTHER_FILES:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"original {relative}\n", encoding="utf-8")
    return tmp_path


def test_hashes_exactly_the_files_the_image_is_built_from(app_dir: Path) -> None:
    assert context_hash.context_files(app_dir) == list(IMAGE_FILES)


@pytest.mark.parametrize("relative", IMAGE_FILES)
def test_a_change_to_an_image_file_changes_the_hash(
    app_dir: Path, relative: str
) -> None:
    before = context_hash.context_hash(app_dir)
    with (app_dir / relative).open("a", encoding="utf-8") as handle:
        handle.write("changed\n")

    assert context_hash.context_hash(app_dir) != before


def test_a_new_fips_file_changes_the_hash(app_dir: Path) -> None:
    before = context_hash.context_hash(app_dir)
    (app_dir / "fips" / "extra.cnf").write_text("new\n", encoding="utf-8")

    assert context_hash.context_hash(app_dir) != before


@pytest.mark.parametrize("relative", OTHER_FILES)
def test_a_change_outside_the_image_keeps_the_hash(
    app_dir: Path, relative: str
) -> None:
    before = context_hash.context_hash(app_dir)
    with (app_dir / relative).open("a", encoding="utf-8") as handle:
        handle.write("changed\n")

    assert context_hash.context_hash(app_dir) == before


def test_a_renamed_file_changes_the_hash(app_dir: Path) -> None:
    before = context_hash.context_hash(app_dir)
    (app_dir / "fips" / "fips_guard.py").rename(app_dir / "fips" / "guard.py")

    assert context_hash.context_hash(app_dir) != before


def test_patterns_follow_docker_rules(tmp_path: Path) -> None:
    """Anchored at the context root, ``**`` for any depth, ``!`` re-includes."""
    (tmp_path / ".dockerignore").write_text(
        "*.md\n**/*.log\nbuild/\n!build/keep.txt\n# a comment\n\n/notes.txt\n",
        encoding="utf-8",
    )
    for relative in (
        "README.md",
        "docs/guide.md",
        "a.log",
        "deep/er/b.log",
        "build/out.bin",
        "build/keep.txt",
        "notes.txt",
        "Dockerfile",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")

    assert context_hash.context_files(tmp_path) == [
        ".dockerignore",
        "Dockerfile",
        "build/keep.txt",
        "docs/guide.md",
    ]


def test_main_prints_a_short_hash(
    app_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert context_hash.main([str(app_dir)]) == 0

    printed = capsys.readouterr().out.strip()
    assert printed == context_hash.context_hash(app_dir)
    assert len(printed) == 16
    int(printed, 16)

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
"""Print the reuse key of the shared CI execution environment's image.

The key is a hash of the Docker build context: every file of the app folder that
``.dockerignore`` lets through, with its path, its executable bit and its content.
The app's Dockerfile copies the whole context (``COPY . .``), so this is exactly
what the image is built from, and a file added to the context later is covered
without editing a list here. The MCP server code (``mcp_core``) and the tools
(``app``) travel with the model files and are in ``.dockerignore``, so a change to
them keeps the key and the run reuses the image.

``.dockerignore`` is read with Docker's rules: patterns are anchored at the
context root, ``*`` and ``?`` stop at ``/``, ``**`` spans folders, a pattern that
matches a folder covers everything in it, ``!`` re-includes, and the last matching
line wins.

Usage: ``python3 context_hash.py <app folder>`` prints 16 hex characters.
stdlib only, so it runs with the container's bare python3.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import posixpath
import re
from pathlib import Path

HASH_LENGTH = 16
_REGEX_SPECIAL = set(".+()|{}$")


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """Docker's translation of one .dockerignore pattern into a regular expression."""
    regex = "^"
    index = 0
    while index < len(pattern):
        char = pattern[index]
        index += 1
        if char == "*":
            if pattern[index : index + 1] == "*":
                index += 1
                if pattern[index : index + 1] == "/":
                    index += 1
                regex += ".*" if index == len(pattern) else "(.*/)?"
            else:
                regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        elif char == "\\" and index < len(pattern):
            regex += re.escape(pattern[index])
            index += 1
        elif char in _REGEX_SPECIAL:
            regex += "\\" + char
        else:
            regex += char
    return re.compile(regex + "$")


def parse_dockerignore(text: str) -> list[tuple[re.Pattern[str], bool]]:
    """(pattern, is_exception) per line, in file order."""
    patterns: list[tuple[re.Pattern[str], bool]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        exception = line.startswith("!")
        if exception:
            line = line[1:].strip()
        line = posixpath.normpath(line).lstrip("/")
        patterns.append((_pattern_regex(line), exception))
    return patterns


def is_ignored(relative: str, patterns: list[tuple[re.Pattern[str], bool]]) -> bool:
    """Whether Docker leaves ``relative`` (a posix path) out of the build context."""
    parents = relative.split("/")[:-1]
    candidates = [relative] + [
        "/".join(parents[: depth + 1]) for depth in range(len(parents))
    ]
    ignored = False
    for regex, exception in patterns:
        if any(regex.match(candidate) for candidate in candidates):
            ignored = not exception
    return ignored


def context_files(app_dir: Path) -> list[str]:
    """Posix paths, relative and sorted, of the files Docker sends as the context."""
    ignore_file = app_dir / ".dockerignore"
    patterns = (
        parse_dockerignore(ignore_file.read_text(encoding="utf-8"))
        if ignore_file.is_file()
        else []
    )
    # A folder can be skipped whole only when no "!" line could bring a file back.
    can_prune = not any(exception for _regex, exception in patterns)
    files: list[str] = []
    for folder, subfolders, names in os.walk(app_dir):
        base = Path(folder).relative_to(app_dir).as_posix()
        prefix = "" if base == "." else base + "/"
        if can_prune:
            subfolders[:] = [
                name for name in subfolders if not is_ignored(prefix + name, patterns)
            ]
        files.extend(
            prefix + name for name in names if not is_ignored(prefix + name, patterns)
        )
    return sorted(files)


def context_hash(app_dir: Path) -> str:
    """The first 16 hex characters of a SHA-256 over every context file."""
    digest = hashlib.sha256()
    for relative in context_files(app_dir):
        path = app_dir / relative
        executable = "x" if os.access(path, os.X_OK) else "-"
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{relative}\0{executable}\0{content}\n".encode())
    return digest.hexdigest()[:HASH_LENGTH]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "app_dir", type=Path, help="The app folder (the Docker context)"
    )
    args = parser.parse_args(argv)
    print(context_hash(args.app_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
"""Every action and reusable workflow the workflows and this repository's own actions
call from another repository is pinned to a full commit SHA, so a moved tag or branch
cannot change what runs here."""

import re
import unittest
from pathlib import Path

GITHUB_DIR = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = GITHUB_DIR / "workflows"
ACTIONS_DIR = GITHUB_DIR / "actions"
WORKFLOW_FILES = sorted(
    path for pattern in ("*.yml", "*.yaml") for path in WORKFLOWS_DIR.glob(pattern)
)
# The composite actions under .github/actions run inside the workflows too.
ACTION_FILES = sorted(
    path
    for pattern in ("action.yml", "action.yaml")
    for path in ACTIONS_DIR.rglob(pattern)
)
# `uses: <ref>` as a step key or a job key, with an optional trailing comment.
USES = re.compile(
    r"""^\s*(?:-\s+)?uses:\s*["']?(?P<ref>[^"'\s#]+)["']?\s*(?:#\s*(?P<comment>.*))?$"""
)
FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _remote_uses() -> list[tuple[str, str, str]]:
    """(file:line, ref, trailing comment) for each `uses:` of another repository.
    Local actions and workflows (`./...`) are this repository's own code."""
    found = []
    for path in WORKFLOW_FILES + ACTION_FILES:
        where = path.relative_to(GITHUB_DIR)
        for number, line in enumerate(path.read_text().splitlines(), start=1):
            match = USES.match(line)
            if match and not match["ref"].startswith("./"):
                found.append(
                    (f"{where}:{number}", match["ref"], match["comment"] or "")
                )
    return found


class TestWorkflowPins(unittest.TestCase):
    def test_there_are_remote_uses(self) -> None:
        self.assertTrue(_remote_uses(), f"no `uses:` found under {WORKFLOWS_DIR}")

    def test_the_local_actions_are_read(self) -> None:
        self.assertTrue(ACTION_FILES, f"no action.yml found under {ACTIONS_DIR}")

    def test_remote_uses_are_pinned_to_a_full_sha(self) -> None:
        unpinned = [
            f"{where}: {ref}"
            for where, ref, _ in _remote_uses()
            if not FULL_SHA.fullmatch(ref.rpartition("@")[2])
        ]

        self.assertFalse(
            unpinned,
            "Pin each to the 40-character commit SHA of its tag, with the version as "
            "a trailing comment (`uses: owner/repo@<sha> # v1.2.3`); Dependabot keeps "
            "both current:\n" + "\n".join(unpinned),
        )

    def test_pins_name_their_version(self) -> None:
        """Dependabot reads the trailing comment to name the version it moves from."""
        unnamed = [
            f"{where}: {ref}" for where, ref, comment in _remote_uses() if not comment
        ]

        self.assertFalse(
            unnamed,
            "Add the version as a trailing comment (`# v1.2.3`):\n" + "\n".join(unnamed),
        )


if __name__ == "__main__":
    unittest.main()

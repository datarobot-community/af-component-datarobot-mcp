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
"""Workflow mistakes that pass in silence: a condition on the event name
`workflow_call`, which no run ever has, a lint step that reports only what it could fix
by itself, and a secret that falls back to a value written in the file."""

import re
import unittest

from test_workflow_pins import ACTION_FILES
from test_workflow_pins import GITHUB_DIR
from test_workflow_pins import WORKFLOW_FILES

EVENT_IS_WORKFLOW_CALL = re.compile(
    r"""github\.event_name\s*[!=]=\s*["']workflow_call["']"""
)
RUFF_CHECK_DIFF = re.compile(r"\bruff check\b.*--diff\b")
SECRET_WITH_FALLBACK = re.compile(r"""secrets\.\w+\s*\|\|\s*["']""")


def _lines_matching(pattern: re.Pattern[str]) -> list[str]:
    """`file:line: text` for each workflow or action line the pattern is found in."""
    return [
        f"{path.relative_to(GITHUB_DIR)}:{number}: {line.strip()}"
        for path in WORKFLOW_FILES + ACTION_FILES
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if pattern.search(line)
    ]


class TestWorkflowConditions(unittest.TestCase):
    def test_no_condition_reads_the_event_name_workflow_call(self) -> None:
        """A called workflow sees its caller's event (`pull_request`, `push`), never
        `workflow_call`, so what such a condition guards is skipped on every run."""
        found = _lines_matching(EVENT_IS_WORKFLOW_CALL)

        self.assertFalse(
            found,
            "`github.event_name` is never 'workflow_call'. To tell a call from a direct "
            "run, test an input only the caller sets (`inputs.git-ref != ''`):\n"
            + "\n".join(found),
        )

    def test_ruff_check_reports_every_violation(self) -> None:
        """`ruff check --diff` exits 0 when no violation has a safe fix."""
        found = _lines_matching(RUFF_CHECK_DIFF)

        self.assertFalse(
            found,
            "Run `ruff check` without `--diff`, so a violation ruff cannot fix by "
            "itself fails the step:\n" + "\n".join(found),
        )

    def test_no_secret_falls_back_to_a_written_value(self) -> None:
        """This repository is public: a fallback in a workflow is a secret anyone
        can read, used whenever the real one is missing."""
        found = _lines_matching(SECRET_WITH_FALLBACK)

        self.assertFalse(
            found,
            "Read the secret alone (`${{ secrets.NAME }}`) and let the script that "
            "uses it refuse an empty value:\n" + "\n".join(found),
        )


if __name__ == "__main__":
    unittest.main()

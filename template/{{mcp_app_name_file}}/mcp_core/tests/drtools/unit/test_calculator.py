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
import pytest

from datarobot_genai_mcp.drtools.calculator import calculator


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("15 * 7", "105"),
        ("(1 + 2) * 3", "9"),
        ("10 / 4", "2.5"),
        ("10 % 3", "1"),
        ("2 - 5", "-3"),
        ("1.5 + 1.5", "3.0"),
    ],
)
def test_calculator_evaluates_arithmetic(expression: str, expected: str) -> None:
    assert calculator(expression) == expected


@pytest.mark.parametrize("expression", ["", "   "])
def test_calculator_rejects_empty_expression(expression: str) -> None:
    assert calculator(expression) == "Error: expression cannot be empty"


@pytest.mark.parametrize(
    "expression",
    ["__import__('os')", "2 ** 3a", "abs(-1)", "1; 2", "x + 1"],
)
def test_calculator_rejects_non_arithmetic_characters(expression: str) -> None:
    assert calculator(expression) == "Error: invalid characters in expression"


def test_calculator_propagates_math_errors() -> None:
    with pytest.raises(ZeroDivisionError):
        calculator("1 / 0")

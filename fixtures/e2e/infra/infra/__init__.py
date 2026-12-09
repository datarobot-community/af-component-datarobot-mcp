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
"""Core Pulumi resources shared by the MCP server infra program."""

import os
from pathlib import Path

import pulumi
import pulumi_datarobot as datarobot

__all__ = ["project_dir", "use_case"]

project_dir = Path(__file__).parent.parent

if use_case_id := os.environ.get("DATAROBOT_DEFAULT_USE_CASE"):
    pulumi.info(f"Using existing use case '{use_case_id}'")

    use_case = datarobot.UseCase.get(
        id=use_case_id,
        resource_name="DataRobot MCP Server [PRE-EXISTING]",
    )
else:
    use_case = datarobot.UseCase(
        resource_name=f"DataRobot MCP Server [{project_dir.name}]",
        # The stack name (ci-e2e-afmcp-<case>-<run id>) is what
        # cleanup_orphan_stacks.py matches, as on every other resource of the run.
        name=f"DataRobot MCP Server [{pulumi.get_stack()}]",
        description="CI E2E deployment test for DataRobot MCP Server.",
    )

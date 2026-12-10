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
"""Skip the remote EE image build when the docker context is unchanged.

The shared CI execution environment (stable name, see use-cases.yaml) stores a
``context-hash=<sha>, version-id=<id>`` marker in its description: the docker
context hash (context_hash.py) and the environment version that build made.
``resolve`` prints ``<EE id> <version id>`` when the stored hash matches the current
docker context and that version built successfully; the caller then deploys that
exact version via ``DATAROBOT_DEFAULT_MCP_EXECUTION_ENVIRONMENT=<id>`` and
``DATAROBOT_DEFAULT_MCP_EXECUTION_ENVIRONMENT_VERSION_ID=<version id>`` (no build).
Pinning the version matters because pull requests share the environment: another
run may have built a newer version for another context since the mark.
``mark`` stamps the description after a successful build, with the version read
from the Pulumi state of the stack that built it (``pulumi stack export``). A
description marked before versions were recorded holds no version id: no match,
so the run builds and marks it again.

stdlib only (urllib) so it runs with the container's bare python3. Failures are
non-fatal by design: on any API error the caller just falls back to building.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HASH_MARKER = "context-hash="
VERSION_MARKER = "version-id="
_MARKER = re.compile(
    rf"{re.escape(HASH_MARKER)}([0-9a-f]+), {re.escape(VERSION_MARKER)}([0-9a-f]{{24}})"
)
EXECUTION_ENVIRONMENT_TYPE = "datarobot:index/executionEnvironment:ExecutionEnvironment"


def format_description(context_hash: str, version_id: str) -> str:
    """The marked description (DataRobot allows 10000 characters; this is under 100)."""
    return (
        f"CI shared EE for MCP server ({HASH_MARKER}{context_hash}, "
        f"{VERSION_MARKER}{version_id})"
    )


def pinned_version(description: str, context_hash: str) -> str | None:
    """The version id the description records for ``context_hash``, if any."""
    match = _MARKER.search(description or "")
    if match and match.group(1) == context_hash:
        return match.group(2)
    return None


def built_version_id(state: dict, environment_id: str) -> str | None:
    """The version of ``environment_id`` in a ``pulumi stack export`` document."""
    for resource in (state.get("deployment") or {}).get("resources") or []:
        if (
            resource.get("type") == EXECUTION_ENVIRONMENT_TYPE
            and resource.get("id") == environment_id
        ):
            return (resource.get("outputs") or {}).get("versionId") or None
    return None


def _api_request(method: str, url: str, payload: dict | None = None) -> dict:
    token = os.environ["DATAROBOT_API_TOKEN"]
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body.strip() else {}


def _find_execution_environment(endpoint: str, name: str) -> dict | None:
    query = urllib.parse.urlencode({"searchFor": name})
    url = f"{endpoint.rstrip('/')}/executionEnvironments/?{query}"
    listing = _api_request("GET", url)
    matches = [
        entity for entity in listing.get("data", []) if entity.get("name") == name
    ]
    return matches[0] if matches else None


def cmd_resolve(endpoint: str, name: str, context_hash: str) -> int:
    entity = _find_execution_environment(endpoint, name)
    if entity is None:
        return 0
    version_id = pinned_version(entity.get("description") or "", context_hash)
    if version_id is None:
        return 0
    url = (
        f"{endpoint.rstrip('/')}/executionEnvironments/{entity['id']}"
        f"/versions/{version_id}/"
    )
    build_status = _api_request("GET", url).get("buildStatus")
    if build_status != "success":
        print(
            f"EE {entity['id']} matches {HASH_MARKER}{context_hash} but its version "
            f"{version_id} buildStatus is {build_status!r}; rebuilding",
            file=sys.stderr,
        )
        return 0
    print(f"{entity['id']} {version_id}")
    return 0


def cmd_mark(endpoint: str, name: str, context_hash: str, state: dict) -> int:
    entity = _find_execution_environment(endpoint, name)
    if entity is None:
        print(f"No execution environment named {name!r} to mark", file=sys.stderr)
        return 0
    version_id = built_version_id(state, entity["id"])
    if version_id is None:
        print(
            f"The Pulumi state holds no version of EE {entity['id']}; not marking it",
            file=sys.stderr,
        )
        return 0
    url = f"{endpoint.rstrip('/')}/executionEnvironments/{entity['id']}/"
    description = format_description(context_hash, version_id)
    _api_request("PATCH", url, {"description": description})
    print(f"Marked EE {entity['id']}: {description}", file=sys.stderr)
    return 0


def _read_state(path: str) -> dict:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as state_file:
        return json.load(state_file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("resolve", "mark"))
    parser.add_argument("--name", required=True)
    parser.add_argument("--context-hash", required=True)
    parser.add_argument(
        "--pulumi-state",
        default="-",
        help="mark: `pulumi stack export` output, a file or - for stdin (default)",
    )
    args = parser.parse_args(argv)

    endpoint = os.environ.get("DATAROBOT_ENDPOINT", "").strip()
    if not endpoint or not os.environ.get("DATAROBOT_API_TOKEN"):
        print("DATAROBOT_ENDPOINT/DATAROBOT_API_TOKEN not set", file=sys.stderr)
        return 0

    try:
        if args.command == "resolve":
            return cmd_resolve(endpoint, args.name, args.context_hash)
        state = _read_state(args.pulumi_state)
        return cmd_mark(endpoint, args.name, args.context_hash, state)
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        # Reuse is an optimization: never fail the deploy over it.
        print(
            f"EE reuse lookup failed ({exc!r}); falling back to build", file=sys.stderr
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

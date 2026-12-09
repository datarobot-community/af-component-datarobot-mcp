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
"""Sweep DataRobot resources leaked by deploy E2E runs whose destroy no-oped.

Deletes, in dependency order (deployments block custom/registered model
deletion): deployments -> registered models -> custom models -> prediction
environments -> use cases. Only this repository's runs are matched: their
Pulumi stack is ``ci-e2e-afmcp-<case>-<run id>`` (reusable-deploy-e2e.yaml), so
every resource name or label holds ``[ci-e2e-afmcp-`` (the use case too, see
fixtures/e2e/infra/infra/__init__.py). Other projects on the same DataRobot
account, such as the recipe's ``[ci-e2e-recipe-<case>-<run id>]`` runs, never
match. Only resources older than ``--min-age-hours`` (default 24) go, so a run
in progress is left alone; a resource whose creation time cannot be read is
kept. The shared execution environment (ci-e2e-mcp-server-docker-ee) is never
touched: it is reused across runs via the context-hash mechanism.

Dry-run by default; pass --delete to actually delete.

Usage:
    export DATAROBOT_API_TOKEN=... DATAROBOT_ENDPOINT=https://app.datarobot.com/api/v2
    python3 fixtures/e2e/cleanup_orphan_stacks.py            # list what would go
    python3 fixtures/e2e/cleanup_orphan_stacks.py --delete   # actually delete
    python3 fixtures/e2e/cleanup_orphan_stacks.py --delete --min-age-hours 6
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Keep in step with STACK_NAME in .github/workflows/reusable-deploy-e2e.yaml.
CI_NAME_MARKER = "[ci-e2e-afmcp-"
DEFAULT_MIN_AGE_HOURS = 24.0

# (route, display-name field, creation-time field path) in deletion order.
RESOURCE_KINDS = (
    ("deployments", "label", ("createdAt",)),
    ("registeredModels", "name", ("createdAt",)),
    ("customModels", "name", ("created",)),
    ("predictionEnvironments", "name", ("importMeta", "dateCreated")),
    ("useCases", "name", ("createdAt",)),
)


def _request(method: str, url: str) -> tuple[int, dict]:
    request = urllib.request.Request(url, method=method)
    request.add_header("Authorization", f"Bearer {os.environ['DATAROBOT_API_TOKEN']}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {"detail": exc.read().decode("utf-8", "replace")}


def _list_all(endpoint: str, route: str) -> list[dict]:
    entities: list[dict] = []
    url: str | None = f"{endpoint}/{route}/?{urllib.parse.urlencode({'limit': 100})}"
    while url:
        status, payload = _request("GET", url)
        if status != 200:
            print(f"  WARNING: GET {route} returned HTTP {status}: {payload}")
            break
        entities.extend(payload.get("data", []))
        url = payload.get("next")
    return entities


def _created_at(entity: dict, field_path: tuple[str, ...]) -> datetime | None:
    """The entity's creation time (UTC), or None when it is missing or unreadable."""
    value: object = entity
    for key in field_path:
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, str):
        return None
    try:
        created = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def sweep(endpoint: str, *, delete: bool, min_age: timedelta, now: datetime) -> int:
    cutoff = now - min_age
    leaked_total = 0
    failed = 0
    for route, name_field, created_field in RESOURCE_KINDS:
        matches = [
            entity
            for entity in _list_all(endpoint, route)
            if CI_NAME_MARKER in (entity.get(name_field) or "")
        ]
        old = []
        for entity in matches:
            created = _created_at(entity, created_field)
            if created is None:
                print(f"  kept {entity['id']}  {entity.get(name_field)} (age unknown)")
            elif created > cutoff:
                print(
                    f"  kept {entity['id']}  {entity.get(name_field)} (created {created:%Y-%m-%d %H:%M} UTC)"
                )
            else:
                old.append(entity)
        print(
            f"{route}: {len(old)} leaked (older than {min_age}), {len(matches) - len(old)} kept"
        )
        leaked_total += len(old)
        for entity in old:
            label = entity.get(name_field) or entity["id"]
            if not delete:
                print(f"  would delete {entity['id']}  {label}")
                continue
            status, payload = _request("DELETE", f"{endpoint}/{route}/{entity['id']}/")
            if status in (200, 202, 204):
                print(f"  deleted {entity['id']}  {label}")
            else:
                failed += 1
                print(
                    f"  WARNING: DELETE {route}/{entity['id']} ({label}) "
                    f"returned HTTP {status}: {payload}"
                )
    print(
        "\nNote: per-run ApiTokenCredentials named "
        "'... Session Secret Key' are not run-scoped and are left alone; "
        "the shared EE ci-e2e-mcp-server-docker-ee is kept on purpose."
    )
    if not delete and leaked_total:
        print(
            f"\nDry run only — re-run with --delete to remove {leaked_total} resources."
        )
    return 1 if failed else 0


def _hours(value: str) -> float:
    hours = float(value)
    if hours < 0:
        raise argparse.ArgumentTypeError("must be 0 or more hours")
    return hours


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Actually delete (default is a dry-run listing)",
    )
    parser.add_argument(
        "--min-age-hours",
        type=_hours,
        default=DEFAULT_MIN_AGE_HOURS,
        help=f"Only resources older than this (default {DEFAULT_MIN_AGE_HOURS:g})",
    )
    args = parser.parse_args(argv)

    endpoint = os.environ.get("DATAROBOT_ENDPOINT", "").strip().rstrip("/")
    if not endpoint or not os.environ.get("DATAROBOT_API_TOKEN"):
        print(
            "DATAROBOT_ENDPOINT and DATAROBOT_API_TOKEN are required",
            file=sys.stderr,
        )
        return 2
    if not endpoint.endswith("/api/v2"):
        endpoint = f"{endpoint}/api/v2"

    return sweep(
        endpoint,
        delete=args.delete,
        min_age=timedelta(hours=args.min_age_hours),
        now=datetime.now(timezone.utc),
    )


if __name__ == "__main__":
    raise SystemExit(main())

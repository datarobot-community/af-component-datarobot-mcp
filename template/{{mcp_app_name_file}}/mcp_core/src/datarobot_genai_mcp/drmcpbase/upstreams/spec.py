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

"""What an MCP server calls as a client: its upstream MCP servers.

An :class:`UpstreamSpec` declares one upstream: what it is (a remote MCP server, a
DataRobot MCP deployment, or a stdio package), how the server signs in to it
(``outbound_auth``), the namespace its tools are served under, and the tools it has
(``tool_snapshot``), so listing never needs to call it.

``outbound_auth`` is never the caller's own credential for an MCP upstream: that would
be token passthrough, which the MCP spec forbids. A stdio package is one process with one
identity, so it signs in with a team credential (``static``) or not at all (``none``).

A user MCP declares its upstreams in ``app/upstreams.yaml`` (or ``MCP_UPSTREAMS``), read
by :func:`load_upstreams`.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import ValidationError
from pydantic import ValidationInfo
from pydantic import field_validator
from pydantic import model_validator
from pydantic.alias_generators import to_camel

from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.net import UnsafeOutboundURLError
from datarobot_genai_mcp.drmcputils.net import allowed_hosts_from_env
from datarobot_genai_mcp.drmcputils.net import check_outbound_url

UPSTREAMS_ENV = "MCP_UPSTREAMS"

UPSTREAM_ID_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
NAMESPACE_PATTERN = r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$"
MAX_NAMESPACE_LENGTH = 20
NAMESPACE_SEPARATOR = "__"
# Claude and OpenAI both cap a tool name at 64 characters; one to spare.
MAX_TOOL_NAME_LENGTH = 63
_DIGEST_LENGTH = 8
_DEPLOYMENT_ID = re.compile(r"^[0-9a-f]{24}$")


def is_deployment_id(value: str) -> bool:
    """Whether *value* has the shape of a DataRobot deployment id (24 hex characters)."""
    return bool(_DEPLOYMENT_ID.fullmatch(value))


_PACKAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@/-]{0,127}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class UpstreamKind(StrEnum):
    REMOTE_MCP = "remote_mcp"
    DR_MCP_DEPLOYMENT = "dr_mcp_deployment"
    STDIO_PACKAGE = "stdio_package"


class OutboundAuth(StrEnum):
    """How a server signs in to something it calls on a caller's behalf.

    - ``minted``: a token minted for that target alone, for the caller (a TokenBroker).
    - ``caller_credential``: the caller's own DataRobot credential. Only for DataRobot API
      targets (deployment tools); never for an MCP upstream.
    - ``static``: a configured team or service credential; every caller acts as it.
    - ``none``: no credential.
    """

    MINTED = "minted"
    CALLER_CREDENTIAL = "caller_credential"
    STATIC = "static"
    NONE = "none"


def proxy_tool_name(namespace: str, tool_name: str) -> str:
    """``<namespace>__<tool_name>``, shortened when it would pass 63 characters.

    Shortening keeps the readable start and appends ``_`` plus 8 hex digits of the full
    name's sha256, so two long names that share a prefix stay distinct. Global MCP's
    ``/proxy/mcp`` names tools by the same rule.
    """
    full = f"{namespace}{NAMESPACE_SEPARATOR}{tool_name}"
    if len(full) <= MAX_TOOL_NAME_LENGTH:
        return full
    digest = hashlib.sha256(full.encode()).hexdigest()[:_DIGEST_LENGTH]
    return f"{full[: MAX_TOOL_NAME_LENGTH - _DIGEST_LENGTH - 1]}_{digest}"


class _Model(BaseModel):
    """Snake case in files, camelCase accepted too (as MCP's own JSON spells it)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, alias_generator=to_camel
    )


class ToolSnapshotEntry(_Model):
    """One tool an upstream has, as declared: what the server lists without calling it."""

    name: str = Field(min_length=1, max_length=128)
    title: str | None = None
    description: str = ""
    read_only: bool | None = None
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})


class UpstreamTimeouts(_Model):
    """Seconds. ``call_s`` bounds one tool call, ``list_s`` one live listing."""

    connect_s: float = Field(default=10.0, gt=0, le=120)
    call_s: float = Field(default=60.0, gt=0, le=600)
    list_s: float = Field(default=15.0, gt=0, le=120)


class UpstreamSpec(_Model):
    """One upstream MCP server and how to call it.

    ``target`` depends on ``kind``:

    - ``remote_mcp``: the server's MCP URL, ``https`` only and not an internal address
      (``MCP_UPSTREAM_ALLOWED_HOSTS`` allowlists one you mean to reach).
    - ``dr_mcp_deployment``: the DataRobot deployment id; the server calls its
      ``directAccess/mcp`` endpoint.
    - ``stdio_package``: the package's name, e.g. ``mcp-server-fetch``; ``command`` is
      how to start it (``python`` is the server's own interpreter). The child gets only a
      minimal environment (``PATH``, ``HOME`` and the like) plus ``env`` and ``env_from``.

    Sign-in, by ``outbound_auth``:

    - ``minted``: a token from the server's TokenBroker. With ``provider`` (a connect
      broker provider, e.g. ``github``), a token for that provider, scoped to ``scopes``:
      for a vendor's MCP server that takes the vendor's own tokens. Without it, a token
      for the upstream itself, with ``aud`` = ``audience`` (default: its MCP URL).
      Listing never mints, so ``tool_snapshot`` is required.
    - ``static``: for an HTTP upstream, the credential in the environment variable
      ``credential_env``, sent as ``Authorization: Bearer``; for a stdio package, the
      variables in ``env_from``.
    - ``none``.
    - ``caller_credential`` is refused: it would pass the caller's credential through.

    With no ``tool_snapshot``, a ``static`` or ``none`` upstream is listed live once, with
    its own credential, and the list is reused.
    """

    id: str = Field(min_length=1, max_length=63, pattern=UPSTREAM_ID_PATTERN)
    kind: UpstreamKind
    target: str = Field(min_length=1, max_length=2048)
    namespace: str = Field(min_length=1, max_length=MAX_NAMESPACE_LENGTH, pattern=NAMESPACE_PATTERN)
    outbound_auth: OutboundAuth
    provider: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    audience: str | None = None
    scopes: tuple[str, ...] = ()
    credential_env: str | None = Field(default=None, pattern=_ENV_NAME.pattern)
    command: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    env_from: dict[str, str] = Field(default_factory=dict)
    tools_allow: tuple[str, ...] = ()
    tools_deny: tuple[str, ...] = ()
    tool_snapshot: tuple[ToolSnapshotEntry, ...] | None = None
    timeouts: UpstreamTimeouts = Field(default_factory=UpstreamTimeouts)
    max_concurrency: int = Field(default=8, ge=1, le=64)

    @field_validator("target", mode="before")
    @classmethod
    def _strip_target(cls, value: object) -> object:
        """Drop surrounding whitespace, which a URL or id never has."""
        return value.strip() if isinstance(value, str) else value

    @field_validator("env", "env_from")
    @classmethod
    def _env_names(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not _ENV_NAME.fullmatch(name):
                raise ValueError(f"{name!r} is not an environment variable name.")
        return value

    @field_validator("env_from")
    @classmethod
    def _env_from_sources(cls, value: dict[str, str]) -> dict[str, str]:
        for source in value.values():
            if not _ENV_NAME.fullmatch(source):
                raise ValueError(f"{source!r} is not an environment variable name.")
        return value

    @model_validator(mode="after")
    def _fits_its_kind(self, info: ValidationInfo) -> UpstreamSpec:
        if self.outbound_auth == OutboundAuth.CALLER_CREDENTIAL:
            raise ValueError(
                f"Upstream {self.id!r}: outbound_auth caller_credential would pass the "
                "caller's credential to another MCP server; use minted, static or none."
            )
        if self.kind == UpstreamKind.STDIO_PACKAGE:
            self._check_stdio()
        else:
            self._check_http(info)
        if self.provider and self.outbound_auth != OutboundAuth.MINTED:
            raise ValueError(f"Upstream {self.id!r}: provider is for minted sign-in only.")
        if self.outbound_auth == OutboundAuth.MINTED and self.tool_snapshot is None:
            raise ValueError(
                f"Upstream {self.id!r}: a minted upstream needs a tool_snapshot, because "
                "listing tools must not mint a token."
            )
        if overlap := set(self.tools_allow) & set(self.tools_deny):
            raise ValueError(
                f"Upstream {self.id!r}: tools both allowed and denied: "
                f"{', '.join(sorted(overlap))}."
            )
        if self.tool_snapshot is not None:
            names = [tool.name for tool in self.tool_snapshot]
            if len(set(names)) != len(names):
                raise ValueError(f"Upstream {self.id!r}: tool_snapshot names a tool twice.")
            proxied = [proxy_tool_name(self.namespace, name) for name in names]
            if len(set(proxied)) != len(proxied):
                raise ValueError(f"Upstream {self.id!r}: two tools get the same served name.")
        return self

    def _check_stdio(self) -> None:
        if self.outbound_auth not in (OutboundAuth.STATIC, OutboundAuth.NONE):
            raise ValueError(
                f"Upstream {self.id!r}: a stdio package is one process with one identity, "
                "so outbound_auth must be static or none."
            )
        if not _PACKAGE_NAME.fullmatch(self.target):
            raise ValueError(f"Upstream {self.id!r}: {self.target!r} is not a package name.")
        if not self.command or not self.command[0]:
            raise ValueError(f"Upstream {self.id!r}: a stdio package needs a command.")
        if self.credential_env:
            raise ValueError(
                f"Upstream {self.id!r}: pass a stdio package's credential with env_from, "
                "not credential_env."
            )
        if self.outbound_auth == OutboundAuth.STATIC and not self.env_from:
            raise ValueError(
                f"Upstream {self.id!r}: static sign-in for a stdio package needs env_from."
            )

    def _check_http(self, info: ValidationInfo) -> None:
        if self.command or self.env or self.env_from:
            raise ValueError(
                f"Upstream {self.id!r}: command, env and env_from are for stdio packages only."
            )
        if self.kind == UpstreamKind.DR_MCP_DEPLOYMENT and not is_deployment_id(self.target):
            raise ValueError(f"Upstream {self.id!r}: {self.target!r} is not a deployment id.")
        if self.kind == UpstreamKind.REMOTE_MCP:
            context = info.context if isinstance(info.context, Mapping) else {}
            allowed = context.get("allowed_hosts")
            try:
                check_outbound_url(
                    self.target,
                    allowed_hosts=allowed if allowed is not None else allowed_hosts_from_env(),
                )
            except UnsafeOutboundURLError as exc:
                raise ValueError(f"Upstream {self.id!r}: {exc}") from None
        if self.outbound_auth == OutboundAuth.STATIC and not self.credential_env:
            raise ValueError(
                f"Upstream {self.id!r}: static sign-in needs credential_env, the "
                "environment variable that holds the credential."
            )

    @property
    def node(self) -> str:
        """Return the upstream's node id in the proxy graph (see ``proxy_chain``)."""
        match self.kind:
            case UpstreamKind.DR_MCP_DEPLOYMENT:
                return proxy_chain.deployment_node(self.target)
            case UpstreamKind.REMOTE_MCP:
                return proxy_chain.remote_mcp_node(self.target)
            case UpstreamKind.STDIO_PACKAGE:
                return proxy_chain.stdio_node(self.target)

    def published(self) -> dict[str, str]:
        """Return what ``/metadata`` publishes about it, so others can walk the graph:
        ``{"id", "kind", "target"}``. Never a credential.
        """
        return {"id": self.id, "kind": self.kind.value, "target": self.target}

    def allows_tool(self, tool_name: str) -> bool:
        """Whether the upstream's tool *tool_name* is served (allow list, then deny list)."""
        if self.tools_allow and tool_name not in self.tools_allow:
            return False
        return tool_name not in self.tools_deny


class UpstreamConfigError(ValueError):
    """The upstreams can't be served as configured; the message names the upstream."""


def validate_upstreams(specs: Sequence[UpstreamSpec], *, self_node: str | None) -> None:
    """Check upstreams against each other and against this server.

    Refuses repeated ids or namespaces, an upstream that is this server itself
    (*self_node*), and Global MCP's ``/proxy/mcp`` (its builtin ``/mcp`` is a leaf and
    allowed). Raises :class:`UpstreamConfigError`.
    """
    seen_ids: set[str] = set()
    seen_namespaces: set[str] = set()
    for spec in specs:
        if spec.id in seen_ids:
            raise UpstreamConfigError(f"Two upstreams have the id {spec.id!r}.")
        if spec.namespace in seen_namespaces:
            raise UpstreamConfigError(f"Two upstreams have the namespace {spec.namespace!r}.")
        seen_ids.add(spec.id)
        seen_namespaces.add(spec.namespace)
        node = spec.node
        if self_node and node == self_node:
            raise UpstreamConfigError(f"Upstream {spec.id!r} is this server itself ({node}).")
        if node == proxy_chain.PROXY_NODE:
            raise UpstreamConfigError(
                f"Upstream {spec.id!r} is Global MCP's /proxy/mcp, which can call this "
                "server back; use its builtin /mcp route instead."
            )


def _configured_upstreams(environ: Mapping[str, str] | None) -> str:
    """Return ``MCP_UPSTREAMS``: from *environ* when given, else the runtime parameter
    ``MLOPS_RUNTIME_PARAM_MCP_UPSTREAMS``, then the environment variable.
    """
    if environ is not None:
        return (environ.get(UPSTREAMS_ENV) or "").strip()
    from datarobot.core.config import getenv  # noqa: PLC0415 — the SDK, only when needed

    value = getenv(UPSTREAMS_ENV)
    return str(value).strip() if value else ""


def load_upstreams(
    source: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    allowed_hosts: Collection[str] | None = None,
) -> list[UpstreamSpec]:
    """Read upstreams from a YAML or JSON file, or from ``MCP_UPSTREAMS``.

    *source* is a file path. Without one, ``MCP_UPSTREAMS`` is read (on a deployment, the
    runtime parameter of that name): a path to such a file, or the YAML or JSON itself.
    The document is a list of upstreams, or a mapping with an ``upstreams`` list.
    Nothing configured returns ``[]``.

    Raises :class:`UpstreamConfigError` naming the problem; it never echoes a credential
    (credentials are named by environment variable, never written in the file).
    """
    text: str
    origin: str
    if source is not None:
        path = Path(source)
        if not path.is_file():
            return []
        text, origin = path.read_text(encoding="utf-8"), str(path)
    else:
        raw = _configured_upstreams(environ)
        if not raw:
            return []
        candidate = Path(raw)
        if (
            "\n" not in raw
            and candidate.suffix in (".yaml", ".yml", ".json")
            and candidate.is_file()
        ):
            text, origin = candidate.read_text(encoding="utf-8"), str(candidate)
        else:
            text, origin = raw, UPSTREAMS_ENV
    try:
        document = yaml.safe_load(text)  # YAML reads JSON too, and flow-style YAML
    except yaml.YAMLError as exc:
        raise UpstreamConfigError(f"{origin} is not valid YAML or JSON: {exc}") from None
    if document is None:
        return []
    if isinstance(document, Mapping):
        document = document.get("upstreams") or []
    if not isinstance(document, list):
        raise UpstreamConfigError(f"{origin} must hold a list of upstreams.")
    context = {"allowed_hosts": allowed_hosts} if allowed_hosts is not None else None
    specs: list[UpstreamSpec] = []
    for index, item in enumerate(document):
        try:
            specs.append(UpstreamSpec.model_validate(item, context=context))
        except ValidationError as exc:
            # Location and message only: pydantic's own text quotes the input, which can
            # hold a credential (a URL with a password, an env value).
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'upstream'}: {error['msg']}"
                for error in exc.errors(include_input=False, include_url=False)
            )
            raise UpstreamConfigError(f"{origin}, upstream {index + 1}: {problems}") from None
    return specs

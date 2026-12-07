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

"""Who a request acts for on a DataRobot MCP server: the principal behind
``current_principal()``.

The principal is built from what DataRobot's gateway adds to a request it has
authenticated:

- ``X-DataRobot-User-Id``, ``-Tenant-Id`` and ``-Org-Id``: who the caller is;
- ``X-DataRobot-Auth-Method``: how they signed in (``api_key``, ``jwt`` or ``cookie``);
- ``x-datarobot-external-access-token``: the caller's own IdP token (Okta over
  Cross-App Access), on routes that ask for it.

The external token becomes the principal's ``subject_token`` -- something a broker may
exchange -- only after its signature, issuer, audience and expiry are checked against the
issuer's keys (:class:`ExternalTokenVerifier`). Without a verifier it is never used. An
API key is never a subject token. The gateway headers are trusted as the gateway sets
them; outside DataRobot's gateway (a server run by hand) a client could set them, so a
broker must check the subject token itself, as the connect broker does.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from typing import Any

from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext
from fastmcp.server.middleware import Middleware
from fastmcp.server.middleware import MiddlewareContext

from datarobot_genai_mcp.drmcputils.token_broker import Principal
from datarobot_genai_mcp.drmcputils.token_broker import PrincipalSource
from datarobot_genai_mcp.drmcputils.token_broker import use_principal

logger = logging.getLogger(__name__)

USER_ID_HEADER = "x-datarobot-user-id"
TENANT_ID_HEADER = "x-datarobot-tenant-id"
ORG_ID_HEADER = "x-datarobot-org-id"
AUTH_METHOD_HEADER = "x-datarobot-auth-method"
EXTERNAL_TOKEN_HEADER = "x-datarobot-external-access-token"

# Envoy's X-DataRobot-Auth-Method values (api-gateway-ext AuthMethod*).
_SOURCES: Mapping[str, PrincipalSource] = {
    "api_key": "api_key",
    "jwt": "platform",
    "cookie": "platform",
}


class ExternalTokenVerifier:
    """Checks an external IdP token against its issuer's published keys.

    Signature (``jwks_uri``, or a fixed ``public_key``), ``iss``, ``aud`` (when
    *audience* is set) and ``exp``. :meth:`verify` returns the claims, or None.
    """

    def __init__(
        self,
        *,
        issuer: str,
        jwks_uri: str | None = None,
        public_key: str | bytes | None = None,
        audience: str | None = None,
        algorithm: str = "RS256",
    ) -> None:
        if not jwks_uri and not public_key:
            raise ValueError("An external token verifier needs a JWKS URI or a public key.")
        self.issuer = issuer
        self._verifier = JWTVerifier(
            jwks_uri=jwks_uri,
            public_key=public_key,
            issuer=issuer,
            audience=audience,
            algorithm=algorithm,
        )

    @classmethod
    def from_settings(
        cls, *, issuer: str | None, jwks_uri: str | None, audience: str | None
    ) -> ExternalTokenVerifier | None:
        """Build one from server settings, or None when the issuer or JWKS URI is unset."""
        if not (issuer and jwks_uri):
            return None
        return cls(issuer=issuer, jwks_uri=jwks_uri, audience=audience or None)

    async def verify(self, token: str) -> dict[str, Any] | None:
        """Return the token's claims when it checks out, else None."""
        try:
            access = await self._verifier.verify_token(token)
        except Exception as exc:  # noqa: BLE001 — any failure means "not verified"
            logger.info("External token not verified (%s).", type(exc).__name__)
            return None
        return dict(access.claims) if access is not None else None


def _header(headers: Mapping[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name:
            return value.strip()
    return ""


async def principal_from_headers(
    headers: Mapping[str, str], *, verifier: ExternalTokenVerifier | None = None
) -> Principal | None:
    """Build the request's principal from the gateway's headers, or None when they don't
    name a user and tenant. See the module docstring for what is trusted.
    """
    user_id, tenant_id = _header(headers, USER_ID_HEADER), _header(headers, TENANT_ID_HEADER)
    if not (user_id and tenant_id):
        return None
    source: PrincipalSource = _SOURCES.get(_header(headers, AUTH_METHOD_HEADER).lower(), "api_key")
    subject: str | None = None
    external = _header(headers, EXTERNAL_TOKEN_HEADER)
    if external.lower().startswith("bearer "):
        external = external[len("bearer ") :].strip()
    if external and verifier is not None and await verifier.verify(external) is not None:
        subject, source = external, "external_jwt"
    return Principal(
        tenant_id=tenant_id,
        org_id=_header(headers, ORG_ID_HEADER) or None,
        user_id=user_id,
        subject_token=subject,
        source=source,
    )


PrincipalResolver = Callable[[Mapping[str, str]], Awaitable[Principal | None]]


class PrincipalMiddleware(Middleware):
    """Sets ``current_principal()`` for every MCP request, from *resolve* (by default
    :func:`principal_from_headers` with *verifier*).
    """

    def __init__(
        self,
        resolve: PrincipalResolver | None = None,
        *,
        verifier: ExternalTokenVerifier | None = None,
    ) -> None:
        self._resolve = resolve or (
            lambda headers: principal_from_headers(headers, verifier=verifier)
        )

    async def on_request(
        self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]
    ) -> Any:
        try:
            headers = get_http_headers(include_all=True)
        except RuntimeError:
            headers = {}
        try:
            principal = await self._resolve(headers)
        except Exception as exc:  # noqa: BLE001 — no principal rather than no answer
            logger.warning("Could not tell who the request acts for (%s).", type(exc).__name__)
            principal = None
        with use_principal(principal):
            return await call_next(context)

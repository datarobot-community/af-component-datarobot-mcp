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

"""The principal of a request, and the check before an IdP token becomes a subject token."""

from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from datarobot_genai_mcp.drmcp.core.auth.principal import ExternalTokenVerifier
from datarobot_genai_mcp.drmcp.core.auth.principal import PrincipalMiddleware
from datarobot_genai_mcp.drmcp.core.auth.principal import principal_from_headers
from datarobot_genai_mcp.drmcputils.token_broker import current_principal

ISSUER = "https://acme.okta.com/oauth2/default"
AUDIENCE = "https://team-mcp.example.com/mcp"
IDS = {"X-DataRobot-User-Id": "u-1", "X-DataRobot-Tenant-Id": "t-1", "X-DataRobot-Org-Id": "o-1"}


@pytest.fixture(scope="module")
def keys() -> RSAKeyPair:
    return RSAKeyPair.generate()


@pytest.fixture
def verifier(keys: RSAKeyPair) -> ExternalTokenVerifier:
    return ExternalTokenVerifier(issuer=ISSUER, public_key=keys.public_key, audience=AUDIENCE)


class TestFromHeaders:
    async def test_ids_and_how_they_signed_in(self) -> None:
        principal = await principal_from_headers({**IDS, "X-DataRobot-Auth-Method": "api_key"})
        assert principal is not None
        assert (principal.tenant_id, principal.org_id, principal.user_id) == ("t-1", "o-1", "u-1")
        assert (principal.source, principal.subject_token) == ("api_key", None)
        for method, source in (("jwt", "platform"), ("cookie", "platform"), ("", "api_key")):
            found = await principal_from_headers({**IDS, "x-datarobot-auth-method": method})
            assert found is not None and found.source == source

    @pytest.mark.parametrize("missing", ["X-DataRobot-User-Id", "X-DataRobot-Tenant-Id"])
    async def test_no_user_or_tenant_no_principal(self, missing: str) -> None:
        headers = {k: v for k, v in IDS.items() if k != missing}
        assert await principal_from_headers(headers) is None

    async def test_a_verified_idp_token_is_the_subject(
        self, keys: RSAKeyPair, verifier: ExternalTokenVerifier
    ) -> None:
        token = keys.create_token(subject="okta-user", issuer=ISSUER, audience=AUDIENCE)
        principal = await principal_from_headers(
            {**IDS, "x-datarobot-external-access-token": f"Bearer {token}"}, verifier=verifier
        )
        assert principal is not None
        assert (principal.source, principal.subject_token) == ("external_jwt", token)

    @pytest.mark.parametrize(
        "claims",
        [
            {"issuer": "https://evil.example.com"},
            {"audience": "https://someone-else.example.com/mcp"},
            {"expires_in_seconds": -60},
        ],
    )
    async def test_a_token_that_doesnt_check_out_is_never_the_subject(
        self, keys: RSAKeyPair, verifier: ExternalTokenVerifier, claims: dict[str, object]
    ) -> None:
        token = keys.create_token(
            subject="okta-user",
            issuer=str(claims.get("issuer", ISSUER)),
            audience=str(claims.get("audience", AUDIENCE)),
            expires_in_seconds=int(claims.get("expires_in_seconds", 3600)),  # type: ignore[call-overload]
        )
        principal = await principal_from_headers(
            {**IDS, "x-datarobot-external-access-token": token}, verifier=verifier
        )
        assert principal is not None and principal.subject_token is None

    async def test_another_key_is_never_the_subject(self, verifier: ExternalTokenVerifier) -> None:
        forged = RSAKeyPair.generate().create_token(subject="x", issuer=ISSUER, audience=AUDIENCE)
        principal = await principal_from_headers(
            {**IDS, "x-datarobot-external-access-token": forged}, verifier=verifier
        )
        assert principal is not None and principal.subject_token is None

    async def test_without_a_verifier_the_token_is_ignored(self, keys: RSAKeyPair) -> None:
        token = keys.create_token(issuer=ISSUER, audience=AUDIENCE)
        principal = await principal_from_headers(
            {**IDS, "x-datarobot-external-access-token": token}
        )
        assert principal is not None and principal.subject_token is None

    def test_settings(self) -> None:
        assert (
            ExternalTokenVerifier.from_settings(issuer=None, jwks_uri="https://k", audience=None)
            is None
        )
        assert (
            ExternalTokenVerifier.from_settings(issuer=ISSUER, jwks_uri=None, audience=None) is None
        )
        built = ExternalTokenVerifier.from_settings(
            issuer=ISSUER, jwks_uri=f"{ISSUER}/v1/keys", audience=AUDIENCE
        )
        assert built is not None and built.issuer == ISSUER
        with pytest.raises(ValueError):
            ExternalTokenVerifier(issuer=ISSUER)


class TestMiddleware:
    async def test_tools_see_the_principal(self) -> None:
        server = FastMCP("t")
        server.add_middleware(PrincipalMiddleware())

        @server.tool
        def who() -> dict[str, str | None]:
            """Report the principal."""
            principal = current_principal()
            return {"user": principal.user_id if principal else None}

        with patch(
            "datarobot_genai_mcp.drmcp.core.auth.principal.get_http_headers", return_value=IDS
        ):
            async with Client(server) as client:
                result = await client.call_tool("who", {})
        assert result.structured_content == {"user": "u-1"}
        assert current_principal() is None

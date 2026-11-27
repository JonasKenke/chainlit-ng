from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

import chainlit.oauth_providers as oauth_module
from chainlit.oauth_providers import (
    Auth0OAuthProvider,
    DescopeOAuthProvider,
    GenericOAuthProvider,
    GithubOAuthProvider,
    GoogleOAuthProvider,
    OktaOAuthProvider,
)


class FakeClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, data=None, headers=None):
        self.calls.append(("post", url, data, headers))
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: self.payload,
        )

    async def get(self, url, headers=None):
        self.calls.append(("get", url, None, headers))
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: self.payload,
        )


@pytest.mark.parametrize(
    ("provider_class", "prefix"),
    [
        (GithubOAuthProvider, "GITHUB"),
        (GoogleOAuthProvider, "GOOGLE"),
        (OktaOAuthProvider, "OKTA"),
        (Auth0OAuthProvider, "AUTH0"),
        (DescopeOAuthProvider, "DESCOPE"),
        (GenericOAuthProvider, "GENERIC"),
    ],
)
def test_providers_apply_prompt_to_authorize_params(provider_class, prefix):
    with patch.dict("os.environ", {f"OAUTH_{prefix}_PROMPT": "consent"}, clear=False):
        provider = provider_class()
    assert provider.authorize_params["prompt"] == "consent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_class",
    [
        GithubOAuthProvider,
        GoogleOAuthProvider,
        OktaOAuthProvider,
        Auth0OAuthProvider,
        DescopeOAuthProvider,
        GenericOAuthProvider,
    ],
)
async def test_providers_reject_missing_access_token(provider_class):
    provider = provider_class()
    with patch.object(provider, "get_raw_token_response", AsyncMock(return_value={})):
        with pytest.raises(HTTPException) as exc_info:
            await provider.get_token("code", "https://app.example/callback")
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_okta_token_exchange_builds_expected_request():
    provider = OktaOAuthProvider()
    client = FakeClient({"access_token": "token"})
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        token = await provider.get_raw_token_response("code", "https://app.example/cb")

    assert token == {"access_token": "token"}
    method, url, data, _ = client.calls[0]
    assert method == "post"
    assert url.startswith("https:///oauth2")
    assert data["grant_type"] == "authorization_code"


@pytest.mark.asyncio
async def test_okta_user_info_builds_user_from_email():
    provider = OktaOAuthProvider()
    payload = {"email": "u@example.com", "name": "User"}
    client = FakeClient(payload)
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        raw, user = await provider.get_user_info("token")

    assert raw is payload
    assert user.identifier == "u@example.com"
    assert user.metadata == {"image": "", "provider": "okta"}
    assert client.calls[0][3] == {"Authorization": "Bearer token"}


@pytest.mark.asyncio
async def test_auth0_token_exchange_and_user_info():
    provider = Auth0OAuthProvider()
    client = FakeClient({"access_token": "token"})
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        token = await provider.get_raw_token_response("code", "https://app.example/cb")
    assert token["access_token"] == "token"
    assert client.calls[0][1].endswith("/oauth/token")

    client = FakeClient({"email": "u@example.com", "picture": "https://img"})
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        raw, user = await provider.get_user_info("token")
    assert raw["email"] == "u@example.com"
    assert user.identifier == "u@example.com"
    assert user.metadata["provider"] == "auth0"
    assert user.metadata["image"] == "https://img"


@pytest.mark.asyncio
async def test_generic_token_exchange_and_user_info():
    with patch.dict(
        "os.environ",
        {
            "OAUTH_GENERIC_TOKEN_URL": "https://idp.example/token",
            "OAUTH_GENERIC_USER_INFO_URL": "https://idp.example/userinfo",
            "OAUTH_GENERIC_USER_IDENTIFIER": "sub",
        },
        clear=False,
    ):
        provider = GenericOAuthProvider()

    client = FakeClient({"access_token": "token"})
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        token = await provider.get_raw_token_response("code", "https://app.example/cb")
    assert token["access_token"] == "token"
    assert client.calls[0][1] == "https://idp.example/token"

    client = FakeClient({"sub": "user-1"})
    with patch.object(oauth_module.httpx, "AsyncClient", lambda: client):
        raw, user = await provider.get_user_info("token")
    assert raw == {"sub": "user-1"}
    assert user.identifier == "user-1"
    assert user.metadata == {"provider": provider.id}

"""Negative-path coverage for the stateless JWT auth boundary.

Existing cookie tests cover transport flags; these tests cover what the token
itself may claim and how /auth/jwt rejects malformed credentials.
"""

import logging
import time
from unittest.mock import Mock

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from chainlit import auth as auth_module
from chainlit.auth import create_jwt, decode_jwt, ensure_jwt_secret
from chainlit.auth.jwt import revoke_token
from chainlit.server import app
from chainlit.user import User

SECRET = "security-baseline-test-secret-at-least-32-bytes"


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", SECRET)
    # Keep the JWT boundary self-contained: an ambient DATABASE_URL must not
    # initialize the process-wide data layer as a side effect of /auth/jwt.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("chainlit.server.get_data_layer", lambda: None)
    monkeypatch.setattr("chainlit.auth.get_data_layer", lambda: None)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _claims(**overrides):
    claims = {
        "identifier": "alice",
        "metadata": {},
        "exp": int(time.time()) + 300,
    }
    claims.update(overrides)
    return claims


class TestDecodeJwt:
    def test_new_tokens_are_unique_within_the_same_second(self):
        user = User(identifier="alice")
        first = create_jwt(user)
        second = create_jwt(user)

        assert first != second
        assert decode_jwt(first).identifier == "alice"
        assert decode_jwt(second).identifier == "alice"

    def test_round_trip_preserves_identity(self):
        token = create_jwt(User(identifier="alice", metadata={"role": "user"}))

        user = decode_jwt(token)

        assert user.identifier == "alice"
        assert user.metadata == {"role": "user"}

    def test_rejects_token_signed_with_another_secret(self):
        token = pyjwt.encode(
            _claims(), "not-the-app-secret-but-at-least-32b", algorithm="HS256"
        )

        with pytest.raises(pyjwt.InvalidSignatureError):
            decode_jwt(token)

    def test_rejects_expired_token(self):
        token = pyjwt.encode(_claims(exp=int(time.time()) - 1), SECRET, "HS256")

        with pytest.raises(pyjwt.ExpiredSignatureError):
            decode_jwt(token)

    def test_rejects_unsigned_alg_none_token(self):
        token = pyjwt.encode(_claims(), None, algorithm="none")

        with pytest.raises(pyjwt.InvalidAlgorithmError):
            decode_jwt(token)

    def test_rejects_algorithm_confusion_with_rs256(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = pyjwt.encode(_claims(), private_key, algorithm="RS256")

        with pytest.raises(pyjwt.InvalidAlgorithmError):
            decode_jwt(token)

    def test_rejects_tampered_signature(self):
        token = create_jwt(User(identifier="alice"))
        header, payload, signature = token.split(".")
        # Tamper the first char: the last base64url char carries padding bits,
        # so changing it can decode to the same signature bytes.
        tampered = ".".join(
            [header, payload, ("A" if signature[0] != "A" else "B") + signature[1:]]
        )

        with pytest.raises(pyjwt.InvalidSignatureError):
            decode_jwt(tampered)

    def test_rejects_malformed_token(self):
        with pytest.raises(pyjwt.DecodeError):
            decode_jwt("not-a-jwt")


class TestJwtEndpoint:
    @pytest.mark.parametrize(
        ("headers", "expected_detail"),
        [
            ({}, "Authorization header missing"),
            (
                {"Authorization": "Basic abc"},
                "Invalid authentication scheme. Please use Bearer",
            ),
            ({"Authorization": "Bearer"}, "Invalid authorization header format"),
            ({"Authorization": "Bearer not-a-jwt"}, "Invalid token"),
        ],
    )
    def test_rejects_bad_credentials(
        self, client: TestClient, headers, expected_detail
    ):
        response = client.post("/auth/jwt", headers=headers)

        assert response.status_code == 401
        assert response.json()["detail"] == expected_detail
        assert "access_token" not in response.cookies

    def test_rejects_expired_token(self, client: TestClient):
        token = pyjwt.encode(_claims(exp=int(time.time()) - 1), SECRET, "HS256")

        response = client.post(
            "/auth/jwt", headers={"Authorization": f"Bearer {token}"}
        )

        assert response.status_code == 401
        assert "access_token" not in response.cookies

    def test_accepts_valid_token_and_sets_httponly_cookie(self, client: TestClient):
        token = create_jwt(User(identifier="alice"))

        response = client.post(
            "/auth/jwt", headers={"Authorization": f"Bearer {token}"}
        )

        assert response.status_code == 200
        assert response.json() == {"success": True}
        set_cookie = response.headers["set-cookie"]
        assert "access_token=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie

    async def test_revoked_token_cannot_be_exchanged_for_a_new_session(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(auth_module, "require_login", lambda: True)
        token = create_jwt(User(identifier="alice"))
        await revoke_token(token)
        client.cookies.set("access_token", token)

        assert client.get("/user").status_code == 401
        response = client.post(
            "/auth/jwt", headers={"Authorization": f"Bearer {token}"}
        )

        assert response.status_code == 401
        assert "access_token" not in response.cookies


class TestJwtSecretConfiguration:
    def test_missing_secret_fails_closed_when_login_is_required(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("CHAINLIT_AUTH_SECRET", raising=False)
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=True))

        with pytest.raises(ValueError, match="JWT secret"):
            ensure_jwt_secret()

    def test_configured_secret_is_accepted(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=True))

        assert ensure_jwt_secret() is None

    def test_secret_is_not_required_without_login(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("CHAINLIT_AUTH_SECRET", raising=False)
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=False))

        assert ensure_jwt_secret() is None

    def test_short_secret_warns_when_login_is_required(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        monkeypatch.setenv("CHAINLIT_AUTH_SECRET", "too-short")
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=True))

        with caplog.at_level(logging.WARNING, logger="chainlit"):
            assert ensure_jwt_secret() is None

        assert "shorter than 32 characters" in caplog.text

    def test_short_secret_is_tolerated_without_login(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("CHAINLIT_AUTH_SECRET", "too-short")
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=False))

        assert ensure_jwt_secret() is None


class TestJwtExpiryRequirement:
    def test_rejects_a_signed_token_without_exp(self):
        token = pyjwt.encode(
            {"identifier": "alice", "metadata": {}}, SECRET, algorithm="HS256"
        )

        with pytest.raises(pyjwt.MissingRequiredClaimError):
            decode_jwt(token)

    def test_empty_secret_is_treated_as_missing(self, monkeypatch):
        monkeypatch.setenv("CHAINLIT_AUTH_SECRET", "")
        monkeypatch.setattr(auth_module, "require_login", Mock(return_value=True))

        with pytest.raises(ValueError, match="JWT secret"):
            ensure_jwt_secret()


class TestJwtIssuerAndAudience:
    def test_rejects_a_foreign_issuer(self):
        token = pyjwt.encode(
            _claims(iss="https://other-issuer.example"), SECRET, algorithm="HS256"
        )

        with pytest.raises(pyjwt.InvalidIssuerError):
            decode_jwt(token)

    def test_rejects_a_foreign_audience(self):
        token = pyjwt.encode(_claims(aud="another-service"), SECRET, algorithm="HS256")

        with pytest.raises(pyjwt.InvalidAudienceError):
            decode_jwt(token)

    def test_new_tokens_carry_issuer_and_audience(self):
        token = create_jwt(User(identifier="alice"))
        claims = pyjwt.decode(token, options={"verify_signature": False})

        assert claims["iss"] == "chainlit"
        assert claims["aud"] == "chainlit"


def test_provider_tokens_are_removed_from_jwt_metadata():
    token = create_jwt(
        User(
            identifier="alice",
            metadata={"refresh_token": "secret-rt", "role": "user"},
        )
    )
    claims = pyjwt.decode(token, options={"verify_signature": False})

    assert claims["metadata"] == {"role": "user"}
    assert "secret-rt" not in token


def test_legacy_refresh_token_metadata_is_redacted_on_decode():
    token = pyjwt.encode(
        _claims(metadata={"refresh_token": "legacy-rt", "role": "user"}),
        SECRET,
        algorithm="HS256",
    )

    user = decode_jwt(token)

    assert user.metadata == {"role": "user"}

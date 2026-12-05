"""Free-tier deployment: Supabase Auth bridge (no network: MockTransport)."""

import datetime as dt

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

from alphaforge import auth, auth_supabase

URL = "https://proj.supabase.test"


@pytest.fixture
def supa(monkeypatch):
    """Supabase env, an ES256 key pair standing in for the project's JWKS, and a fake HTTP API."""
    monkeypatch.setenv("SUPABASE_URL", URL)
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_test")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")
    monkeypatch.setenv("AF_AUTH", "on")
    monkeypatch.setenv("AF_AUTH_PROVIDER", "supabase")
    private = ec.generate_private_key(ec.SECP256R1())

    class _Key:
        key = private.public_key()

    class _Jwks:
        def get_signing_key_from_jwt(self, token):
            return _Key()

    monkeypatch.setattr(auth_supabase, "get_jwks", lambda: _Jwks())
    users: dict[str, dict] = {}
    calls: list[tuple[str, str, dict]] = []

    def token_for(user: dict, **override) -> str:
        now = dt.datetime.now(dt.UTC)
        claims = {
            "sub": user["id"], "email": user["email"], "aud": "authenticated", "iss": f"{URL}/auth/v1",
            "app_metadata": user["app_metadata"], "user_metadata": user["user_metadata"],
            "iat": int(now.timestamp()), "exp": int((now + dt.timedelta(hours=1)).timestamp()),
        } | override
        return jwt.encode(claims, private, algorithm="ES256")

    def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content or b"{}")
        calls.append((request.method, request.url.path, dict(request.headers)))
        if request.url.path == "/auth/v1/admin/users":
            if request.headers.get("apikey") != "sb_secret_test":
                return httpx.Response(401, json={"msg": "no"})
            if body["email"] in users:
                return httpx.Response(422, json={"error_code": "email_exists", "msg": "already registered"})
            user = {"id": f"id-{len(users)}", "password": body["password"], **{k: body[k] for k in ("email", "app_metadata", "user_metadata")}}
            users[body["email"]] = user
            return httpx.Response(200, json={k: v for k, v in user.items() if k != "password"})
        if request.url.path == "/auth/v1/token":
            user = users.get(body["email"])
            if not user or user["password"] != body["password"]:
                return httpx.Response(400, json={"error_code": "invalid_credentials"})
            return httpx.Response(200, json={"access_token": token_for(user), "expires_in": 3600})
        return httpx.Response(404, json={})

    monkeypatch.setattr(auth_supabase, "_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return {"users": users, "calls": calls, "token_for": token_for}


def test_register_then_login_and_verify(supa):
    bundle = auth.register_user("Camille", "Passw0rd-long", email="camille@example.com")
    assert bundle["user"]["username"] == "Camille" and bundle["user"]["groups"] == []
    assert bundle["user"]["email"] == "camille@example.com"  # contact address, not the login one
    assert "camille@users.alphaforge.app" in supa["users"]  # sign-in identifier derived from the username
    user = auth.verify_token(bundle["access_token"])
    assert user.username == "Camille" and not user.is_advisor
    assert auth.authenticate_user("Camille", "Passw0rd-long")["user"]["user_id"] == user.user_id


def test_registration_never_grants_a_group_and_duplicates_are_refused(supa):
    auth.register_user("advisor2", "Passw0rd-long")
    assert supa["users"]["advisor2@users.alphaforge.app"]["app_metadata"] == {"username": "advisor2", "groups": []}
    with pytest.raises(HTTPException) as e:
        auth.register_user("ADVISOR2", "Another-Passw0rd")  # same account, whatever the case
    assert e.value.status_code == 409


def test_wrong_password_is_401(supa):
    auth.register_user("camille", "Passw0rd-long")
    with pytest.raises(HTTPException) as e:
        auth.authenticate_user("camille", "wrong")
    assert e.value.status_code == 401


def test_identity_and_groups_come_from_app_metadata_only(supa):
    """user_metadata is editable by the user: it must never grant a name or a role."""
    victim = {"id": "id-9", "email": "eve@users.alphaforge.app",
              "app_metadata": {"username": "eve", "groups": []},
              "user_metadata": {"username": "advisor", "groups": ["advisor"]}}
    user = auth.verify_token(supa["token_for"](victim))
    assert user.username == "eve" and user.groups == [] and not user.is_advisor
    advisor = dict(victim, app_metadata={"username": "advisor", "groups": ["advisor"]})
    assert auth.verify_token(supa["token_for"](advisor)).is_advisor


@pytest.mark.parametrize("override", [
    {"iss": "https://evil.example/auth/v1"},
    {"aud": "anon"},
    {"exp": 1},
])
def test_wrong_issuer_audience_or_expiry_is_rejected(supa, override):
    user = {"id": "i", "email": "x@users.alphaforge.app", "app_metadata": {"username": "x"}, "user_metadata": {}}
    with pytest.raises(HTTPException) as e:
        auth.verify_token(supa["token_for"](user, **override))
    assert e.value.status_code == 401


def test_locally_signed_dev_tokens_are_rejected_when_auth_is_on(supa):
    forged = auth.create_dev_token(auth.User(user_id="x", username="advisor", groups=["advisor"]))
    with pytest.raises(HTTPException) as e:
        auth.verify_token(forged)
    assert e.value.status_code == 401


def test_admin_calls_use_the_secret_key_and_sign_in_the_publishable_one(supa):
    auth.register_user("camille", "Passw0rd-long")
    by_path = {path: headers for _, path, headers in supa["calls"]}
    assert by_path["/auth/v1/admin/users"]["apikey"] == "sb_secret_test"
    assert by_path["/auth/v1/token"]["apikey"] == "sb_publishable_test"


def test_missing_configuration_is_a_503_not_a_crash(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    with pytest.raises(HTTPException) as e:
        auth_supabase.base_url()
    assert e.value.status_code == 503


def test_a_token_issued_a_few_seconds_in_the_future_is_accepted(supa):
    """The issuer's clock can be slightly ahead of ours: a small skew must not fail the login."""
    import datetime as dt

    user = {"id": "i", "email": "x@users.alphaforge.app", "app_metadata": {"username": "x"}, "user_metadata": {}}
    soon = int((dt.datetime.now(dt.UTC) + dt.timedelta(seconds=20)).timestamp())
    assert auth.verify_token(supa["token_for"](user, iat=soon)).username == "x"
    late = int((dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10)).timestamp())
    with pytest.raises(HTTPException):
        auth.verify_token(supa["token_for"](user, iat=late))

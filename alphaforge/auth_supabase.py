"""Supabase Auth for the free-tier deployment: sign-up, sign-in and token verification.

Selected with AF_AUTH_PROVIDER=supabase (AF_AUTH=on). The browser keeps talking to our own
/auth/login and /auth/register routes with a username and a password; this module is the
server-side bridge to Supabase:

- sign-up goes through the admin API with the secret key, so the account is confirmed at once
  and no confirmation e-mail is needed;
- the login identifier is a synthetic address derived from the username (Supabase signs in by
  e-mail); a contact e-mail, when given, is kept as metadata only;
- the username and the groups (`advisor`) live in `app_metadata`, which only the secret key can
  write. `user_metadata` is editable by the user and is never trusted for identity or roles;
- access tokens are verified locally against the project's JWKS (ES256), issuer and audience.

Keys come from the environment: SUPABASE_URL, SUPABASE_SECRET_KEY, SUPABASE_PUBLISHABLE_KEY.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

import httpx
import jwt
from fastapi import HTTPException
from jwt import PyJWKClient

logger = logging.getLogger(__name__)

LOGIN_DOMAIN = "users.alphaforge.app"  # synthetic sign-in addresses, never mailed
TIMEOUT_S = 15.0
CLOCK_SKEW_S = 60  # tolerated difference between this host's clock and Supabase's

_jwks: PyJWKClient | None = None
_jwks_lock = threading.Lock()


def base_url() -> str:
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    if not url:
        raise HTTPException(status_code=503, detail="Authentification indisponible (SUPABASE_URL manquant).")
    return url


def _secret_key() -> str:
    key = os.getenv("SUPABASE_SECRET_KEY") or ""
    if not key:
        raise HTTPException(status_code=503, detail="Authentification indisponible (clé serveur manquante).")
    return key


def _public_key() -> str:
    return os.getenv("SUPABASE_PUBLISHABLE_KEY") or _secret_key()


def login_email(username: str) -> str:
    return f"{username.strip().lower()}@{LOGIN_DOMAIN}"


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_S)


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    return " ".join(str(body.get(k, "")) for k in ("error_code", "code", "msg", "message", "error_description")).lower()


def user_from_claims(claims: dict[str, Any]) -> dict[str, Any]:
    """Identity and groups from a verified token or an admin user object (app_metadata only)."""
    app = claims.get("app_metadata") or {}
    groups = app.get("groups") or []
    if isinstance(groups, str):
        groups = [groups]
    user_id = str(claims.get("sub") or claims.get("id") or "")
    email = claims.get("email")
    username = str(app.get("username") or (str(email).split("@")[0] if email else "") or user_id)
    contact = (claims.get("user_metadata") or {}).get("contact_email")
    return {
        "user_id": user_id,
        "username": username,
        "email": contact or email,
        "groups": [str(g) for g in groups],
    }


def get_jwks() -> PyJWKClient:
    global _jwks
    with _jwks_lock:
        if _jwks is None:
            _jwks = PyJWKClient(f"{base_url()}/auth/v1/.well-known/jwks.json", cache_keys=True, max_cached_keys=10)
        return _jwks


def verify(token: str) -> dict[str, Any]:
    """Verified claims of a Supabase access token. Raises jwt exceptions on any failure."""
    header = jwt.get_unverified_header(token)
    alg = header.get("alg")
    if alg not in ("ES256", "RS256"):
        # HS256 tokens (the locally signed dev tokens) are never valid when auth is on
        raise jwt.InvalidAlgorithmError("unsupported token algorithm")
    key = get_jwks().get_signing_key_from_jwt(token)
    return jwt.decode(
        token,
        key.key,
        algorithms=[alg],
        issuer=f"{base_url()}/auth/v1",
        audience="authenticated",
        leeway=CLOCK_SKEW_S,
    )


def create_user(
    username: str, password: str, email: str | None = None, groups: list[str] | None = None
) -> dict[str, Any]:
    """Create a confirmed account (admin API). 409 when the username is taken."""
    payload = {
        "email": login_email(username),
        "password": password,
        "email_confirm": True,
        "app_metadata": {"username": username, "groups": list(groups or [])},
        "user_metadata": {"contact_email": email} if email else {},
    }
    key = _secret_key()
    with _client() as c:
        resp = c.post(
            f"{base_url()}/auth/v1/admin/users",
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            json=payload,
        )
    if resp.status_code in (200, 201):
        return resp.json()
    code = _error_code(resp)
    if resp.status_code in (409, 422) and ("exist" in code or "already" in code or "registered" in code):
        raise HTTPException(status_code=409, detail="Ce nom d'utilisateur est déjà pris.")
    if resp.status_code in (400, 422) and "password" in code:
        raise HTTPException(status_code=400, detail="Mot de passe refusé : 8 caractères minimum.")
    logger.warning("Supabase create user failed: HTTP %s %s", resp.status_code, code[:200])
    raise HTTPException(status_code=503, detail="La création de compte est indisponible pour le moment.")


def sign_in(username: str, password: str) -> dict[str, Any]:
    """Password sign-in. Returns {"access_token", "expires_in", "claims"}; 401 on bad credentials."""
    key = _public_key()
    with _client() as c:
        resp = c.post(
            f"{base_url()}/auth/v1/token",
            params={"grant_type": "password"},
            headers={"apikey": key},
            json={"email": login_email(username), "password": password},
        )
    if resp.status_code == 200:
        body = resp.json()
        token = body.get("access_token")
        try:
            claims = verify(token)
        except Exception as e:  # noqa: BLE001
            logger.warning("Supabase issued a token that failed verification: %s", e)
            raise HTTPException(status_code=503, detail="La connexion est indisponible pour le moment.") from e
        return {"access_token": token, "expires_in": body.get("expires_in", 3600), "claims": claims}
    if resp.status_code in (400, 401, 403):
        raise HTTPException(status_code=401, detail="Nom d'utilisateur ou mot de passe incorrect.")
    logger.warning("Supabase sign-in failed: HTTP %s %s", resp.status_code, _error_code(resp)[:200])
    raise HTTPException(status_code=503, detail="La connexion est indisponible pour le moment.")

"""Authentication: Keycloak access tokens (OIDC, RS256), verified against the realm's published keys.

- Roles come from the token (`realm_access.roles`); Keycloak is the source of truth for who is what.
- Which customers a user sees comes from iam.user_customers (assigned by an admin); row-level security then
  limits every query to those customers.
- A user is created in iam.users on first login (subject, email, name).
- Tests and CI use a local test key (AUTH_JWKS_FILE); there is no unauthenticated mode.
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException, Request

ROLES = ["SALES_REP", "PRICING_MGR", "AR_ANALYST", "EDI_IT", "ADMIN"]


@dataclass
class User:
    sub: str
    email: str
    name: str
    roles: set[str]
    user_id: uuid.UUID | None = None
    customers: list[str] = field(default_factory=list)
    all_customers: bool = False             # a role that sees every customer (sales reps)

    def has(self, *roles: str) -> bool:
        return bool(self.roles & set(roles))


class AuthConfig:
    def __init__(self):
        self.issuer = os.environ.get("OIDC_ISSUER", "http://localhost:8080/realms/edi-price")
        self.client_id = os.environ.get("OIDC_CLIENT_ID", "edi-price-dashboard")
        self.jwks_file = os.environ.get("AUTH_JWKS_FILE")          # tests: a local key set
        self.jwks_url = os.environ.get("OIDC_JWKS_URL", f"{self.issuer}/protocol/openid-connect/certs")


@lru_cache(maxsize=1)
def _jwk_client(url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(url, cache_keys=True, lifespan=300)


def _signing_key(token: str, cfg: AuthConfig):
    if cfg.jwks_file:
        keys = jwt.PyJWKSet.from_dict(json.loads(open(cfg.jwks_file).read()))
        kid = jwt.get_unverified_header(token).get("kid")
        for k in keys.keys:
            if k.key_id == kid:
                return k.key
        raise jwt.InvalidTokenError("unknown signing key")
    return _jwk_client(cfg.jwks_url).get_signing_key_from_jwt(token).key


def decode(token: str, cfg: AuthConfig | None = None) -> dict:
    cfg = cfg or AuthConfig()
    claims = jwt.decode(token, _signing_key(token, cfg), algorithms=["RS256"], issuer=cfg.issuer,
                        options={"require": ["exp", "iat", "sub", "iss"], "verify_aud": False}, leeway=30)
    # Keycloak access tokens name the client in `azp`; accept only our dashboard client
    if claims.get("azp") != cfg.client_id:
        raise jwt.InvalidTokenError("token was not issued to the dashboard client")
    return claims


def user_from_claims(claims: dict) -> User:
    roles = set((claims.get("realm_access") or {}).get("roles", [])) & set(ROLES)
    return User(sub=claims["sub"], email=claims.get("email") or f"{claims['sub']}@unknown.example",
                name=claims.get("name") or claims.get("preferred_username") or claims["sub"], roles=roles)


def bearer(request: Request) -> str:
    h = request.headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    return h[7:]


def current_claims(token: str = Depends(bearer)) -> dict:
    try:
        return decode(token)
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid token: {e}", headers={"WWW-Authenticate": "Bearer"}) from e

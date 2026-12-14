"""Read people's current roles and status from Keycloak (the only source of roles).

Uses a confidential client with a service account that may only view users (realm-management/view-users).
It can read, never change: roles are changed in Keycloak by an admin. Used by the daily digest (so a removed
role stops mattering at once, not at the person's next sign-in), the admin screen and the access review.

    OIDC_ISSUER=http://localhost:8080/realms/edi-price
    KC_DIRECTORY_CLIENT_ID=edi-price-directory          (default)
    KC_DIRECTORY_CLIENT_SECRET=...                       (in .env; the realm import reads the same variable)
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

APP_ROLES = {"SALES_REP", "PRICING_MGR", "AR_ANALYST", "EDI_IT", "ADMIN"}


class DirectoryUnavailable(RuntimeError):
    """Keycloak could not be asked. Callers must not fall back to a stored copy of roles."""


@dataclass(frozen=True)
class Access:
    keycloak_id: str
    enabled: bool
    roles: frozenset[str]


class KeycloakDirectory:
    def __init__(self, issuer: str, client_id: str, secret: str, timeout: float = 5.0):
        if "/realms/" not in issuer or not issuer.startswith(("http://", "https://")):
            raise ValueError("OIDC_ISSUER must look like http://host:port/realms/<realm>")   # no file: or other schemes
        self.issuer = issuer.rstrip("/")
        self.base, self.realm = self.issuer.split("/realms/", 1)
        self.client_id, self.secret, self.timeout = client_id, secret, timeout
        self._token: tuple[str, float] | None = None

    def _call(self, url: str, data: dict | None = None, token: str | None = None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={"authorization": f"Bearer {token}"} if token else {})  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 (http(s) only, checked above)
                return json.loads(r.read() or b"null")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            raise DirectoryUnavailable(f"Keycloak at {self.base} could not be read: {e}") from e

    def _bearer(self) -> str:
        if self._token and self._token[1] > time.monotonic() + 10:
            return self._token[0]
        tok = self._call(f"{self.issuer}/protocol/openid-connect/token",
                         {"grant_type": "client_credentials", "client_id": self.client_id,
                          "client_secret": self.secret})
        if not tok or "access_token" not in tok:
            raise DirectoryUnavailable("Keycloak did not issue a token to the directory client")
        self._token = (tok["access_token"], time.monotonic() + float(tok.get("expires_in", 60)))
        return self._token[0]

    def access(self, email: str) -> Access | None:
        """Current status and application roles of the person with this e-mail; None if Keycloak has no such
        person."""
        admin = f"{self.base}/admin/realms/{self.realm}"
        users = self._call(f"{admin}/users?" + urllib.parse.urlencode({"email": email, "exact": "true"}),
                           token=self._bearer())
        if not users:
            return None
        u = users[0]
        mapped = self._call(f"{admin}/users/{u['id']}/role-mappings/realm/composite", token=self._bearer()) or []
        return Access(u["id"], bool(u.get("enabled", False)),
                      frozenset(r["name"] for r in mapped if r.get("name") in APP_ROLES))

    def console_url(self, keycloak_id: str) -> str:
        """Where an admin changes this person's roles."""
        return f"{self.base}/admin/master/console/#/{self.realm}/users/{keycloak_id}/role-mapping"


def directory_from_env() -> KeycloakDirectory | None:
    """The configured directory, or None when no secret is set (then nothing may rely on live roles)."""
    secret = os.environ.get("KC_DIRECTORY_CLIENT_SECRET")
    issuer = os.environ.get("OIDC_ISSUER")
    if not secret or not issuer:
        return None
    return KeycloakDirectory(issuer, os.environ.get("KC_DIRECTORY_CLIENT_ID", "edi-price-directory"), secret)

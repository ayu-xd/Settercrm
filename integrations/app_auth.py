"""Small Supabase Auth client for the shared two-person Setter workspace."""

from __future__ import annotations

import os
from urllib.parse import urljoin

import requests


class AuthError(RuntimeError):
    def __init__(self, status_code: int, message: str = "Authentication failed"):
        self.status_code = status_code
        super().__init__(message)


def _config() -> tuple[str, str]:
    base = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_PUBLISHABLE_KEY", "").strip()
    if not base or not key:
        raise AuthError(503, "Sign-in is not configured on the server.")
    return base, key


def _request(path: str, *, method: str = "GET", token: str = "", body: dict | None = None):
    base, key = _config()
    headers = {"apikey": key, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(
            method, urljoin(base + "/", path.lstrip("/")),
            headers=headers, json=body, timeout=8,
        )
    except requests.RequestException:
        raise AuthError(503, "Sign-in service is temporarily unavailable.") from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok:
        message = str(data.get("msg") or data.get("message") or data.get("error_description") or "Authentication failed")
        raise AuthError(response.status_code, message[:180])
    return data


def sign_in(email: str, password: str) -> dict:
    return _request("/auth/v1/token?grant_type=password", method="POST", body={"email": email, "password": password})


def refresh(refresh_token: str) -> dict:
    return _request("/auth/v1/token?grant_type=refresh_token", method="POST", body={"refresh_token": refresh_token})


def get_user(access_token: str) -> dict:
    return _request("/auth/v1/user", token=access_token)


def sign_out(access_token: str) -> None:
    _request("/auth/v1/logout", method="POST", token=access_token, body={})


def allowed_emails() -> list[str]:
    return [part.strip().casefold() for part in os.getenv("APP_ALLOWED_EMAILS", "").split(",") if part.strip()]


def role_for(email: str) -> str:
    allowed = allowed_emails()
    owner = os.getenv("APP_OWNER_EMAIL", "").strip().casefold()
    if not owner and allowed:
        owner = allowed[0]
    return "owner" if email.strip().casefold() == owner else "member"


def session_expiry(token_data: dict, default_seconds: int = 3600) -> int:
    try:
        return max(60, min(int(token_data.get("expires_in", default_seconds)), 86400))
    except (TypeError, ValueError):
        return default_seconds


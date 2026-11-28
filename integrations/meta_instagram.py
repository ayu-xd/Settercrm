"""Small Meta Instagram Messaging client with explicit login-path selection.

No credentials are required in practice mode. This client does not decide what
the setter says; it only performs the requested transport operation.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests


class MetaApiError(RuntimeError):
    def __init__(self, status_code: int, code: int | None, message: str):
        self.status_code = status_code
        self.code = code
        super().__init__(f"Meta API HTTP {status_code}" + (f" (code {code})" if code else "") + f": {message[:300]}")


@dataclass(frozen=True)
class InstagramConfig:
    login_type: str
    api_version: str
    account_id: str
    access_token: str
    page_id: str = ""

    @classmethod
    def from_env(cls) -> "InstagramConfig":
        login_type = os.getenv("IG_LOGIN_TYPE", "unified_login").strip().lower()
        account_id = os.getenv("IG_ACCOUNT_ID", "").strip()
        access_token = os.getenv("IG_ACCESS_TOKEN", "").strip()
        if login_type == "unified_login":
            store = Path(os.getenv("IG_UNIFIED_TOKEN_FILE", ".instagram-unified-token.json"))
            if not store.is_absolute():
                store = Path(__file__).resolve().parents[1] / store
            try:
                saved = json.loads(store.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    account_id = account_id or str(saved.get("instagram_account_id", "")).strip()
                    access_token = access_token or str(saved.get("access_token", "")).strip()
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        return cls(
            login_type=login_type,
            api_version=os.getenv("IG_API_VERSION", "v27.0").strip(),
            account_id=account_id,
            access_token=access_token,
            page_id=os.getenv("IG_PAGE_ID", "").strip(),
        )

    @property
    def configured(self) -> bool:
        if not self.access_token:
            return False
        if self.login_type == "instagram_login":
            return bool(self.account_id)
        if self.login_type == "facebook_login":
            return bool(self.page_id and self.account_id)
        if self.login_type == "unified_login":
            return bool(self.account_id)
        return False


class InstagramMessagingClient:
    """Meta Send API client for Unified Login, Instagram Login, or Page-linked login."""

    def __init__(self, config: InstagramConfig | None = None, session: requests.Session | None = None):
        self.config = config or InstagramConfig.from_env()
        self.session = session or requests.Session()

    def _endpoint(self) -> str:
        if not self.config.configured:
            raise RuntimeError("Instagram transport is not configured. Set IG_LOGIN_TYPE, IG_ACCESS_TOKEN, and the matching account ID.")
        if self.config.login_type == "instagram_login":
            host = "https://graph.instagram.com"
            object_id = self.config.account_id
        elif self.config.login_type in {"facebook_login", "unified_login"}:
            host = "https://graph.facebook.com"
            object_id = self.config.account_id if self.config.login_type == "unified_login" else self.config.page_id
        else:
            raise RuntimeError("IG_LOGIN_TYPE must be unified_login, instagram_login, or facebook_login.")
        version = self.config.api_version
        if not version.startswith("v"):
            version = "v" + version
        return f"{host}/{version}/{object_id}/messages"

    def _post(self, payload: dict[str, Any], *, require_message_id: bool = True) -> dict[str, Any]:
        endpoint = self._endpoint()
        headers = {"Content-Type": "application/json"}
        kwargs: dict[str, Any] = {"headers": headers, "json": payload, "timeout": 15}
        if self.config.login_type == "instagram_login":
            headers["Authorization"] = f"Bearer {self.config.access_token}"
        else:
            kwargs["params"] = {"access_token": self.config.access_token}
        try:
            response = self.session.post(endpoint, **kwargs)
        except requests.RequestException as exc:
            # Do not include request headers or URL query strings in the error.
            raise RuntimeError(f"Meta transport request failed: {type(exc).__name__}") from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not response.ok or (isinstance(data, dict) and data.get("error")):
            error = data.get("error") if isinstance(data, dict) else {}
            error = error if isinstance(error, dict) else {}
            raise MetaApiError(response.status_code, error.get("code"), error.get("message", "request rejected"))
        if not isinstance(data, dict) or (require_message_id and not data.get("message_id")):
            raise RuntimeError("Meta returned success without a message_id; delivery is unconfirmed.")
        return data

    def _get_graph(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.config.configured:
            raise RuntimeError("Instagram transport is not configured.")
        version = self.config.api_version
        if not version.startswith("v"):
            version = "v" + version
        if self.config.login_type in {"facebook_login", "unified_login"}:
            host = "https://graph.facebook.com"
        elif self.config.login_type == "instagram_login":
            host = "https://graph.instagram.com"
        else:
            raise RuntimeError("Unknown Instagram login type.")
        query = dict(params or {})
        if self.config.login_type == "instagram_login":
            headers = {"Authorization": f"Bearer {self.config.access_token}"}
        else:
            headers = {}
            query["access_token"] = self.config.access_token
        try:
            response = self.session.get(f"{host}/{version}/{path.lstrip('/')}",
                                        params=query, headers=headers, timeout=20)
        except requests.RequestException as exc:
            raise RuntimeError(f"Meta read request failed: {type(exc).__name__}") from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not response.ok or (isinstance(data, dict) and data.get("error")):
            error = data.get("error") if isinstance(data, dict) else {}
            error = error if isinstance(error, dict) else {}
            raise MetaApiError(response.status_code, error.get("code"), error.get("message", "request rejected"))
        if not isinstance(data, dict):
            raise RuntimeError("Meta returned an invalid response while reading conversations.")
        return data

    def list_conversations(self, *, limit: int = 100, max_pages: int = 100) -> list[dict[str, Any]]:
        """Read IG threads using the Page Conversations edge (requires Page access)."""
        if self.config.login_type == "instagram_login":
            raise RuntimeError("Conversation import currently requires a Page access token and Facebook Login for Business.")
        if not self.config.page_id:
            raise RuntimeError("Set IG_PAGE_ID to the Facebook Page linked to this Instagram account to import existing conversations.")
        path = f"{self.config.page_id}/conversations"
        params: dict[str, Any] = {
            "platform": "instagram", "limit": max(1, min(int(limit), 100)),
            "fields": "id,updated_time,participants",
        }
        rows: list[dict[str, Any]] = []
        for _ in range(max_pages):
            data = self._get_graph(path, params)
            page = data.get("data") or []
            if isinstance(page, list):
                rows.extend(item for item in page if isinstance(item, dict) and item.get("id"))
            paging = data.get("paging") or {}
            cursors = paging.get("cursors") or {}
            after = cursors.get("after")
            if not after or not page:
                break
            params["after"] = after
        return rows

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        fields = "id,updated_time,participants,messages.limit(20){id,message,from,to,created_time,attachments}"
        return self._get_graph(str(conversation_id), {"fields": fields})

    def send_text(self, recipient_id: str, text: str, *, reply_to_mid: str | None = None) -> dict[str, Any]:
        if not text or len(text.encode("utf-8")) > 1000:
            raise ValueError("Instagram DM text must be non-empty and at most 1,000 UTF-8 bytes.")
        body: dict[str, Any] = {"recipient": {"id": recipient_id}, "message": {"text": text}}
        if reply_to_mid:
            body["reply_to"] = {"mid": reply_to_mid}
        return self._post(body)

    def send_media(self, recipient_id: str, media_type: str, media_url: str) -> dict[str, Any]:
        if media_type not in {"audio", "video", "image", "file"}:
            raise ValueError("Supported media types are audio, video, image, and file.")
        parsed = urlparse(media_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Meta media URL must be a valid HTTPS URL.")
        return self._post({
            "recipient": {"id": recipient_id},
            "message": {"attachment": {"type": media_type, "payload": {"url": media_url}}},
        })

    def sender_action(self, recipient_id: str, action: str) -> dict[str, Any]:
        if action not in {"mark_seen", "typing_on", "typing_off"}:
            raise ValueError("Unsupported sender action.")
        # Meta requires sender actions to be separate requests without message fields.
        return self._post({"recipient": {"id": recipient_id}, "sender_action": action}, require_message_id=False)

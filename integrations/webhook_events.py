"""Strict signature verification and batch-safe Instagram event normalization."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any


def verify_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def normalize_events(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return inbound and outbound message events, retaining attachment metadata.

    Message echoes are retained as outbound history but must never enter the
    prospect reply queue. Non-message events are ignored here.
    """
    if payload.get("object") != "instagram":
        return []
    normalized: list[dict[str, Any]] = []
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        account_id = str(entry.get("id") or "")
        for event in entry.get("messaging") or []:
            if not isinstance(event, dict):
                continue
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            is_echo = bool(message.get("is_echo"))
            mid = str(message.get("mid") or "").strip()
            sender = event.get("sender") or {}
            recipient = event.get("recipient") or {}
            sender_id = str(sender.get("id") or "").strip()
            recipient_id = str(recipient.get("id") or "").strip()
            # For an echo, bind the event to the prospect recipient; otherwise
            # it would be keyed under the business account itself.
            peer_id = recipient_id if is_echo else sender_id
            if not mid or not peer_id:
                continue
            # Ignore own-account event copies that are not marked as echoes.
            if not is_echo and (sender_id == account_id or sender_id == recipient_id):
                continue
            attachments = []
            for attachment in message.get("attachments") or []:
                if not isinstance(attachment, dict):
                    continue
                item = {"type": str(attachment.get("type") or "unknown")}
                details = attachment.get("payload") or {}
                if isinstance(details, dict):
                    # Never retain signed/CDN media URLs in the durable inbox.
                    item["has_url"] = bool(details.get("url"))
                    if details.get("title"):
                        item["title"] = str(details["title"])
                attachments.append(item)
            text = str(message.get("text") or "").strip()
            if not text and attachments:
                labels = ", ".join(a["type"] for a in attachments)
                who = "Instagram account sent" if is_echo else "Prospect sent"
                text = f"[{who} {labels} attachment(s); media content needs review.]"
            if not text:
                continue
            normalized.append({
                "message_id": mid,
                "sender_id": peer_id,
                "account_id": account_id,
                "direction": "out" if is_echo else "in",
                "timestamp": event.get("timestamp") or entry.get("time"),
                "text": text,
                "attachments": attachments,
                "reply_to_mid": (message.get("reply_to") or {}).get("mid"),
                "referral": event.get("referral"),
            })
    return normalized

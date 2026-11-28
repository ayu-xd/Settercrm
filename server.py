"""Instagram setter runtime and local practice-chat backend."""
import hmac
import base64
import html
import hashlib
import json
import logging
import os
import random
import re
import secrets
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode, urlparse

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("FLASK_SKIP_DOTENV", "1")
env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # For the local runner, this explicit project switch must override a
        # stale shell export; otherwise .env can say enabled while the actual
        # ASGI process silently stays receive-only. Other environment values
        # continue to override .env for deployment credentials/configuration.
        if key == "IG_AUTOREPLY_ENABLED":
            os.environ[key] = value
        else:
            os.environ.setdefault(key, value)

import requests
from flask import Flask, g, jsonify, make_response, redirect, request, send_from_directory

import prompts
from integrations.groq_client import (
    API_KEYS as GROQ_API_KEYS,
    CACHING_MODELS,
    COMPLETION_TOKENS as MAX_COMPLETION_TOKENS,
    MODEL as GROQ_MODEL,
    ROTATE_ON_429 as GROQ_ROTATE_ON_429,
    estimate_tokens,
    groq_json_call,
)
from integrations.meta_instagram import InstagramConfig, InstagramMessagingClient, MetaApiError
from integrations.observability import event_fingerprint, log_event
from integrations.webhook_events import normalize_events
from integrations.webhook_store import WebhookInbox
from integrations import followup_tasks
from integrations.app_auth import AuthError, allowed_emails, get_user as supabase_get_user, refresh as supabase_refresh, role_for, sign_in as supabase_sign_in, session_expiry

STATE_FILE = ROOT / "state.json"
DATABASE_URL = os.environ.get("POSTGRES_URL") or os.environ.get("DATABASE_URL", "")
ON_VERCEL = os.environ.get("VERCEL", "").lower() in ("1", "true")
app = Flask(__name__, static_folder=None)
app.logger.setLevel(logging.INFO)
app.secret_key = os.environ.get("META_OAUTH_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

_UNIFIED_OAUTH_STATES = {}
_UNIFIED_OAUTH_LOCK = threading.Lock()


def _unified_login_settings():
    app_id = os.environ.get("META_APP_ID", "").strip()
    config_id = os.environ.get("META_LOGIN_CONFIG_ID", "").strip()
    redirect_uri = os.environ.get("META_REDIRECT_URI", "").strip()
    if redirect_uri and not redirect_uri.startswith("https://"):
        raise RuntimeError("META_REDIRECT_URI must be an HTTPS URL registered in the Meta configuration.")
    return app_id, config_id, redirect_uri


def _unified_token_path():
    path = Path(os.environ.get("IG_UNIFIED_TOKEN_FILE", ".instagram-unified-token.json"))
    return path if path.is_absolute() else ROOT / path


def _save_unified_connection(connection):
    path = _unified_token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(connection), encoding="utf-8")
    try:
        temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    temporary.replace(path)
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass

MAX_HISTORY_TOKENS = max(1200, int(os.environ.get("MAX_HISTORY_TOKENS", "2500")))
IG_BURST_QUIET_SECONDS = max(0.2, min(5.0, float(os.environ.get("IG_BURST_QUIET_SECONDS", "1.2"))))
IG_BURST_MAX_SECONDS = max(IG_BURST_QUIET_SECONDS, min(10.0, float(os.environ.get("IG_BURST_MAX_SECONDS", "3.0"))))
IG_BURST_MAX_MESSAGES = max(2, min(50, int(os.environ.get("IG_BURST_MAX_MESSAGES", "20"))))
APPROVED_COMPANY_FACTS = os.environ.get("APPROVED_COMPANY_FACTS", "").strip()
DEFAULT_BOOKING_LINK = os.environ.get("DEFAULT_BOOKING_LINK", "").strip()
CONVERSATIONS = {}
STATE_LOADED = False
IG_INBOX = None
IG_INBOX_LOCK = threading.Lock()
IG_WORKER_STARTED = False
IG_WORKER_THREAD = None
IG_PROCESS_LOCK = threading.Lock()
IG_SEND_STATE_LOCK = threading.Lock()
FOLLOWUP_SCAN_LOCK = threading.Lock()
META_SYNC_LOCK = threading.Lock()
FOLLOWUP_SCHEDULER_STARTED = False
_AUTH_USER_CACHE = {}
_AUTH_CACHE_LOCK = threading.Lock()
AUTH_ACCESS_COOKIE = "setter_access"
AUTH_REFRESH_COOKIE = "setter_refresh"


def instagram_inbox():
    """Create the durable local webhook ledger on first use."""
    global IG_INBOX
    with IG_INBOX_LOCK:
        if IG_INBOX is None:
            IG_INBOX = WebhookInbox()
        return IG_INBOX


def _env_flag(name):
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _live_asset_actions(result, conversation):
    """Build send operations only from configured assets and model-approved text."""
    reply = re.sub(r"\[(?:CAL|calendar|VSL|proof)(?:\s*[^\]]*)?\]", "", str(result.get("reply", "")), flags=re.I)
    reply = re.sub(r"\b(?:calendar\s*:\s*calendar|here is my calendar:\s*calendar)\b", "", reply, flags=re.I).strip()
    requested = [str(x).lower() for x in (result.get("assets") or []) if isinstance(x, str)]
    actions = [{"type": "text", "text": part.strip()} for part in reply.split("|||") if part.strip()]

    existing = {
        str((item.get("media") or {}).get("kind", "")).lower()
        for item in conversation.get("messages", []) if item.get("media")
    }
    recipient_id = str(conversation.get("instagram_sender_id") or "")
    if recipient_id:
        # Use the durable send ledger too: a stale/reloaded conversation cache
        # must not make the same Loom or other media look unsent.
        existing.update(instagram_inbox().sent_asset_kinds(recipient_id))
    if any("vsl" in item for item in requested) and "vsl" not in existing:
        url = os.environ.get("IG_VSL_URL", "").strip()
        if not url:
            raise RuntimeError("VSL asset was requested but IG_VSL_URL is not configured.")
        parsed_vsl = urlparse(url)
        if parsed_vsl.scheme == "https" and parsed_vsl.netloc.endswith("loom.com") and parsed_vsl.path.startswith("/share/"):
            # The source transcripts send Loom as a normal URL, which produces
            # Instagram's link preview. A Loom share page is not a raw video file.
            actions.append({"type": "text", "kind": "vsl", "text": url})
        else:
            actions.append({"type": "media", "kind": "vsl", "media_type": "video", "url": url})
    if any("calendar" in item for item in requested) and "calendar" not in existing:
        url = (conversation.get("booking_link") or os.environ.get("DEFAULT_BOOKING_LINK", "")).strip()
        if not url:
            raise RuntimeError("Calendar was requested but DEFAULT_BOOKING_LINK is not configured.")
        if url not in reply:
            actions.append({"type": "text", "text": url, "kind": "calendar"})
    if any("proof" in item for item in requested) and "proof" not in existing:
        url = os.environ.get("PROOF_LINK", "").strip()
        if not url:
            raise RuntimeError("Proof was requested but PROOF_LINK is not configured.")
        if url not in reply:
            actions.append({"type": "text", "text": url, "kind": "proof"})
    return actions


def _conversation_for_instagram_event(event, inbox):
    sender_id = event["sender_id"]
    cid = inbox.thread_for_sender(sender_id)
    if cid and cid in CONVERSATIONS:
        return cid, CONVERSATIONS[cid]
    if cid:
        load_state()
        if cid in CONVERSATIONS:
            return cid, CONVERSATIONS[cid]

    opener = os.environ.get("IG_A0_TRANSCRIPT", "").strip()
    cid = uuid.uuid4().hex[:12]
    stamp = int(float(event.get("timestamp") or time.time() * 1000) / 1000)
    conversation = {
        "name": sender_id,
        "platform": "instagram",
        "stage": "A",
        "facts": APPROVED_COMPANY_FACTS,
        "booking_link": DEFAULT_BOOKING_LINK,
        "messages": ([{
            "role": "assistant",
            "content": f"[MANUALLY SENT A0 PERSONAL OPENER — NOT THE VSL]\nTranscript: {opener}",
            "at": max(0, stamp - 1),
            "media": {"kind": "opener", "title": "Personal opener (sent manually)", "mock": False},
        }] if opener else []),
        "closed": False,
        "handoff_paused": False,
        "booking_status": "unknown",
        "durable_memory": {"prospect_timezone": None},
        "created_at": int(time.time()),
        "instagram_sender_id": sender_id,
        "instagram_account_id": event.get("account_id", ""),
        "unread": False,
    }
    CONVERSATIONS[cid] = conversation
    inbox.bind_thread(sender_id, event.get("account_id", ""), cid)
    save_state(cid)
    return cid, conversation


def _cancel_pending_followup_tasks(conversation, reason):
    now = int(time.time())
    for task in conversation.get("followup_tasks", []):
        if task.get("status") == "pending":
            task["status"] = "cancelled"
            task["cancelled_at"] = now
            task["reason"] = reason
            if task.get("kind") == "promised_reminder":
                conversation.setdefault("follow_up", {})["status"] = "cancelled"


def _append_inbound_event(conversation, event, event_stamp):
    if any(m.get("provider_message_id") == event["message_id"] for m in conversation["messages"]):
        return False
    inbound = {
        "role": "user", "content": event["text"], "at": int(event_stamp),
        "provider_message_id": event["message_id"],
        "provider_timestamp": event.get("timestamp"),
    }
    if event.get("attachments"):
        inbound["attachments"] = event["attachments"]
    if event.get("reply_to_mid"):
        inbound["reply_to_mid"] = event["reply_to_mid"]
    conversation["messages"].append(inbound)
    _cancel_pending_followup_tasks(conversation, "A new prospect message arrived after this task was proposed.")
    conversation["unread"] = True
    conversation["last_inbound_at"] = int(event_stamp)
    return True


def _append_outbound_echo(conversation, event, event_stamp):
    if any(m.get("provider_message_id") == event["message_id"] for m in conversation["messages"]):
        return False
    manual_match = next((m for m in reversed(conversation["messages"])
                         if m.get("role") == "assistant"
                         and not m.get("provider_message_id")
                         and str(m.get("content") or "").strip() == str(event.get("text") or "").strip()
                         and abs(int(m.get("at") or 0) - int(event_stamp)) <= 180), None)
    if manual_match:
        manual_match["provider_message_id"] = event["message_id"]
        manual_match["provider_timestamp"] = event.get("timestamp")
        manual_match["sent_via"] = "instagram_echo"
        manual_match["send_status"] = "sent"
        for task in conversation.get("followup_tasks", []):
            if task.get("status") == "pending" and str(task.get("text") or "").strip() == str(event.get("text") or "").strip():
                task["status"] = "manually_sent"
                task["sent_at"] = int(event_stamp)
                task["provider_message_id"] = event["message_id"]
                manual_match["followup_task_id"] = task.get("id")
                manual_match["beat_id"] = task.get("beat")
                if task.get("kind") == "promised_reminder":
                    conversation.setdefault("follow_up", {})["status"] = "completed"
        _cancel_pending_followup_tasks(conversation, "A newer setter message replaced this proposed task.")
        return True
    outbound = {
        "role": "assistant", "content": event["text"], "at": int(event_stamp),
        "provider_message_id": event["message_id"], "provider_timestamp": event.get("timestamp"),
        "sent_via": "instagram_echo", "send_status": "sent",
    }
    if event.get("attachments"):
        outbound["attachments"] = event["attachments"]
    conversation["messages"].append(outbound)
    for task in conversation.get("followup_tasks", []):
        if task.get("status") == "pending" and str(task.get("text") or "").strip() == event["text"].strip():
            task["status"] = "manually_sent"
            task["sent_at"] = int(event_stamp)
            task["provider_message_id"] = event["message_id"]
            outbound["followup_task_id"] = task.get("id")
            outbound["beat_id"] = task.get("beat")
            if task.get("kind") == "promised_reminder":
                conversation.setdefault("follow_up", {})["status"] = "completed"
        elif task.get("status") == "pending":
            task["status"] = "cancelled"
            task["cancelled_at"] = int(event_stamp)
            task["reason"] = "A newer setter message replaced this proposed task."
    return True


def _persist_model_memory(conversation, result, inbound_events):
    """Persist only explicit memory updates grounded in this inbound burst."""
    updates = result.get("memory_updates") if isinstance(result.get("memory_updates"), dict) else {}
    proposed_timezone = str(updates.get("prospect_timezone") or "").strip()
    inbound_text = " ".join(str(item.get("text", "")) for item in inbound_events).casefold()
    if proposed_timezone and proposed_timezone.casefold() in inbound_text:
        conversation.setdefault("durable_memory", {})["prospect_timezone"] = proposed_timezone[:80]


def _set_booking_status(conversation, stage):
    if stage == "D" and conversation.get("booking_status", "unknown") == "unknown":
        conversation["booking_status"] = "prospect_reported"
    elif stage == "E":
        conversation["booking_status"] = "no_show_reported"


def process_instagram_event(event, inbox):
    """One inbound event to one model decision and verified Meta outbox sends."""
    events = event if isinstance(event, list) else [event]
    if not events:
        return
    events.sort(key=lambda item: (float(item.get("timestamp") or 0), item.get("message_id", "")))
    event = events[-1]
    with IG_PROCESS_LOCK:
        # A human Unibox reply can close queued work while it waits for this
        # lock. Never draft/send after that event was marked handled.
        if any(inbox.inbound_status(item["message_id"]).get("status") != "processing" for item in events):
            return
        # The first inbound ID stays stable if later messages join this batch
        # during a retry, keeping outbound idempotency keys stable as well.
        event_key = event_fingerprint(events[0].get("message_id", ""))
        valid_events = []
        stamps = {}
        for item in events:
            stamp = float(item.get("timestamp") or time.time() * 1000)
            if stamp > 10_000_000_000:
                stamp /= 1000
            if stamp > time.time() + 300 or time.time() - stamp > 24 * 60 * 60:
                inbox.finish_inbound(item["message_id"], status="human_review", error_code="response_window_expired")
                continue
            valid_events.append(item)
            stamps[item["message_id"]] = stamp
        events = valid_events
        if not events:
            return
        event = events[-1]
        event_ids = [item["message_id"] for item in events]

        def finish_batch(status, error_code=None):
            for message_id in event_ids:
                inbox.finish_inbound(message_id, status=status, error_code=error_code)

        configured_account = InstagramConfig.from_env().account_id
        if configured_account and event.get("account_id") and event["account_id"] != configured_account:
            finish_batch("human_review", "unexpected_instagram_account")
            return

        cid, conversation = _conversation_for_instagram_event(events[0], inbox)
        ledger_assets = inbox.sent_asset_kinds(events[0].get("sender_id", ""))
        recorded_assets = {
            str((message.get("media") or {}).get("kind", "")).lower()
            for message in conversation.get("messages", []) if message.get("media")
        }
        first_inbound_at = min(stamps[item["message_id"]] for item in events)
        for kind in sorted(ledger_assets - recorded_assets):
            marker = {
                "role": "assistant",
                "content": f"[Confirmed previously sent {kind.upper()} asset; recovered from delivery ledger]",
                "at": int(first_inbound_at) - 1,
                "media": {"kind": kind, "title": kind.upper(), "mock": False},
                "delivery_source": "outbound_ledger",
            }
            messages = conversation.setdefault("messages", [])
            insert_at = next((i for i, old in enumerate(messages)
                              if int(old.get("at") or 0) > marker["at"]), len(messages))
            messages.insert(insert_at, marker)
            recorded_assets.add(kind)
            log_event(app.logger, 30, "outbound_asset_reconciled", event_id=event_fingerprint(events[0]["message_id"]),
                      conversation_id=cid, asset_kind=kind)
        stage_rank = {"A": 0, "B": 1, "C": 2, "D": 3}
        media_kinds = {
            str((message.get("media") or {}).get("kind", "")).lower()
            for message in conversation.get("messages", []) if message.get("media")
        }
        minimum_stage = "C" if "calendar" in media_kinds else "B" if "vsl" in media_kinds else None
        if minimum_stage and stage_rank.get(conversation.get("stage"), -1) < stage_rank[minimum_stage]:
            old_stage = conversation.get("stage", "A")
            conversation["stage"] = minimum_stage
            log_event(app.logger, 30, "stage_reconciled_from_sent_asset", event_id=event_fingerprint(events[0]["message_id"]),
                      conversation_id=cid, previous_stage=old_stage, stage=minimum_stage)
        if conversation.get("handoff_paused"):
            finish_batch("human_review", "thread_paused_for_human")
            return

        minor_signal = any(re.search(
            r"\b(?:i\s*(?:am|'m)|im)\s*(?:only\s*)?(?:under\s+18|1[0-7](?:\s+years?\s+old)?)\b|\bi am a minor\b",
            item["text"], flags=re.I,
        ) for item in events)
        if minor_signal:
            conversation["handoff_paused"] = True
            conversation["stage_before_handoff"] = conversation.get("stage", "A")
            conversation["stage"] = "X"
            conversation["last_handoff_reason"] = "Prospect explicitly states they are under 18; stop outreach and review manually."
            for item in events:
                _append_inbound_event(conversation, item, stamps[item["message_id"]])
            conversation["messages"].append({"role": "system", "content": "Under-18 safety handoff. No sales reply generated.", "at": int(time.time())})
            conversation["last_result"] = {"decision": "handoff", "usage": {}}
            save_state(cid)
            finish_batch("human_review", "under_18")
            return

        client = InstagramMessagingClient()
        recipient_id = event["sender_id"]
        typing_started = False
        ai_send_locked = False

        if conversation.get("closed"):
            prior_stage = conversation.get("stage_before_stop", "A")
            conversation["closed"] = False
            conversation["stage"] = prior_stage if prior_stage in {"A", "B", "C", "D", "E"} else "A"
            conversation["messages"].append({
                "role": "system",
                "content": "A new prospect inbound reopened the conversation after an earlier stop. Respond to this new inbound naturally; do not resume old sales pressure.",
                "at": int(time.time()),
            })
        added_events = []
        for item in events:
            _append_inbound_event(conversation, item, stamps[item["message_id"]])
            # Include already-persisted batch members on retries; their inbound
            # records are not duplicated, but the pending turn is drafted again.
            added_events.append(item)
        try:
            # Start the potentially slow model call first. Send the read
            # receipt while it runs, but do not show typing until a reply is
            # actually ready to send.
            draft_started = time.monotonic()
            draft_started_ns = time.time_ns()
            save_state(cid)
            log_event(app.logger, 20, "draft_started", event_id=event_key,
                      stage=conversation.get("stage", "A"), message_count=len(conversation["messages"]),
                      inbound_batch_size=len(added_events), batch_ids=[event_fingerprint(x["message_id"]) for x in added_events])
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="setter-draft") as executor:
                draft_future = executor.submit(groq_chat, conversation, None, event_key, added_events)
                try:
                    client.sender_action(recipient_id, "mark_seen")
                except Exception:
                    app.logger.warning("Instagram mark_seen failed; continuing with reply processing")
                result, usage = draft_future.result()
            with IG_SEND_STATE_LOCK:
                if int(conversation.get("human_send_started_ns") or 0) >= draft_started_ns:
                    conversation["last_result"] = {"decision": "human_replied", "usage": usage}
                    save_state(cid)
                    finish_batch("processed")
                    log_event(app.logger, 20, "ai_reply_suppressed", event_id=event_key, reason="human_replied_during_draft")
                    return
            log_event(app.logger, 20, "draft_completed", event_id=event_key,
                      elapsed_ms=int((time.monotonic() - draft_started) * 1000),
                      prompt_tokens=usage.get("prompt_tokens"), model=usage.get("model"),
                      decision=result.get("decision"), stage=result.get("stage_after", result.get("stage")))
            decision = result.get("decision", "reply")
            reply = str(result.get("reply", "")).strip()
            if decision not in {"reply", "stop", "handoff"} or (decision == "reply" and not reply):
                raise RuntimeError("Setter returned an invalid decision or empty reply.")
            _persist_model_memory(conversation, result, added_events)

            if decision == "stop":
                conversation["stage_before_stop"] = conversation.get("stage", "A")
                conversation["stage"] = "X"
                conversation["closed"] = True
                conversation["last_result"] = {"decision": "stop", "usage": usage}
                save_state(cid)
                finish_batch("processed")
                return

            if decision == "handoff":
                conversation["stage_before_handoff"] = conversation.get("stage", "A")
                conversation["stage"] = "X"
                conversation["handoff_paused"] = True
                conversation["last_handoff_reason"] = str(result.get("handoff_reason") or "Human review requested")[:300]
                conversation["messages"].append({"role": "system", "content": "Human handoff: " + conversation["last_handoff_reason"], "at": int(time.time())})
                conversation["last_result"] = {"decision": "handoff", "usage": usage}
                save_state(cid)
                finish_batch("human_review", "model_requested_handoff")
                return

            try:
                actions = _live_asset_actions(result, conversation)
            except RuntimeError as config_error:
                conversation["handoff_paused"] = True
                conversation["last_handoff_reason"] = str(config_error)[:300]
                conversation["messages"].append({"role": "system", "content": "Human setup needed: " + conversation["last_handoff_reason"], "at": int(time.time())})
                conversation["last_result"] = {"decision": "handoff", "usage": usage}
                save_state(cid)
                finish_batch("human_review", "required_asset_not_configured")
                return
            requested_asset_kinds = {
                str(asset).lower() for asset in result.get("assets", []) if isinstance(asset, str)
            }
            existing_asset_kinds = {
                str((message.get("media") or {}).get("kind", "")).lower()
                for message in conversation.get("messages", []) if message.get("media")
            }
            existing_asset_kinds.update(inbox.sent_asset_kinds(recipient_id))
            suppressed = sorted(requested_asset_kinds & existing_asset_kinds)
            if suppressed:
                log_event(app.logger, 30, "duplicate_asset_suppressed", event_id=event_key,
                          conversation_id=cid, asset_kinds=suppressed)
            existing_assets = {
                str((item.get("media") or {}).get("kind", "")).lower()
                for item in conversation.get("messages", []) if item.get("media")
            }
            with IG_SEND_STATE_LOCK:
                if int(conversation.get("human_send_started_ns") or 0) >= draft_started_ns:
                    finish_batch("processed")
                    return
                conversation["ai_send_in_progress"] = True
                ai_send_locked = True
            for action_index, action in enumerate(actions):
                idem = f"{event_key}:{action_index}"
                body = {k: v for k, v in action.items() if k != "url"}
                if action.get("url"):
                    body["url"] = action["url"]
                created = inbox.prepare_outbound(idem, recipient_id, body)
                if not created:
                    prior = inbox.outbound_status(idem)
                    if prior == "sent":
                        continue
                    finish_batch("human_review", "outbound_delivery_state_unknown")
                    conversation["handoff_paused"] = True
                    conversation["last_handoff_reason"] = "Previous Meta send has an unknown outcome; paused to avoid a duplicate DM."
                    conversation["messages"].append({"role": "system", "content": "Human review: " + conversation["last_handoff_reason"], "at": int(time.time())})
                    save_state(cid)
                    return
                if not typing_started:
                    try:
                        client.sender_action(recipient_id, "typing_on")
                        typing_started = True
                    except Exception:
                        app.logger.warning("Instagram typing_on failed; sending reply without indicator")
                    # Keep the post-draft pause short and bounded. This avoids
                    # displaying a false typing indicator during model waits.
                    if typing_started:
                        time.sleep(random.uniform(5.0, 10.0))
                try:
                    send_started = time.monotonic()
                    if action["type"] == "media":
                        response = client.send_media(recipient_id, action["media_type"], action["url"])
                    else:
                        response = client.send_text(recipient_id, action["text"])
                    inbox.finish_outbound(idem, status="sent", provider_message_id=response.get("message_id"))
                    log_event(app.logger, 20, "outbound_sent", event_id=event_key,
                              action=action.get("kind", action["type"]),
                              elapsed_ms=int((time.monotonic() - send_started) * 1000))
                except Exception as send_error:
                    inbox.finish_outbound(idem, status="unknown", error_code=type(send_error).__name__)
                    finish_batch("human_review", "outbound_send_unconfirmed")
                    conversation["handoff_paused"] = True
                    conversation["last_handoff_reason"] = "Meta did not confirm delivery; paused to avoid sending duplicate messages."
                    conversation["messages"].append({"role": "system", "content": "Human review: " + conversation["last_handoff_reason"], "at": int(time.time())})
                    save_state(cid)
                    return

                sent_at = int(time.time())
                if action["type"] == "media":
                    conversation["messages"].append({
                        "role": "assistant", "content": f"[Sent {action['kind']} video attachment]", "at": sent_at,
                        "provider_message_id": response.get("message_id"),
                        "media": {"kind": action["kind"], "title": action["kind"].upper(), "mock": False},
                    })
                    existing_assets.add(action["kind"])
                else:
                    conversation["messages"].append({
                        "role": "assistant", "content": action["text"], "at": sent_at,
                        "provider_message_id": response.get("message_id"),
                        **({"media": {"kind": action["kind"], "title": action["kind"], "mock": False}} if action.get("kind") else {}),
                    })
                    if action.get("kind"):
                        existing_assets.add(action["kind"])

            next_stage = result.get("stage")
            if next_stage in {"A", "B", "C", "D", "E", "X"}:
                current_stage = conversation.get("stage", "A")
                if (current_stage in stage_rank and next_stage in stage_rank
                        and stage_rank[next_stage] < stage_rank[current_stage]):
                    log_event(app.logger, 30, "stage_regression_suppressed", event_id=event_key,
                              conversation_id=cid, current_stage=current_stage, proposed_stage=next_stage)
                    next_stage = current_stage
                conversation["stage"] = next_stage
                _set_booking_status(conversation, next_stage)
            sent_kinds = {str(action.get("kind", "")).lower() for action in actions}
            if "vsl" in sent_kinds and conversation["stage"] == "A":
                conversation["stage"] = "B"
            if "calendar" in sent_kinds and conversation["stage"] in {"A", "B"}:
                conversation["stage"] = "C"
            conversation["last_result"] = {"decision": "reply", "usage": usage, "routing": result.get("routing", {})}
            if isinstance(result.get("follow_up"), dict):
                conversation["follow_up"] = {**result["follow_up"], "status": "manual pending"}
            save_state(cid)
            finish_batch("processed")
        finally:
            if ai_send_locked:
                with IG_SEND_STATE_LOCK:
                    conversation["ai_send_in_progress"] = False
                save_state(cid)
            if typing_started:
                try:
                    client.sender_action(recipient_id, "typing_off")
                except Exception:
                    app.logger.warning("Instagram typing_off failed")


def instagram_worker_loop():
    """Single-process worker with a small per-sender burst window."""
    inbox = instagram_inbox()
    log_event(app.logger, 20, "instagram_worker_loop_started", pid=os.getpid())
    last_idle_log = 0.0
    while True:
        try:
            item = inbox.claim_next()
        except Exception as exc:
            # Keep one transient SQLite/JSON failure from silently killing the
            # daemon and leaving every later webhook event queued forever.
            app.logger.exception("Instagram queue claim failed (%s)", type(exc).__name__)
            time.sleep(1.0)
            continue
        if item is None:
            if time.monotonic() - last_idle_log >= 60:
                log_event(app.logger, 20, "instagram_worker_idle", queue=inbox.counts())
                last_idle_log = time.monotonic()
            time.sleep(0.5)
            continue
        batch = [item]
        first_claimed_at = time.monotonic()
        last_claimed_at = first_claimed_at
        while len(batch) < IG_BURST_MAX_MESSAGES:
            try:
                claimed = inbox.claim_sender_batch(
                    item["sender_id"], item.get("account_id", ""),
                    limit=IG_BURST_MAX_MESSAGES - len(batch),
                )
            except Exception as exc:
                app.logger.exception("Instagram burst-claim failed (%s); processing the claimed event alone",
                                     type(exc).__name__)
                break
            if claimed:
                batch.extend(claimed)
                last_claimed_at = time.monotonic()
                continue
            now = time.monotonic()
            if now - last_claimed_at >= IG_BURST_QUIET_SECONDS or now - first_claimed_at >= IG_BURST_MAX_SECONDS:
                break
            time.sleep(min(0.15, IG_BURST_QUIET_SECONDS - (now - last_claimed_at)))

        batch.sort(key=lambda row: (row["received_at"], row["message_id"]))
        events = [row["payload"] for row in batch]
        batch_ids = [row["message_id"] for row in batch]
        event_id = event_fingerprint("|".join(batch_ids))
        started = time.monotonic()
        log_event(app.logger, 20, "inbound_processing_started", event_id=event_id,
                  attempt=max(row["attempts"] for row in batch), batch_size=len(batch),
                  buffer_ms=int((time.monotonic() - first_claimed_at) * 1000),
                  queue_wait_ms=max(0, int((time.time() - batch[0]["received_at"]) * 1000)))
        try:
            process_instagram_event(events, inbox)
            outcomes = [inbox.inbound_status(message_id) for message_id in batch_ids]
            log_event(app.logger, 20, "inbound_processing_finished", event_id=event_id,
                      attempt=max(row["attempts"] for row in batch), batch_size=len(batch),
                      elapsed_ms=int((time.monotonic() - started) * 1000),
                      status_counts={status: sum(1 for outcome in outcomes if outcome["status"] == status)
                                     for status in {outcome["status"] for outcome in outcomes}},
                      error_codes=sorted({outcome["error_code"] for outcome in outcomes if outcome["error_code"]}))
        except Exception as exc:
            detail = str(exc)[:400]
            lowered = detail.lower()
            retryable = any(marker in lowered for marker in (
                "429", "rate limit", "cooldown", "readtimeout", "connectionerror",
                "timed out", "temporarily", "unreadable json",
            )) or bool(re.search(r"\bhttp\s+5\d\d\b", lowered))
            retry_match = re.search(r"(?:retry in about|wait about)\s*(\d+(?:\.\d+)?)\s*(?:s|seconds?)", lowered)
            if retry_match:
                retry_delay = min(3600.0, float(retry_match.group(1)) + 1.0)
            else:
                retry_delay = min(60.0, (2 ** min(max(row["attempts"] for row in batch), 6)) + random.uniform(0.1, 1.0))

            quota = re.search(r"\blimit\s+([\d,]+).*?\brequested\s+([\d,]+)", lowered)
            if quota and int(quota.group(2).replace(",", "")) > int(quota.group(1).replace(",", "")):
                retryable = False
                final_quota_code = "request_exceeds_provider_limit"
            else:
                final_quota_code = ""

            max_attempts = max(row["attempts"] for row in batch)
            if retryable and max_attempts < 5:
                for row in batch:
                    inbox.schedule_retry(row["message_id"], available_at=time.time() + retry_delay,
                                         error_code="provider_retry_pending")
                log_event(app.logger, 30, "inbound_retry_scheduled", event_id=event_id,
                          attempt=max_attempts, batch_size=len(batch), delay_seconds=round(retry_delay, 1),
                          error_type=type(exc).__name__, reason=detail)
            else:
                final_code = ("retries_exhausted" if retryable else
                              final_quota_code or "processing_error")
                for row in batch:
                    inbox.finish_inbound(row["message_id"], status="human_review", error_code=final_code)
                log_event(app.logger, 40, "inbound_human_review", event_id=event_id,
                          attempt=max_attempts, batch_size=len(batch),
                          elapsed_ms=int((time.monotonic() - started) * 1000),
                          error_type=type(exc).__name__, reason=detail, error_code=final_code)


def start_instagram_worker():
    global IG_WORKER_STARTED, IG_WORKER_THREAD
    if not _env_flag("IG_AUTOREPLY_ENABLED"):
        log_event(app.logger, 30, "instagram_worker_not_started", reason="auto_reply_disabled")
        return False
    config = InstagramConfig.from_env()
    if (not config.configured or not os.environ.get("IG_A0_TRANSCRIPT", "").strip()
            or not os.environ.get("IG_APP_SECRET") or not os.environ.get("IG_WEBHOOK_VERIFY_TOKEN")):
        raise RuntimeError("IG_AUTOREPLY_ENABLED requires valid IG credentials, webhook secrets, and IG_A0_TRANSCRIPT.")
    with IG_INBOX_LOCK:
        if IG_WORKER_THREAD is None or not IG_WORKER_THREAD.is_alive():
            restarting = IG_WORKER_THREAD is not None
            IG_WORKER_THREAD = threading.Thread(target=instagram_worker_loop, name="instagram-setter-worker", daemon=True)
            IG_WORKER_THREAD.start()
            log_event(app.logger, 20, "instagram_worker_started", restarted=restarting, pid=os.getpid())
        IG_WORKER_STARTED = IG_WORKER_THREAD.is_alive()
    return True


@app.route("/auth/instagram", methods=["GET", "POST"])
def start_unified_instagram_login():
    """Start Meta's Facebook Login for Business flow for Instagram Unified Login."""
    if request.method == "POST":
        return make_response(redirect("/auth/instagram"))
    try:
        app_id, config_id, redirect_uri = _unified_login_settings()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    if not all((app_id, config_id, redirect_uri)):
        return jsonify({"error": "Set META_APP_ID, META_LOGIN_CONFIG_ID, and META_REDIRECT_URI in .env first."}), 503
    state = secrets.token_urlsafe(32)
    now = time.time()
    with _UNIFIED_OAUTH_LOCK:
        for key, expires in list(_UNIFIED_OAUTH_STATES.items()):
            if expires < now:
                _UNIFIED_OAUTH_STATES.pop(key, None)
        _UNIFIED_OAUTH_STATES[state] = now + 600
    query = urlencode({
        "client_id": app_id,
        "config_id": config_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "display": "popup",
        "prompt": "login",
        "state": state,
    })
    response = make_response(redirect(f"https://www.facebook.com/dialog/oauth?{query}"))
    response.set_cookie("ig_oauth_state", state, max_age=600, secure=_cookie_secure(), httponly=True, samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/auth/instagram/callback")
def finish_unified_instagram_login():
    """Exchange Meta's one-time code server-side and save shared account credentials locally."""
    error = request.args.get("error")
    if error:
        return "<h2>Instagram connection was not completed</h2><p>Login was cancelled or denied. Start again from the agent.</p>", 400
    state = request.args.get("state", "")
    cookie_state = request.cookies.get("ig_oauth_state", "")
    now = time.time()
    with _UNIFIED_OAUTH_LOCK:
        expires = _UNIFIED_OAUTH_STATES.pop(state, None)
    if not state or not cookie_state or not hmac.compare_digest(state, cookie_state) or not expires or expires < now:
        return "<h2>Instagram connection failed</h2><p>The login state expired or did not match. Start again from the agent.</p>", 400
    code = request.args.get("code", "")
    if not code:
        return "<h2>Instagram connection failed</h2><p>Meta did not return an authorization code. Start again.</p>", 400
    app_id, _, redirect_uri = _unified_login_settings()
    app_secret = os.environ.get("IG_APP_SECRET", "").strip()
    if not app_id or not app_secret or not redirect_uri:
        return "<h2>Instagram connection is not configured</h2><p>Set the Meta app ID, app secret, and redirect URL on the server.</p>", 503
    version = os.environ.get("IG_API_VERSION", "v27.0").strip()
    if not version.startswith("v"):
        version = "v" + version
    base = f"https://graph.facebook.com/{version}"
    try:
        token_response = requests.get(
            f"{base}/oauth/access_token",
            params={"client_id": app_id, "client_secret": app_secret, "code": code, "redirect_uri": redirect_uri},
            timeout=20,
        )
        token_data = token_response.json()
        if not token_response.ok or not isinstance(token_data, dict) or not token_data.get("access_token"):
            app.logger.warning("Unified Login token exchange failed (HTTP %s)", token_response.status_code)
            return "<h2>Instagram connection failed</h2><p>Meta rejected the code exchange. Check app ID, secret, and exact redirect URL, then retry.</p>", 502
        access_token = token_data["access_token"]
        accounts_response = requests.get(
            f"{base}/me/assigned_instagram_accounts",
            params={"fields": "id,username", "access_token": access_token}, timeout=20,
        )
        accounts_data = accounts_response.json()
        if not accounts_response.ok or not isinstance(accounts_data, dict) or not isinstance(accounts_data.get("data"), list):
            app.logger.warning("Unified Login account lookup failed (HTTP %s)", accounts_response.status_code)
            return "<h2>Login succeeded, but no Instagram accounts were returned</h2><p>Confirm the configuration includes instagram_basic and that the account was shared during login.</p>", 502
        accounts = [
            {"id": str(account.get("id", "")), "username": str(account.get("username", ""))}
            for account in accounts_data["data"] if isinstance(account, dict) and account.get("id")
        ]
        if not accounts:
            return "<h2>No Instagram professional account was shared</h2><p>Reconnect and select the intended Instagram account.</p>", 400
        selected = accounts[0]
        try:
            business_response = requests.get(f"{base}/me", params={"fields": "client_business_id", "access_token": access_token}, timeout=20)
            business_data = business_response.json() if business_response.ok else {}
            if not isinstance(business_data, dict):
                business_data = {}
        except requests.RequestException:
            business_data = {}
        _save_unified_connection({
            "login_type": "unified_login",
            "access_token": access_token,
            "instagram_account_id": selected["id"],
            "instagram_username": selected["username"],
            "accounts": accounts,
            "client_business_id": business_data.get("client_business_id", ""),
            "config_id": _unified_login_settings()[1],
            "connected_at": int(time.time()),
        })
        response = make_response("<h2>Instagram account connected</h2>"
                f"<p>Connected <strong>@{html.escape(selected['username'] or selected['id'])}</strong>. This window can be closed.</p>"
                "<p>The credential is stored on this server and is not shown in the browser.</p>")
        response.delete_cookie("ig_oauth_state")
        return response
    except (requests.RequestException, ValueError, OSError) as exc:
        app.logger.warning("Unified Login callback failed (%s)", type(exc).__name__)
        return "<h2>Instagram connection failed</h2><p>Could not complete the server-side connection. Check server logs and retry.</p>", 502


def history_messages(conversation):
    """Keep complete storage, send A0 + recent turns + older material that fits."""
    source = conversation.get("messages", [])
    formatted = []
    for index, item in enumerate(source):
        role = item.get("role")
        if role not in ("user", "assistant", "system"):
            continue
        content = str(item.get("content", ""))
        content = f"[message_index={index}] {content}"
        if item.get("at"):
            try:
                stamp = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(item["at"]))
                content = f"[{stamp}] {content}"
            except (OverflowError, TypeError, ValueError):
                pass
        media = item.get("media")
        if isinstance(media, dict):
            note = "; ".join(filter(None, (
                str(media.get("kind", "")),
                str(media.get("title", "")),
                str(media.get("disclaimer", "")),
            )))
            if note:
                content += f"\n[Media event: {note}]"
        attachments = item.get("attachments")
        if isinstance(attachments, list) and attachments:
            content += "\n[Inbound attachments: " + json.dumps(attachments, ensure_ascii=False, separators=(",", ":")) + "]"
        formatted.append({"index": index, "role": role, "content": content,
                          "tokens": estimate_tokens(content), "media_kind": str((media or {}).get("kind", "")).lower()})

    total_tokens = sum(item["tokens"] for item in formatted)
    if total_tokens <= MAX_HISTORY_TOKENS:
        return [{"role": item["role"], "content": item["content"]} for item in formatted]

    budget = MAX_HISTORY_TOKENS
    count = len(formatted)
    selected = set()
    if formatted:
        # Preserve the A0 that explains the conversation and all recent context.
        selected.add(0)
        selected.update(range(max(0, count - 10), count))
        # Preserve the latest occurrence of each previously sent asset.
        latest_asset_index = {}
        for item in formatted:
            if item["media_kind"]:
                latest_asset_index[item["media_kind"]] = item["index"]
        selected.update(latest_asset_index.values())

    by_index = {item["index"]: item for item in formatted}
    def cost(indices):
        return sum(by_index[index]["tokens"] for index in indices if index in by_index)

    # If the latest window is unusually large, discard its oldest non-essential
    # turns first. The newest inbound is never dropped.
    newest_inbound = max((item["index"] for item in formatted if item["role"] == "user"), default=None)
    protected = {newest_inbound} if newest_inbound is not None else set()
    for index in sorted(selected):
        if cost(selected) <= budget:
            break
        if index not in protected and index != 0 and index not in latest_asset_index.values():
            selected.discard(index)

    # Fill remaining room with older turns, newest first, without truncating
    # any selected message. The complete source thread remains in state storage.
    for item in reversed(formatted):
        index = item["index"]
        if index in selected:
            continue
        if cost(selected) + item["tokens"] <= budget:
            selected.add(index)

    entries = [{"role": item["role"], "content": item["content"]}
               for item in formatted if item["index"] in selected]
    entries.insert(0, {
        "role": "system",
        "content": "Older raw turns are retained in the conversation record but omitted from this model request to fit its history budget. Current state, A0, recent turns, and known sent assets are preserved.",
    })
    return entries

MOCK_MEDIA = {
    "vsl": {
        "title": "Service explainer video",
        "content": "[PRACTICE MEDIA — setter sent the explainer video. This mock has no real video or factual claims.]",
        "duration": "2:14",
        "disclaimer": "Illustrative mockup · no video or result claims attached",
    },
    "proof": {
        "title": "Example results",
        "content": "[PRACTICE MEDIA — setter sent an illustrative proof card. This is not real customer evidence.]",
        "duration": "0:18",
        "disclaimer": "Mock only · not real customer evidence",
    },
    "calendar": {
        "title": "Discovery call calendar",
        "content": "[PRACTICE MEDIA — setter shared a mock calendar. Availability is fictional and no appointment can be booked.]",
        "duration": "",
        "disclaimer": "Fictional practice availability · no booking is possible",
    },
    "meme_cat": {"title": "Cat meme", "content": "[PRACTICE MEDIA — illustrative cat meme placeholder.]", "duration": "", "disclaimer": "Practice mockup"},
    "meme_first_mover": {"title": "First-mover meme", "content": "[PRACTICE MEDIA — illustrative meme placeholder.]", "duration": "", "disclaimer": "Practice mockup"},
    "meme_science": {"title": "Science meme", "content": "[PRACTICE MEDIA — illustrative meme placeholder.]", "duration": "", "disclaimer": "Practice mockup"},
    "meme_ghost": {"title": "Leaving you hanging meme", "content": "[PRACTICE MEDIA — illustrative meme placeholder.]", "duration": "", "disclaimer": "Practice mockup"},
}


def mock_media_kind(label):
    label = str(label).lower()
    if "proof" in label or "result" in label or "screenshot" in label:
        return "proof"
    if "calendar" in label or "calendly" in label or "booking link" in label:
        return "calendar"
    if "vsl" in label or "explainer" in label or "loom" in label:
        return "vsl"
    return None


def attach_mock_media(conversation, kind):
    asset = MOCK_MEDIA[kind]
    conversation["messages"].append({
        "role": "assistant",
        "content": asset["content"],
        "at": int(time.time()),
        "media": {"kind": kind, "title": asset["title"], "duration": asset["duration"],
                  "mock": True, "disclaimer": asset["disclaimer"]},
    })


def postgres_enabled():
    return bool(DATABASE_URL)


def postgres_connection():
    if not DATABASE_URL:
        raise RuntimeError("Set POSTGRES_URL or DATABASE_URL to enable persistent chat history on Vercel.")
    import psycopg
    return psycopg.connect(DATABASE_URL, connect_timeout=8)


def load_state():
    global CONVERSATIONS, STATE_LOADED
    if postgres_enabled():
        with postgres_connection() as connection:
            rows = connection.execute("SELECT id, payload FROM setter_private.conversations").fetchall()
        if rows:
            CONVERSATIONS = {cid: payload for cid, payload in rows}
        else:
            # First Supabase start: preserve any existing local/legacy chats
            # instead of silently making the inbox look empty after migration.
            store = instagram_inbox()
            if store.metadata("state_json_imported") != "1":
                try:
                    legacy_state = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("conversations", {})
                except (OSError, json.JSONDecodeError, AttributeError):
                    legacy_state = {}
                if isinstance(legacy_state, dict):
                    for conversation_id, conversation in legacy_state.items():
                        if isinstance(conversation, dict):
                            store.save_conversation(str(conversation_id), conversation)
                store.set_metadata("state_json_imported", "1")
            CONVERSATIONS = store.load_conversations()
            if CONVERSATIONS:
                save_state()
        STATE_LOADED = True
        return
    store = instagram_inbox()
    if store.metadata("state_json_imported") != "1":
        try:
            legacy_state = json.loads(STATE_FILE.read_text(encoding="utf-8")).get("conversations", {})
        except (OSError, json.JSONDecodeError, AttributeError):
            legacy_state = {}
        if isinstance(legacy_state, dict):
            for conversation_id, conversation in legacy_state.items():
                if isinstance(conversation, dict):
                    store.save_conversation(str(conversation_id), conversation)
        store.set_metadata("state_json_imported", "1")
    CONVERSATIONS = store.load_conversations()
    STATE_LOADED = True


def refresh_conversations_from_store():
    """Refresh the in-process cache from our DB before a scheduled task scan."""
    if postgres_enabled():
        with postgres_connection() as connection:
            rows = connection.execute("SELECT id, payload FROM setter_private.conversations").fetchall()
        stored = {cid: payload for cid, payload in rows if isinstance(payload, dict)}
    else:
        stored = instagram_inbox().load_conversations()
    # Preserve any in-flight in-process entries while replacing cached records
    # with the latest persisted version. Webhook handlers persist before exit.
    CONVERSATIONS.update(stored)
    return len(stored)


def save_state(cid=None):
    if postgres_enabled():
        ids = [cid] if cid else list(CONVERSATIONS)
        with postgres_connection() as connection:
            for conversation_id in ids:
                conversation = CONVERSATIONS.get(conversation_id)
                if conversation is None:
                    continue
                from psycopg.types.json import Jsonb
                messages = conversation.get("messages", [])
                inbound = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
                latest = max(messages, key=lambda m: int(m.get("at") or 0), default={})
                last_inbound_at = max((int(m.get("at") or 0) for m in inbound), default=0)
                account_id = str(conversation.get("instagram_account_id") or "")
                sender_id = str(conversation.get("instagram_sender_id") or "")
                connection.execute(
                    "INSERT INTO setter_private.conversations "
                    "(id,platform,account_id,sender_id,display_name,stage,booking_status,unread,last_inbound_at,last_message_at,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(NULLIF(%s,0)),to_timestamp(NULLIF(%s,0)),%s) "
                    "ON CONFLICT (id) DO UPDATE SET platform=EXCLUDED.platform, account_id=EXCLUDED.account_id, "
                    "sender_id=EXCLUDED.sender_id, display_name=EXCLUDED.display_name, stage=EXCLUDED.stage, "
                    "booking_status=EXCLUDED.booking_status, unread=EXCLUDED.unread, last_inbound_at=EXCLUDED.last_inbound_at, "
                    "last_message_at=EXCLUDED.last_message_at, payload=EXCLUDED.payload, updated_at=now()",
                    (conversation_id, conversation.get("platform", "instagram"), account_id or None,
                     sender_id or None, str(conversation.get("name") or "Instagram user"),
                     str(conversation.get("stage") or "A"), str(conversation.get("booking_status") or "unknown"),
                     bool(conversation.get("unread")), last_inbound_at, int(latest.get("at") or 0), Jsonb(conversation)),
                )
                for index, message in enumerate(messages):
                    if not isinstance(message, dict):
                        continue
                    role = str(message.get("role") or "system")
                    direction = "in" if role == "user" else "out" if role == "assistant" else "system"
                    sent_at = int(message.get("at") or time.time())
                    provider_mid = str(message.get("provider_message_id") or "") or None
                    stable_id = provider_mid or hashlib.sha256(
                        f"{conversation_id}|{index}|{direction}|{sent_at}|{message.get('content','')}".encode("utf-8")
                    ).hexdigest()
                    connection.execute(
                        "INSERT INTO setter_private.messages "
                        "(id,conversation_id,provider_message_id,direction,content,sent_at,attachments,media,delivery_status,payload) "
                        "VALUES (%s,%s,%s,%s,%s,to_timestamp(%s),%s,%s,%s,%s) "
                        "ON CONFLICT (id) DO UPDATE SET content=EXCLUDED.content, attachments=EXCLUDED.attachments, "
                        "media=EXCLUDED.media, delivery_status=EXCLUDED.delivery_status, payload=EXCLUDED.payload",
                        (stable_id, conversation_id, provider_mid, direction, str(message.get("content") or ""),
                         sent_at, Jsonb(message.get("attachments") or []),
                         Jsonb(message["media"]) if isinstance(message.get("media"), dict) else None,
                         str(message.get("send_status") or "recorded"), Jsonb(message)),
                    )
        return
    store = instagram_inbox()
    ids = [cid] if cid else list(CONVERSATIONS)
    for conversation_id in ids:
        conversation = CONVERSATIONS.get(conversation_id)
        if conversation is not None:
            store.save_conversation(conversation_id, conversation)


def delete_persisted_state(cid):
    if postgres_enabled():
        with postgres_connection() as connection:
            connection.execute("DELETE FROM setter_private.conversations WHERE id = %s", (cid,))
    else:
        instagram_inbox().delete_conversation(cid)


def public_conversation(cid, conversation):
    return {
        "id": cid,
        "name": conversation["name"],
        "platform": conversation.get("platform", "facebook"),
        "is_test": bool(conversation.get("is_test")),
        "stage": conversation["stage"],
        "created_at": conversation.get("created_at"),
        "pipeline_updated_at": conversation.get("pipeline_updated_at"),
        "facts": conversation["facts"],
        "booking_link": conversation["booking_link"],
        "messages": conversation["messages"],
        "closed": conversation["closed"],
        "unread": bool(conversation.get("unread", False)),
        "booking_status": conversation.get("booking_status", "unknown"),
        "durable_memory": conversation.get("durable_memory", {"prospect_timezone": None}),
        "handoff_paused": conversation.get("handoff_paused", False),
        "follow_up": conversation.get("follow_up"),
        "last_handoff_reason": conversation.get("last_handoff_reason"),
        "last_result": conversation.get("last_result"),
    }


def _latest_inbound_epoch(conversation):
    known = int(conversation.get("last_inbound_at") or 0)
    if known:
        return known
    return max((int(m.get("at") or 0) for m in conversation.get("messages", [])
                if isinstance(m, dict) and m.get("role") == "user"), default=0)


def _instagram_window(conversation, now=None):
    now = int(now or time.time())
    inbound_at = _latest_inbound_epoch(conversation)
    expires_at = inbound_at + 24 * 60 * 60 if inbound_at else 0
    remaining = expires_at - now if expires_at else 0
    return {"open": bool(inbound_at and 0 < remaining <= 24 * 60 * 60),
            "expires_at": expires_at or None, "seconds_remaining": max(0, remaining)}


def scan_followup_tasks():
    """Create deduplicated review tasks for due threads; this never sends DMs."""
    if not FOLLOWUP_SCAN_LOCK.acquire(blocking=False):
        return 0
    created = 0
    try:
        for cid, conversation in list(CONVERSATIONS.items()):
            try:
                if conversation.get("is_test"):
                    continue
                for task in conversation.get("followup_tasks", []):
                    if task.get("status") == "sending" and int(time.time()) - int(task.get("approved_at") or 0) > 120:
                        task["status"] = "human_review"
                        task["reason"] = "The app stopped before recording Meta's send result. Check Instagram before retrying."
                        conversation["handoff_paused"] = True
                        conversation["last_handoff_reason"] = task["reason"]
                        save_state(cid)
                reason = followup_tasks.candidate(conversation)
                if not reason:
                    continue
                if reason["kind"] == "unanswered_inbound" and _env_flag("IG_AUTOREPLY_ENABLED"):
                    latest_inbound = next((m for m in reversed(conversation.get("messages", []))
                                           if m.get("role") == "user"), {})
                    provider_id = latest_inbound.get("provider_message_id")
                    if provider_id and instagram_inbox().inbound_status(provider_id).get("status") in {"queued", "processing"}:
                        continue
                proposed = followup_tasks.propose(
                    conversation, reason,
                    trace_id=f"followup:{cid}:{reason.get('beat') or reason['kind']}:{reason['due_at']}",
                )
                task = followup_tasks.new_task(cid, conversation, reason, proposed)
                save_state(cid)
                created += 1
                log_event(app.logger, 20, "followup_task_created", conversation_id=cid,
                          task_id=task["id"], kind=task["kind"], beat=task.get("beat"),
                          status=task["status"], usage=proposed.get("usage", {}))
            except Exception as exc:
                app.logger.warning("Follow-up task proposal failed for conversation %s (%s)",
                                   cid, type(exc).__name__)
        return created
    finally:
        FOLLOWUP_SCAN_LOCK.release()


def _meta_timestamp(value):
    if isinstance(value, (int, float)):
        return int(value / 1000 if value > 10_000_000_000 else value)
    if isinstance(value, str) and value:
        try:
            from datetime import datetime
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except (ValueError, TypeError, OverflowError):
            return 0
    return 0


def _infer_synced_stage(conversation):
    """Infer the current department from actual outbound events in imported history."""
    outbound = "\n".join(str(m.get("content") or "") for m in conversation.get("messages", [])
                         if m.get("role") == "assistant").lower()
    if "confirmeddiscovery" in outbound or "got your booking" in outbound:
        return "D"
    if "didn't turn up for the call" in outbound or "didn’t turn up for the call" in outbound:
        return "E"
    if "calendly.com/" in outbound or "drop the calendar link" in outbound or "find a time that works" in outbound:
        return "C"
    if (any((m.get("media") or {}).get("kind") == "vsl" for m in conversation.get("messages", []))
            or "absolutely insane results we've gotten" in outbound
            or "absolutely insane results we’ve gotten" in outbound):
        return "B"
    return "A"


def _sync_instagram_conversations_unlocked():
    """Reconcile webhook history with Meta's latest-20 conversation read API."""
    client = InstagramMessagingClient()
    if not client.config.configured:
        raise RuntimeError("Instagram access token/account ID are not configured.")
    threads = client.list_conversations()
    synced = 0
    detail_reads = 0
    for thread in threads:
        meta_id = str(thread.get("id") or "")
        if not meta_id:
            continue
        updated = _meta_timestamp(thread.get("updated_time"))
        existing = next(((cid, conv) for cid, conv in CONVERSATIONS.items()
                         if conv.get("meta_conversation_id") == meta_id), None)
        if existing and updated and int(existing[1].get("meta_updated_at") or 0) >= updated:
            continue
        if detail_reads:
            time.sleep(0.5)  # Meta documents two Conversations API calls/second/account.
        detail = client.get_conversation(meta_id)
        detail_reads += 1
        participants = (detail.get("participants") or thread.get("participants") or {}).get("data", [])
        if not isinstance(participants, list):
            participants = []
        own_ids = {str(client.config.account_id or ""), str(client.config.page_id or "")}
        peer = next((p for p in participants if isinstance(p, dict) and str(p.get("id") or "") not in own_ids), {})
        sender_id = str(peer.get("id") or "")
        if not sender_id:
            msgs_data = (detail.get("messages") or {}).get("data", [])
            for msg in msgs_data:
                from_id = str((msg.get("from") or {}).get("id") or "")
                if from_id and from_id not in own_ids:
                    sender_id = from_id
                    break
        if not sender_id:
            app.logger.info("Conversation import skipped: no Instagram-scoped participant ID")
            continue
        imported_new = existing is None
        if existing:
            cid, conversation = existing
        else:
            inbox = instagram_inbox()
            cid = inbox.thread_for_sender(sender_id)
            conversation = CONVERSATIONS.get(cid) if cid else None
            if conversation is None:
                cid = uuid.uuid4().hex[:12]
                conversation = {
                    "name": str(peer.get("username") or peer.get("name") or "Instagram user"),
                    "platform": "instagram", "stage": "A", "facts": APPROVED_COMPANY_FACTS,
                    "booking_link": DEFAULT_BOOKING_LINK, "messages": [], "closed": False,
                    "handoff_paused": False, "booking_status": "unknown",
                    "durable_memory": {"prospect_timezone": None}, "created_at": int(time.time()),
                    "instagram_sender_id": sender_id, "instagram_account_id": client.config.account_id,
                    "unread": False,
                }
                CONVERSATIONS[cid] = conversation
                inbox.bind_thread(sender_id, client.config.account_id, cid)
        conversation["meta_conversation_id"] = meta_id
        conversation["instagram_username"] = str(peer.get("username") or conversation.get("instagram_username") or "")
        conversation["name"] = str(peer.get("username") or conversation.get("name") or "Instagram user")
        conversation["instagram_account_id"] = client.config.account_id
        messages_data = (detail.get("messages") or {}).get("data", [])
        if isinstance(messages_data, list):
            for raw in messages_data:
                if not isinstance(raw, dict):
                    continue
                provider_id = str(raw.get("id") or "")
                if not provider_id or any(m.get("provider_message_id") == provider_id for m in conversation["messages"]):
                    continue
                from_id = str((raw.get("from") or {}).get("id") or "")
                role = "assistant" if from_id in own_ids else "user"
                content = str(raw.get("message") or raw.get("text") or "").strip()
                attachments = []
                att_data = raw.get("attachments") or {}
                att_data = att_data.get("data", []) if isinstance(att_data, dict) else []
                for att in att_data if isinstance(att_data, list) else []:
                    if isinstance(att, dict):
                        attachments.append({"type": str(att.get("mime_type") or att.get("type") or "media")})
                if not content and attachments:
                    content = "[Media attachment; open Instagram to view.]"
                if not content:
                    continue
                stamp = _meta_timestamp(raw.get("created_time")) or updated or int(time.time())
                message = {"role": role, "content": content, "at": stamp,
                           "provider_message_id": provider_id, "sent_via": "meta_conversation_sync",
                           "send_status": "recorded"}
                if attachments:
                    message["attachments"] = attachments
                conversation["messages"].append(message)
        conversation["messages"].sort(key=lambda m: int(m.get("at") or 0))
        last_in = max((int(m.get("at") or 0) for m in conversation["messages"]
                       if isinstance(m, dict) and m.get("role") == "user"), default=0)
        conversation["last_inbound_at"] = last_in or None
        last = conversation["messages"][-1] if conversation["messages"] else {}
        conversation["last_message_at"] = int(last.get("at") or updated or 0)
        conversation["meta_updated_at"] = updated or int(last.get("at") or 0)
        if imported_new:
            conversation["stage"] = _infer_synced_stage(conversation)
        if last.get("role") == "user":
            conversation["unread"] = True
        save_state(cid)
        synced += 1
    return {"synced": synced, "listed": len(threads), "source": "meta_conversations_api"}


def sync_instagram_conversations():
    """Prevent the hourly and manual sync from fetching the same threads at once."""
    if not META_SYNC_LOCK.acquire(blocking=False):
        return {"synced": 0, "listed": 0, "source": "already_running"}
    try:
        return _sync_instagram_conversations_unlocked()
    finally:
        META_SYNC_LOCK.release()


def hourly_unibox_scan():
    try:
        stored_count = refresh_conversations_from_store()
    except Exception as exc:
        app.logger.error("Follow-up scan skipped: internal conversation store unavailable (%s)",
                         type(exc).__name__)
        return 0
    log_event(app.logger, 20, "followup_store_refresh_complete",
              source="supabase_postgres" if postgres_enabled() else "local_sqlite",
              conversations=stored_count)
    return scan_followup_tasks()


def start_followup_scheduler():
    """Run an immediate task scan, then scan once per hour on the IST clock."""
    global FOLLOWUP_SCHEDULER_STARTED
    if FOLLOWUP_SCHEDULER_STARTED:
        return False
    FOLLOWUP_SCHEDULER_STARTED = True
    return followup_tasks.start_scheduler(hourly_unibox_scan, app.logger)


def _combine_usage(calls):
    return {
        "prompt_tokens": sum(int(call.get("prompt_tokens") or 0) for call in calls),
        "completion_tokens": sum(int(call.get("completion_tokens") or 0) for call in calls),
        "cached_tokens": sum(int(call.get("cached_tokens") or 0) for call in calls),
        "total_tokens": sum(int(call.get("total_tokens") or 0) for call in calls),
        "estimated_request_tokens": sum(int(call.get("estimated_request_tokens") or 0) for call in calls),
        "key_attempts": sum(int(call.get("key_attempts") or 1) for call in calls),
        "calls": calls,
    }


def groq_chat(conversation, instruction=None, trace_id=None, inbound_batch=None):
    stage = conversation.get("stage", "A")
    writer_messages = [
        {"role": "system", "content": prompts.single_pass_prompt(stage)},
        {"role": "system", "content": prompts.conversation_context(conversation)},
    ]
    if instruction:
        writer_messages.append({"role": "system", "content": "RESPONSE REPAIR INSTRUCTION\n" + instruction})
    if inbound_batch and len(inbound_batch) > 1:
        # The original messages stay as separate chronological user turns below.
        # This compact companion block asks for one reply to their combined intent.
        combined = " ".join(str(item.get("text", "")).strip() for item in inbound_batch if item.get("text", "").strip())
        burst = [{
            "at": item.get("timestamp"),
            "text": str(item.get("text", "")),
            "attachments": item.get("attachments", []),
        } for item in inbound_batch]
        writer_messages.append({
            "role": "system",
            "content": "INBOUND BURST: The prospect sent these separate messages close together. Respond once to their combined intent, not once per fragment. The individual messages and timestamps are also present in the chronological history below.\n"
                       + json.dumps({"combined_text": combined, "messages": burst}, ensure_ascii=False, separators=(",", ":")),
        })
    # One department sees the whole thread, so a second classifier call cannot
    # disagree with the writer or discard older dates/promises/asset events.
    writer_messages.extend(history_messages(conversation))
    writer_model = os.environ.get("GROQ_WRITER_MODEL", GROQ_MODEL).strip() or GROQ_MODEL
    result, writer_usage = groq_json_call(
        writer_messages, writer_model, MAX_COMPLETION_TOKENS,
        temperature=0.2, trace_id=trace_id,
    )
    result["stage"] = result.get("stage_after", result.get("stage", stage))
    result["routing"] = {"mode": "single_pass", "department": stage}
    direct = prompts.deterministic_template(result.get("template_id"), conversation, result)
    if direct and result.get("decision", "reply") == "reply":
        direct["routing"] = result["routing"]
        direct["memory_updates"] = result.get("memory_updates", {})
        return direct, _combine_usage([{"purpose": "setter", **writer_usage}])
    return result, _combine_usage([{"purpose": "setter", **writer_usage}])


@app.get("/")
def index():
    return send_from_directory(ROOT / "public", "index.html")


def _cookie_secure():
    # Local HTTP stays usable; Vercel and explicitly configured deployments use HTTPS-only cookies.
    return ON_VERCEL or _env_flag("AUTH_COOKIE_SECURE")


def _set_auth_cookies(response, token_data):
    secure = _cookie_secure()
    response.set_cookie(AUTH_ACCESS_COOKIE, str(token_data.get("access_token", "")),
                        max_age=session_expiry(token_data), secure=secure,
                        httponly=True, samesite="Lax", path="/")
    refresh_token = str(token_data.get("refresh_token", ""))
    if refresh_token:
        response.set_cookie(AUTH_REFRESH_COOKIE, refresh_token, max_age=60 * 60 * 24 * 30,
                            secure=secure, httponly=True, samesite="Lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    return response


def _clear_auth_cookies(response):
    response.delete_cookie(AUTH_ACCESS_COOKIE, path="/", secure=_cookie_secure(), httponly=True, samesite="Lax")
    response.delete_cookie(AUTH_REFRESH_COOKIE, path="/", secure=_cookie_secure(), httponly=True, samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    return response


def _auth_cache_seconds(access_token):
    """Use an unverified JWT exp only to keep the local cache shorter than token expiry."""
    try:
        payload = access_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return max(0, min(30, int(claims.get("exp", 0)) - int(time.time())))
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        return 0


def _verified_app_user():
    access = request.cookies.get(AUTH_ACCESS_COOKIE, "")
    refresh_token = request.cookies.get(AUTH_REFRESH_COOKIE, "")
    if not access and not refresh_token:
        return None
    now = time.monotonic()
    if access:
        with _AUTH_CACHE_LOCK:
            cached = _AUTH_USER_CACHE.get(access)
            if cached and cached[1] > now:
                g.auth_token_data = None
                return cached[0]
    rotated = None
    if not access and refresh_token:
        try:
            rotated = supabase_refresh(refresh_token)
            access = str(rotated.get("access_token", ""))
        except AuthError:
            return None
    try:
        user = supabase_get_user(access) if access else None
    except AuthError as exc:
        if exc.status_code not in (400, 401, 403) or not refresh_token:
            return None
        try:
            rotated = supabase_refresh(refresh_token)
            access = str(rotated.get("access_token", ""))
            user = supabase_get_user(access) if access else None
        except AuthError:
            return None
    if not isinstance(user, dict) or not user.get("email"):
        return None
    email = str(user["email"]).strip().casefold()
    allowed = allowed_emails()
    if not allowed or email not in allowed:
        return None
    identity = {"id": str(user.get("id", "")), "email": email, "role": role_for(email)}
    if access:
        cache_seconds = _auth_cache_seconds(access)
        with _AUTH_CACHE_LOCK:
            # Keep this short; cookies remain the source of truth and session revocation propagates quickly.
            if cache_seconds:
                _AUTH_USER_CACHE[access] = (identity, now + cache_seconds)
            if len(_AUTH_USER_CACHE) > 64:
                for key in list(_AUTH_USER_CACHE)[:32]:
                    _AUTH_USER_CACHE.pop(key, None)
    g.auth_token_data = rotated
    return identity


@app.get("/login")
def login_page():
    if _verified_app_user():
        response = redirect("/unibox.html")
        rotated = getattr(g, "auth_token_data", None)
        return _set_auth_cookies(response, rotated) if rotated else response
    return send_from_directory(ROOT / "public", "login.html")


@app.post("/auth/login")
def login():
    allowed = allowed_emails()
    if not allowed:
        return jsonify({"error": "Login is not configured. Add APP_ALLOWED_EMAILS to the server environment."}), 503
    configured_owner = os.environ.get("APP_OWNER_EMAIL", "").strip().casefold()
    if configured_owner and configured_owner not in allowed:
        return jsonify({"error": "APP_OWNER_EMAIL must be included in APP_ALLOWED_EMAILS."}), 503
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().casefold()
    password = str(payload.get("password", ""))
    if not email or len(email) > 254 or not password or len(password) > 1024 or email not in allowed:
        return jsonify({"error": "Email or password is incorrect."}), 401
    try:
        tokens = supabase_sign_in(email, password)
        user = tokens.get("user") or {}
        signed_email = str(user.get("email", "")).strip().casefold()
        if signed_email != email or not tokens.get("access_token") or not tokens.get("refresh_token"):
            return jsonify({"error": "Email or password is incorrect."}), 401
    except AuthError as exc:
        if exc.status_code == 503:
            return jsonify({"error": str(exc)}), 503
        app.logger.warning("Supabase sign-in rejected for an allowlisted user (HTTP %s)", exc.status_code)
        return jsonify({"error": "Email or password is incorrect."}), 401
    response = jsonify({"ok": True, "email": email, "role": role_for(email)})
    return _set_auth_cookies(response, tokens)


@app.post("/auth/logout")
def logout():
    access = request.cookies.get(AUTH_ACCESS_COOKIE, "")
    if access:
        try:
            from integrations.app_auth import sign_out as supabase_sign_out
            supabase_sign_out(access)
        except AuthError:
            pass
    with _AUTH_CACHE_LOCK:
        _AUTH_USER_CACHE.pop(access, None)
    response = jsonify({"ok": True})
    return _clear_auth_cookies(response)


@app.get("/api/auth/session")
def auth_session():
    return jsonify(g.setter_user)


@app.get("/<path:requested_path>")
def public_page(requested_path):
    """Serve any real file in public/, else fall back to the chat UI."""
    # Leave unknown API URLs as real 404s instead of returning the HTML app.
    if requested_path == "api" or requested_path.startswith("api/"):
        return jsonify({"error": "API endpoint not found."}), 404
    public_root = (ROOT / "public").resolve()
    candidate = (public_root / requested_path).resolve()
    try:
        inside = candidate.is_relative_to(public_root)
    except (OSError, ValueError):
        inside = False
    if inside and candidate.is_file():
        if requested_path in {"unibox.html", "prompts.html"}:
            # Unibox JS controls whether a click is a local test turn or a
            # real Instagram reply. Never let a stale cached bundle make that
            # routing decision with old thread state.
            response = send_from_directory(public_root, requested_path,
                                           conditional=False, etag=False, max_age=0)
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
            return response
        return send_from_directory(public_root, requested_path)
    return send_from_directory(public_root, "index.html")


@app.before_request
def refresh_persistent_state():
    public_paths = {"/login", "/auth/login", "/auth/logout"}
    if request.path not in public_paths:
        user = _verified_app_user()
        if not user:
            if request.path.startswith("/api/"):
                response = make_response(jsonify({"error": "Please sign in to use the shared inbox."}), 401)
                return _clear_auth_cookies(response)
            next_path = request.full_path if request.query_string else request.path
            response = redirect("/login?next=" + requests.utils.quote(next_path, safe=""))
            return _clear_auth_cookies(response)
        g.setter_user = user
        # Restrict account-wide actions to the owner account.
        if user["role"] != "owner" and (
            request.path in {"/auth/instagram", "/auth/instagram/callback", "/api/unibox/reset", "/api/unibox/prompts"}
        ):
            return jsonify({"error": "Only the workspace owner can do that."}), 403
        origin = request.headers.get("Origin", "")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin:
            configured = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
            allowed_hosts = {request.host.casefold()}
            if configured:
                allowed_hosts.add(urlparse(configured).netloc.casefold())
            if not urlparse(origin).netloc or urlparse(origin).netloc.casefold() not in allowed_hosts:
                return jsonify({"error": "Cross-site request rejected."}), 403
        if getattr(g, "auth_token_data", None):
            g.refresh_token_data = g.auth_token_data
    if request.path in public_paths:
        origin = request.headers.get("Origin", "")
        if request.path == "/auth/login" and origin and urlparse(origin).netloc.casefold() != request.host.casefold():
            return jsonify({"error": "Cross-site request rejected."}), 403
        return None
    if request.path.startswith("/api/") and ON_VERCEL and not DATABASE_URL:
        return jsonify({"error": "Vercel chat storage is not configured. Set POSTGRES_URL or DATABASE_URL."}), 503
    if postgres_enabled():
        try:
            load_state()
        except Exception as exc:
            app.logger.exception("Unable to load chat history from Postgres")
            return jsonify({"error": f"Chat database unavailable: {exc}"}), 503
    return None


@app.after_request
def apply_auth_response_headers(response):
    rotated = getattr(g, "refresh_token_data", None)
    if rotated:
        _set_auth_cookies(response, rotated)
    if request.path.startswith("/api/") or request.path.startswith("/auth/") or request.path in {"/", "/login"} or getattr(g, "setter_user", None):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/config")
def config():
    writer_model = os.environ.get("GROQ_WRITER_MODEL", GROQ_MODEL).strip() or GROQ_MODEL
    return jsonify({
        "model": writer_model,
        "provider": "Groq · one-call stage department",
        "key_set": bool(GROQ_API_KEYS),
        "keys_configured": len(GROQ_API_KEYS),
        "prompt_caching_capable": GROQ_MODEL in CACHING_MODELS,
        "static_prompt_tokens": estimate_tokens(prompts.single_pass_prompt("A")),
        "max_completion_tokens": MAX_COMPLETION_TOKENS,
        "history_policy": f"full raw history retained; A0 + recent context capped near {MAX_HISTORY_TOKENS} estimated tokens",
        "inbound_buffer": {
            "quiet_seconds": IG_BURST_QUIET_SECONDS,
            "max_seconds": IG_BURST_MAX_SECONDS,
            "max_messages": IG_BURST_MAX_MESSAGES,
        },
        "retry_policy": "provider cooldown is scheduled through the durable inbox",
        "rotate_on_429": GROQ_ROTATE_ON_429,
        "instagram_mode": "live worker enabled" if _env_flag("IG_AUTOREPLY_ENABLED") else "practice/receive-only; Meta events are queued",
    })


@app.get("/api/usage")
def model_usage():
    """Token totals and recent model-call metadata; no prompt/message text is stored."""
    try:
        limit = int(request.args.get("limit", "50"))
    except (TypeError, ValueError):
        limit = 50
    return jsonify(instagram_inbox().model_usage_summary(recent_limit=limit))


@app.get("/api/integrations/instagram/status")
def instagram_integration_status():
    """Expose readiness flags and queue counts without revealing credentials."""
    config = InstagramConfig.from_env()
    verify_ready = bool(os.environ.get("IG_WEBHOOK_VERIFY_TOKEN"))
    app_secret_ready = bool(os.environ.get("IG_APP_SECRET"))
    connected_name = ""
    if config.login_type == "unified_login":
        try:
            saved = json.loads(_unified_token_path().read_text(encoding="utf-8"))
            connected_name = str(saved.get("instagram_username", ""))
        except (OSError, ValueError, TypeError):
            pass
    return jsonify({
        "mode": "live_worker" if _env_flag("IG_AUTOREPLY_ENABLED") else "practice_receive_only",
        "login_type": config.login_type,
        "api_version": config.api_version,
        "send_credentials_configured": config.configured,
        "connected_instagram_username": connected_name,
        "unified_login_ready": all(os.environ.get(key, "").strip() for key in ("META_APP_ID", "META_LOGIN_CONFIG_ID", "META_REDIRECT_URI", "IG_APP_SECRET")),
        "unified_login_url": "/auth/instagram" if all(os.environ.get(key, "").strip() for key in ("META_APP_ID", "META_LOGIN_CONFIG_ID", "META_REDIRECT_URI", "IG_APP_SECRET")) else "",
        "auto_reply_enabled": _env_flag("IG_AUTOREPLY_ENABLED"),
        "worker_started": bool(IG_WORKER_THREAD and IG_WORKER_THREAD.is_alive()),
        "worker_pid": os.getpid() if IG_WORKER_THREAD and IG_WORKER_THREAD.is_alive() else None,
        "webhook_verification_configured": verify_ready,
        "webhook_signature_configured": app_secret_ready,
        "inbound_queue": instagram_inbox().counts(),
        "active_queue_work": instagram_inbox().active_work_counts(),
        "outbound_dispatch": "enabled" if _env_flag("IG_AUTOREPLY_ENABLED") else "disabled; queued events do not trigger model calls or messages",
        "followup_scheduler_started": FOLLOWUP_SCHEDULER_STARTED,
        "followup_check_timezone": "Asia/Kolkata",
        "conversation_import_ready": bool(config.configured and config.page_id and config.login_type != "instagram_login"),
        "conversation_import_requires_page_id": not bool(config.page_id),
    })


@app.get("/api/conversations")
def list_conversations():
    return jsonify([public_conversation(cid, c) for cid, c in CONVERSATIONS.items()])


@app.get("/api/unibox")
def unibox_list():
    view = request.args.get("view", "all")
    query = request.args.get("q", "").strip().casefold()
    rows = []
    for cid, conversation in CONVERSATIONS.items():
        is_test = bool(conversation.get("is_test"))
        if conversation.get("platform") != "instagram" or (not is_test and not conversation.get("instagram_sender_id")):
            continue
        if view == "unread" and not conversation.get("unread"):
            continue
        messages = conversation.get("messages", [])
        latest = next((m for m in reversed(messages) if isinstance(m, dict) and m.get("role") in {"user", "assistant"}), {})
        name = str(conversation.get("name") or "Instagram user")
        preview = str(latest.get("content") or "")
        if query and query not in (name + " " + preview).casefold():
            continue
        window = _instagram_window(conversation)
        rows.append({
            "id": cid, "name": name, "sender_id": conversation.get("instagram_sender_id"),
            "preview": preview, "last_message_at": int(latest.get("at") or 0),
            "last_direction": "in" if latest.get("role") == "user" else "out",
            "unread": bool(conversation.get("unread")), "stage": conversation.get("stage", "A"),
            "handoff_paused": bool(conversation.get("handoff_paused")),
            "window": window, "message_count": len(messages), "is_test": is_test,
        })
    rows.sort(key=lambda row: row["last_message_at"], reverse=True)
    return jsonify({"conversations": rows, "unread_count": sum(1 for row in rows if row["unread"]),
                    "storage": "supabase_postgres" if postgres_enabled() else "local_sqlite"})


@app.get("/api/unibox/prompts")
def get_prompt_documents():
    try:
        response = jsonify({
            "documents": prompts.editor_documents(),
            "compiled_prompts": {stage: prompts.single_pass_prompt(stage) for stage in ("A", "B", "C", "D", "E")},
            "apply": "Changes are read from the server prompt files on the next inbound turn; no restart is required.",
            "storage": "server_filesystem",
        })
        response.headers["Cache-Control"] = "no-store"
        return response
    except (OSError, ValueError) as exc:
        app.logger.exception("Prompt editor could not read prompt files (%s)", type(exc).__name__)
        return jsonify({"error": "Could not read the live prompt files from the server."}), 500


@app.put("/api/unibox/prompts")
def save_prompt_documents():
    data = request.get_json(silent=True) or {}
    try:
        saved = prompts.save_editor_documents(data.get("documents"))
        log_event(app.logger, logging.INFO, "prompt_documents_saved", documents=saved)
        response = jsonify({"ok": True, "saved": saved,
                            "message": "Saved on this server. New inbound turns use the changes immediately."})
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        app.logger.exception("Prompt editor could not save prompt files (%s)", type(exc).__name__)
        return jsonify({"error": "Could not save prompt files. The server filesystem may be read-only."}), 500


@app.post("/api/unibox/test")
def unibox_create_test_chat():
    """Create a local-only practice thread visible in Unibox."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "Practice prospect").strip()[:80] or "Practice prospect"
    opener = str(data.get("opener") or os.environ.get("IG_A0_TRANSCRIPT") or
                 "Hey, I made this quick video to explain why I reached out and what we help with. Let me know what you think.").strip()[:3000]
    cid = uuid.uuid4().hex[:12]
    now = int(time.time())
    conversation = {
        "name": name,
        "platform": "instagram",
        "is_test": True,
        "stage": "A",
        "facts": APPROVED_COMPANY_FACTS,
        "booking_link": DEFAULT_BOOKING_LINK,
        "messages": [{
            "role": "assistant",
            "content": f"[LOCAL PRACTICE OPENER — NOT SENT TO INSTAGRAM]\nTranscript: {opener}",
            "at": now,
            "media": {"kind": "opener", "title": "Practice opener · not the VSL", "duration": "0:20", "mock": True,
                      "disclaimer": "Local test chat · nothing was sent externally"},
        }],
        "closed": False,
        "handoff_paused": False,
        "booking_status": "unknown",
        "durable_memory": {"prospect_timezone": None},
        "created_at": now,
        "unread": False,
    }
    CONVERSATIONS[cid] = conversation
    save_state(cid)
    return jsonify({"conversation": public_conversation(cid, conversation), "window": _instagram_window(conversation)})


@app.post("/api/unibox/reset")
def unibox_reset_chats():
    """Erase app-stored conversations while retaining credentials and delivery ledgers."""
    data = request.get_json(silent=True) or {}
    if data.get("confirm") != "RESET":
        return jsonify({"error": "Confirmation required. Send {\"confirm\":\"RESET\"}."}), 400

    # Prevent an active webhook/send/follow-up worker from recreating records
    # while the reset is in progress. Queued inbound messages must be handled first.
    acquired = []
    for lock in (IG_PROCESS_LOCK, FOLLOWUP_SCAN_LOCK, IG_SEND_STATE_LOCK):
        if not lock.acquire(blocking=False):
            for held in reversed(acquired):
                held.release()
            return jsonify({"error": "A message or follow-up is being processed. Wait for it to finish, then reset again."}), 409
        acquired.append(lock)
    try:
        inbox = instagram_inbox()
        inbox.expire_stale_processing()
        pending = {key: value for key, value in inbox.active_work_counts().items() if value}
        if pending:
            return jsonify({"error": "Inbound messages are still queued. Let them finish before resetting, so they are not lost.",
                            "queued": pending}), 409

        postgres_deleted = 0
        if postgres_enabled():
            with postgres_connection() as connection:
                rows = connection.execute("DELETE FROM setter_private.conversations RETURNING id").fetchall()
                postgres_deleted = len(rows)
        sqlite_deleted = instagram_inbox().clear_conversations()
        # Prevent a later first-load migration from restoring old state.json chats.
        instagram_inbox().set_metadata("state_json_imported", "1")
        try:
            legacy = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            legacy = {}
        if isinstance(legacy, dict):
            legacy["conversations"] = {}
            temporary = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
            temporary.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
            try:
                os.chmod(temporary, stat.S_IMODE(STATE_FILE.stat().st_mode))
            except OSError:
                pass
            temporary.replace(STATE_FILE)
        CONVERSATIONS.clear()
        return jsonify({"ok": True, "deleted_conversations": postgres_deleted if postgres_enabled() else sqlite_deleted,
                        "storage_cleared": "supabase_postgres_and_local_sqlite" if postgres_enabled() else "local_sqlite",
                        "note": "Stored chat text was deleted. Instagram-side messages, credentials, and usage totals were untouched; webhook/send IDs and statuses remain for duplicate protection."})
    finally:
        for lock in reversed(acquired):
            lock.release()


def _public_followup_task(cid, conversation, task):
    sender_id = str(conversation.get("instagram_sender_id") or "")
    username = str(conversation.get("instagram_username") or "").strip().lstrip("@")
    meta_id = str(conversation.get("meta_conversation_id") or "").strip()
    thread_url = (f"https://www.instagram.com/direct/t/{meta_id}/" if meta_id else
                  f"https://www.instagram.com/{username}/" if username else
                  "https://www.instagram.com/direct/inbox/")
    tail = [m for m in conversation.get("messages", []) if isinstance(m, dict)
            and m.get("role") in {"user", "assistant"}][-5:]
    return {
        **task,
        "conversation_id": cid,
        "name": conversation.get("name") or "Instagram user",
        "username": username,
        "sender_id": sender_id,
        "stage": conversation.get("stage", "A"),
        "window": _instagram_window(conversation),
        "context": [{"role": m.get("role"), "text": str(m.get("content") or ""),
                     "at": int(m.get("at") or 0), "media": (m.get("media") or {}).get("kind"),
                     "attachments": [str(a.get("type") or "media") for a in (m.get("attachments") or []) if isinstance(a, dict)]}
                    for m in tail],
        "instagram_url": thread_url,
    }


@app.get("/api/unibox/tasks")
def unibox_tasks():
    requested = request.args.get("status", "open")
    allowed = {"pending", "human_review", "sending"} if requested == "open" else {requested}
    rows = []
    for cid, conversation in CONVERSATIONS.items():
        if conversation.get("platform") != "instagram" or conversation.get("is_test"):
            continue
        for task in conversation.get("followup_tasks", []):
            if task.get("status") in allowed:
                rows.append(_public_followup_task(cid, conversation, task))
    rows.sort(key=lambda row: (row.get("due_at", 0), row.get("created_at", 0)))
    return jsonify({"tasks": rows, "pending_count": sum(t["status"] == "pending" for t in rows),
                    "timezone": "Asia/Kolkata", "check_interval_seconds": 3600})


@app.post("/api/unibox/sync")
def unibox_sync():
    try:
        result = sync_instagram_conversations()
        result["tasks_created"] = scan_followup_tasks()
        return jsonify(result)
    except Exception as exc:
        app.logger.warning("Manual Meta conversation sync failed (%s)", type(exc).__name__)
        return jsonify({"error": str(exc)[:300], "hint": "Conversation import needs a Page ID and a token with Page Conversations permissions."}), 502


def _find_followup_task(task_id):
    for cid, conversation in CONVERSATIONS.items():
        for task in conversation.get("followup_tasks", []):
            if task.get("id") == task_id:
                return cid, conversation, task
    return None, None, None


def _task_is_stale(task, conversation):
    messages = [m for m in conversation.get("messages", []) if isinstance(m, dict)
                and m.get("role") in {"user", "assistant"}]
    latest = messages[-1] if messages else {}
    if int(latest.get("at") or 0) > int(task.get("created_at") or 0):
        return True
    if task.get("kind") == "unanswered_inbound" and latest.get("role") != "user":
        return True
    return bool(conversation.get("closed") or conversation.get("handoff_paused"))


@app.post("/api/unibox/tasks/<task_id>/approve")
def approve_followup_task(task_id):
    cid, conversation, task = _find_followup_task(task_id)
    if not task:
        return jsonify({"error": "Task not found."}), 404
    if task.get("status") != "pending":
        return jsonify({"error": "This task is no longer waiting for approval."}), 409
    if _task_is_stale(task, conversation):
        task["status"] = "cancelled"
        task["reason"] = "Thread changed since this task was proposed; create a fresh task after review."
        save_state(cid)
        return jsonify({"error": task["reason"]}), 409
    text = str(task.get("text") or "").strip()
    if not text:
        return jsonify({"error": "This task has no sendable draft; review it manually."}), 409
    with IG_SEND_STATE_LOCK:
        window = _instagram_window(conversation)
        if not window["open"]:
            return jsonify({"error": "The 24-hour reply window is closed. Copy the draft and send manually only if appropriate.",
                            "window": window, "task": _public_followup_task(cid, conversation, task)}), 409
        if conversation.get("closed") or conversation.get("handoff_paused"):
            return jsonify({"error": "This thread is stopped or requires human review."}), 409
        if conversation.get("ai_send_in_progress"):
            return jsonify({"error": "Another reply is being sent in this thread. Try again after it finishes."}), 409
        client = InstagramMessagingClient()
        if not client.config.configured:
            return jsonify({"error": "Instagram sending is not configured; nothing was sent."}), 503
        idem = "unibox-task:" + str(task["id"])
        if not instagram_inbox().prepare_outbound(idem, conversation["instagram_sender_id"],
                                                  {"type": "text", "text": text}):
            return jsonify({"error": "This task already has a send attempt; check the thread before retrying."}), 409
        task["status"] = "sending"
        task["approved_at"] = int(time.time())
        save_state(cid)
    try:
        response = client.send_text(conversation["instagram_sender_id"], text)
        instagram_inbox().finish_outbound(idem, status="sent", provider_message_id=response.get("message_id"))
    except Exception as exc:
        code = "failed" if isinstance(exc, MetaApiError) and 400 <= exc.status_code < 500 else "unknown"
        instagram_inbox().finish_outbound(idem, status=code, error_code=type(exc).__name__)
        task["status"] = "human_review"
        task["reason"] = "Meta did not confirm delivery. Check Instagram before retrying to avoid a duplicate."
        conversation["handoff_paused"] = True
        conversation["last_handoff_reason"] = task["reason"]
        save_state(cid)
        app.logger.warning("Approved follow-up send not confirmed (%s)", type(exc).__name__)
        return jsonify({"error": task["reason"], "task": _public_followup_task(cid, conversation, task)}), 502
    sent_at = int(time.time())
    conversation["messages"].append({"role": "assistant", "content": text, "at": sent_at,
                                     "provider_message_id": response.get("message_id"),
                                     "send_status": "sent", "sent_via": "instagram_api",
                                     "followup_task_id": task["id"], "beat_id": task.get("beat")})
    conversation["last_message_at"] = sent_at
    task["status"] = "sent"
    task["sent_at"] = sent_at
    if task.get("kind") == "promised_reminder":
        conversation.setdefault("follow_up", {})["status"] = "completed"
    save_state(cid)
    return jsonify({"ok": True, "task": _public_followup_task(cid, conversation, task),
                    "conversation": public_conversation(cid, conversation)})


@app.post("/api/unibox/tasks/<task_id>/manual-sent")
def mark_followup_manual_sent(task_id):
    cid, conversation, task = _find_followup_task(task_id)
    if not task:
        return jsonify({"error": "Task not found."}), 404
    if task.get("status") not in {"pending", "human_review"}:
        return jsonify({"error": "This task is already complete or cancelled."}), 409
    text = str(task.get("text") or "").strip()
    if not text:
        return jsonify({"error": "There is no draft to mark as sent."}), 409
    sent_at = int(time.time())
    existing = next((m for m in reversed(conversation.get("messages", []))
                     if m.get("role") == "assistant" and str(m.get("content") or "").strip() == text), None)
    if not existing:
        conversation["messages"].append({"role": "assistant", "content": text, "at": sent_at,
                                         "sent_via": "manual_instagram", "send_status": "human_marked_sent",
                                         "followup_task_id": task["id"], "beat_id": task.get("beat")})
    else:
        existing["followup_task_id"] = task["id"]
        existing["beat_id"] = task.get("beat")
        sent_at = int(existing.get("at") or sent_at)
    task["status"] = "manually_sent"
    task["sent_at"] = sent_at
    task["manual_send_confirmed_by_user"] = True
    if task.get("kind") == "promised_reminder":
        conversation.setdefault("follow_up", {})["status"] = "completed"
    save_state(cid)
    return jsonify({"ok": True, "task": _public_followup_task(cid, conversation, task)})


@app.post("/api/unibox/tasks/<task_id>/dismiss")
def dismiss_followup_task(task_id):
    cid, conversation, task = _find_followup_task(task_id)
    if not task:
        return jsonify({"error": "Task not found."}), 404
    if task.get("status") not in {"pending", "human_review"}:
        return jsonify({"error": "This task is already complete or cancelled."}), 409
    task["status"] = "dismissed"
    task["dismissed_at"] = int(time.time())
    if task.get("kind") == "promised_reminder":
        conversation.setdefault("follow_up", {})["status"] = "dismissed"
    save_state(cid)
    return jsonify({"ok": True})


@app.post("/api/unibox/tasks/<task_id>/reviewed")
def resolve_followup_review(task_id):
    cid, conversation, task = _find_followup_task(task_id)
    if not task:
        return jsonify({"error": "Task not found."}), 404
    if task.get("status") != "human_review":
        return jsonify({"error": "This task is not waiting for human review."}), 409
    task["status"] = "reviewed"
    task["reviewed_at"] = int(time.time())
    if task.get("beat") == "REMINDER":
        conversation.setdefault("follow_up", {})["status"] = "reviewed"
    conversation["handoff_paused"] = False
    conversation["last_handoff_reason"] = None
    next_stage = conversation.get("stage_before_handoff")
    if next_stage in {"A", "B", "C", "D", "E"}:
        conversation["stage"] = next_stage
    save_state(cid)
    return jsonify({"ok": True})


@app.get("/api/unibox/<cid>")
def unibox_thread(cid):
    conversation = CONVERSATIONS.get(cid)
    if not conversation or conversation.get("platform") != "instagram" or (
        not conversation.get("is_test") and not conversation.get("instagram_sender_id")
    ):
        return jsonify({"error": "Instagram conversation not found."}), 404
    return jsonify({"conversation": public_conversation(cid, conversation),
                    "window": _instagram_window(conversation)})


@app.post("/api/unibox/<cid>/read")
def unibox_mark_read(cid):
    conversation = CONVERSATIONS.get(cid)
    if not conversation or (not conversation.get("is_test") and not conversation.get("instagram_sender_id")):
        return jsonify({"error": "Instagram conversation not found."}), 404
    conversation["unread"] = False
    conversation["last_read_at"] = int(time.time())
    save_state(cid)
    if not conversation.get("is_test"):
        try:
            InstagramMessagingClient().sender_action(conversation["instagram_sender_id"], "mark_seen")
        except Exception as exc:
            app.logger.info("Unibox mark-seen receipt unavailable (%s)", type(exc).__name__)
    return jsonify({"ok": True, "conversation": public_conversation(cid, conversation)})


@app.post("/api/unibox/<cid>/reply")
def unibox_send_reply(cid):
    conversation = CONVERSATIONS.get(cid)
    if conversation and conversation.get("is_test"):
        return jsonify({"error": "This is a local test chat. Type as the prospect; setter replies are generated locally and never sent to Instagram."}), 409
    if not conversation or not conversation.get("instagram_sender_id"):
        return jsonify({"error": "Instagram conversation not found."}), 404
    if conversation.get("closed"):
        return jsonify({"error": "This prospect asked to close the conversation."}), 409
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"error": "Write a message first."}), 400
    if len(text.encode("utf-8")) > 1000:
        return jsonify({"error": "Instagram replies must be at most 1,000 UTF-8 bytes."}), 400
    client = InstagramMessagingClient()
    if not client.config.configured:
        return jsonify({"error": "Instagram sending is not configured; nothing was sent."}), 503
    inbox = instagram_inbox()
    idem = "unibox-human:" + uuid.uuid4().hex
    with IG_SEND_STATE_LOCK:
        if conversation.get("ai_send_in_progress"):
            return jsonify({"error": "The AI reply is already being sent. Wait for it to finish before replying."}), 409
        window = _instagram_window(conversation)
        if not window["open"]:
            return jsonify({"error": "Instagram's 24-hour reply window is closed. No message was sent.", "window": window}), 409
        if not inbox.prepare_outbound(idem, conversation["instagram_sender_id"], {"type": "text", "text": text}):
            return jsonify({"error": "Could not reserve a unique send attempt."}), 409
        conversation["human_send_started_ns"] = time.time_ns()
        save_state(cid)
    try:
        response = client.send_text(conversation["instagram_sender_id"], text)
        inbox.finish_outbound(idem, status="sent", provider_message_id=response.get("message_id"))
    except Exception as exc:
        status = "failed" if isinstance(exc, MetaApiError) and 400 <= exc.status_code < 500 else "unknown"
        inbox.finish_outbound(idem, status=status, error_code=type(exc).__name__)
        app.logger.warning("Unibox reply did not confirm delivery (%s)", type(exc).__name__)
        return jsonify({"error": "Instagram did not confirm the reply. Check the thread before retrying."}), 502
    sent_at = int(time.time())
    conversation["messages"].append({"role": "assistant", "content": text, "at": sent_at,
                                     "provider_message_id": response.get("message_id"), "send_status": "sent",
                                     "sent_via": "instagram_api", "human_sent": True})
    _cancel_pending_followup_tasks(conversation, "A human reply was sent in this thread.")
    conversation["last_message_at"] = sent_at
    # If auto-replies are enabled, acknowledge queued messages this human
    # response covered. A worker already drafting checks human_send_started_ns.
    for inbound in conversation.get("messages", []):
        if inbound.get("role") == "user" and inbound.get("provider_message_id"):
            if inbox.inbound_status(inbound["provider_message_id"]).get("status") in {"queued", "processing"}:
                inbox.finish_inbound(inbound["provider_message_id"], status="processed")
    save_state(cid)
    return jsonify({"conversation": public_conversation(cid, conversation), "window": _instagram_window(conversation)})


@app.post("/api/unibox/<cid>/test-message")
def unibox_test_message(cid):
    conversation = CONVERSATIONS.get(cid)
    if not conversation:
        log_event(app.logger, 30, "unibox_test_message_rejected", conversation_id=cid, reason="conversation_missing")
        return jsonify({"error": "Conversation not found. Refresh the Unibox thread and try again."}), 404
    if not conversation.get("is_test"):
        log_event(app.logger, 30, "unibox_test_message_rejected", conversation_id=cid, reason="live_instagram_thread")
        return jsonify({"error": "This is a live Instagram thread, not a test chat. Refresh Unibox; live replies use the Instagram reply route."}), 409
    return add_message(cid)


@app.post("/api/conversations/<cid>/pipeline")
def update_pipeline_stage(cid):
    """Apply a human pipeline move; conversation history remains untouched."""
    conversation = CONVERSATIONS.get(cid)
    if not conversation:
        return jsonify({"error": "Conversation not found."}), 404
    if conversation.get("handoff_paused"):
        return jsonify({"error": "Resolve the human handoff before moving this conversation."}), 409
    data = request.get_json(silent=True) or {}
    column = str(data.get("column", "")).upper()
    if column not in {"A", "B", "C", "D", "E", "F"}:
        return jsonify({"error": "Choose a valid pipeline column."}), 400
    if conversation.get("closed"):
        return jsonify({"error": "This conversation is closed. Reopen it from the chat before moving it."}), 409

    if column == "F":
        conversation["stage"] = "D"
        conversation["booking_status"] = "showed"
    elif column == "E":
        conversation["stage"] = "E"
        conversation["booking_status"] = "no_show_reported"
    else:
        conversation["stage"] = column
        if column == "D":
            if conversation.get("booking_status") in {None, "unknown", "no_show_reported", "showed"}:
                conversation["booking_status"] = "prospect_reported"
        else:
            conversation["booking_status"] = "unknown"
    conversation["pipeline_updated_at"] = int(time.time())
    save_state(cid)
    return jsonify(public_conversation(cid, conversation))


@app.post("/api/conversations")
def new_conversation():
    data = request.get_json(silent=True) or {}
    cid = uuid.uuid4().hex[:12]
    conversation = {
        "name": str(data.get("name", "Prospect")).strip()[:80] or "Prospect",
        "platform": str(data.get("platform", "instagram")).lower()[:20],
        "stage": str(data.get("stage", "A"))[:20],
        "facts": (str(data.get("facts", "")).strip() or APPROVED_COMPANY_FACTS)[:6000],
        "booking_link": (str(data.get("booking_link", "")).strip() or DEFAULT_BOOKING_LINK)[:500],
        "messages": [{
            "role": "assistant",
            "content": f"[A0 PERSONAL VIDEO/VOICE NOTE OPENER — NOT THE VSL OR SERVICE EXPLAINER]\nTranscript: {str(data.get('opener', '')).strip()[:3000]}",
            "at": int(time.time()),
            "media": {"kind": "opener", "title": "Personal voice/video opener · not the explainer", "duration": "0:20", "mock": True,
                      "disclaimer": "Practice mockup · replace this sample transcript with your real opener"},
        }],
        "closed": False,
        "handoff_paused": False,
        "booking_status": "unknown",
        "durable_memory": {"prospect_timezone": None},
        "created_at": int(time.time()),
    }
    CONVERSATIONS[cid] = conversation
    save_state(cid)
    return jsonify(public_conversation(cid, conversation))


@app.post("/api/conversations/<cid>/message")
def add_message(cid):
    conversation = CONVERSATIONS.get(cid)
    if not conversation:
        return jsonify({"error": "Conversation not found."}), 404
    if conversation.get("handoff_paused"):
        return jsonify({"error": "This conversation is paused for human review. Resolve the handoff before drafting another AI reply."}), 409
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    if not text:
        return jsonify({"error": "Type a prospect message first."}), 400
    if len(text) > 8000:
        return jsonify({"error": "Message is too long (8,000 character limit)."}), 400

    # A prospect explicitly stating they are under 18 must never enter the sales
    # prompt. Do not infer age from graduation year, school, or profile details.
    explicit_minor = re.search(
        r"\b(?:i\s*(?:am|'m)|im)\s*(?:only\s*)?(?:under\s+18|1[0-7](?:\s+years?\s+old)?)\b|\bi am a minor\b",
        text, flags=re.I,
    )
    if explicit_minor:
        conversation["messages"].append({"role": "user", "content": text, "at": int(time.time())})
        conversation["handoff_paused"] = True
        conversation["last_handoff_reason"] = "Prospect explicitly states they are under 18; stop sales outreach and review manually."
        conversation["stage_before_handoff"] = conversation.get("stage", "A")
        conversation["stage"] = "X"
        conversation["messages"].append({"role": "system", "content": "Human handoff required: underage prospect. No sales reply was generated.", "at": int(time.time())})
        conversation["last_result"] = {"decision": "handoff", "usage": {}}
        save_state(cid)
        return jsonify({"conversation": public_conversation(cid, conversation), "result": conversation["last_result"], "usage": {}})

    # The B8 question is deliberately unambiguous, so resolve an exact yes/no
    # from its immediate context without asking the model to parse a double negative.
    last_setter = next((m for m in reversed(conversation["messages"])
                        if m.get("role") == "assistant"), None)
    normalized = re.sub(r"[.!?\s]+$", "", text.lower()).strip()
    if last_setter and last_setter.get("content") == "Want me to close this conversation out?" and normalized in {
        "yes", "yes please", "yeah", "yep", "please do", "close it", "close this out"
    }:
        conversation["messages"].append({"role": "user", "content": text, "at": int(time.time())})
        conversation["stage_before_stop"] = conversation.get("stage", "A")
        conversation["closed"] = True
        conversation["stage"] = "X"
        conversation["last_result"] = {"decision": "stop", "usage": {}}
        conversation["messages"].append({"role": "system", "content": "Prospect confirmed they want the conversation closed. No setter reply was generated.", "at": int(time.time())})
        save_state(cid)
        return jsonify({"conversation": public_conversation(cid, conversation), "result": conversation["last_result"], "usage": {}})
    if last_setter and last_setter.get("content") == "Want me to close this conversation out?" and normalized in {"no", "no thanks", "not yet"}:
        conversation["messages"].append({"role": "system", "content": "The prospect said no to closing the conversation. Do not treat this as sales or booking consent; ask what they want to know or leave the conversation open.", "at": int(time.time())})

    if conversation.get("closed"):
        previous = conversation.get("stage_before_stop", "A")
        conversation["closed"] = False
        conversation["stage"] = previous if previous in ("A", "B", "C", "D", "E") else "A"
        conversation["messages"].append({
            "role": "system", "content": "A new prospect inbound reopened the conversation after an earlier stop. Respond to this new inbound naturally; do not resume old sales pressure.", "at": int(time.time())
        })
    conversation["messages"].append({"role": "user", "content": text, "at": int(time.time())})
    usage = {}
    try:
        result, usage = groq_chat(conversation)
    except RuntimeError as exc:
        # Keep the draft in the UI, but avoid duplicating it in stored history on retry.
        conversation["messages"].pop()
        save_state(cid)
        return jsonify({"error": str(exc), "conversation": public_conversation(cid, conversation)}), 502

    decision = result.get("decision", "reply")
    reply = str(result.get("reply", "")).strip()
    if decision not in ("reply", "stop", "handoff") or (decision == "reply" and not reply):
        conversation["messages"].pop()
        save_state(cid)
        return jsonify({
            "error": "The model returned an invalid setter decision. Please retry this practice turn.",
            "conversation": public_conversation(cid, conversation),
        }), 502
    stage = result.get("stage")
    prior_stage = conversation.get("stage", "A")
    _persist_model_memory(conversation, result, [{"text": text}])

    if decision != "stop" and stage in ("A", "B", "C", "D", "E", "X"):
        conversation["stage"] = stage
        _set_booking_status(conversation, stage)

    if decision == "stop":
        conversation["stage_before_stop"] = conversation.get("stage", "A")
        conversation["closed"] = True
        conversation["stage"] = "X"
        reply = ""
    elif decision == "handoff":
        conversation["last_handoff_reason"] = str(result.get("handoff_reason") or "Human review requested")[:300]
        conversation["handoff_paused"] = True
        conversation["stage_before_handoff"] = prior_stage
        conversation["stage"] = "X"
        conversation["messages"].append({
            "role": "system", "content": "Human handoff recommended: " + conversation["last_handoff_reason"], "at": int(time.time())
        })
    elif reply:
        reply = re.sub(r"\[(?:CAL|calendar|VSL|proof)(?:\s*[^\]]*)?\]", "", reply, flags=re.I)
        reply = re.sub(r"\b(?:calendar\s*:\s*calendar|here is my calendar:\s*calendar)\b", "", reply, flags=re.I).strip()
        reaction = str(result.get("reaction") or "").strip()
        if reaction in ("👍", "❤️", "😂"):
            target = next((m for m in reversed(conversation["messages"]) if m.get("role") == "user"), None)
            if target is not None:
                target["reaction"] = reaction
        quote = str(result.get("reply_quote") or "").strip()
        if quote and not any(
            item.get("role") == "user" and quote in str(item.get("content", ""))
            for item in conversation["messages"]
        ):
            quote = ""
        for bubble in [part.strip() for part in reply.split("|||") if part.strip()]:
            conversation["messages"].append({"role": "assistant", "content": bubble, "at": int(time.time()), "reply_quote": quote or None})
            quote = ""  # quote belongs on the first bubble only

    assets = result.get("assets", [])
    if decision == "reply" and isinstance(assets, list):
        attached = set()
        prior_media = {
            str((item.get("media") or {}).get("kind", "")).lower()
            for item in conversation["messages"] if item.get("media")
        }
        prior_outbound = " ".join(
            str(item.get("content", "")) for item in conversation["messages"]
            if item.get("role") == "assistant"
        ).lower()
        latest_inbound = next((str(item.get("content", "")).lower()
                               for item in reversed(conversation["messages"])
                               if item.get("role") == "user"), "")
        for label in assets:
            kind = mock_media_kind(label)
            if kind == "vsl" and ("vsl" in prior_media or "service explainer video" in prior_outbound):
                continue
            if kind == "proof" and ("proof" in prior_media or "drive.google.com/drive/folders/" in prior_outbound) and not any(word in latest_inbound for word in ("proof", "results", "testimonial")):
                continue
            if kind == "calendar" and ("calendar" in prior_media or "calendly.com/" in prior_outbound) and not any(word in latest_inbound for word in ("reschedule", "calendar", "link", "book", "time")):
                continue
            if kind and kind not in attached:
                attach_mock_media(conversation, kind)
                attached.add(kind)
        if "vsl" in attached and conversation["stage"] == "A":
            conversation["stage"] = "B"
        if "calendar" in attached and conversation["stage"] in ("A", "B"):
            conversation["stage"] = "C"

    conversation["last_result"] = {
        "decision": decision,
        "usage": usage,
        "routing": result.get("routing", {}),
    }
    if result.get("follow_up"):
        follow_up = result.get("follow_up")
        if isinstance(follow_up, dict):
            conversation["follow_up"] = {
                "when": str(follow_up.get("when", ""))[:160],
                "date": follow_up.get("date") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(follow_up.get("date", ""))) else None,
                "time": follow_up.get("time") if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(follow_up.get("time", ""))) else None,
                "status": "manual pending",
            }
    save_state(cid)
    return jsonify({
        "conversation": public_conversation(cid, conversation),
        "result": conversation["last_result"],
        "usage": usage,
    })


@app.post("/api/conversations/<cid>/event")
def add_event(cid):
    """Local-only event controls for practicing booking/no-show replies."""
    conversation = CONVERSATIONS.get(cid)
    if not conversation:
        return jsonify({"error": "Conversation not found."}), 404
    data = request.get_json(silent=True) or {}
    event = str(data.get("event", ""))
    if event == "refusal":
        conversation["closed"] = True
        conversation["stage"] = "X"
        message = "Prospect declined. Outbound replies are paused for this chat."
    elif event == "booked":
        conversation["stage"] = "D"
        conversation["booking_status"] = "practice_confirmed"
        message = "Practice event: marked booked (no calendar API was called)."
    elif event == "no_show":
        conversation["stage"] = "E"
        conversation["booking_status"] = "no_show_reported"
        message = "Practice event: marked no-show (no call provider was checked)."
    elif event == "reopen":
        conversation["closed"] = False
        conversation["handoff_paused"] = False
        conversation["stage"] = "A"
        conversation["messages"] = []
        conversation["booking_status"] = "unknown"
        conversation["durable_memory"] = {"prospect_timezone": None}
        message = "Practice event: conversation reopened for a new scenario."
    elif event == "resolve_handoff":
        if not conversation.get("handoff_paused"):
            return jsonify({"error": "There is no human handoff to resolve."}), 409
        conversation["handoff_paused"] = False
        conversation["stage"] = conversation.get("stage_before_handoff", "A")
        if conversation["stage"] == "X":
            conversation["stage"] = "A"
        message = "Human handoff manually resolved in this practice chat. Confirm the approved facts/safety decision before resuming."
    elif event in ("vsl", "proof", "calendar"):
        attach_mock_media(conversation, event)
        if event == "vsl" and conversation["stage"] == "A":
            conversation["stage"] = "B"
        message = f"Practice asset added: {MOCK_MEDIA[event]['title']}. Mock only; nothing was sent externally."
    elif event == "gap_1d":
        message = "Practice timing: one day passed since the last message. Continue only if a new prospect message or explicit follow-up action is provided."
    elif event == "vsl_followup":
        if conversation["closed"] or conversation["stage"] != "B":
            return jsonify({"error": "B1 is only available while the prospect is still silent in stage B."}), 409
        vsl_index = next((i for i in range(len(conversation["messages"]) - 1, -1, -1)
                          if conversation["messages"][i].get("media", {}).get("kind") == "vsl"), None)
        if vsl_index is None:
            return jsonify({"error": "Send the B0 VSL before practicing its follow-up."}), 409
        later_messages = conversation["messages"][vsl_index + 1:]
        if any(m.get("role") == "user" for m in later_messages):
            return jsonify({"error": "The prospect has replied to the VSL; B1 is only for silence."}), 409
        if not any(m.get("role") == "system" and "one day passed" in m.get("content", "")
                   for m in later_messages):
            return jsonify({"error": "Simulate the follow-up delay first."}), 409
        if any(m.get("role") == "assistant" and "thoughts on that video" in m.get("content", "").lower()
               for m in later_messages):
            return jsonify({"error": "The B1 video follow-up was already used in this silence window."}), 409
        conversation["messages"].append({"role": "assistant", "content": "Thoughts on that video?", "at": int(time.time()), "beat_id": "B1"})
        message = "Practice B1 drafted: short VSL follow-up after a day of silence."
    elif event == "followup":
        if conversation["closed"]:
            return jsonify({"error": "This conversation is closed; no follow-up can be drafted."}), 409
        beat = str(data.get("beat", ""))
        messages = conversation["messages"]
        latest_outbound = next((i for i in range(len(messages) - 1, -1, -1)
                                if messages[i].get("role") == "assistant"), None)
        if latest_outbound is None:
            return jsonify({"error": "There is no setter message to follow up on."}), 409
        tail = messages[latest_outbound + 1:]
        if any(m.get("role") == "user" for m in tail):
            return jsonify({"error": "The prospect has replied; the silence follow-up is canceled."}), 409
        if not any(m.get("role") == "system" and "one day passed" in str(m.get("content", "")) for m in tail):
            return jsonify({"error": "Simulate the follow-up delay first."}), 409

        sent_beats = {m.get("beat_id") for m in messages if m.get("beat_id")}
        text, media_kind = "", None
        if beat == "A1":
            if conversation["stage"] != "A" or "A1" in sent_beats:
                return jsonify({"error": "A1 is not the next eligible beat."}), 409
            text = f"Hey {conversation['name']}, is the above cool with you? :)"
        elif beat == "A2":
            if conversation["stage"] != "A" or "A1" not in sent_beats or "A2" in sent_beats:
                return jsonify({"error": "A2 is not the next eligible beat."}), 409
            if conversation.get("platform") != "facebook":
                return jsonify({"error": "The guide permits A2 only on Facebook; skip it on Instagram/LinkedIn unless a manager approves."}), 409
            text = "Looking fly! Btw check your inbox when you've got a moment 🙂"
        elif beat == "B_NEXT":
            if conversation["stage"] != "B":
                return jsonify({"error": "B follow-ups are only available in stage B."}), 409
            if not any(m.get("media", {}).get("kind") == "vsl" for m in messages):
                return jsonify({"error": "Send B0 and its VSL before the B follow-up sequence."}), 409
            b_sent = [int(b[1:]) for b in sent_beats if isinstance(b, str) and b.startswith("B") and b[1:].isdigit()]
            next_num = max(b_sent, default=0) + 1
            if next_num > 8:
                return jsonify({"error": "The B1–B8 follow-up sequence is complete."}), 409
            beat = f"B{next_num}"
            configs = {
                "B1": ("Thoughts on that video?", None),
                "B2": ("Was it that terrible? 😉", None),
                "B3": ("Check out this sample of results our clients have gotten", "proof"),
                "B4": ("Still alive?", "meme_cat"),
                "B5": ("We're first-movers on this stuff... I advise checking this out before the rest of the world catches up 😉", "meme_first_mover"),
                "B6": ("The science is in...", "meme_science"),
                "B7": ("This is an actual photo depiction of you leaving me hanging lol", "meme_ghost"),
                "B8": ("Want me to close this conversation out?", None),
            }
            text, media_kind = configs[beat]
        else:
            return jsonify({"error": "Unknown follow-up beat."}), 400

        conversation["messages"].append({"role": "assistant", "content": text, "at": int(time.time()), "beat_id": beat})
        if media_kind:
            attach_mock_media(conversation, media_kind)
            conversation["messages"][-1]["beat_id"] = beat
        message = f"Practice follow-up {beat} drafted after silence. Any new lead reply cancels the next follow-up."
    else:
        return jsonify({"error": "Unknown practice event."}), 400
    conversation["messages"].append({"role": "system", "content": message, "at": int(time.time())})
    save_state(cid)
    return jsonify(public_conversation(cid, conversation))


@app.delete("/api/conversations/<cid>")
def delete_conversation(cid):
    if cid not in CONVERSATIONS:
        return jsonify({"error": "Conversation not found."}), 404
    del CONVERSATIONS[cid]
    delete_persisted_state(cid)
    return jsonify({"ok": True})


if not ON_VERCEL:
    load_state()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5001"))
    print(f"Setter Chat Lab at http://127.0.0.1:{port} | {GROQ_MODEL} | Groq keys configured: {len(GROQ_API_KEYS)}")
    print(f"Stage A prompt ~{estimate_tokens(prompts.single_pass_prompt('A'))} tokens | "
          f"history window ~{MAX_HISTORY_TOKENS} tokens | max reply {MAX_COMPLETION_TOKENS}")
    if GROQ_MODEL in CACHING_MODELS:
        print("Prompt caching: capable model with a stable prefix (check cached_tokens in replies; "
              "it did not activate on the current free-tier org).")
    else:
        print("Prompt caching: not available on this model; full conversation is stored and stage context is selected per turn.")
    if len(GROQ_API_KEYS) > 1:
        print(f"Multiple Groq accounts configured; 429 failover is {'enabled' if GROQ_ROTATE_ON_429 else 'deferred to the queued retry'}.")
    if _env_flag("IG_AUTOREPLY_ENABLED"):
        start_instagram_worker()
        print("Instagram auto-reply worker enabled. Keep this single process and use a public HTTPS webhook endpoint.")
    else:
        print("Instagram auto-reply disabled; verified webhooks are queued only.")
    start_followup_scheduler()
    app.run(host="127.0.0.1", port=port, debug=False)

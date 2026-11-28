"""FastAPI/Uvicorn entrypoint for the Instagram setter.

The live Instagram webhook is ASGI-native. The existing practice chat UI is
mounted through WSGI as a compatibility layer while its routes are migrated.
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.middleware.wsgi import WSGIMiddleware

import server as legacy
from integrations.observability import event_fingerprint, log_event
from integrations.webhook_events import normalize_events, verify_signature


@asynccontextmanager
async def lifespan(_: FastAPI):
    legacy.load_state()
    legacy.start_followup_scheduler()
    auto_reply = legacy._env_flag("IG_AUTOREPLY_ENABLED")
    if auto_reply:
        legacy.start_instagram_worker()
    log_event(legacy.app.logger, 20, "asgi_startup_ready",
              auto_reply_enabled=auto_reply,
              worker_alive=bool(legacy.IG_WORKER_THREAD and legacy.IG_WORKER_THREAD.is_alive()),
              queue=legacy.instagram_inbox().counts(), pid=legacy.os.getpid())
    yield


app = FastAPI(
    title="Instagram Setter",
    description="FastAPI webhook and OAuth service with the practice chat UI retained during migration.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {"status": "ok", "framework": "fastapi", "auto_reply_enabled": legacy._env_flag("IG_AUTOREPLY_ENABLED")}


@app.get("/webhooks/instagram")
async def verify_instagram_webhook(request: Request):
    verify_token = legacy.os.environ.get("IG_WEBHOOK_VERIFY_TOKEN", "")
    if not verify_token:
        return JSONResponse({"error": "Instagram webhook verification is not configured."}, status_code=503)
    mode = request.query_params.get("hub.mode", "")
    token = request.query_params.get("hub.verify_token", "")
    challenge = request.query_params.get("hub.challenge", "")
    if mode == "subscribe" and legacy.hmac.compare_digest(token, verify_token) and challenge:
        return PlainTextResponse(challenge)
    return JSONResponse({"error": "Webhook verification failed."}, status_code=403)


@app.post("/webhooks/instagram")
async def receive_instagram_webhook(request: Request):
    raw_body = await request.body()
    app_secret = legacy.os.environ.get("IG_APP_SECRET", "")
    signature = request.headers.get("X-Hub-Signature-256")
    if not verify_signature(raw_body, signature, app_secret):
        legacy.app.logger.warning("Rejected Instagram webhook: missing/invalid signature or app secret")
        return JSONResponse({"error": "Invalid webhook signature."}, status_code=403)
    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError):
        return JSONResponse({"error": "Malformed webhook JSON."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Webhook JSON must be an object."}, status_code=400)

    events = normalize_events(payload)
    if not events:
        log_event(legacy.app.logger, 20, "webhook_accepted", events=0, queued=0, duplicates=0)
        return {"status": "received", "queued": 0, "duplicates": 0}
    inbox = legacy.instagram_inbox()
    # Persist every inbound to the conversation store before AI/queue work. The
    # Unibox must retain and show a DM even if Groq is slow, rate-limited, or off.
    queued = 0
    inbound_count = 0
    outbound_saved = 0
    conversation_ids = []
    queued_event_ids = []
    for event in events:
        cid, conversation = legacy._conversation_for_instagram_event(event, inbox)
        conversation_ids.append(cid)
        stamp = float(event.get("timestamp") or 0)
        if stamp > 10_000_000_000:
            stamp /= 1000
        if stamp <= 0:
            stamp = time.time()
        conversation["instagram_account_id"] = event.get("account_id", "")
        if event.get("direction") == "out":
            if legacy._append_outbound_echo(conversation, event, stamp):
                outbound_saved += 1
        else:
            inbound_count += 1
            if conversation.get("closed"):
                conversation["closed"] = False
                prior_stage = conversation.get("stage_before_stop", "A")
                conversation["stage"] = prior_stage if prior_stage in {"A", "B", "C", "D", "E"} else "A"
                conversation["stage_before_stop"] = None
                conversation["messages"].append({
                    "role": "system",
                    "content": "New prospect-initiated message reopened the thread after an earlier refusal. Treat this as fresh context; do not resume the old pitch.",
                    "at": int(stamp),
                })
            legacy._append_inbound_event(conversation, event, stamp)
            conversation["unread"] = True
            conversation["last_inbound_at"] = max(int(conversation.get("last_inbound_at") or 0), int(stamp))
        legacy.save_state(cid)
        if event.get("direction") != "out":
            if inbox.enqueue(event):
                queued += 1
                queued_event_ids.append(event_fingerprint(event["message_id"]))
    worker_ready = False
    if legacy._env_flag("IG_AUTOREPLY_ENABLED"):
        try:
            legacy.start_instagram_worker()
            worker_ready = bool(legacy.IG_WORKER_THREAD and legacy.IG_WORKER_THREAD.is_alive())
        except RuntimeError as exc:
            legacy.app.logger.error("Auto-reply worker unavailable; inbound remains saved in Unibox (%s)", type(exc).__name__)
    log_event(legacy.app.logger, 20, "webhook_queue_state",
              inbound=inbound_count, newly_queued=queued, event_ids=queued_event_ids,
              conversation_ids=conversation_ids,
              auto_reply_enabled=legacy._env_flag("IG_AUTOREPLY_ENABLED"),
              worker_alive=bool(legacy.IG_WORKER_THREAD and legacy.IG_WORKER_THREAD.is_alive()),
              queue=inbox.counts())
    if legacy._env_flag("IG_AUTOREPLY_ENABLED") and not worker_ready:
        legacy.app.logger.error("Webhook saved inbound messages, but the Instagram reply worker is not alive")
    log_event(
        legacy.app.logger, 20, "webhook_accepted",
        events=len(events), inbound=inbound_count, outbound_echoes=outbound_saved,
        queued=queued, duplicates=inbound_count - queued,
        event_ids=[event_fingerprint(event["message_id"]) for event in events],
        auto_reply=worker_ready,
    )
    return {
        "status": "received",
        "queued": queued,
        "outbound_echoes_saved": outbound_saved,
        "duplicates": inbound_count - queued,
        "processing": "queued" if worker_ready else "saved_to_unibox",
    }


# Keep the familiar dark practice UI and its existing endpoints available.
app.mount("/", WSGIMiddleware(legacy.app))

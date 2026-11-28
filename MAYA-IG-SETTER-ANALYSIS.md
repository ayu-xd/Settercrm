# Maya AI vs. the Setter Chat Lab: Instagram agent migration notes

**Purpose:** preserve the current, transcript-grounded setter as an isolated copy and document what can be reused from `Maya-ai-main` to turn it into an Instagram DM agent.

**Audit basis:** source-code review of both repositories plus Meta's official Instagram Messaging documentation checked on 26 November 2026. This is not a claim that Maya's integration is currently deployed or authenticated; source code shows intended implementation, not production credentials or live behavior.

**Which setter was duplicated:** this folder is based on the newest `stage-router-ui` experiment (the two-pass router + stage-specific writer, with deterministic shortcuts), not the older one-call `test-rig`. The original `test-rig` remains the useful one-call cost/fidelity baseline.

## Executive read

The Setter Chat Lab is the better conversation brain for this business. It has the setter guide, transcript-derived stage rules, and explicit guardrails around what Karl can claim. The stable `test-rig` sends one prompt call per turn with the full thread. The newer `stage-router-ui` supplied the UI and stage prompt pack, but this duplicate now uses one stage department call over the complete thread. The separate classifier pass was removed based on the cost/context findings. The duplicate defaults to practice/receive-only, with an opt-in single-process worker that can call the setter and Meta adapter when configured. The local practice UI still uses mock media/calendar actions.

Maya is useful as a reference for the surrounding plumbing: receive a Meta webhook, normalize the event, persist it, mark the message seen, show typing, call the model, send one or more messages, and store the result. It should not be copied wholesale. It is a different med-spa product, and several transport, reliability, security, and booking details in its implementation need correction before reuse.

The practical design is **one setter brain plus deterministic application state and explicit tools**. Keep the tested prompt as the conversation policy. Let code own message deduplication, stage/asset ledger, response-window checks, human handoff, media delivery, calendar availability/booking, and outbound delivery status. A separate model classifier on every inbound is not required: use the message event and persisted state first, and ask the model for one structured next-turn decision only when language interpretation is needed.

## What each project actually does

| Concern | Current Setter Chat Lab (`test-rig`) | Maya AI (`Maya-ai-main`) |
|---|---|---|
| Input | Prospect text typed into local dark chat UI | Meta POST webhook, currently normalized as one text message |
| Conversation logic | `prompts.py`, full chronological messages + timestamp/media markers | Med-spa unified prompt/workers, user fields, last five messages and summary |
| Model | `test-rig`: OpenAI-compatible Groq HTTP API, one response call (with error/format retry behavior). `stage-router-ui` source: two passes. This duplicate: one stage-specific writer pass; code selects the saved stage and applies approved templates after model selection. | LLM abstraction with provider fallback; classifier/unified agent/workers in different routes |
| Tools | Mock VSL/proof/calendar assets; no external action | Google Calendar, RAG, email/Airtable modules exist; actual integration varies by code path |
| Delivery | Browser displays mock assets; optional live worker dispatches through the new Meta adapter | `InstagramClient` sends text/video and sender actions |
| Persistence | Local state file or optional Postgres | SQLAlchemy conversation/user/webhook records |
| Live Meta | Optional worker handles queued inbound; production needs a public webhook host and shared durable queue | Code exists, but must be validated against the chosen login path and current Meta app setup |

Key references: the original `test-rig/server.py` and the one-pass duplicate both serialize the complete chronological history. The duplicate selects a stage department from saved state and combines that prompt with shared rules and the objection overlay in one call. Prompt edits reload without restarting. The stage prompt pack remains the setter-specific conversation policy.

## Maya's message path, traced through code

1. **Webhook receives the POST.** `app/api/webhooks.py` reads the raw request, logs it, checks `X-Hub-Signature-256`, parses the body, and queues work with FastAPI `BackgroundTasks`.
2. **Normalizer extracts a message.** `app/core/normalizer.py` currently takes `entry[0].messaging[0]`, assumes a text field, and drops echoes. It does not iterate through all entries/events in a batch or retain media-only input.
3. **Dedup and rate limiting.** A process-local dictionary tracks message IDs for 60 seconds; a user limiter is called before work proceeds.
4. **Persistence/context.** It records the inbound, loads a user record and five recent conversation rows, and passes the current message/state to a unified or legacy route.
5. **Seen and typing.** It calls `mark_seen`, waits one second, and enables typing. Near the send, it toggles typing again and sends the formatted reply.
6. **Model/workers.** The older path classifies then routes to workers. The unified agent dynamically loads RAG/calendar context based on keyword/intent checks, generates a response, then validates it.
7. **Outbound and logging.** It writes the assistant text/tool metadata and marks the webhook processed; on exceptions it tries to turn typing off and send a generic fallback.
8. **Calendar.** `app/tools/calendar.py` checks free/busy events and inserts a Google event. Its current code explicitly does not attach the attendee, despite accepting `attendee_email`; it also appends `Z` to ISO timestamps, which can be wrong for already timezone-aware values.

## Important things to learn from Maya—and things not to copy

### Useful patterns

- Treat the webhook as an event adapter, separate from conversation policy.
- Persist inbound and outbound turns with provider message IDs and timestamps.
- Use a stable conversation/user record for stage, booking state, and handoff state.
- Send `mark_seen` promptly, then `typing_on` while doing real work, then reliably stop typing after dispatch.
- Separate the Meta transport client from the agent prompt so the same setter can run in practice mode and live mode.
- Make tool actions explicit and record their inputs/results. Calendar access should be a tool, not a sentence the model can pretend it completed.

### Applied to this duplicate

- Replaced the duplicate's two-pass router/writer request with one stage-specific writer call over the complete history. The objection overlay is supplied in that call; deterministic application state and selected approved scripts stay in code.
- Copied the prompt pack inside the duplicate and removed the stale router prompt/spec from its runtime pack. The shared rules now explicitly describe one model call; the facts register is included in that call, with the user-selected B0 wording and supplied proof/results links recorded as scoped exceptions.
- Added `integrations/meta_instagram.py`: explicit Instagram Login vs Page-linked configuration, path-matched host/token style, checked HTTP errors, text/media sending, and separate sender-action requests. It requires a successful provider `message_id` before reporting delivery.
- Added `integrations/webhook_events.py`: raw-body HMAC verification and batch-safe iteration over all inbound message events. Echoes are ignored; media-only inbound is marked with its attachment types. Signed/CDN URLs are not persisted.
- Added `integrations/webhook_store.py`: SQLite inbox/outbox ledger with unique inbound message IDs, atomic local claims, and send status. It is a local single-process development primitive, not a production multi-instance queue.
- Added `/webhooks/instagram` for Meta challenge verification and signed event ingestion, plus `/api/integrations/instagram/status` with no credential disclosure.
- Corrected the copied `.env.example` to wait on Groq 429s rather than rotating across accounts. Original folders were not modified.
- Live dispatch defaults off. With `IG_AUTOREPLY_ENABLED=1` and all required credentials/A0/media settings, a local worker can draft and send within its conservative 24-hour gate. The local server still binds to loopback, so an external HTTPS tunnel or deployment is needed for Meta to reach it; SQLite/in-process state are not production multi-instance infrastructure.

### Verified implementation risks in Maya

- **Webhook event loss:** the normalizer only reads the first entry and first messaging item; non-text messages can fail because `message.text` is required. Instagram DMs can contain video/audio/attachments, story replies, quick replies, reactions, edits, postbacks, and read events.
- **Weak dedupe:** the 60-second dictionary disappears on restart and is not shared by workers/instances. Use a database uniqueness constraint on Meta message ID and persist processing status.
- **Non-durable background work:** FastAPI `BackgroundTasks` is not a durable queue. A restart after acknowledging the webhook can lose processing. Commit a verified event to a durable inbox/outbox before returning success, then run a worker with retry/backoff.
- **Secret/PII exposure:** the signature verifier logs both the received and expected HMAC signature. The API client logs response bodies, recipient IDs, and message/video URLs. Raw webhook logging also stores the signature. Keep secrets out of logs and minimize/expire raw message payloads.
- **HTTP handling:** `_request` returns parsed response data even on HTTP errors and does not raise/return an explicit typed failure, so callers can treat a failed send as success. Check status, parse Graph error codes, and persist send outcome before logging delivery as complete.
- **URL/auth ambiguity:** Maya uses `https://graph.instagram.com/v24.0/me/messages` and `instagram_access_token`. That can be correct for **Instagram Login**, whose current docs use `graph.instagram.com` and an Instagram User token. However, the same code resembles the Page-linked Messenger API transport, which uses a Page ID/Page access token and `graph.facebook.com`. Choose one auth route and its matching scopes/token/recipient IDs; do not combine recipes. The configured endpoint version is also behind the current docs' v27 examples.
- **Unified tool-call illusion:** `SafeUnifiedMayaAgent.execute()` returns `needs_tools=False` and `tool_calls=[]` in its shown success/fallback responses. Dynamic context can read availability, but that is not equivalent to executing a confirmed booking transaction. The legacy worker route does run more specialized steps. A model saying “booked” must never be treated as proof a calendar event was created.
- **Multi-intent truncation:** the webhook path composes multiple worker responses, then deliberately sends only the first response when there is more than one. Questions/booking intents can therefore be dropped.
- **Unsafe SQL construction:** some webhook status updates use f-string SQL with hand-escaped user content. Use parameterized SQL/ORM operations.
- **Calendar side effects:** service-account events currently omit attendees; timezone handling should use aware datetimes and explicit IANA zones. Calendar writes need idempotency/booking keys and a success response before the agent confirms.
- **Prompt/state mismatch:** Maya's med-spa prompt and stages do not represent Karl's A0→B0/VSL→C0/calendar→D/booked sequence. Reuse the transport concepts, not its business prompt, product facts, stages, or worker scripts.

## Meta API path: what is supported now

Meta has two distinct ways to connect Instagram messaging. Select one at the start of implementation and make the choice visible in configuration.

### Path 1: Instagram Login

Use this when the connected Instagram professional account should not require a linked Facebook Page. Current docs use `graph.instagram.com`, an Instagram User access token, account-scoped Instagram ID in `/<IG_ID>/messages` (or `/me/messages`), and permissions `instagram_business_basic` plus `instagram_business_manage_messages`. The documented API supports text, links, audio, images, videos, files/PDF, reactions, stickers, and replies to a specific message. Audio formats include AAC/M4A/WAV/MP4 (up to 25 MB); videos include MP4/OGG/AVI/MOV/WEBM (up to 25 MB). See [Instagram Login send messages](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/messaging-api).

### Path 2: Facebook Login / Page-linked Messenger API for Instagram

Use this when the IG professional account is connected to a Facebook Page and the integration will use Page access tokens. The current getting-started guide lists `instagram_basic`, `instagram_manage_messages`, and `pages_manage_metadata` permissions, and the send guide requires a Page ID, Page access token, and Instagram-scoped recipient ID. See [Meta's setup guide](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/get-started) and [Instagram Send API](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/features/send-message).

### Typing and seen indicators

Both are supported as sender actions. Send `mark_seen` when the inbound is received; send `typing_on` while the agent is genuinely working; send `typing_off` when the response is ready or on every error/finally path. Each action must be its own request with only `recipient` and `sender_action`. Meta cautions against unnatural typing delays. See [Sender Actions](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/features/sender-actions).

### Conversation policy and important boundaries

- The person must message the professional account first before the app can send messages in a conversation. This fits the current flow: Karl manually sends the A0 voice/video opener, and the automation begins only after the prospect replies. Do not build cold-DM initiation into this API agent. The official Instagram Login docs explicitly say the conversation begins when the Instagram user sends a message.
- The normal messaging window is 24 hours after most initiating actions. As of Meta's 28 September 2026 update, Click-to-Instagram-Direct ad conversations may have a window up to 7 days from the first post-click message. Human Agent is a separate human-response exception, not an AI follow-up loophole. That means long-gap guide follow-ups need a policy/window check and a supported opt-in route; do not blindly schedule every transcript follow-up through Send API. See [current messaging window rules](https://developers.facebook.com/documentation/business-messaging/messenger-platform/send-messages#standard-messaging-window) and [Instagram Messaging changelog](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/changelog).
- API reply actions can move message requests to General; the API does not expose all the same inbox-folder behavior as the Instagram app. The API's `mark_seen` is a sender action, but Meta also documents that webhooks/API deliveries are not considered read in the Instagram inbox until a reply is sent. Don't promise exact synchronization with every native inbox UI.
- Automated-experience disclosure may be required by applicable law; Meta specifically highlights California and Germany and recommends disclosure as good practice. Include a human handoff path. Review legal/compliance rules for the markets you target.
- Current docs list rate limits separately: text/link/reaction/sticker sends and audio/video sends are metered differently. Add provider rate handling and queueing; do not transplant Groq's token limiter as an Instagram API limiter.

## Proposed production architecture

```text
Instagram professional account
  └─ Meta webhook (signature-verified raw bytes)
       └─ Durable inbox: persist + unique event/message ID
            └─ Worker: normalize every event; ignore echoes/read events safely
                 ├─ update thread/asset ledger + 24h deadline + handoff state
                 ├─ mark_seen; typing_on
                 ├─ one Groq call using setter prompt + full recent thread + durable summary
                 ├─ deterministic tool runner (media / proof / booking / handoff)
                 ├─ persist exact outbound message(s) in outbox
                 └─ send via selected Meta adapter; verify response; typing_off
```

### Responsibilities by layer

1. **Meta adapter:** token refresh/health, webhook verification, batch iteration, attachment retrieval/normalization, sender actions, text/media send, retries that respect idempotency, and Graph error mapping. Maintain distinct `InstagramLoginAdapter` and `PageMessengerInstagramAdapter` only if both are genuinely needed.
2. **Conversation store:** full ordered turns (inbound/outbound/media), Meta message IDs, timestamp, sender, asset ledger, stage, user timezone, follow-up due date, booking ID, 24-hour response-window expiry, current human owner, and delivery status.
3. **Setter brain:** use the existing tested setter-specific prompts. Give it actual thread history and structured state, and request one response plus explicit intent/tool proposals. The prompt can propose; only application code authorizes and executes side effects.
4. **Tool executor:** narrow allowlist: send configured VSL/proof link, generate calendar link, check availability, create/cancel/reschedule booking, schedule a manual follow-up job, human handoff. Verify tool result before writing “sent,” “booked,” or “reminded.”
5. **Outbox/scheduler:** persist before send; enforce event uniqueness, retry transient errors, avoid duplicate bubbles/assets on retries, and re-check messaging window when a delayed follow-up fires. A scheduled job should become a human task if the API policy window is closed.
6. **Human inbox:** allow a human to take over, pause automation, see full thread/tool/send status, and resume intentionally. This also satisfies the escalation need in Meta's automated experience docs.
7. **Observability:** correlate inbound message ID → model call → tool calls → each outbound message ID. Log timings, token counts, status/error codes, and redacted identifiers; never log access tokens, signatures, full private raw payloads, or signed media URLs.

## Remaining work before production

1. Validate one-call conversation quality and token usage against the original `test-rig` on the same transcript scenarios. The current copy keeps full history, so token usage can still grow with long threads.
2. Choose one Meta login path and finish the app-side setup: professional account, access level/review, scopes, connected-tools setting, webhook fields, token lifecycle, and a public HTTPS callback.
3. Replace the local SQLite/in-process worker with a managed durable queue and shared conversation store. Add lease recovery, bounded retries, retention, and an operator inbox before scaling beyond one process.
4. Complete event coverage for edits/deletes, postbacks, reactions, read events, referral/ad metadata, and voice/video inbound understanding. The current normalizer preserves attachment types but does not interpret the media.
5. Configure and verify real VSL/proof assets. Test the send response and actual Instagram UI presentation; video/audio attachment support does not guarantee a native voice-note presentation.
6. Add booking-provider integration. Today the worker can send a configured calendar URL, but it cannot verify a booked/cancelled slot, create an appointment, send an invitation, or schedule follow-ups.
7. Add handoff operations and enforce messaging policy from stored event provenance. The worker currently uses a conservative 24-hour cutoff and does not use the special ad window; human review is required for older queued messages.
8. Run replay, duplicate, timeout, stale-token, missing-asset, partial-send, refusal/reopen, and booking confirmation scenarios before enabling automated sends.

## Bottom line

Maya demonstrates the broad shape of a real DM agent, but its code is not a production-ready integration template. The newer setter should supply the language and guide logic; Maya supplies a starting point for the event/send/calendar boundary. The safest efficient conversion is not “make the prompt do everything.” It is: **one model turn for language + code-owned state + real, verified tools + durable message delivery**.

## Main code locations reviewed

- Current one-call baseline: `setter-harness/test-rig/server.py`, `prompts.py`, `README.md`
- Isolated one-call Instagram setter: `setter-harness/instagram-setter-agent/server.py`, `prompts.py`, stage prompts in the duplicate's isolated `stage-prompt-pack/`
- Instagram transport, event normalization, and store: `setter-harness/instagram-setter-agent/integrations/`
- Maya transport: `Maya-ai-main/app/clients/instagram.py`
- Maya webhook path: `Maya-ai-main/app/api/webhooks.py`
- Maya parser/schemas: `Maya-ai-main/app/core/normalizer.py`, `Maya-ai-main/app/models/schemas.py`
- Maya agent/workers: `Maya-ai-main/app/workers/unified_maya.py`, `Maya-ai-main/app/clients/llm.py`
- Maya calendar: `Maya-ai-main/app/tools/calendar.py`


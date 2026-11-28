# Instagram Setter Agent — isolated stage-prompt copy

This is an isolated copy of the latest setter prompts and dark practice chat UI, adapted to a single-call department writer plus optional Instagram transport. The default mode is **practice/receive-only**. The copy includes a Meta send client and signed webhook receiver, and can run a single-process local auto-reply worker only when explicitly enabled with `IG_AUTOREPLY_ENABLED=1` and all required settings. Do not enable it until account permissions, asset URLs, the manual A0 transcript, public webhook, and policy setup are verified.

The isolated stage prompt pack in `./stage-prompt-pack/` is read at runtime. The original `test-rig`, `stage-router-ui`, and root prompt pack are left untouched. No `.env`, API keys, `state.json`, virtual environment, cache, or Git history was copied. Create `.env` from `.env.example` and add only your authorized credentials. New Meta apps should use `IG_LOGIN_TYPE=unified_login`.

## Start

The app now runs under **FastAPI + Uvicorn**. The Instagram webhook and health endpoint are native FastAPI routes. The existing practice chat and OAuth pages are still served through a small Flask WSGI compatibility mount while those older routes are migrated; this lets the live webhook use ASGI without rewriting the entire proven UI at once. Ngrok is independent of the framework and continues to forward HTTPS traffic to port 5003.

Create a project-local virtual environment and install the dependencies once:

```bash
./setup-venv.sh
```

Then run from this directory:

```bash
./run.sh
```

Open <http://127.0.0.1:5003/>. Set `PORT` to change the local port.
The local launcher uses Uvicorn auto-reload for Python and `.env` edits. Prompt-pack files are read from disk as each turn is drafted. Set `UVICORN_RELOAD=0` only when you need a stable process for debugging.

## Shared login for you and your client

The app uses one shared company inbox with separate Supabase Auth accounts. There is no public signup page. Create/invite both people under **Supabase Dashboard → Authentication → Users**, then run `python3 configure_access.py` to allowlist those emails and mark your account as owner. The owner can reset chats, edit prompts, and connect Instagram. The client account can use the shared inbox and reply to messages.

The local `.env` includes the project Auth URL and publishable key. The app verifies each Supabase Auth session server-side and uses HTTP-only cookies; it does not store the password or expose the access token to page JavaScript. Set the same Auth URL/key, allowlist, owner email, `POSTGRES_URL`, and existing Meta/Groq settings in the deployment environment. Vercel forces secure cookies. Other HTTPS hosts should set `AUTH_COOKIE_SECURE=1` and `APP_BASE_URL` to the public origin. Use the same exact callback URL for Meta OAuth.

Open `/login` to sign in. Sign out is available from the inbox, tasks, prompts, dashboard, and practice chat. Requests without a valid invited account are denied across the UI and API.

The pipeline dashboard is at <http://127.0.0.1:5003/dashboard.html> and is linked from the chat inbox. It groups saved conversations into Initiated, Engaged, Calendly, Booked, No-show, and Showed columns, with quick moves and drag-and-drop. “Showed” is stored as a booking outcome while the model stage stays D (Booked); this keeps the setter prompt routing on its existing A–E departments. Closed or human-paused threads appear in the attention strip and open in the inbox for review. Dashboard totals come from the current conversation store and local token ledger.

After installing ngrok and adding your ngrok authtoken, `./run-public.sh` starts the local server and exposes port 5003. Copy the HTTPS hostname it prints; the Meta redirect URL is that hostname plus `/auth/instagram/callback`.

## How this agent currently drafts

1. Code selects the current stage department from saved state; this is a hint, and the prompt tells the model to reconcile it with the actual thread and sent-asset events.
2. One model call reads A0, compact current state, recent chronological context, and known asset events, then returns the next decision/reply. The full raw thread remains stored; the prompt history window is capped to control cost and latency.
3. B0, proof, and booked-results replies use approved fixed wording when selected. C0 keeps the model's context-aware reply; code adds the calendar asset if it has not already been sent. This avoids a separate classifier call and prevents a classifier from disagreeing with the writer.
4. Tool-like actions in the practice UI remain practice-only. Meta webhook events are signature-checked, normalized, persisted with message-ID dedupe, and passed to a single-process worker only when explicitly enabled. The Unibox follow-up queue creates review tasks hourly in Asia/Kolkata; it never sends from its scheduler. An approved task sends only after a fresh 24-hour-window check.

### Inbound bursts and retained memory

The live worker waits for a short quiet period per sender before drafting (`IG_BURST_QUIET_SECONDS`, default 1.2 seconds; hard-capped by `IG_BURST_MAX_SECONDS`, default 3 seconds). It combines up to `IG_BURST_MAX_MESSAGES` (default 20) rapid messages into one Groq request and one setter response. The transcript still stores every inbound as an individual message with its provider timestamp, ID, and attachment metadata; the model gets those raw entries plus a compact combined-burst note. Duplicate events remain deduplicated by provider message ID, and one worker processes a sender's older queued events before newer ones.

The complete raw transcript remains in SQLite/Postgres. Each model request keeps A0, recent turns, and previously sent asset events within `MAX_HISTORY_TOKENS`, with older material omitted from that request rather than deleted from storage. The compact state also includes links already present in setter messages, the manual follow-up, booking status, and an explicitly stated prospect timezone when the model can quote it from the current inbound. No extra summarizer/classifier call is made. This stays a single model call per buffered reply.

### Token usage

The app records Groq's returned prompt/completion/cached token counts and model, plus estimated attempted input tokens for failed/key-rotated requests and request latency. It stores no prompt text, DM content, or API key in this ledger. The chat footer shows the last turn and local today/all-time totals; `GET /api/usage` returns the full local aggregate and recent call metadata. This is intentionally a small SQLite table in the existing inbox database, so it needs no Langfuse service, extra package, account, or credentials. The local SQLite usage totals are not durable on ephemeral/serverless hosting; use a persistent database before relying on them there.

The webhook receiver is at `/webhooks/instagram`; Meta needs a publicly reachable HTTPS deployment to call it. In local mode, conversations and webhook/outbox events share SQLite; legacy `state.json` is imported once and then left untouched. The single-process worker is not suitable for Vercel/serverless or multiple app instances. Provider retry-after values are scheduled in the durable inbox rather than stacked across local sleep/retry loops. The agent enforces a conservative 24-hour response window and sends unconfigured assets to human review rather than claiming they were sent.

## Meta Unified Login setup

1. In Meta's Instagram API with Unified Login screen, save a configuration requesting `instagram_basic` and `instagram_manage_messages` (no ad account needed for DM-only use).
2. Run this FastAPI/Uvicorn app behind a public HTTPS hostname or tunnel. Put these values in `.env`: `IG_LOGIN_TYPE=unified_login`, `META_APP_ID`, `META_LOGIN_CONFIG_ID`, `META_REDIRECT_URI` (exactly `https://YOUR-HOST/auth/instagram/callback`), `IG_APP_SECRET`, and a random `META_OAUTH_SESSION_SECRET`. Register that exact redirect URL in the Meta configuration. Keep the app secret private.
3. Sign in as the workspace owner and open `https://YOUR-HOST/auth/instagram`, then sign in to Meta, select the business portfolio and Instagram professional account, and approve access. The server exchanges the code and stores the returned token in the ignored, owner-readable `.instagram-unified-token.json` file; it never returns the token to the browser.
4. Check `/api/integrations/instagram/status` for `send_credentials_configured` and the connected username. Configure and verify `/webhooks/instagram` separately before enabling `IG_AUTOREPLY_ENABLED=1`.

If Meta's dashboard has already generated a Unified Login test token, run `python3 save_unified_token.py` from this directory. It prompts for the token without echoing it, looks up the shared Instagram account ID, and saves both to `.env` with owner-only file permissions.

Run `python3 save_groq_keys.py` to enter keys whose account owners have authorized their use. Requests are round-robin across healthy configured accounts. When `GROQ_ROTATE_ON_429=1`, a 429 cools down only that key and the same logical turn tries the next account; if every account is limited, the durable inbox retries at the earliest cooldown. This improves availability across separately authorized accounts but cannot raise any one account's limits.

The local token file is suitable only for single-server development. For a deployed multi-user service, replace it with encrypted persistent secret storage and per-business account selection before onboarding other accounts. A public HTTPS callback and webhook host are required; localhost alone cannot receive Meta redirects/webhooks.

## Instagram Unibox

Open `/unibox.html` for the Instagram inbox. Verified webhook messages are saved to the conversation store before any model call, so unread DMs remain visible if Groq is slow, rate-limited, or disabled. The page refreshes every four seconds, supports all/unread views and search, and marks the Instagram thread seen when opened. Replies from its composer go through the configured Instagram Send API only while the latest prospect message is inside Meta's standard 24-hour window; the composer locks after expiry. The live AI worker already applies the same 24-hour window check.

Open `/tasks.html` for follow-up proposals. The scheduler runs once at startup and then hourly on the IST hour. Each scheduled scan refreshes conversations from Supabase when `POSTGRES_URL` is configured (otherwise local SQLite), then proposes tasks from that internal store. It does not call Meta to read chat history during routine scans. It proposes a task for an unanswered inbound or a due silence beat, includes the latest five messages, and stops the sequence on a refusal. Its initial silence delay is 20 hours; later beats are spaced at least 48 hours apart. A prospect-requested reminder becomes a task at their requested date/time in IST; if they gave a date but no time, it is due at 10:00 IST. Review and approve to send while the current Meta window is open. After expiry, copy the draft and open the Instagram thread to handle it manually; the app will not send it through the API. A manual send can be marked complete so the sequence does not repeat. Unsupported/media-dependent beats are routed to human review.

Meta history sync is reserved for initial import or manual recovery. It needs `IG_PAGE_ID` for the Facebook Page linked to the Instagram professional account and a Page access token with the required messaging permissions. On `/tasks.html`, use **Sync Meta history** to import/reconcile threads and see a clear permissions error if the current connection cannot read them. Meta returns at most the latest 20 messages per Instagram conversation; ongoing updates are captured and persisted from webhooks. If the app is later deployed to a serverless host such as Vercel, move the hourly database scan to an external cron job rather than relying on an in-process thread.

For durable cloud storage, apply `supabase/migrations/20261127190000_unibox.sql`, then run `python3 configure_unibox.py` and paste the PostgreSQL URI from Supabase's project Connect dialog when prompted. The app writes full conversation payloads plus normalized conversation/message rows in the private `setter_private` schema; the schema is not exposed through the public Data API. Without `POSTGRES_URL`, local runs keep using SQLite. Keep database credentials out of frontend files and Git.

This webhook flow imports messages delivered after Meta webhook subscriptions are active. It does not download historical conversations or older unread threads that never reached the webhook.

See [MAYA-IG-SETTER-ANALYSIS.md](MAYA-IG-SETTER-ANALYSIS.md) for the detailed comparison and migration plan.

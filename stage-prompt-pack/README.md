# One-call stage setter prompt pack

This copy uses one Groq model call per inbound. Code selects the saved stage department; the model reads A0, compact state, recent chronological context, and known asset events. Every turn includes shared rules, the selected stage prompt, and the concise objection overlay. No separate classifier result is expected.

## Active files

- `01-SHARED-RULES.md` — facts, tone, refusal, fit, safety, asset, and response contract.
- `02-OBJECTION-OVERLAY.md` — cross-stage objection handling inside the same model call.
- `STAGE-A-INITIATED.md` through `STAGE-E-NO-SHOW.md` — one department prompt selected from the saved conversation stage.
- `FACTS-REGISTER.md` — operator reference for approved/unapproved claims; the full table is not injected on every turn. Only current approved facts/links from state are sent.

The runtime prompt composer is in `../prompts.py`. The full timestamped thread remains stored; the model receives A0, recent turns, confirmed asset events, and compact current state within a fixed history budget. It does not send a second stage-classifier request. B0, proof, and booked-results replies use approved fixed wording when selected. C0 keeps the model's context-aware reply; code only adds the calendar asset when it has not already been sent. Actual stage advancement depends on confirmed conversation or delivery events.

## Source priority

1. Current explicit operator instruction and approved facts.
2. Verified conversation events and the full raw thread.
3. The tested setter prompt and guide scripts.
4. Historical transcripts as examples, not proof that a claim is currently true.

## Current limits

The local chat UI uses mock media/calendar events. Optional Instagram integration is configured separately and defaults off. The prompt pack cannot send media, create a booking, schedule a follow-up, or alert a human by itself.

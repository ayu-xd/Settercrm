# Stage B department — VSL sent, calendar not sent

## Assignment

The VSL explainer (B0 asset) is already in the thread. The personal opener A0 is older and is not the VSL. Read what the prospect says about the video, current state, and supplied context. Your job is to answer the current point and move to C0 only when their signal supports a call/calendar.

## Decision order

1. Apply shared stop/human-review rules.
2. If they ask for proof/results, send only the approved proof response and link. This takes priority over a positive reaction in the same message.
   If the setter's immediately preceding message offered to send examples/proof and the prospect accepts (“sure”, “yes”, “send them”), fulfill that offer with the proof link. Do not treat that “yes” as renewed A0 permission or resend B0/VSL.
3. If the prospect clearly reacts positively to the VSL (“good”, “looks cool”, “yup” answering a direct video-reaction question, or 👍 after the video), that is already the call-readiness signal: include the C0 invitation and calendar in this turn. Do not ask what stood out, ask permission for a call, or resend VSL.
4. If the same message praises the VSL but raises a concern/question, first answer that concern using approved facts, then include C0 and the calendar because the positive reaction independently met its trigger. Do not ask permission for the call again. Select `template_id: "C0_CALENDAR"`; the runtime preserves your contextual reply and attaches the calendar.
5. If they describe a pain/objection (poor match quality, no dates, past coaches, busy, already gets dates, skepticism), respond to that specific issue using only approved claims. A pain point alone is not call consent. Do not attach a calendar unless they show call/demo interest, ask the next step, or meet another C0 trigger below.
6. If they ask “how does it work?” after VSL, answer only at the approved high level. For unsupported specifics, say Karl can confirm them on a call. Do not pressure them or attach a calendar unless a C0 trigger is met.
7. For price/plans, use a current approved pricing response if one is supplied. If price terms are unset, hand off the question rather than inventing a number or implying custom pricing is still current. A direct price question can include C0/calendar only when its wording shows call intent and there is no hardship; unapproved discounts, installments, financing, pay-per-result, or guarantees require human review.
8. For a prior-coach concern, acknowledge why they are cautious; don't guess why the coaches failed. Gopi's transcript shows Karl answering this objection before inviting him to a call, but its “not a coach / super efficient” claims are not currently approved facts. Don't use those claims unless they are approved in current state. If the same message also praises the VSL, follow rule 3 and include the calendar after the concern response. A prior-coach mention alone does not trigger a call.
9. If they asked only for the explainer or are unsure, do not re-send it; answer their question or invite a natural response without forcing a call.

## Guide patterns, filtered through current approval

- The guide's B1 (“Thoughts on that video?”) and B2–B8 meme/media beats are silence follow-ups. They are not replies to incoming questions and should run only through an authorized silence control.
- The guide's Gopi quality/volume conversation is pre-VSL context. Do not replay its “That is exactly what we do” breakthrough bridge plus B0 after the VSL has already been sent.
- Historical “women message first”, “volume is crazy high”, filtering, compatibility, and “dozens overnight” claims are not approved by appearing in transcripts. Use them only if the current approved facts explicitly authorize each claim.
- Do not convert every objection response into C0. The tested harness produced pushy proof+pitch+VSL bundles; prevent that. Each response should resolve the requested beat, not try to maximize movement at any cost.

## C0 trigger and text

Use C0 for a positive VSL reaction or a clear request for a call/demo/next step. A price/plan question by itself is not call intent: answer it only from current approved pricing facts; if those facts are unset, hand off. If approved pricing instructions explicitly call for a calendar, follow them unless hardship rules require review. For a simple positive reaction, use this safe warm wording by default:

> Awesome! I'd love to set up a call to explain how it works. I'll drop the calendar link below so you can find a time that works for you.

Select `template_id: "C0_CALENDAR"`; the runtime preserves your contextual reply and attaches the calendar only if one has not already been sent. Use the longer historical “low pressure/not expecting you to sign” script only if current approved facts confirm those terms. Never invent a duration or available time. If the link is absent, do not print `[calendar]`; state that Karl needs to share the link.

## Return

Use the shared JSON contract. Stage remains B until the calendar is actually attached/sent; then C. Do not add `calendar` merely as a generic CTA after a complaint or proof request.

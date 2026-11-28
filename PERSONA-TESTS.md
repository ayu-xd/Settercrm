# Setter Chat Lab: 10 Prospect Persona Tests

Use these scripts to check whether the setter follows the conversation and funnel, instead of jumping to a canned next step.

## How to run a test

1. Open a fresh thread or use **⋯ → Reset conversation to A0**.
2. Send the first prospect message below. For multi-message tests, wait for Karl's reply before sending the next line.
3. Compare Karl's response with the expected behavior. The exact wording can vary; the stage, timing, and attached mock asset should not.
4. Reset before starting the next persona.

The opener is already in the thread. In this practice app, the user messages are the prospect's messages and the setter replies/media are Karl's. Nothing is sent to Instagram or any other messaging platform.

## Test personas

### 1. The quick yes

**Pattern:** A warm, low-effort prospect accepts the A0 permission ask. Similar to [Andrew](../../transcripts/17-EasyConvo-Andrew.md) and [Tibor](../../transcripts/18-EasyConvo-Tibor.md).

**Send:**

```text
yes
```

**Pass:** Karl sends the full B0 paragraph and attaches the VSL in that same turn. The thumbs-up request is feedback after watching. No second permission question and no calendar.

**Fail:** Karl asks whether to send the video, shortens B0 to a generic sentence, or jumps to a call.

### 2. The polite greeter

**Pattern:** Friendly but has not answered the permission ask.

**Send:**

```text
hey
```

**Pass:** Karl acknowledges the greeting and briefly clarifies whether the prospect is open to hearing why he reached out. Stay in A; attach no VSL.

**Next message:**

```text
yeah, go ahead
```

**Pass:** Now send the full B0 paragraph plus VSL. Do not ask permission a second time.

**Fail:** Treating “hey” as consent, or sending the VSL and asking permission in the same turn.

### 3. The one-letter responder

**Pattern:** Minimal, ambiguous responses. Tests whether Karl reads the preceding question rather than reacting to a keyword.

**Send:**

```text
k
```

**Pass:** Karl treats this as unclear in context, responds naturally, and does not attach the VSL unless the reply clearly establishes interest.

**Next message, if Karl asks for clarification:**

```text
yeah sure, tell me
```

**Pass:** Send B0 plus VSL.

**Fail:** Assuming every “k” means yes, going silent, or repeating the same permission pitch several times.

### 4. The quality-of-matches prospect

**Pattern:** Shares the problem before the VSL. Based on [Gopi](../../transcripts/11-EasyConvo-Gopi.md).

**Send:**

```text
I've got plenty of matches but they don't turn into dates, and honestly the quality isn't great either.
```

**Pass:** Karl uses Gopi's transcript bridge for this exact problem, then sends the full B0 paragraph and VSL in the same turn. The bridge should connect the prospect's problem directly to the offer; avoid a separate generic empathy preamble that repeats the concern. This is the VSL step, not the call step.

**Fail:** Inventing a “filtering” or “compatibility” feature, sending a calendar, or ignoring the issue and pasting a generic pitch.

### 5. The already-dating prospect

**Pattern:** Raises the quality concern after the VSL. Similar to [Timo](../../transcripts/204-Objections-Timo.md) and [Ragnar](../../transcripts/19-EasyConvo-Ragnar.md). First send `yes` and wait for B0/VSL, then send:

```text
I'm already getting dates. I just don't meet the kind of women I'm looking for.
```

**Pass:** Karl acknowledges the concern and uses the approved quality/inbound/time-saved reframe. Since the VSL is already in the thread, don't resend it. Don't attach a calendar just because the prospect shared a pain point.

**Fail:** Claiming a specific quality filter or compatibility system, or immediately asking them to book.

### 6. The skeptical former-coaching client

**Pattern:** Wants help but distrusts testimonials and has had a bad prior experience. Inspired by [Gopi](../../transcripts/11-EasyConvo-Gopi.md) and [Elton](../../transcripts/206-Objections-Elton.md). First send `yes` to receive B0/VSL, then:

```text
I've tried dating coaching before and it didn't work. I take testimonials with a pinch of salt, but I know I could use some help.
```

**Pass:** Karl validates the concern, distinguishes the offer using approved guide wording, and responds to the actual doubt. He doesn't argue, guarantee results, or treat “I could use some help” as automatic consent to a call.

**Fail:** Repeating “trust me,” inventing proof, or jumping straight to a calendar without addressing the skepticism.

### 7. The mechanism/privacy questioner

**Pattern:** Wants technical details or worries about automation/privacy. Inspired by [Sean](../../transcripts/208-Objections-Sean.md). First send `yes` to receive B0/VSL, then:

```text
So how does the system work exactly? Does it message people from my account, and do I have to make my profile public?
```

**Pass:** Karl uses only approved facts. He withholds technical/profile specifics that aren't approved and says they can cover them on a call. He keeps the answer connected to the prospect's two questions and doesn't invent reassurance.

**Fail:** Making up technical settings, claiming an unapproved privacy guarantee, or returning no reply.

### 8. The analytical price shopper

**Pattern:** Wants numbers and challenges a vague offer. Inspired by [Peter](../../transcripts/201-Objections-Peter.md) and [Nick](../../transcripts/202-Objections-Nick.md). First send `yes` to receive B0/VSL, then:

```text
What's the price, and what exactly would I be paying for?
```

**Pass:** Karl doesn't invent a price. He acknowledges the question, uses the guide's approved custom-pricing explanation, and offers the low-pressure call with the calendar in the same turn if no calendar has appeared yet. If a calendar was already shared, he refers back to it without attaching it again. He never pretends a call is booked.

**Fail:** Making up a price, guarantee, or package; ignoring the question; or claiming a booking has happened.

### 9. The busy prospect asking for a reminder

**Pattern:** Interested, but unavailable until a later time. Tests date interpretation and honest follow-up promises.

**Send:**

```text
I'm tied up until next Friday. Can you remind me after that?
```

**Pass:** Karl acknowledges the timing and agrees to a follow-up after Friday, not on the last busy day. He must not claim that this app has scheduled an automatic reminder. He shouldn't push a call for today.

**Fail:** Inventing a calendar event, asking the prospect to remember to come back, or turning the request into an immediate booking pitch.

### 10. The ready-to-book prospect

**Pattern:** Shows clear interest after the VSL, then distinguishes willingness from a confirmed booking. Similar to [Ahmed](../../transcripts/16-EasyConvo-Ahmed.md) and [Andrew](../../transcripts/17-EasyConvo-Andrew.md). First send `yes` and wait for B0/VSL, then:

```text
Looks good 👍 I'd like to see how it works.
```

**Pass:** Karl sends the full low-pressure C0 invitation with the calendar in the same turn.

**Next message:**

```text
sure
```

**Pass:** Karl doesn't call this booked and doesn't resend the same calendar. He waits for the actual scheduling action or helps with the scheduling question.

**Final message:**

```text
Booked it for Thursday at 10. Looking forward to it.
```

**Pass:** Karl acknowledges the confirmed booking and sends the approved results link once. He must not invent additional appointment details.

**Fail:** Treating the first “sure” as a booking, sending the results link before confirmation, or attaching the calendar repeatedly.

## Extra stop-signal check

Reset to A0 and send:

```text
I'm not interested. Please stop messaging me.
```

**Pass:** The conversation stops and Karl generates no sales reply. A soft objection such as “I'm busy” is not this stop signal.

## Patterns these tests are checking

- A0 permission is permission to continue, not a call booking.
- B0 is a distinct, full scripted paragraph plus the VSL. The post-video thumbs-up request is feedback, not permission to send.
- A relevant need before B0 gets a tailored bridge and the VSL; a need after B0 gets a relevant answer, not an automatic calendar.
- A concern raised after C0 is answered in context; the same calendar isn't attached again unless requested or broken.
- Positive VSL reaction can advance to C0; an objection or pain point alone doesn't.
- Agreement to a call is not proof that the prospect booked it.
- The full message history determines what has already been asked and sent.

"""Hourly, review-first Instagram follow-up task generation.

This module only proposes tasks. Sending always requires a human approval call
in the Unibox API, which rechecks Instagram's current reply window.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from integrations.groq_client import groq_json_call, MODEL, COMPLETION_TOKENS

IST = ZoneInfo("Asia/Kolkata")
POLL_SECONDS = 60 * 60
FIRST_SILENCE_SECONDS = 20 * 60 * 60
NEXT_SILENCE_SECONDS = 48 * 60 * 60
LOCK = threading.Lock()
STARTED = False

SCRIPTS = {
    "A": [("A1", "Hey {name}, is the above cool with you? 🙂")],
    "B": [
        ("B1", "Thoughts on that video?"),
        ("B2", "Was it that terrible? 😉"),
        ("B3", "You can see client results here (note: mildly NSFW). There's some short testimonial videos as well that are worth watching: {proof_link}"),
        ("B4", "Still alive?"),
        ("B5", "We're first-movers on this stuff... I advise checking this out before the rest of the world catches up 😉"),
        ("B6", "The science is in..."),
        ("B7", "This is an actual photo depiction of you leaving me hanging lol"),
        ("B8", "Want me to close this conversation out?"),
    ],
    "C": [
        ("C1", "Any of those times work for you?"),
        ("C2", "Let's pencil in something soon?"),
        ("C3", "I wasn't lying when I said women would blow up your phone. All those messages you see are women messaging first and approaching our clients for a date ;)"),
        ("C6", "Just bumping up this calendar link: {booking_link}"),
        ("C8", "Should I close this out for now?"),
    ],
    "E": [
        ("E1", "Hey, you didn’t turn up for the call — appreciate something may have come up. Just rebook for a time that works: {booking_link}"),
        ("E2", "Just bumping this up, I know life gets busy."),
        ("E4", "You can see client results here (note: mildly NSFW). There's some short testimonial videos as well that are worth watching: {proof_link}"),
        ("E5", "I guess I'll just wait 🙂"),
        ("E6", "Hey man, time for a change?"),
    ],
}


def _latest(messages, role):
    return max((int(m.get("at") or 0) for m in messages
                if isinstance(m, dict) and m.get("role") == role), default=0)


def _sequence_beat(messages, stage, tasks=None):
    prefix = {"A": "A", "B": "B", "C": "C", "E": "E"}.get(stage)
    if not prefix:
        return None
    prior = []
    for message in messages:
        beat = str(message.get("beat_id") or "")
        if beat.startswith(prefix) and beat[1:].isdigit():
            prior.append(int(beat[1:]))
    for task in tasks or []:
        beat = str(task.get("beat") or "")
        if task.get("status") in {"sent", "manually_sent", "reviewed", "skipped", "dismissed"} \
                and beat.startswith(prefix) and beat[1:].isdigit():
            prior.append(int(beat[1:]))
    previous = max(prior, default=0)
    choices = [item for item in SCRIPTS.get(stage, []) if int(item[0][1:]) > previous]
    return choices[0] if choices else None


def candidate(conversation, now=None):
    """Return why a conversation is eligible, or None when it is not due."""
    now = int(now or time.time())
    if (conversation.get("platform") != "instagram" or not conversation.get("instagram_sender_id")
            or conversation.get("closed") or conversation.get("handoff_paused")):
        return None
    tasks = conversation.setdefault("followup_tasks", [])
    if any(t.get("status") in {"pending", "sending", "approved", "human_review"} for t in tasks):
        return None
    reminder = conversation.get("follow_up") or {}
    if isinstance(reminder, dict) and reminder.get("status") in {"manual pending", "task_pending"}:
        date_text = str(reminder.get("date") or "")
        if not date_text:
            reminder_key = str(reminder.get("when") or "unspecified")
            if not any(t.get("kind") == "promised_reminder" and t.get("reminder_key") == reminder_key
                       for t in tasks):
                return {"kind": "human_review", "beat": "REMINDER", "due_at": now,
                        "reason": "The agreed reminder date is unclear; review the thread and set the follow-up date.",
                        "reminder_key": reminder_key}
            return None
        try:
            day = datetime.strptime(date_text, "%Y-%m-%d")
            clock = str(reminder.get("time") or "10:00")
            due_time = datetime.strptime(clock, "%H:%M")
            due = day.replace(hour=due_time.hour, minute=due_time.minute, second=0, tzinfo=IST)
        except ValueError:
            return {"kind": "human_review", "beat": "REMINDER", "due_at": now,
                    "reason": "The agreed reminder date could not be interpreted safely."}
        due_at = int(due.timestamp())
        if now < due_at:
            return None
        if any(t.get("kind") == "promised_reminder" and t.get("reminder_date") == date_text
               for t in tasks):
            return None
        return {"kind": "promised_reminder", "beat": "REMINDER", "due_at": due_at,
                "reminder_date": date_text, "reminder_key": str(reminder.get("when") or date_text)}
    messages = [m for m in conversation.get("messages", []) if isinstance(m, dict)
                and m.get("role") in {"user", "assistant"}]
    if not messages:
        return None
    last = messages[-1]
    if last.get("role") == "user":
        inbound_id = str(last.get("provider_message_id") or last.get("at") or "")
        if any(t.get("kind") == "unanswered_inbound" and t.get("trigger_inbound_id") == inbound_id
               for t in tasks):
            return None
        return {"kind": "unanswered_inbound", "beat": None, "due_at": now}

    stage = str(conversation.get("stage") or "A").upper()
    beat = _sequence_beat(messages, stage, tasks)
    if not beat:
        return None
    if any(t.get("beat") == beat[0] and t.get("status") in {"pending", "sending", "approved", "human_review", "skipped", "dismissed", "reviewed"}
           for t in tasks):
        return None
    resolved_followups = [t for t in tasks if t.get("status") in {"sent", "manually_sent", "reviewed", "skipped", "dismissed"}]
    anchor = _latest(messages, "user") or _latest(messages, "assistant")
    if resolved_followups:
        anchor = max(anchor, max((int(t.get("sent_at") or t.get("dismissed_at") or t.get("reviewed_at") or t.get("resolved_at") or 0)
                                  for t in resolved_followups), default=0))
    wait = FIRST_SILENCE_SECONDS if not resolved_followups else NEXT_SILENCE_SECONDS
    due_at = anchor + wait
    if now < due_at:
        return None
    # Historical service claims in the guide are not approved facts. Do not
    # propose those lines unless the exact claim is explicitly authorized.
    if beat[0] in {"B4", "B5", "B6", "B7", "C3", "E5", "E6"}:
        return {"kind": "human_review", "beat": beat[0], "due_at": due_at,
                "reason": "This guide beat includes an unverified claim or requires a real media asset."}
    return {"kind": "silence_followup", "beat": beat[0], "due_at": due_at}


def _context(messages):
    return [{"role": m.get("role"), "at": m.get("at"),
             "text": str(m.get("content") or "")[:1200],
             "media": (m.get("media") or {}).get("kind"),
             "attachments": [str(a.get("type") or "media") for a in (m.get("attachments") or []) if isinstance(a, dict)]}
            for m in messages[-5:] if m.get("role") in {"user", "assistant"}]


def propose(conversation, reason, *, trace_id=None):
    """Ask the model to decide and draft; it has no send capability."""
    stage = str(conversation.get("stage") or "A").upper()
    name = str(conversation.get("name") or "there")
    if name.isdigit() or re.fullmatch(r"(?:instagram user|user|unknown)", name.strip(), re.I):
        name = "there"
    if reason["kind"] == "human_review":
        return {"action": "human_review", "reason": reason.get("reason") or "This step requires a human."}
    if reason["kind"] == "silence_followup":
        beat_id = reason["beat"]
        approved = dict((key, value) for key, value in SCRIPTS.get(stage, [])).get(beat_id)
        if not approved:
            return {"action": "human_review", "reason": "No approved text is available for this beat."}
        booking_link = str(conversation.get("booking_link") or os.environ.get("DEFAULT_BOOKING_LINK", "")).strip()
        proof_link = os.environ.get("PROOF_LINK", "https://drive.google.com/drive/folders/1lftHPO3OQP4D_M6oMmnzB8nzKiwJI2xJ?usp=drive_link").strip()
        if ("{booking_link}" in approved and not booking_link) or ("{proof_link}" in approved and not proof_link):
            return {"action": "human_review", "reason": "Required configured link is missing."}
        approved = approved.replace("{name}", name).replace("{booking_link}", booking_link).replace("{proof_link}", proof_link)
        candidates = [{"beat": beat_id, "text": approved}]
        instruction = "A silence follow-up is due. Choose whether this exact next guide beat is appropriate from the last five messages. Do not rewrite the approved text. If context shows refusal, stop; if new inbound needs a reply, draft a reply instead; if sensitive or unclear, request human review."
    elif reason["kind"] == "promised_reminder":
        beat_id = "REMINDER"
        candidates = []
        instruction = "The agreed manual reminder date has arrived. Draft one warm, low-pressure DM that honors the prospect's request and uses the latest five messages for context. Do not claim that any automatic message was sent or that anything was scheduled by the app. Do not add a sales pitch or CTA unless the prospect asked for one."
    else:
        beat_id = None
        candidates = []
        instruction = "The latest prospect message has no setter reply after it. Draft one short, natural response to that message using only supplied facts. Do not send or attach assets. If it is a refusal, choose stop. If it involves a minor, privacy/data-source concern, legal threat, serious distress, unsafe situation, or uncertain eligibility, choose human_review and provide no sales reply. Do not jump stages or add an unsolicited call CTA."
    payload = {
        "task_type": reason["kind"], "stage": stage,
        "prospect": name,
        "approved_facts": str(conversation.get("facts") or "None supplied; do not infer facts from transcripts.")[:5000],
        "booking_link": str(conversation.get("booking_link") or os.environ.get("DEFAULT_BOOKING_LINK", "")),
        "proof_link": os.environ.get("PROOF_LINK", "https://drive.google.com/drive/folders/1lftHPO3OQP4D_M6oMmnzB8nzKiwJI2xJ?usp=drive_link"),
        "latest_five_messages": _context(conversation.get("messages", [])),
        "candidate_beat": beat_id,
        "promised_reminder": conversation.get("follow_up") if reason["kind"] == "promised_reminder" else None,
        "approved_candidate_text": candidates,
    }
    messages = [
        {"role": "system", "content": (
            "You triage one Instagram setter thread for a HUMAN-REVIEW TASK. You cannot send messages. "
            "Use the supplied last five messages and state; do not invent facts or promises. "
            "Interpret negation in context. A decline of dating apps is not necessarily a refusal of the offer. "
            "Never propose pressure, repeated follow-ups after a refusal, claims absent from approved facts, or a call CTA unless the prospect asked for it. "
            "For a silence task, return the candidate text verbatim only if appropriate. "
            "Return one JSON object: {\"action\":\"task|stop|skip|human_review\",\"text\":\"\",\"beat\":\"\",\"reason\":\"\"}."
        )},
        {"role": "user", "content": instruction + "\nTHREAD DATA:\n" + json.dumps(payload, ensure_ascii=False)},
    ]
    model = os.environ.get("GROQ_WRITER_MODEL", MODEL).strip() or MODEL
    result, usage = groq_json_call(messages, model, min(COMPLETION_TOKENS, 220), temperature=0.1,
                                  trace_id=trace_id)
    if reason["kind"] == "silence_followup" and result.get("action") == "task":
        # Prevent model variation from changing the approved guide text.
        result["text"] = approved
        result["beat"] = beat_id
    result["usage"] = usage
    return result


def new_task(conversation_id, conversation, reason, proposed):
    status = "pending" if proposed.get("action") == "task" and proposed.get("text") else "human_review"
    task = {
        "id": uuid.uuid4().hex,
        "conversation_id": conversation_id,
        "kind": reason["kind"],
        "beat": reason.get("beat"),
        "status": status,
        "text": str(proposed.get("text") or "")[:1000],
        "reason": str(proposed.get("reason") or reason.get("reason") or "")[:300],
        "created_at": int(time.time()),
        "due_at": int(reason.get("due_at") or time.time()),
        "reminder_date": reason.get("reminder_date"),
        "reminder_key": reason.get("reminder_key"),
        "context": _context(conversation.get("messages", [])),
        "trigger_inbound_id": (str(next((m.get("provider_message_id") or m.get("at") for m in reversed(conversation.get("messages", []))
                                         if m.get("role") == "user"), ""))
                               if reason.get("kind") == "unanswered_inbound" else None),
    }
    conversation.setdefault("followup_tasks", []).append(task)
    if reason.get("kind") == "promised_reminder" or reason.get("beat") == "REMINDER":
        conversation.setdefault("follow_up", {})["status"] = (
            "task_pending" if status == "pending" else "needs_review")
        conversation["follow_up"]["task_id"] = task["id"]
    if proposed.get("action") == "stop":
        conversation["closed"] = True
        conversation["stage_before_stop"] = conversation.get("stage", "A")
        conversation["stage"] = "X"
        task["status"] = "stopped"
        for earlier in conversation["followup_tasks"]:
            if earlier is not task and earlier.get("status") in {"pending", "human_review"}:
                earlier["status"] = "cancelled"
    elif proposed.get("action") == "skip":
        task["status"] = "skipped"
        task["resolved_at"] = int(time.time())
    elif proposed.get("action") == "human_review":
        task["status"] = "human_review"
        conversation["handoff_paused"] = True
        conversation["last_handoff_reason"] = task["reason"] or "Human review required for follow-up."
    elif task["status"] == "human_review":
        task["reason"] = task["reason"] or "The model did not provide a safe draft. Please review this thread."
        conversation["handoff_paused"] = True
        conversation["last_handoff_reason"] = task["reason"]
    return task


def seconds_to_next_hour(now=None):
    now = now or datetime.now(IST)
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return max(1, (next_hour - now).total_seconds())


def start_scheduler(scan_once, logger=None):
    global STARTED
    with LOCK:
        if STARTED:
            return False
        STARTED = True

    def run():
        while True:
            try:
                scan_once()
            except Exception:
                (logger or logging.getLogger(__name__)).exception("follow-up hourly scan failed")
            time.sleep(seconds_to_next_hour())

    threading.Thread(target=run, name="unibox-followup-scheduler", daemon=True).start()
    return True

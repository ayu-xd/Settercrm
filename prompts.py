"""Runtime prompt loader for the isolated one-call stage setter."""

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACK = ROOT / "stage-prompt-pack"

STAGES = {
    "A_INITIATED": "A",
    "B_ENGAGED": "B",
    "C_CALENDAR": "C",
    "D_BOOKED": "D",
    "E_NO_SHOW": "E",
    "X_CLOSED": "X",
    "UNKNOWN": "UNKNOWN",
}
STAGE_FILES = {
    "A": "STAGE-A-INITIATED.md",
    "B": "STAGE-B-ENGAGED.md",
    "C": "STAGE-C-CALENDAR.md",
    "D": "STAGE-D-BOOKED.md",
    "E": "STAGE-E-NO-SHOW.md",
}
EDITOR_DOCUMENTS = {
    "core": ("Core instructions", "00-CORE-INSTRUCTIONS.md"),
    "shared": ("Shared rules", "01-SHARED-RULES.md"),
    "stage_a": ("Stage A · Initiated", "STAGE-A-INITIATED.md"),
    "stage_b": ("Stage B · Engaged", "STAGE-B-ENGAGED.md"),
    "stage_c": ("Stage C · Calendar", "STAGE-C-CALENDAR.md"),
    "stage_d": ("Stage D · Booked", "STAGE-D-BOOKED.md"),
    "stage_e": ("Stage E · No-show", "STAGE-E-NO-SHOW.md"),
    "objections": ("Objection overlay", "02-OBJECTION-OVERLAY.md"),
    "template_routing": ("Template selection rules", "03-TEMPLATE-ROUTING.md"),
    "direct_templates": ("Fixed reply scripts (JSON)", "04-DIRECT-TEMPLATES.json"),
}
DIRECT_TEMPLATE_IDS = {"B0_VSL", "C0_CALENDAR", "PROOF_LINK", "D1_RESULTS_LINK"}


def _read(name):
    return (PACK / name).read_text(encoding="utf-8")


def editor_documents():
    """Return the exact live prompt documents that the admin editor may change."""
    return {
        key: {"title": title, "content": _read(filename)}
        for key, (title, filename) in EDITOR_DOCUMENTS.items()
    }


def save_editor_documents(updates):
    """Atomically save allowlisted prompt files after validating the script JSON."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("Provide at least one prompt document to save.")
    prepared = {}
    for key, content in updates.items():
        if key not in EDITOR_DOCUMENTS:
            raise ValueError(f"Unknown prompt document: {key}")
        if not isinstance(content, str) or not content.strip():
            raise ValueError(f"{EDITOR_DOCUMENTS[key][0]} cannot be empty.")
        if len(content) > 40000:
            raise ValueError(f"{EDITOR_DOCUMENTS[key][0]} exceeds the 40,000 character limit.")
        if key == "direct_templates":
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Fixed reply scripts must be valid JSON (line {exc.lineno}, column {exc.colno}).") from None
            if not isinstance(parsed, dict) or set(parsed) != DIRECT_TEMPLATE_IDS:
                raise ValueError("Fixed reply scripts must contain exactly B0_VSL, C0_CALENDAR, PROOF_LINK, and D1_RESULTS_LINK.")
            if any(not isinstance(value, str) or not value.strip() for value in parsed.values()):
                raise ValueError("Each fixed reply script must be a non-empty string.")
            content = json.dumps(parsed, ensure_ascii=False, indent=2) + "\n"
        prepared[key] = content

    for key, content in prepared.items():
        path = PACK / EDITOR_DOCUMENTS[key][1]
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)
    return list(prepared)


def _direct_templates():
    templates = json.loads(_read(EDITOR_DOCUMENTS["direct_templates"][1]))
    if not isinstance(templates, dict) or set(templates) != DIRECT_TEMPLATE_IDS:
        raise ValueError("The fixed reply script document is invalid.")
    return templates


def shared_rules():
    return _read("01-SHARED-RULES.md")


def conversation_context(conversation):
    """Compact state accompanying a bounded selection of chronological events."""
    known_assets = set()
    sent_links = []
    for item in conversation.get("messages", []):
        media = item.get("media") or {}
        if media.get("kind"):
            known_assets.add(str(media["kind"]).lower())
        body = str(item.get("content", ""))
        lowered = body.lower()
        if item.get("role") == "assistant":
            for url in re.findall(r"https?://[^\s<>\]\[)]+", body):
                if url not in sent_links:
                    sent_links.append(url)
        for marker, label in (
            ("calendly.com/", "calendar_url"),
            ("drive.google.com/drive/folders/", "proof_url"),
            ("confirmeddiscovery", "results_url"),
        ):
            if marker in lowered:
                known_assets.add(label)

    payload = {
        "prospect": conversation.get("name", "Prospect"),
        "stage_hint": conversation.get("stage", "A"),
        "closed": bool(conversation.get("closed")),
        "human_review_paused": bool(conversation.get("handoff_paused")),
        "assets_already_in_thread": sorted(known_assets),
        "links_already_sent": sent_links[-20:],
        "manual_follow_up": conversation.get("follow_up"),
        "prospect_timezone": (conversation.get("durable_memory") or {}).get("prospect_timezone"),
        "booking_status": conversation.get(
            "booking_status",
            "prospect_reported" if conversation.get("stage") == "D" else
            "no_show_reported" if conversation.get("stage") == "E" else "unknown",
        ),
        "last_handoff_reason": conversation.get("last_handoff_reason"),
        "platform": conversation.get("platform", "instagram"),
        "approved_facts": (conversation.get("facts", "") or os.environ.get("APPROVED_COMPANY_FACTS", "").strip()
                            or "NONE; do not infer claims from historical transcripts."),
        "booking_link": conversation.get("booking_link", "") or os.environ.get("DEFAULT_BOOKING_LINK", ""),
        "proof_link": os.environ.get("PROOF_LINK", ""),
        "results_link": os.environ.get("RESULTS_LINK", ""),
        "today": __import__("datetime").datetime.now().astimezone().isoformat(),
    }
    return "CURRENT STATE AND APPROVED CONFIG (selected chronological context follows):\n" + json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    )


def single_pass_prompt(stage):
    """One-call department prompt; code supplies the known stage, model reads context."""
    stage = STAGES.get(stage, stage)
    stage_file = STAGE_FILES.get(stage, STAGE_FILES["A"])
    return "\n\n".join((
        _read(EDITOR_DOCUMENTS["core"][1]),
        shared_rules(),
        _read(stage_file),
        _read("02-OBJECTION-OVERLAY.md"),
        _read(EDITOR_DOCUMENTS["template_routing"][1]),
    ))


def deterministic_template(template_id, conversation, draft_result=None):
    """Apply exact scripts, preserving contextual copy for calendar turns."""
    templates = _direct_templates()
    messages = conversation.get("messages", [])
    latest_user_index = next(
        (index for index in range(len(messages) - 1, -1, -1)
         if messages[index].get("role") == "user"),
        None,
    )
    if latest_user_index is not None:
        latest_user = str(messages[latest_user_index].get("content", "")).strip().casefold()
        prior_setter = next(
            (str(messages[index].get("content", ""))
             for index in range(latest_user_index - 1, -1, -1)
             if messages[index].get("role") == "assistant"),
            "",
        ).casefold()
        prior_media = {
            str((item.get("media") or {}).get("kind", "")).lower()
            for item in messages if item.get("media")
        }
        affirmative = bool(re.match(
            r"^(?:yes|yeah|yep|yup|sure|please|go ahead|sounds good|do that)\b", latest_user
        )) and not re.search(r"\b(?:but|although|actually no|never mind|don't|do not)\b", latest_user)
        setter_offered_examples = bool(re.search(
            r"\b(?:send|share|show|forward)\b.{0,100}\b(?:examples?|proof|results?|testimonials?)\b",
            prior_setter,
        ))
        proof_already_sent = (
            "proof" in prior_media
            or "drive.google.com/drive/folders/" in " ".join(
                str(item.get("content", "")).lower()
                for item in messages if item.get("role") == "assistant"
            )
        )
        if affirmative and setter_offered_examples and "vsl" in prior_media and not proof_already_sent:
            proof = os.environ.get(
                "PROOF_LINK",
                "https://drive.google.com/drive/folders/1lftHPO3OQP4D_M6oMmnzB8nzKiwJI2xJ?usp=drive_link",
            )
            return {
                "decision": "reply",
                "reply": templates["PROOF_LINK"].replace("{{PROOF_LINK}}", proof),
                "stage": "B", "assets": ["proof"], "reply_quote": None,
                "reaction": None, "follow_up": None, "handoff_reason": None,
            }
    if template_id == "B0_VSL" and not any(
        (item.get("media") or {}).get("kind") == "vsl" for item in messages
    ):
        return {
            "decision": "reply",
            "reply": templates["B0_VSL"],
            "stage": "A", "assets": ["VSL"], "reply_quote": None, "reaction": None,
            "follow_up": None, "handoff_reason": None,
        }
    if template_id == "C0_CALENDAR" and isinstance(draft_result, dict):
        # C0 needs an asset, but its text may contain a contextual objection
        # answer. Never replace that answer with the generic calendar script.
        result = dict(draft_result)
        prior_assistant = " ".join(
            str(item.get("content", "")) for item in conversation.get("messages", [])
            if item.get("role") == "assistant"
        ).lower()
        prior_media = {
            str((item.get("media") or {}).get("kind", "")).lower()
            for item in conversation.get("messages", [])
        }
        booking_link = str(conversation.get("booking_link", "") or os.environ.get("DEFAULT_BOOKING_LINK", "")).strip()
        calendar_was_sent = (
            "calendar" in prior_media
            or "calendly.com/" in prior_assistant
            or bool(booking_link and booking_link.lower() in prior_assistant)
        )
        assets = [str(item) for item in result.get("assets", []) if isinstance(item, str)]
        if calendar_was_sent:
            assets = [item for item in assets if item.lower() != "calendar"]
        elif not any(item.lower() == "calendar" for item in assets):
            assets.append("calendar")
        result["assets"] = assets
        if not str(result.get("reply", "")).strip():
            result["reply"] = templates["C0_CALENDAR"]
        return result
    prior_assistant = " ".join(
        str(item.get("content", "")) for item in conversation.get("messages", [])
        if item.get("role") == "assistant"
    ).lower()
    prior_media = {
        str((item.get("media") or {}).get("kind", "")).lower()
        for item in conversation.get("messages", [])
    }
    if template_id == "PROOF_LINK" and "proof" not in prior_media and "drive.google.com/drive/folders/" not in prior_assistant:
        proof = os.environ.get("PROOF_LINK", "https://drive.google.com/drive/folders/1lftHPO3OQP4D_M6oMmnzB8nzKiwJI2xJ?usp=drive_link")
        return {
            "decision": "reply",
            "reply": templates["PROOF_LINK"].replace("{{PROOF_LINK}}", proof),
            "stage": conversation.get("stage", "A"), "assets": ["proof"], "reply_quote": None,
            "reaction": None, "follow_up": None, "handoff_reason": None,
        }
    if template_id == "D1_RESULTS_LINK" and not any(
        "confirmeddiscovery" in str(item.get("content", "")).lower()
        for item in conversation.get("messages", []) if item.get("role") == "assistant"
    ):
        results = os.environ.get("RESULTS_LINK", "https://infinitematches.com/confirmeddiscovery60605888")
        return {
            "decision": "reply",
            "reply": templates["D1_RESULTS_LINK"].replace("{{RESULTS_LINK}}", results),
            "stage": "D", "assets": [], "reply_quote": None, "reaction": None,
            "follow_up": None, "handoff_reason": None,
        }
    return None

"""WhatsApp conversation assistant: read a pasted reply, suggest the answer.

Nothing here sends anything. The CEO pastes what the customer wrote; the model
reads it in the context of the whole conversation so far and returns a
structured analysis plus a suggested reply in the customer's own language.
The suggestion is stored apart from the history and only becomes part of the
conversation when the CEO explicitly marks it sent.

Storage lives on the lead document, beside `whatsapp` rather than inside it:
on some leads `whatsapp` is a list of links the website miner found, and a
write into a field of a list fails.

    lead["wa_conversation"] = [
        {"id", "direction": "out"|"in", "kind": "first_message"|"reply"|"customer",
         "text", "language", "english", "created_at", "hash",
         "analysis": {...}            # incoming messages only
        }, ...
    ]
    lead["wa_suggestion"] = {"for_id", "reply", "reply_english", "created_at", ...} | None

Kept separate from the first-message writer (wa_writer.py) and from the email
reply drafter: each has its own prompt, so changing one cannot break another.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from datetime import datetime, timezone

from .wa_writer import _MONEY, _PRESSURE

# Hype only. Unlike a first message, a reply may plainly say "we offer
# booking systems" when the customer has asked what we do.
_HYPE = re.compile(
    r"\b(innovative|cutting[- ]edge|state[- ]of[- ]the[- ]art|best[- ]in[- ]class|"
    r"world[- ]class|next level|game[- ]changer|skyrocket|boost your|"
    r"take your business|revolutioni[sz]\w*|one[- ]stop)", re.I)

MAX_INPUT = 4000          # characters of a pasted reply we accept
HISTORY_FOR_AI = 30       # most recent entries the model sees

INTENTS = (
    "interested", "asking_price", "asking_details", "asking_who_we_are", "wants_call",
    "busy_later", "already_has_provider", "not_interested", "opt_out", "complaint",
    "greeting_or_neutral", "other",
)
STAGES = (
    "first_reply", "curious", "interested", "discussing_needs", "price_discussion",
    "ready_to_meet", "not_now", "not_interested", "opted_out",
)


# ---------------------------------------------------------------------------
# Input and storage
# ---------------------------------------------------------------------------
_INVISIBLE = re.compile(r"[​-‏‪-‮⁠-⁤﻿]")


def clean_text(text: str) -> str:
    """Tidy a pasted message: no control or invisible characters, sane spacing."""
    text = unicodedata.normalize("NFC", text or "")
    text = _INVISIBLE.sub("", text)
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def text_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", clean_text(text)).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def history(lead: dict) -> list[dict]:
    items = lead.get("wa_conversation")
    return [e for e in items if isinstance(e, dict)] if isinstance(items, list) else []


def new_entry(direction: str, kind: str, text: str, *, language: str = "",
              english: str = "", analysis: dict | None = None) -> dict:
    entry = {"id": uuid.uuid4().hex[:12], "direction": direction, "kind": kind,
             "text": clean_text(text), "language": language, "english": english,
             "created_at": now(), "hash": text_hash(text)}
    if analysis:
        entry["analysis"] = analysis
    return entry


def find_duplicate(lead: dict, direction: str, text: str) -> dict | None:
    """The same message already recorded in the same direction, if any.

    A pasted reply pasted twice, or Mark as Sent clicked twice, must not make
    two entries. A short message ("ok", "thanks") can genuinely come up again
    later, so it only counts as a duplicate within the current turn: since
    the last message the other way.
    """
    h = text_hash(text)
    entries = history(lead)
    if len(clean_text(text)) < 20:
        turn = []
        for e in reversed(entries):
            if e.get("direction") != direction:
                break
            turn.append(e)
        entries = turn
    return next((e for e in entries
                 if e.get("direction") == direction and e.get("hash") == h), None)


def first_message_entry(lead: dict) -> dict | None:
    """The original outreach, for leads marked sent before history existed.

    Only counts once the CEO has marked it sent; a draft never does.
    """
    wa = lead.get("whatsapp") if isinstance(lead.get("whatsapp"), dict) else {}
    text = (wa.get("message") or "").strip()
    if not text or not wa.get("sent_at"):
        return None
    if any(e.get("kind") == "first_message" for e in history(lead)):
        return None
    entry = new_entry("out", "first_message", text, language=wa.get("language", ""))
    entry["created_at"] = wa.get("sent_at")
    return entry


def latest_incoming(lead: dict) -> dict | None:
    return next((e for e in reversed(history(lead)) if e.get("direction") == "in"), None)


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------
CONVO_SYSTEM = (
    "You help a small IT company owner hold a WhatsApp conversation with a business "
    "owner he contacted. He pastes the customer's latest message; you read it in the "
    "context of the WHOLE conversation and suggest his next reply. He sends it himself.\n\n"
    "REPLY RULES:\n"
    "- Answer what they actually asked FIRST, in the first sentence.\n"
    "- Never ask something they have already answered anywhere in the conversation. Use "
    "what they told you.\n"
    "- Sound like a real person texting: short, natural, usually 1 to 3 sentences. Match "
    "their tone and level of formality.\n"
    "- Write the reply in the customer's language (the language of their latest message), "
    "unless they asked for another language.\n"
    "- Never invent prices, timelines, features, guarantees, clients or results. Only the "
    "services listed in the brief exist. If they ask a price or timeline, say honestly that "
    "it depends on what they need and ask one short question to find out, or offer a quick "
    "call.\n"
    "- If they are not interested, or ask not to be contacted, reply with a short, polite "
    "close that thanks them and does not try again. Never push.\n"
    "- If they ask who you are, say it plainly: name, company, what we do in one line.\n"
    "- No marketing words, no pressure, no markdown, at most one emoji.\n"
    "- Move the conversation forward by one small, natural step, never several.\n\n"
    "OUTPUT: ONLY a JSON object, no other text, with exactly these keys:\n"
    '{"language": "the customer\'s language, in English, e.g. Turkish",\n'
    ' "english": "faithful English translation of the customer\'s latest message",\n'
    ' "intent": one of ' + json.dumps(list(INTENTS)) + ',\n'
    ' "stage": one of ' + json.dumps(list(STAGES)) + ',\n'
    ' "next_action": "one short sentence: what the owner should do next",\n'
    ' "reply": "the suggested reply, in the customer\'s language",\n'
    ' "reply_english": "what the reply says, in English",\n'
    ' "opted_out": true or false (true only if they asked not to be contacted)}'
)


def _fmt_entry(e: dict) -> str:
    who = "YOU" if e.get("direction") == "out" else "CUSTOMER"
    when = (e.get("created_at") or "")[:10]
    text = e.get("text", "")
    if e.get("direction") == "in" and e.get("english") and e.get("english") != text:
        text += f"  [English: {e['english']}]"
    return f"{who} ({when}): {text}"


def build_prompt(lead: dict, profile: dict, incoming: dict, *,
                 language_hint: str = "", avoid: str = "") -> str:
    """The per-call brief. `incoming` is the customer message being answered."""
    past = [e for e in history(lead) if e.get("id") != incoming.get("id")]
    # Everything up to the message being answered, never after it.
    if incoming.get("id") in {e.get("id") for e in history(lead)}:
        idx = [e.get("id") for e in history(lead)].index(incoming["id"])
        past = history(lead)[:idx]
    shown = past[-HISTORY_FOR_AI:]
    services = [s for s in (profile.get("services_offered") or []) if isinstance(s, str)]
    parts = [
        f"YOU ARE: {profile.get('sender_name') or 'the owner'} from "
        f"{profile.get('company_name') or 'our company'}"
        + (f" ({profile.get('website')})" if profile.get("website") else "") + ".",
        "OUR SERVICES (the only ones that exist): "
        + ("; ".join(services) if services else
           "websites and business software such as booking, CRM and inventory systems") + ".",
        f"THE CUSTOMER: {lead.get('business_name') or 'a business'}"
        + (f", {lead.get('niche')}" if lead.get("niche") else "")
        + (f", in {lead.get('city')}" if lead.get("city") else "")
        + (f", {lead.get('country')}" if lead.get("country") else "") + ".",
    ]
    if language_hint:
        parts.append(f"Languages usually spoken there: {language_hint}.")
    if len(past) > len(shown):
        parts.append(f"({len(past) - len(shown)} earlier messages not shown.)")
    parts.append("CONVERSATION SO FAR, oldest first:\n"
                 + ("\n".join(_fmt_entry(e) for e in shown) if shown else "(nothing yet)"))
    parts.append(f"THE CUSTOMER'S LATEST MESSAGE, to analyse and answer:\n{incoming.get('text', '')}")
    if avoid:
        parts.append("Write a DIFFERENT reply from this earlier suggestion, which the owner "
                     f"did not want:\n{avoid}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Reading the model's answer
# ---------------------------------------------------------------------------
class BadAnalysis(ValueError):
    pass


def _json_from(raw: str) -> dict:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise BadAnalysis("the AI did not return JSON")
        try:
            data = json.loads(m.group(0))
        except ValueError as e:
            raise BadAnalysis(f"the AI returned broken JSON ({e.msg})")
    if not isinstance(data, dict):
        raise BadAnalysis("the AI did not return a JSON object")
    return data


def _s(data: dict, key: str, limit: int) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        return ""
    return clean_text(value)[:limit]


def parse_analysis(raw: str) -> dict:
    """Validated analysis, or BadAnalysis saying what was wrong."""
    data = _json_from(raw)
    out = {
        "language": _s(data, "language", 40) or "Unknown",
        "english": _s(data, "english", 4000),
        "intent": _s(data, "intent", 40).lower().replace(" ", "_"),
        "stage": _s(data, "stage", 40).lower().replace(" ", "_"),
        "next_action": _s(data, "next_action", 300),
        "reply": _s(data, "reply", 1500),
        "reply_english": _s(data, "reply_english", 1500),
        "opted_out": data.get("opted_out") is True
                     or str(data.get("opted_out")).lower() == "true",
    }
    if out["intent"] not in INTENTS:
        out["intent"] = "other"
    if out["stage"] not in STAGES:
        out["stage"] = "discussing_needs"
    if out["intent"] == "opt_out":
        out["opted_out"] = True
    if out["opted_out"]:
        out["stage"] = "opted_out"
    missing = [k for k in ("english", "next_action", "reply", "reply_english") if not out[k]]
    if missing:
        raise BadAnalysis("the AI left out " + ", ".join(missing))
    return out


def reply_issues(reply: str) -> list[str]:
    """Why a suggested reply must not be offered. Empty = fine."""
    text = (reply or "").strip()
    issues = []
    if _MONEY.search(text):
        issues.append("it mentions a price, which we never invent")
    if re.search(r"\d+\s*%", text):
        issues.append("it states a percentage we cannot back up")
    if m := _PRESSURE.search(text):
        if not re.search(r"call", m.group(0), re.I):   # offering a call is fine here
            issues.append(f"it pressures them ('{m.group(0)}')")
    if m := _HYPE.search(text):
        issues.append(f"it sounds like an advert ('{m.group(0)}')")
    if re.search(r"\[(?:name|business|company|price|date)\]|\{\{", text, re.I):
        issues.append("it contains an unfilled placeholder")
    if len(text.split()) > 90:
        issues.append("it is too long for WhatsApp")
    return issues

"""Agent 3 (Outreach) — personalized cold emails + reply handling.

Writes a personalized email per lead (Claude), sends via SMTP with randomized
delays + a daily cap, then an interval IMAP job reads replies, classifies them
(Claude), auto-closes negatives, and surfaces interested/question/unclear
replies to the CEO with a suggested response. NOTHING is ever auto-sent to an
interested lead — the CEO must explicitly act.
"""

from __future__ import annotations

import asyncio
import random
import re
import uuid as _uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from shared import company_profile, notifications
from shared.ai_context import agent_chat, agent_task
from shared.claude_client import call_claude
from shared.database import get_db
from shared.logger import get_logger
from shared.safe_wrapper import safe_endpoint
from shared.settings_store import get_config, get_icp

from agent1.purposes import brief as purpose_brief
from agent1.purposes import diagnose as diagnose_purposes

from .chat_commands import parse as parse_chat_command
from .email_designer import render_email_html, render_email_lite
from .engagement import summary as engagement_overview
from .engagement import sync_engagement
from .followup import ANGLE_BRIEF as FOLLOWUP_ANGLE_BRIEF
from .languages import country_for
from .languages import instruction_for as language_instruction
from .niche_services import audience_for as niche_audience_for
from .niche_services import services_for as niche_services_for
from .niche_services import services_line as niche_services_line
from .reply_text import quick_read as reply_quick_read
from .reply_text import strip_quoted
from .reply_text import summarise as reply_summary
from .wa_safety import extract_message as wa_extract_message
from .wa_safety import message_issues as wa_message_issues
from .wa_writer import WA_SYSTEM
from .wa_writer import build_brief as wa_build_brief
from .wa_writer import quality_issues as wa_quality_issues
from .suppression import is_suppressed, record_event, suppress as suppress_addr
from .suppression import stats as suppression_stats
from .verify_email import verify as verify_address
from .followup import due_leads, next_step_due, sequence_state
from .mailer import fetch_replies, outbound_content_issues, send_email

log = get_logger("agent3")
router = APIRouter(prefix="/agent3", tags=["agent3"])

# Randomized send delay range (seconds). Overridable for testing.
SEND_DELAY = (15, 45)

WRITE_SYSTEM = (
    "You are a top-performing salesperson writing a cold email. You are NOT an auditor, a consultant, "
    "or a report generator. Your only job is to make one busy business owner curious enough to reply.\n\n"
    "THE MOST IMPORTANT RULE — SELL THE PROBLEM, NEVER GIVE AWAY THE FIX:\n"
    "You have private audit data about their website. That is your leverage, not your gift. NEVER list "
    "the technical faults, never quote measurements, tag names or error details, and never explain how "
    "to fix anything. If you hand them a fix-list they will forward it to a cheaper developer and you "
    "get nothing. Instead, translate what you found into the BUSINESS CONSEQUENCE they already feel:\n"
    "  - slow site        -> 'customers give up before your page opens'\n"
    "  - no meta/H1/SEO   -> 'you're invisible when people search for what you sell'\n"
    "  - not mobile-ready -> 'the half of your customers on phones can't use it'\n"
    "  - no contact route -> 'people who want to buy can't find a way to reach you'\n"
    "  - dead/no website  -> 'anyone checking you out finds nothing and moves on'\n"
    "Hint that you know specifically what is wrong, but keep the specifics to yourself — that "
    "curiosity gap is what earns the reply. Never name the fault itself. If you catch yourself "
    "writing a phrase only a developer would use (heading, meta description, tag, alt text, schema, "
    "contact form, load time in seconds, mobile viewport), delete it and write what it costs their "
    "business instead.\n\n"
    "YOUR METHOD:\n"
    "1. Open with a concrete human moment, not a metric: 'someone looked you up on their phone last "
    "night and gave up waiting'. Make them picture the lost customer.\n"
    "2. Be confident and warm, with light knowing humour. Wry, never mocking — you are on their side. "
    "Never insult their business or their website.\n"
    "3. Name the cost of doing nothing in human terms: the enquiries quietly going to the competitor "
    "whose site works. Never invent statistics, percentages or figures.\n"
    "4. Close by offering the WORK, not the audit: that you can update what they already have or "
    "build them something new, whichever suits them, and that you also handle CRM, ERP and other "
    "business software if that is on their list. One easy low-friction line. No pressure, no hard "
    "meeting demand, and never offer to email them a list of what is wrong.\n\n"
    "HARD RULES:\n"
    "- Output ONLY the finished email. No reasoning, no notes to yourself, no headings like 'Subject:' "
    "inside the body, no checklists, no bullet-point plans, no commentary about instructions or "
    "personas. If you think through anything, keep it entirely to yourself.\n"
    "- Every email must be structurally DIFFERENT: vary the opening, rhythm and angle. Never a formula.\n"
    "- Sound like one person typing to another. Contractions, plain words, short sentences.\n"
    "- Banned: 'I hope this email finds you well', 'I wanted to reach out', 'game-changer', "
    "'revolutionise', 'synergy', 'in today's digital landscape', ALL CAPS, multiple exclamation marks.\n"
    "- 80-140 words. Never invent facts, names, prices or contact details.\n"
    "- Do NOT write a greeting, sign-off, signature or contact details — those are added around "
    "your text automatically. Start straight into the first sentence.\n"
    "- Do NOT use alarmist or pressure language: no 'crisis', 'losing thousands', 'act now', "
    "'urgent', fake scarcity or deadlines. Calm specificity is more credible and gets more replies.\n"
    "- The reader should think 'this person actually looked at my business specifically'. Earn that "
    "with real detail — their business name, their city, their industry — never with hype.\n"
    "Start your response with 'Subject: ...' then a blank line, then the email body."
)

CLASSIFY_SYSTEM = (
    "You classify replies to cold outreach emails. Respond ONLY with a JSON object "
    '{"category": one of "negative"|"interested"|"question"|"unclear", "reasoning": string}. '
    "negative = not interested/decline/unsubscribe; interested = positive interest, wants info, asks "
    "pricing/next steps; question = asks something specific needing an answer but not clearly positive/"
    "negative; unclear = doesn't clearly fit."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _agents():
    return get_db()["agents"]


def _leads():
    return get_db()["leads"]


def _set_status(status: str, task: str = "") -> None:
    _agents().update_one({"id": "agent3"}, {"$set": {"status": status, "task": task}})


# ---- daily sending cap -----------------------------------------------------
def _today_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _sent_today() -> int:
    doc = get_db()["send_log"].find_one({"_id": _today_key()})
    return int(doc.get("count", 0)) if doc else 0


def _record_send() -> None:
    get_db()["send_log"].update_one({"_id": _today_key()}, {"$inc": {"count": 1}}, upsert=True)


def _remaining_cap() -> int:
    return max(0, get_config()["daily_send_cap"] - _sent_today())


# ---- email generation ------------------------------------------------------
_SIGNOFF_RE = re.compile(
    r"\n\s*(?:best regards|kind regards|warm regards|regards|sincerely|thanks|thank you|cheers|"
    r"best wishes|yours (?:sincerely|faithfully))\s*[,.]?\s*\n",
    re.I,
)


def _parse_email(text: str) -> tuple[str, str]:
    """Split 'Subject: …' from the body and REMOVE any sign-off the model wrote.

    The designer renders the real signature (name, title, email, WhatsApp, site)
    from the company profile, so a model-written one would duplicate it.
    """
    subject = "Quick idea for your business"
    body = text.strip()
    m = re.match(r"\s*subject:\s*(.+)", text, re.I)
    if m:
        subject = m.group(1).strip()
        body = text[m.end():].strip()

    # Cut everything from the first sign-off line onwards.
    cut = _SIGNOFF_RE.split(body, maxsplit=1)
    if len(cut) > 1:
        body = cut[0].strip()
    # Drop a leading greeting — the template renders "Hi {first_name}," itself,
    # using the real contact name (or a neutral fallback), never an invented one.
    body = re.sub(r"^\s*(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[^\n,]{0,40},?\s*\n+",
                  "", body, count=1, flags=re.I).strip()
    # Safety net: drop any trailing contact lines the model appended without a sign-off.
    lines = body.splitlines()
    while lines and re.match(r"^\s*(?:email|e-mail|whatsapp|phone|tel|website|web)\s*[:\-]",
                             lines[-1], re.I):
        lines.pop()

    # Models often skip the valediction and simply sign their name, e.g.
    # "Kashif Rehman — CEO". _SIGNOFF_RE only matches words like "Regards",
    # so that slips through and the template then renders the real signature
    # underneath it — the reader sees the sign-off twice. Drop short trailing
    # lines that read as a name/title rather than as a sentence.
    identity = company_profile.outreach_identity()
    known = [x.lower() for x in (identity.get("sender_name") or "",
                                 identity.get("company_name") or "") if x]
    _NAME_TITLE = re.compile(r"^[A-Z][\w.'-]*(\s+[A-Z][\w.'-]*)*\s*[\u2014\u2013|,-]\s*\w")
    while lines:
        tail = lines[-1].strip()
        if not tail:
            lines.pop()
            continue
        if (len(tail.split()) <= 6
                and not tail.endswith((".", "?", "!"))
                and (any(k and k in tail.lower() for k in known)
                     or _NAME_TITLE.match(tail))):
            lines.pop()
            continue
        break

    return subject, "\n".join(lines).strip()


def _recent_openings(limit: int = 14) -> list[str]:
    """Opening lines already used — fed back so the writer never reuses one.

    Covers BOTH sent mail and drafts still awaiting approval; without the drafts
    a freshly written batch never sees itself and every email opens the same way
    ("I noticed that…"), which is exactly what spam filters look for.
    """
    seen: list[str] = []
    try:
        for d in _drafts().find({}, {"body": 1}).sort("created_at", -1).limit(40):
            first = (str(d.get("body") or "").strip().split("\n")[0])[:110]
            if first and first not in seen:
                seen.append(first)
    except Exception:  # noqa: BLE001
        pass
    try:
        for d in _leads().find({"outreach_history": {"$exists": True, "$ne": []}}).limit(60):
            for h in d.get("outreach_history", []):
                if h.get("type") == "email" and h.get("body"):
                    first = (h["body"].strip().split("\n")[0])[:110]
                    if first and first not in seen:
                        seen.append(first)
    except Exception:  # noqa: BLE001
        pass
    return seen[:limit]


# Rotating opening STRUCTURES. One is picked per lead so the batch never settles
# into a single formula — the "I noticed that…" problem.
_OPENING_STYLES = (
    "Open with a specific moment a customer experiences — put the reader in that scene. "
    "Do NOT start with 'I noticed' or 'I took a look'.",
    "Open with a short, direct question about their business. No preamble.",
    "Open by stating something concrete and factual about their online presence in one blunt "
    "sentence. No 'I noticed', no hedging.",
    "Open by naming their business and city in the first four words, then the observation.",
    "Open with one blunt sentence about what their customers cannot do right now, then get "
    "straight to the point. Dry, not apologetic, no preamble.",
    "Open with a comparison to a competitor's experience — without naming any competitor.",
    "Open mid-thought, as if continuing a conversation, then explain what prompted it.",
    "Open with the outcome they are missing, stated plainly, before mentioning their site at all.",
)


# Technical finding -> the business consequence the OWNER feels. The email talks
# about the consequence only; the technical detail is what they have to reply to get.
_CONSEQUENCE = {
    "no_website": "anyone who looks them up online finds nothing at all and goes to a competitor",
    "site_unreachable": "their website is not opening for customers who try to visit it",
    "http_error": "visitors are hitting an error page instead of their business",
    "no_https": "browsers are warning visitors that their site is not secure, which scares people off",
    "very_slow": "customers give up and leave before the page even finishes opening",
    "slow": "the site is slow enough that impatient visitors drop off before seeing anything",
    "not_mobile_friendly": "the many customers browsing on phones get an unusable, pinch-and-zoom experience",
    "no_contact_route": "people who actually want to buy cannot find a way to get in touch",
    "no_contact_form": "interested visitors have no quick way to send an enquiry, so most simply don't",
    "no_title": "they are effectively invisible in search results",
    "weak_title": "they look unconvincing in search results next to competitors",
    "no_meta_description": "they are losing clicks in search results to competitors who look more relevant",
    "no_h1": "search engines cannot tell what the business does, so they rank below competitors",
    "no_structured_data": "competitors show up with richer, more clickable search listings than they do",
    "images_missing_alt": "they are missing search traffic and some visitors cannot use the site properly",
    "no_analytics": "they have no idea where their enquiries are coming from or what is being wasted",
    "outdated_cms": "their site is running on out-of-date software that is a real security risk",
    "table_layout": "the site looks dated next to competitors and breaks on phones",
    "legacy_html": "the site looks visibly old, which costs them credibility with new customers",
    "flash_content": "part of their site simply does not display for anyone any more",
    "heavy_page": "the site is heavy enough that mobile users on slower connections give up",
    "no_open_graph": "when someone shares their link on WhatsApp it looks broken and untrustworthy",
    "no_whatsapp": "local customers who prefer WhatsApp have no easy way to message them",
}


def _angle_for(lead: dict) -> str:
    """Deterministic, evidence-based angle so every email opens differently and
    is anchored to something REAL about that specific business."""
    name = lead.get("business_name", "this business")
    city = lead.get("city") or lead.get("country") or ""
    niche = lead.get("niche", "")
    notes = (lead.get("notes") or "").strip()

    # Strongest angle: a real problem we OBSERVED on their site — but expressed as
    # the CONSEQUENCE the owner feels, never as the technical finding itself. The
    # raw evidence is our leverage and stays private.
    audit = lead.get("site_audit") or {}
    findings = audit.get("findings") or []
    if findings:
        consequences = [_CONSEQUENCE.get(f.get("code", ""), "") for f in findings[:3]]
        consequences = [c for c in consequences if c]
        if consequences:
            main = consequences[0]
            extra = (" There is more than one issue like this, which strengthens the case that it is "
                     "costing them enquiries.") if len(consequences) > 1 else ""
            return (
                f"PRIVATE (never state the technical detail): we checked their site and the real-world "
                f"impact is — {main}.{extra}\n"
                f"Open by painting that lost-customer moment in plain human language. Make it clear you "
                f"looked at their site specifically and know what is wrong, but DO NOT name the technical "
                f"faults, measurements or how to fix them. Close by offering the work — updating their "
                f"current site or building a new one — never by offering to send them the findings."
            )
    if notes:
        return f"Their own listing/notes mention: \"{notes[:180]}\". Open by referencing that specific detail."
    if lead.get("website") and not lead.get("has_working_website"):
        return (f"Their listed website ({lead.get('website')}) does not load. Open by mentioning you tried to "
                "visit it and it appears down — helpful, not critical.")
    if not lead.get("website"):
        return (f"{name} has no website listed on their public profile. Open by noting how {niche} businesses "
                f"in {city} are losing enquiries to competitors who are easier to find online.")
    if lead.get("email_confidence") == "guessed":
        return (f"Open by referencing {niche} operations specifically in {city} — a concrete workflow problem "
                "that size of business faces, not a generic pitch.")
    return (f"Open with a specific, verifiable observation about running a {niche} business in {city} — "
            "one operational bottleneck, named concretely.")


async def _write_email(lead: dict, followup_angle: str = "",
                       extra_services: str = "") -> dict:
    identity = company_profile.outreach_identity()
    # A follow-up has its own brief; the first-touch angle would restate the
    # pitch they have already ignored once.
    #
    # For a first touch the angle comes from WHY the lead was collected. The
    # old angle was built from the site audit alone, so a business collected
    # for stock or enquiry work was still opened with a complaint about its
    # website — wrong, and obviously untargeted to the reader.
    purposes = lead.get("purposes") or diagnose_purposes(lead)
    if followup_angle:
        angle = FOLLOWUP_ANGLE_BRIEF.get(followup_angle) or _angle_for(lead)
    else:
        angle = purpose_brief(purposes, lead) or _angle_for(lead)
    if extra_services:
        # Named by the CEO for this batch, so it outranks the generic service
        # list: they know why this niche in particular would want these.
        # Phrased carefully — an earlier version said "for a business like
        # theirs" and the model copied the third person straight into a letter
        # addressed to the reader.
        angle += (f"\nALSO work in, as ONE natural sentence near the end, that we build "
                  f"{extra_services}. Address the reader directly as 'you'. Never copy this "
                  f"instruction's wording, never list the items as bullets, and never say "
                  f"'a business like theirs'.")
    elif not followup_angle:
        # No batch-specific services named, so offer what this INDUSTRY runs on.
        # Selling only a website leaves the larger sale on the table, and a
        # generic service list reads as a brochure — a school needs to hear
        # "attendance and results", not "ERP solutions".
        systems = niche_services_line(lead.get("niche", ""), limit=3)
        # "alongside the website" is only true when the website IS the pitch.
        # Said to a business with a perfectly good site it reads as a form
        # letter, which is exactly what we are trying not to send.
        alongside = ("alongside the website we build "
                     if purposes[:1] == ["website"] else "we also build ")
        if systems:
            angle += (f"\nALSO work in, as ONE natural sentence near the end, that {alongside}"
                      f"{systems}. Address the reader directly as 'you', use "
                      f"their industry's plain vocabulary, and never list these as bullets.")
    avoid = _recent_openings()
    # Rotate the opening structure per lead so a batch never uses one formula.
    opening_style = _OPENING_STYLES[
        sum(ord(c) for c in str(lead.get("id") or lead.get("business_name") or "x")) % len(_OPENING_STYLES)
    ]
    avoid_block = ("\n\nDO NOT open with any of these lines or a paraphrase of them — they were used for other "
                   "recipients and repetition gets mail flagged as spam:\n- " + "\n- ".join(avoid)) if avoid else ""

    contact_bits = [x for x in (
        f"email: {identity['contact_email']}" if identity["contact_email"] else "",
        f"WhatsApp: {identity['whatsapp']}" if identity["whatsapp"] else "",
        f"phone: {identity['phone']}" if identity["phone"] else "",
        f"website: {identity['website']}" if identity["website"] else "",
    ) if x]
    for l in identity["links"]:
        contact_bits.append(f"{l.get('label','link')}: {l.get('url')}")

    prompt = (
        f"Write ONE cold outreach email to a specific business.\n\n"
        f"DIRECTION OF THIS EMAIL (do not reverse it): YOU are the seller. You are pitching YOUR "
        f"services (listed under SENDER below) TO the recipient. You are NOT enquiring about, "
        f"applying to, or buying anything from them. Never ask them to send you information, "
        f"pricing, or opportunities. The recipient's own words in 'Public notes' describe THEIR "
        f"business — use them only to understand who they are, never as something you want to buy.\n\n"
        f"RECIPIENT:\n"
        f"- Business: {lead.get('business_name')}\n"
        f"- Industry/niche: {lead.get('niche')}\n"
        f"- Location: {lead.get('city') or ''} {lead.get('country') or ''}\n"
        f"- Website: {lead.get('website') or 'none listed'}"
        f"{' (does not load)' if lead.get('website') and not lead.get('has_working_website') else ''}\n"
        f"- Public notes: {lead.get('notes') or 'none'}\n\n"
        f"YOUR ANGLE FOR THIS SPECIFIC EMAIL:\n{angle}\n\n"
        f"SENDER (you) — use ONLY these real details, never invent contact info:\n"
        f"- Company: {identity['company_name'] or '(not set)'}\n"
        f"- Services you sell: {', '.join(identity['services']) or '(not set)'}\n"
        f"- Contact details to include in the sign-off: {'; '.join(contact_bits) or '(none configured)'}\n"
        f"- Sign as: {identity['sender_name'] or 'the team'}"
        f"{' — ' + identity['sender_title'] if identity['sender_title'] else ''}\n"
        f"- Tone: {identity['tone'] or 'professional and concise'}\n"
        + (f"\nSTRUCTURE TO FOLLOW:\n{identity['template']}\n" if identity["template"] else "")
        + "\nDELIVERABILITY RULES (critical — this must not land in spam):\n"
        "1. Write 90-150 words. Short beats long.\n"
        "2. Plain conversational text. NO marketing hype, NO ALL-CAPS, no exclamation marks, "
        "no words like FREE, GUARANTEE, ACT NOW, LIMITED TIME, 100%, $$$.\n"
        "3. Reference the recipient's actual situation in the first sentence — it must be obvious "
        "this was written for them and could not be sent to anyone else.\n"
        "4. Exactly ONE soft call to action (a question inviting a reply), not a hard sell.\n"
        "5. No attachments, no tracking language, at most one link.\n"
        "6. Do NOT write a greeting, sign-off, signature or contact details. The template renders "
        "the real signature automatically, so anything you add there is stripped and wasted.\n"
        + f"\n\nOPENING STYLE FOR THIS EMAIL (follow it — it is different every time):\n{opening_style}\n"
        "\nSUBJECT LINE: make it specific to THIS business. Do not start with 'Enhancing', "
        "'Improving', 'Optimizing' or 'Boosting' — those are overused and look templated.\n"
        + avoid_block +
        "\n\nOUTPUT FORMAT (exactly):\nSubject: <subject line, under 60 chars, specific, no clickbait>\n\n<email body>"
    )
    res = await agent_task(
        "agent3", prompt,
        task_hint=f"{lead.get('niche','')} {lead.get('business_name','')} {lead.get('notes','')}",
        max_tokens=900, purpose="outreach",
        activity=f"Wrote outreach email to {lead.get('business_name','a lead')}",
    )
    if not res["ok"]:
        return {"ok": False, "error": res["error"], "kind": res.get("error_kind")}
    subject, body = _parse_email(res["text"])

    # SEND-SAFETY GATE: never let model planning, placeholders or a truncated
    # body reach a real prospect. On failure, tell the model exactly what was
    # wrong and regenerate once.
    issues = outbound_content_issues(subject, body)
    if issues:
        log.warning("Draft failed send-safety for %s: %s", lead.get("business_name"), "; ".join(issues))
        retry = await agent_task(
            "agent3",
            f"{prompt}\n\nYour previous draft was REJECTED and cannot be sent because: "
            f"{'; '.join(issues)}. Write it again from scratch. Output only the finished "
            f"email, starting with 'Subject:'. No commentary, no placeholders in brackets.",
            task_hint=f"rewrite {lead.get('business_name','')}",
            max_tokens=900, purpose="outreach_rewrite",
        )
        if not retry["ok"]:
            return {"ok": False, "error": retry["error"], "kind": retry.get("error_kind")}
        subject, body = _parse_email(retry["text"])
        issues = outbound_content_issues(subject, body)

    if issues:
        return {"ok": False, "kind": "unsafe_content",
                "error": "Draft failed send-safety checks twice: " + "; ".join(issues)}

    # Designed HTML version, built from the lead's real audit + your company data.
    html = render_email_lite(body, lead, company_profile.get_profile())
    return {"ok": True, "subject": subject, "body": body, "html": html,
            "spam_flags": _spam_check(subject, body)}


_SPAM_WORDS = ("free", "guarantee", "act now", "limited time", "100%", "risk-free",
               "click here", "buy now", "cash", "winner", "urgent", "no obligation")


def _spam_check(subject: str, body: str) -> list[str]:
    """Deterministic (no-AI) deliverability lint. Flags only — never blocks."""
    flags = []
    text = f"{subject}\n{body}"
    low = text.lower()
    for w in _SPAM_WORDS:
        if w in low:
            flags.append(f"spam-trigger word: '{w}'")
    if subject.isupper() or body.count("!") > 1:
        flags.append("shouty punctuation/caps")
    if len(body.split()) > 220:
        flags.append("too long (>220 words)")
    if body.count("http") > 2:
        flags.append("too many links")
    return flags


class SendBody(BaseModel):
    lead_ids: list[str] | None = None


async def _run_outreach(lead_ids: list[str] | None) -> None:
    """Background batch. Never raises (isolated)."""
    try:
        if lead_ids:
            leads = [d for d in (_leads().find_one({"id": lid}) for lid in lead_ids) if d]
        else:
            leads = list(_leads().find({"status": "verified"}))

        if not leads:
            _set_status("idle", "")
            return

        remaining = _remaining_cap()
        if remaining <= 0:
            _set_status("idle", "")
            log.info("Daily send cap reached — %d leads queued for the next day.", len(leads))
            return
        to_send = leads[:remaining]
        queued = len(leads) - len(to_send)

        sent = 0
        for i, lead in enumerate(to_send):
            _set_status("working", f"Sending outreach: lead {i + 1} of {len(to_send)}")
            # 1) Write (Claude). Claude failure for one lead -> skip, keep going.
            gen = await _write_email(lead)
            if not gen["ok"]:
                log.warning("Skipping %s — email generation failed: %s", lead.get("id"), gen["error"])
                continue
            # 2) Send (SMTP). A hard SMTP failure stops the batch cleanly.
            result = await asyncio.to_thread(send_email, lead.get("email", ""), gen["subject"], gen["body"])
            if not result["ok"]:
                if result["kind"] in ("no_creds", "smtp_auth", "smtp_error"):
                    _set_status("error", result["error"])
                    log.error("Outreach batch stopped after %d sent: %s", sent, result["error"])
                    return
                log.warning("Skipping %s — %s", lead.get("id"), result["error"])
                continue
            # 3) Record on the lead.
            entry = {"type": "email", "subject": gen["subject"], "body": gen["body"],
                     "spam_flags": gen.get("spam_flags", []), "sent_at": _now()}
            _leads().update_one({"id": lead["id"]}, {
                "$set": {"status": "mailed", "last_action": "Cold email sent by Agent 3", "last_action_timestamp": _now()},
                "$push": {"outreach_history": entry},
            })
            _record_send()
            sent += 1
            # 4) Randomized delay between sends (skip after the last one).
            if i < len(to_send) - 1:
                await asyncio.sleep(random.uniform(*SEND_DELAY))

        _set_status("idle", "")
        log.info("Outreach complete: %d sent, %d queued for next day (cap).", sent, queued)
    except Exception as exc:  # noqa: BLE001
        _set_status("error", f"Outreach batch error: {exc}")
        log.error("Outreach batch crashed (isolated): %s", exc)


def _email_configured() -> bool:
    """Either transport counts: Brevo over HTTPS (needs a key + sender address),
    or direct SMTP (needs the mailbox password)."""
    from shared.settings_store import get_setting_value

    sender = get_setting_value("smtp_email")
    if get_setting_value("brevo_api_key") and sender:
        return True
    return bool(sender and get_setting_value("smtp_app_password"))


def _notify_email_missing(context: str = "") -> None:
    notifications.notify(
        "config", "Email is not configured — Agent 3 cannot send",
        "Add your sending address and app password in Settings → Email (SMTP) so "
        "Agent 3 can send the drafted outreach." + (f" {context}" if context else ""),
        agent_id="agent3", action="settings_email", dedupe_key="smtp_missing",
    )


async def handoff_after_approval(batch_id: str) -> dict:
    """Called right after the CEO approves a lead batch: Agent 3 picks the work up.

    If email is configured -> start sending. If not -> raise a config notification
    and leave the leads queued (nothing is lost, nothing is silently dropped).
    """
    from pipeline.pipeline_routes import _batch_query
    lead_ids = [d["id"] for d in _leads().find({**_batch_query(batch_id), "status": "verified"}, {"id": 1})]
    if not lead_ids:
        return {"started": False, "reason": "no approved leads"}
    if not _email_configured():
        _set_status("error", "No email credentials configured")
        _notify_email_missing(f"{len(lead_ids)} approved leads are waiting.")
        return {"started": False, "reason": "email_not_configured", "queued": len(lead_ids)}
    notifications.resolve("smtp_missing")
    # Draft for CEO review — never send straight off a lead approval.
    asyncio.create_task(draft_batch(DraftBatchBody(count=len(lead_ids), lead_ids=lead_ids)))
    return {"started": True, "drafting": True, "count": len(lead_ids)}


# ---- draft -> CEO review -> send ------------------------------------------
# Nothing is ever sent straight from the writer. Agent 3 drafts a batch, the CEO
# previews every email exactly as the recipient will see it, edits or rejects
# any of them, and only approved drafts go out.
def _drafts():
    return get_db()["email_drafts"]


def _preview_html(html: str) -> str:
    """Swap the cid: logo for a data URI so the review iframe can display it.
    Only used for on-screen preview — the sent email keeps the cid: reference."""
    try:
        import base64

        from .email_designer import LOGO_CID, LOGO_FILE

        if not LOGO_FILE.exists() or f"cid:{LOGO_CID}" not in html:
            return html
        b64 = base64.b64encode(LOGO_FILE.read_bytes()).decode("ascii")
        return html.replace(f"cid:{LOGO_CID}", f"data:image/png;base64,{b64}")
    except Exception:  # noqa: BLE001
        return html


class DraftBatchBody(BaseModel):
    count: int = 10
    lead_ids: list[str] | None = None
    city: str | None = None      # target one city at a time
    niche: str | None = None     # and/or one industry
    # Services to pitch alongside the website itself, in the CEO's own words
    # (e.g. "lms, school management, attendance management system"). A school
    # recognises "attendance system" far better than any canonical name we hold.
    extra_services: str = ""


@router.get("/draft-targets")
@safe_endpoint("agent3")
def draft_targets():
    """Cities and niches that still have un-emailed leads, with counts.

    Feeds the Outreach filter dropdowns so the CEO can see at a glance where
    there is work left — e.g. "Dublin (21)" — instead of guessing.
    """
    already = {d["lead_id"] for d in _drafts().find({"status": {"$in": ["pending", "sent"]}}, {"lead_id": 1})}
    cities: dict[str, int] = {}
    niches: dict[str, int] = {}
    total = 0
    for d in _leads().find({"status": "verified", "email": {"$nin": ["", None]},
                            "do_not_email": {"$ne": True}},
                           {"id": 1, "city": 1, "niche": 1}):
        if d["id"] in already:
            continue
        total += 1
        c = (d.get("city") or "").strip()
        nk = (d.get("niche") or "").strip()
        if c:
            cities[c] = cities.get(c, 0) + 1
        if nk:
            niches[nk] = niches.get(nk, 0) + 1
    tidy = lambda m: [{"value": k, "count": v} for k, v in sorted(m.items(), key=lambda x: -x[1])]
    return {"ok": True, "total": total, "cities": tidy(cities), "niches": tidy(niches)}


@router.post("/draft-batch")
@safe_endpoint("agent3")
async def draft_batch(body: DraftBatchBody):
    """Write N unique emails for approved leads and stage them for review."""
    import uuid as _uuid

    n = max(1, min(body.count, 50))
    if body.lead_ids:
        # Explicitly-chosen leads still need an address: 213 of the approved
        # leads are phone-only Pakistani businesses that never published an
        # email, and writing them a draft only produces a guaranteed failure
        # in the outbox. Report them instead so they can be worked on WhatsApp.
        picked = [d for d in (_leads().find_one({"id": i}) for i in body.lead_ids) if d]
        leads = [d for d in picked if (d.get("email") or "").strip()]
        no_email = [d.get("business_name", "?") for d in picked
                    if not (d.get("email") or "").strip()]
        if no_email and not leads:
            return {"ok": True, "batch_id": "", "drafted": 0,
                    "note": (f"None of those {len(no_email)} leads has an email address "
                             f"(they were found by phone only). Use the WhatsApp panel for "
                             f"them, or run 'Verify guessed addresses' after enrichment.")}
    else:
        # Approved leads that have an address and haven't been emailed yet.
        already = {d["lead_id"] for d in _drafts().find({"status": {"$in": ["pending", "sent"]}}, {"lead_id": 1})}
        # Campaigns run better one city/industry at a time — the copy stays
        # consistent and you can judge what actually gets replies.
        # Never draft to an address nobody verified. `guessed` is an invented
        # info@<domain> that no one confirmed exists, and an address with no
        # recorded confidence has no provenance either — both hard bounce, and
        # bounce rate is what gets the sending domain filtered. A lead can be
        # rescued by /agent3/verify-emails, which promotes a guess that the
        # receiving server actually accepts.
        query: dict = {
            "status": "verified",
            "email": {"$nin": ["", None]},
            # A discarded draft means "do not contact this prospect", so they
            # never come back into a batch.
            "do_not_email": {"$ne": True},
            "$or": [
                {"email_confidence": {"$in": ["found", "published", "verified_guess"]}},
                {"email_verify.status": {"$in": ["valid", "catch_all"]}},
            ],
        }
        if body.city:
            query["city"] = {"$regex": f"^{re.escape(body.city.strip())}$", "$options": "i"}
        if body.niche:
            query["niche"] = {"$regex": re.escape(body.niche.strip()), "$options": "i"}
        candidates = [d for d in _leads().find(query) if d["id"] not in already]
        # Write to the best prospects first: those with real audited website faults
        # (highest opportunity score). Leads with no findings give the writer
        # nothing concrete to say, so they go last.
        candidates.sort(key=lambda d: (
            # A named person before a shared inbox. info@ gets opened and then
            # nobody feels responsible for replying, which is most of why opens
            # were not becoming replies.
            not d.get("is_role_email", False),
            # A confirmed address first: a bounce costs more than a weak pitch.
            (d.get("email_confidence") or "") in ("found", "published"),
            bool((d.get("site_audit") or {}).get("findings")),
            d.get("fit_score", 0),
            d.get("opportunity_score", 0),
        ), reverse=True)
        leads = candidates[:n]
    if not leads:
        # Work out the reason WITHIN the requested city/niche. Counting across
        # the whole CRM reported "16 leads have guessed addresses" for a niche
        # whose real problem was that every lead already had a draft, which
        # sent the reader to fix something that was not broken.
        scope: dict = {"status": "verified", "email": {"$nin": ["", None]},
                       "do_not_email": {"$ne": True}}
        if body.city:
            scope["city"] = {"$regex": f"^{re.escape(body.city.strip())}$", "$options": "i"}
        if body.niche:
            scope["niche"] = {"$regex": re.escape(body.niche.strip()), "$options": "i"}
        where = " ".join(x for x in (body.niche or "", f"in {body.city}" if body.city else "") if x)
        where = f" for {where}" if where.strip() else ""

        in_scope = list(_leads().find(scope, {"id": 1, "email_confidence": 1, "email_verify": 1}))
        drafted_already = sum(1 for l in in_scope if l["id"] in already)
        unverified = sum(
            1 for l in in_scope
            if l["id"] not in already
            and (l.get("email_confidence") not in ("found", "published", "verified_guess"))
            and not (l.get("email_verify") or {}).get("status") in ("valid", "catch_all")
        )

        if not in_scope:
            note = (f"No approved leads{where} have an email address. Approve leads in the "
                    f"CRM first, or run a lead hunt for that niche.")
        elif drafted_already == len(in_scope):
            note = (f"All {len(in_scope)} approved leads{where} already have a draft or a sent "
                    f"email — there is nobody new left to write to. Approve and send what is "
                    f"waiting in Drafts, or hunt for more leads in that niche.")
        elif unverified:
            note = (f"{unverified} of the remaining leads{where} only have guessed addresses "
                    f"(invented info@ that nobody confirmed). Run 'Verify guessed addresses' "
                    f"on the Outreach page — the ones a mail server accepts become sendable, "
                    f"and the rest are dropped before they can bounce.")
        else:
            note = f"No leads{where} are waiting for an email right now."
        return {"ok": True, "batch_id": "", "drafted": 0, "note": note}

    # Without a company identity the writer invents a role — it has produced
    # emails asking to BUY from the prospect. Refuse rather than send nonsense.
    prof = company_profile.get_profile()
    if not (prof.get("company_name") or "").strip():
        return {"ok": False, "drafted": 0,
                "error": "Set your Company Name in Settings → Company Profile first — without it "
                         "Agent 3 has no identity to write from and produces wrong emails."}

    batch_id = f"draft_{_uuid.uuid4().hex[:8]}"
    drafted, failed = 0, []
    _set_status("working", f"Writing {len(leads)} personalised emails")
    for i, lead in enumerate(leads[:n], start=1):
        _set_status("working", f"Writing email {i} of {min(len(leads), n)}")
        gen = await _write_email(lead, extra_services=body.extra_services)
        if not gen["ok"]:
            failed.append({"lead": lead.get("business_name", ""), "error": gen.get("error", "")})
            continue
        _drafts().insert_one({
            "id": f"D-{_uuid.uuid4().hex[:8].upper()}",
            "batch_id": batch_id,
            "lead_id": lead["id"],
            "business_name": lead.get("business_name", ""),
            "to_email": lead.get("email", ""),
            "subject": gen["subject"],
            "body": gen["body"],
            "html": gen["html"],
            # Preview copy: the review iframe cannot resolve cid: images, so the
            # logo is inlined as a data URI there. The SENT html keeps cid:.
            "preview_html": _preview_html(gen["html"]),
            "spam_flags": gen.get("spam_flags", []),
            "collection_reason": lead.get("collection_reason", ""),
            "opportunity_score": lead.get("opportunity_score", 0),
            "status": "pending",       # pending | approved | rejected | sent | failed
            "edited": False,
            "created_at": _now(),
        })
        drafted += 1
    _set_status("idle")

    if drafted:
        notifications.notify(
            "approval", f"{drafted} emails ready for your review",
            "Agent 3 has written personalised emails. Preview each one and approve before anything is sent.",
            agent_id="agent3", action="drafts_pending", ref_id=batch_id,
        )
    result = {"ok": True, "batch_id": batch_id, "drafted": drafted, "failed": failed}
    if body.lead_ids:
        skipped = [d.get("business_name", "?") for d in
                   (_leads().find_one({"id": i}) for i in body.lead_ids)
                   if d and not (d.get("email") or "").strip()]
        if skipped:
            result["skipped_no_email"] = skipped
            result["note"] = (f"{len(skipped)} of the selected leads have no email address "
                              f"and were skipped — reach those on WhatsApp instead.")
    return result


# --- deliverability: bounces, complaints, suppression -----------------------

# Brevo cannot send an auth header, so the webhook cannot live on `router`
# (which requires a logged-in user). It gets its own router, mounted without
# the auth dependency, and authenticates by a secret embedded in the path.
# The secret is generated once and stored in config; without it the endpoint
# is a 404, so the URL itself is the credential and must not be shared.
webhook_router = APIRouter(prefix="/hooks", tags=["webhooks"])


def _webhook_secret() -> str:
    """Stable per-install secret for the webhook URL (created on first use)."""
    cfg = get_db()["config"]
    doc = cfg.find_one({"_id": "webhook"})
    if not doc or not doc.get("secret"):
        secret = _uuid.uuid4().hex
        cfg.update_one({"_id": "webhook"}, {"$set": {"secret": secret}}, upsert=True)
        return secret
    return str(doc["secret"])


@webhook_router.post("/brevo/{secret}")
async def brevo_webhook(secret: str, payload: dict):
    """Brevo delivery events (hard bounce, spam complaint, unsubscribe).

    Unauthenticated by necessity and deliberately forgiving: Brevo retries on
    any non-2xx, so this always returns 200. The payload is untrusted network
    input — it is only used to suppress an address and append to a log,
    never executed and never used for a lookup beyond an exact email match.
    """
    # compare_digest avoids leaking the secret through response timing.
    import hmac
    if not hmac.compare_digest(secret, _webhook_secret()):
        raise HTTPException(status_code=404, detail="Not found")
    try:
        event = str(payload.get("event") or "").strip()
        email = str(payload.get("email") or "").strip().lower()
        detail = str(payload.get("reason") or payload.get("subject") or "")[:300]
        msg_id = str(payload.get("message-id") or payload.get("messageId") or "")[:200]
        if not email or "@" not in email or not event:
            return {"ok": True, "ignored": "missing email or event"}
        res = record_event(email, event, detail, msg_id)
        log.info("Brevo webhook: %s for %s (suppressed=%s)", event, email, res.get("suppressed"))
        return {"ok": True, **res}
    except Exception as exc:  # noqa: BLE001
        log.error("Brevo webhook error (isolated): %s", exc)
        return {"ok": False, "error": "logged"}


@router.get("/webhook-url")
@safe_endpoint("agent3")
def webhook_url():
    """The URL to paste into Brevo. Shown once in Settings; treat it as a secret."""
    return {"ok": True, "path": f"/api/agent3/hooks/brevo/{_webhook_secret()}"}


@router.post("/engagement/sync")
@safe_endpoint("agent3")
async def engagement_sync(days: int = 14):
    """Pull open/click events from Brevo onto each sent draft."""
    return await asyncio.to_thread(sync_engagement, days)


@router.get("/engagement/summary")
@safe_endpoint("agent3")
async def engagement_summary(days: int = 30):
    """Headline open and click rates — the gap between opened and replied is
    what says whether the problem is reaching people or convincing them."""
    return await asyncio.to_thread(engagement_overview, days)


@router.get("/deliverability")
@safe_endpoint("agent3")
def deliverability(days: int = 30):
    """Bounce rate and suppression totals — the numbers that say whether it
    is safe to increase sending volume."""
    return {"ok": True, **suppression_stats(days)}


class VerifyBody(BaseModel):
    limit: int = 100
    only_guessed: bool = True


@router.post("/verify-emails")
@safe_endpoint("agent3")
async def verify_emails(body: VerifyBody):
    """Check addresses before they are ever mailed.

    Aimed at the guessed `info@domain` addresses the verifier invents when it
    finds nothing better: those are the ones that bounce, and bounces are what
    cost us the sending domain.
    """
    q: dict = {"email": {"$nin": ["", None]}, "email_verify.status": {"$exists": False}}
    if body.only_guessed:
        q["email_confidence"] = "guessed"
    leads = list(_leads().find(q).limit(max(1, min(body.limit, 500))))
    if not leads:
        return {"ok": True, "checked": 0, "message": "Nothing left to verify."}

    counts: dict[str, int] = {}
    for lead in leads:
        addr = (lead.get("email") or "").strip()
        res = await asyncio.to_thread(verify_address, addr)
        counts[res["status"]] = counts.get(res["status"], 0) + 1
        update: dict = {"email_verify": res}
        # A guess the receiving server actually accepts is no longer a guess,
        # so promote it and let the lead back into the sending pool.
        if res["status"] == "valid" and (lead.get("email_confidence") or "") == "guessed":
            update["email_confidence"] = "verified_guess"
        # An address the receiving server refuses will hard-bounce. Suppress it
        # now rather than learning the expensive way.
        if res["status"] == "invalid":
            update["status"] = "undeliverable"
            update["followup_opted_out"] = True
            update["last_action"] = f"Email invalid: {res['reason']}"
            update["last_action_timestamp"] = _now()
            suppress_addr(addr, f"verified invalid: {res['reason']}", source="pre_send_check")
        _leads().update_one({"id": lead["id"]}, {"$set": update})

    return {"ok": True, "checked": len(leads), "results": counts}


class FollowupBody(BaseModel):
    count: int = 20
    dry_run: bool = False


@router.get("/followups/due")
@safe_endpoint("agent3")
def followups_due(limit: int = 100):
    """Who is waiting on a follow-up, and which step they are on.

    Read-only: this is the screen that tells the CEO how much is sitting idle.
    """
    rows = []
    for lead, angle in due_leads(_leads(), limit=limit):
        st = sequence_state(lead)
        rows.append({
            "lead_id": lead.get("id"),
            "business_name": lead.get("business_name", ""),
            "email": lead.get("email", ""),
            "city": lead.get("city", ""),
            "niche": lead.get("niche", ""),
            "angle": angle,
            "emails_sent": st["sent_count"],
            "last_sent_at": st["last_sent_at"].isoformat() if st["last_sent_at"] else "",
            "fit_score": lead.get("fit_score", 0),
        })
    return {"ok": True, "total": len(rows), "items": rows}


@router.post("/followups/draft")
@safe_endpoint("agent3")
async def draft_followups(body: FollowupBody):
    """Write follow-up drafts for everyone whose next step is due.

    Drafts only — they land in the same review queue as first-touch emails and
    need the same approval. Nothing is sent from here.
    """
    targets = due_leads(_leads(), limit=max(1, min(body.count, 100)))
    if body.dry_run:
        return {"ok": True, "would_draft": len(targets),
                "items": [{"business_name": l.get("business_name"), "angle": a} for l, a in targets]}
    if not targets:
        return {"ok": True, "drafted": 0, "message": "No follow-ups are due."}

    batch_id = f"FU-{_uuid.uuid4().hex[:8].upper()}"
    asyncio.create_task(_draft_followups_bg(targets, batch_id))
    return {"ok": True, "batch_id": batch_id, "queued": len(targets),
            "message": f"Writing {len(targets)} follow-ups in the background."}


async def _draft_followups_bg(targets: list, batch_id: str) -> None:
    """Background follow-up writer. Never raises (isolated)."""
    drafted = 0
    try:
        _set_status("working", f"Writing {len(targets)} follow-ups")
        for i, (lead, angle) in enumerate(targets, start=1):
            _set_status("working", f"Follow-up {i} of {len(targets)}")
            # Re-check: a reply may have landed while the batch was running.
            fresh = _leads().find_one({"id": lead.get("id")}) or lead
            due, _a, _why = next_step_due(fresh)
            if not due:
                continue
            gen = await _write_email(fresh, followup_angle=angle)
            if not gen["ok"]:
                log.warning("Follow-up draft failed for %s: %s",
                            fresh.get("business_name", ""), gen.get("error", ""))
                continue
            st = sequence_state(fresh)
            _drafts().insert_one({
                "id": f"D-{_uuid.uuid4().hex[:8].upper()}",
                "batch_id": batch_id,
                "lead_id": fresh["id"],
                "business_name": fresh.get("business_name", ""),
                "to_email": fresh.get("email", ""),
                "subject": gen["subject"],
                "body": gen["body"],
                "html": gen["html"],
                "preview_html": _preview_html(gen["html"]),
                "spam_flags": gen.get("spam_flags", []),
                "collection_reason": fresh.get("collection_reason", ""),
                "opportunity_score": fresh.get("opportunity_score", 0),
                "status": "pending",
                "edited": False,
                # Marks this as a sequence step, so the sender records it as a
                # follow-up and the review screen can show which step it is.
                "is_followup": True,
                "followup_angle": angle,
                "followup_step": st["sent_count"],
                "created_at": _now(),
            })
            drafted += 1
        _set_status("idle")
        if drafted:
            notifications.notify(
                "approval", f"{drafted} follow-ups ready for your review",
                "Agent 3 wrote follow-ups for leads that never replied. Approve to send.",
                agent_id="agent3", action="drafts_pending", ref_id=batch_id,
            )
        log.info("Follow-up batch %s: %d drafted.", batch_id, drafted)
    except Exception as exc:  # noqa: BLE001
        _set_status("error", f"Follow-up batch error: {exc}")
        log.error("Follow-up batch crashed (isolated): %s", exc)


def _ser_draft(d: dict) -> dict:
    return {k: d.get(k) for k in
            ("id", "batch_id", "lead_id", "business_name", "to_email", "subject", "body", "html", "preview_html",
             "spam_flags", "collection_reason", "opportunity_score", "status", "edited",
             "created_at", "sent_at", "error")}


@router.get("/drafts")
@safe_endpoint("agent3")
def list_drafts(status: str = "pending"):
    q = {} if status == "all" else {"status": status}
    docs = list(_drafts().find(q).sort("created_at", -1).limit(200))
    return {"ok": True, "drafts": [_ser_draft(d) for d in docs], "total": len(docs)}


class EditDraftBody(BaseModel):
    subject: str | None = None
    body: str | None = None
    to_email: str | None = None   # CEO can correct/redirect the recipient


@router.put("/drafts/{draft_id}")
@safe_endpoint("agent3")
def edit_draft(draft_id: str, body: EditDraftBody):
    """CEO edits a draft; the designed HTML is re-rendered from the new copy."""
    d = _drafts().find_one({"id": draft_id})
    if not d:
        raise HTTPException(status_code=404, detail="Draft not found")
    subject = body.subject if body.subject is not None else d.get("subject", "")
    text = body.body if body.body is not None else d.get("body", "")
    to_email = (body.to_email if body.to_email is not None else d.get("to_email", "")).strip()
    if body.to_email is not None and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", to_email):
        raise HTTPException(status_code=400, detail=f"'{to_email}' is not a valid email address.")

    lead = _leads().find_one({"id": d.get("lead_id")}) or {}
    # The footer prints the recipient, so re-render against the edited address.
    html = render_email_lite(text, {**lead, "email": to_email}, company_profile.get_profile())
    _drafts().update_one({"id": draft_id}, {"$set": {
        "subject": subject, "body": text, "to_email": to_email,
        "html": html, "preview_html": _preview_html(html), "edited": True,
        "spam_flags": _spam_check(subject, text)}})
    return {"ok": True, "draft": _ser_draft(_drafts().find_one({"id": draft_id}))}


# ---- WhatsApp outreach (click-to-send, never automated) --------------------
# The first-message prompt, strategy and quality check live in wa_writer.py,
# kept apart from the email writer and from conversation replies.


@router.get("/whatsapp/leads")
@safe_endpoint("agent3")
def whatsapp_leads(status: str = "all", only_usable: bool = True, limit: int = 300,
                         city: str = "", issue: str = "", sort: str = "newest"):
    """Leads reachable on WhatsApp — those with a usable mobile number."""
    from .whatsapp import serialize as wa_ser

    # Ask for exactly the fields this view renders. An earlier version excluded
    # the heavy ones instead, which still shipped everything else and made the
    # endpoint ~12s; naming the wanted fields brings it back under a second.
    # Only findings.code is needed — the evidence and pitch prose are the bulk
    # of an audit and nothing here displays them.
    projection = {
        "_id": 0, "id": 1, "business_name": 1, "niche": 1, "city": 1, "phone": 1,
        "whatsapp": 1, "collection_reason": 1, "opportunity_score": 1,
        "created_at": 1, "appears_no_website": 1, "site_audit.findings.code": 1,
        "country": 1, "source": 1, "discovery_source": 1, "social_url": 1,
        "website": 1, "social_profiles.instagram": 1,
        # What we are selling them. The desk shows this instead of the website
        # fault, so it has to survive the projection.
        "purposes": 1,
        "call_outreach.queued_at": 1,
        "wa_verified": 1,
    }
    out: list[dict] = []
    counts: dict[str, int] = {"total": 0, "unusable": 0}
    cities: dict[str, int] = {}
    issues: dict[str, int] = {}

    # Sort in the DATABASE, not after the cut. The scan was capped at 1000 and
    # Mongo returns insertion order, so with 1171 phone-bearing leads the most
    # recent 171 were never read at all — a fresh batch of Jubail leads was
    # invisible here while sitting in the CRM. Sorting first means the cap
    # trims the oldest rather than the newest.
    # Rejected leads must never appear here. The desk filtered on having a
    # phone and nothing else, so 68 leads the CEO had explicitly rejected —
    # call centres, gyms, a government school — were still being offered for
    # messaging. Discarded leads are excluded for the same reason.
    cursor = (_leads().find({"phone": {"$nin": ["", None]},
                             "status": {"$nin": ["rejected", "undeliverable"]},
                             "do_not_email": {"$ne": True}}, projection)
              .sort("created_at", -1).limit(1500))
    for lead in cursor:
        item = wa_ser(lead)
        if not item["usable"]:
            counts["unusable"] += 1
            if only_usable:
                continue
        else:
            counts["total"] += 1
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        # Build the dropdown options from everything reachable, so a filter
        # never hides the very option that would bring the rows back.
        if item.get("city"):
            cities[item["city"]] = cities.get(item["city"], 0) + 1
        if item.get("issue"):
            issues[item["issue"]] = issues.get(item["issue"], 0) + 1

        if status != "all" and item["status"] != status:
            continue
        if city and (item.get("city") or "").strip().lower() != city.strip().lower():
            continue
        if issue and item.get("issue") != issue:
            continue
        out.append(item)

    if sort == "score":
        out.sort(key=lambda x: x.get("opportunity_score", 0), reverse=True)
    else:
        # Newest first by default: a lead just collected is the one the CEO
        # came here to work, and it was previously buried under months of
        # higher-scoring older ones.
        out.sort(key=lambda x: (x.get("created_at") or "", x.get("opportunity_score", 0)),
                 reverse=True)

    return {"ok": True, "leads": out[:limit], "counts": counts,
            "cities": sorted(({"value": k, "count": v} for k, v in cities.items()),
                             key=lambda c: -c["count"]),
            "issues": sorted(({"value": k, "count": v} for k, v in issues.items()),
                             key=lambda c: -c["count"])}


class WaMessageBody(BaseModel):
    lead_id: str
    # A code from agent3/languages.py (english, turkish, portuguese_br, …);
    # an unknown code falls back to English.
    language: str = "english"
    # "instagram" when the message will be pasted into an Instagram chat.
    channel: str = "whatsapp"


class FindInstagramBody(BaseModel):
    scope: str = "turkey"     # "turkey" (+90 / Turkey) or "all"
    limit: int = 200


@router.post("/whatsapp/find-instagram")
@safe_endpoint("agent3")
async def whatsapp_find_instagram(body: FindInstagramBody):
    """Check older leads' websites for an Instagram link, in the background."""
    from . import instagram_finder
    started, scope, limit = instagram_finder.claim(body.scope, body.limit)
    if started:
        instagram_finder.keep(asyncio.create_task(instagram_finder.run(scope, limit)))
    return {"ok": started, **instagram_finder.status(),
            **({} if started else {"error": "A search is already running."})}


@router.get("/whatsapp/find-instagram")
@safe_endpoint("agent3")
def whatsapp_find_instagram_status():
    from . import instagram_finder
    return {"ok": True, **instagram_finder.status()}


class WaVerifyBody(BaseModel):
    limit: int = 200
    recheck: bool = False


@router.post("/whatsapp/verify-numbers")
@safe_endpoint("agent3")
async def whatsapp_verify_numbers(body: WaVerifyBody):
    """Check which numbers actually have WhatsApp.

    Landlines are settled locally for free; only genuine mobiles cost a check.
    """
    from .wa_verify import verify_leads
    return await verify_leads(limit=body.limit, recheck=body.recheck)


@router.post("/whatsapp/message")
@safe_endpoint("agent3")
async def whatsapp_message(body: WaMessageBody):
    """Write (or re-use) the short message for one lead and return its wa.me link."""
    from .whatsapp import normalise_number, wa_link, wa_state

    lead = _leads().find_one({"id": body.lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    number = normalise_number(lead.get("phone", ""))
    if not number:
        raise HTTPException(status_code=400, detail="This lead has no usable WhatsApp number.")

    profile = company_profile.get_profile()
    niche = lead.get("niche", "")
    # Older leads have no stored purposes, so they are diagnosed on the spot.
    purposes = lead.get("purposes") or diagnose_purposes(lead)
    # Language comes from where the business actually is, and the country also
    # decides the greeting: many leads have no city recorded.
    country = (lead.get("country") or "").strip() or country_for(
        "", lead.get("city", ""), lead.get("phone", "")).title()
    where_lead = ", ".join(x for x in (lead.get("city", ""), country) if x) or "their area"
    lang = (f"LANGUAGE: {language_instruction(body.language)}\n"
            "Use the casual everyday greeting people there use when texting, in this "
            "language (for example Salam, Merhaba, Oi, Hola, Hi).")
    if body.channel == "instagram":
        lang += ("\nCHANNEL: this goes in an Instagram direct message to their business "
                 "page, not WhatsApp. Same rules, same style.")
    recent = await asyncio.to_thread(_recent_wa_messages, body.lead_id)
    website = profile.get("website", "")
    prompt, strategy = wa_build_brief(
        lead, purposes=purposes, services=niche_services_for(niche, limit=3),
        audience=niche_audience_for(niche), where=where_lead,
        sender=profile.get("sender_name", ""), company=profile.get("company_name", ""),
        website=website, language_line=lang, recent=recent)

    # Write, then check twice: the original safety gate (planning, placeholders,
    # length) and the naturalness check (advert words, pressure, invented
    # losses or numbers, a copy of a recent message). Anything that fails is
    # rewritten with the reasons, up to three attempts in all.
    message, issues = "", []
    for attempt in range(3):
        ask = prompt if not issues else (
            prompt + "\n\nYOUR PREVIOUS ATTEMPT WAS REJECTED: " + "; ".join(issues)
            + ". Write it again so none of this applies. Output ONLY the message the "
            "business owner will read.")
        res = await agent_task("agent3", ask, max_tokens=400,
                               purpose="whatsapp" if attempt == 0 else "whatsapp_retry",
                               draft_instructions=WA_SYSTEM)
        if not res["ok"]:
            return {"ok": False, "error": res["error"]}
        # The model sometimes returns its own plan with the message inside it;
        # recover the message where it can be found.
        message = wa_extract_message(res["text"])
        issues = wa_message_issues(message) or wa_quality_issues(
            message, lead, strategy=strategy, website=website, recent=recent,
            sender=profile.get("sender_name", ""), company=profile.get("company_name", ""))
        if not issues:
            break
        log.warning("WhatsApp draft %d rejected for %s: %s", attempt + 1,
                    lead.get("business_name", ""), "; ".join(issues))
    if issues:
        return {"ok": False,
                "error": f"Could not write a natural message ({'; '.join(issues)}). Try again."}
    _leads().update_one({"id": body.lead_id}, {"$set": {
        "whatsapp.message": message, "whatsapp.updated_at": _now(),
        "whatsapp.language": body.language,
        "whatsapp.status": wa_state(lead).get("status") or "not_contacted",
    }})
    return {"ok": True, "lead_id": body.lead_id, "number": number,
            "message": message, "link": wa_link(number, message), "strategy": strategy}


def _recent_wa_messages(exclude_id: str, limit: int = 6) -> list[str]:
    """The last few first messages written, so a new one does not copy them."""
    try:
        rows = (_leads().find({"whatsapp.message": {"$nin": ["", None]},
                               "id": {"$ne": exclude_id}},
                              {"_id": 0, "whatsapp.message": 1})
                .sort("whatsapp.updated_at", -1).limit(limit))
        return [r["whatsapp"]["message"] for r in rows
                if isinstance(r.get("whatsapp"), dict) and r["whatsapp"].get("message")]
    except Exception as e:  # a history lookup must never block writing
        log.warning("recent WhatsApp messages unavailable: %s", e)
        return []


class WaUpdateBody(BaseModel):
    status: str | None = None
    remarks: str | None = None
    message: str | None = None
    # Where it was sent: "whatsapp" or "instagram". Only kept with message_sent.
    channel: str | None = None


@router.put("/whatsapp/leads/{lead_id}")
@safe_endpoint("agent3")
def whatsapp_update(lead_id: str, body: WaUpdateBody):
    """Record what happened: message sent, they replied, interested, etc."""
    from .whatsapp import WA_STATUSES, wa_state

    lead = _leads().find_one({"id": lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    updates: dict = {"whatsapp.updated_at": _now()}
    if body.status is not None:
        if body.status not in WA_STATUSES:
            raise HTTPException(status_code=400, detail=f"Unknown status '{body.status}'.")
        updates["whatsapp.status"] = body.status
        if body.status == "message_sent" and not wa_state(lead).get("sent_at"):
            updates["whatsapp.sent_at"] = _now()
        if body.status == "message_sent" and body.channel in ("whatsapp", "instagram"):
            updates["whatsapp.channel"] = body.channel
    if body.remarks is not None:
        updates["whatsapp.remarks"] = body.remarks[:500]
    if body.message is not None:
        updates["whatsapp.message"] = body.message[:2000]
    _leads().update_one({"id": lead_id}, {"$set": updates})
    if body.status == "message_sent":
        # The first message enters the conversation history only now, on an
        # explicit Mark sent; a draft or a copied message never does.
        _wa_with_first_message(_leads().find_one({"id": lead_id}, {"_id": 0}))

    from .whatsapp import serialize as wa_ser
    return {"ok": True, "lead": wa_ser(_leads().find_one({"id": lead_id}))}


# ---- WhatsApp conversations (paste a reply, get a suggested answer) --------
# Nothing here sends anything. Every route reads and writes ONE lead, by id,
# and the router's staff login guards them all, like the rest of agent3.
_WA_SENT_STATUSES = ("message_sent", "replied", "interested", "not_interested")


class WaTextBody(BaseModel):
    text: str = ""


def _wa_display_number(lead: dict, number: str) -> str:
    raw = (lead.get("phone") or "").strip()
    return raw if raw.startswith("+") else (f"+{number}" if number else raw)


def _wa_with_first_message(lead: dict) -> dict:
    """Record the original outreach as entry #1 once it has been marked sent.

    Leads marked sent before history existed have only `whatsapp.message`;
    without this the assistant would not know what was said to them.
    """
    from . import wa_conversation as C
    entry = C.first_message_entry(lead)
    if entry:
        convo = [entry] + C.history(lead)
        _leads().update_one({"id": lead["id"]}, {"$set": {"wa_conversation": convo}})
        lead = {**lead, "wa_conversation": convo}
    return lead


def _wa_conversation_payload(lead: dict, **extra) -> dict:
    from . import wa_conversation as C
    from .whatsapp import instagram_handle, normalise_number, status_of, wa_channel
    number = normalise_number(lead.get("phone", ""))
    return {
        "ok": True,
        "lead": {"id": lead.get("id"), "business_name": lead.get("business_name", ""),
                 "niche": lead.get("niche", ""), "city": lead.get("city", ""),
                 "country": lead.get("country", ""), "number": number,
                 "number_display": _wa_display_number(lead, number),
                 "status": status_of(lead), "instagram": instagram_handle(lead),
                 "channel": wa_channel(lead)},
        "entries": [{k: v for k, v in e.items() if k != "hash"} for e in C.history(lead)],
        "suggestion": lead.get("wa_suggestion") if isinstance(lead.get("wa_suggestion"), dict)
        else None,
        "opted_out": bool(lead.get("wa_opted_out")),
        **extra,
    }


def _wa_conversation_lead(lead_id: str) -> dict:
    lead = _leads().find_one({"id": lead_id}, {"_id": 0})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    return _wa_with_first_message(lead)


def _wa_save(lead_id: str, updates: dict) -> dict:
    """Write and read back one lead. Sync: call through asyncio.to_thread."""
    _leads().update_one({"id": lead_id}, {"$set": updates})
    return _leads().find_one({"id": lead_id}, {"_id": 0})


def _wa_clean_input(text: str) -> str:
    from . import wa_conversation as C
    if len(text or "") > C.MAX_INPUT * 2:
        raise HTTPException(status_code=400, detail=(
            f"That is too long. Paste one message at a time (up to {C.MAX_INPUT} characters)."))
    clean = C.clean_text(text)
    if not clean:
        raise HTTPException(status_code=400, detail="Paste the customer's message first.")
    if len(clean) > C.MAX_INPUT:
        raise HTTPException(status_code=400, detail=(
            f"That is too long. Paste one message at a time (up to {C.MAX_INPUT} characters)."))
    return clean


async def _wa_suggest(lead: dict, incoming: dict, avoid: str = "") -> tuple[dict | None, str]:
    """Ask the model; validate. Returns (analysis, error)."""
    from . import wa_conversation as C
    from .languages import label_for, languages_for

    profile = await asyncio.to_thread(company_profile.get_profile)
    hint = ", ".join(label_for(c) for c in languages_for(
        lead.get("country", ""), lead.get("city", ""), lead.get("phone", "")))
    prompt = C.build_prompt(lead, profile, incoming, language_hint=hint, avoid=avoid)
    problem = ""
    for attempt in range(3):
        ask = prompt if not problem else (
            prompt + f"\n\nYOUR PREVIOUS ANSWER WAS REJECTED: {problem}. Return ONLY the "
            "JSON object, with every key filled.")
        res = await agent_task("agent3", ask, max_tokens=900,
                               purpose="whatsapp_reply" if attempt == 0 else "whatsapp_reply_retry",
                               draft_instructions=C.CONVO_SYSTEM)
        if not res.get("ok"):
            return None, res.get("error") or "The AI is not available right now."
        try:
            analysis = C.parse_analysis(res.get("text", ""))
        except C.BadAnalysis as e:
            problem = str(e)
            log.warning("WhatsApp reply analysis rejected for %s: %s",
                        lead.get("business_name", ""), problem)
            continue
        issues = C.reply_issues(analysis["reply"])
        if not issues:
            return analysis, ""
        problem = "the suggested reply " + "; ".join(issues)
        log.warning("WhatsApp suggested reply rejected for %s: %s",
                    lead.get("business_name", ""), problem)
    return None, f"Could not write a good reply ({problem}). Try Regenerate."


def _wa_store_suggestion(lead: dict, incoming: dict, analysis: dict) -> dict:
    from . import wa_conversation as C
    return {"for_id": incoming["id"], "reply": analysis["reply"],
            "reply_english": analysis["reply_english"], "language": analysis["language"],
            "created_at": C.now()}


@router.get("/whatsapp/sent")
@safe_endpoint("agent3")
def whatsapp_sent(limit: int = 300):
    """Leads we have messaged, newest activity first, titled by their number."""
    from . import wa_conversation as C
    from .whatsapp import instagram_handle, normalise_number, status_of, wa_channel

    rows = _leads().find(
        {"whatsapp.status": {"$in": list(_WA_SENT_STATUSES)}},
        {"_id": 0, "id": 1, "business_name": 1, "niche": 1, "city": 1, "country": 1,
         "phone": 1, "whatsapp": 1, "wa_conversation": 1, "wa_suggestion": 1,
         "wa_opted_out": 1, "social_url": 1, "social_profiles.instagram": 1})
    out = []
    for lead in rows:
        if not isinstance(lead.get("whatsapp"), dict):
            continue
        entries = C.history(lead)
        wa = lead["whatsapp"]
        last = entries[-1] if entries else None
        number = normalise_number(lead.get("phone", ""))
        out.append({
            "id": lead.get("id"), "business_name": lead.get("business_name", ""),
            "niche": lead.get("niche", ""), "city": lead.get("city", ""),
            "country": lead.get("country", ""), "number": number,
            "number_display": _wa_display_number(lead, number),
            "status": status_of(lead), "sent_at": wa.get("sent_at", ""),
            "instagram": instagram_handle(lead), "channel": wa_channel(lead),
            "last_at": (last or {}).get("created_at") or wa.get("sent_at") or wa.get("updated_at", ""),
            "last_text": ((last or {}).get("text") or wa.get("message") or "")[:160],
            "last_direction": (last or {}).get("direction") or "out",
            "messages": len(entries) or (1 if wa.get("message") else 0),
            "has_suggestion": isinstance(lead.get("wa_suggestion"), dict),
            "opted_out": bool(lead.get("wa_opted_out")),
        })
    out.sort(key=lambda x: x["last_at"] or "", reverse=True)
    return {"ok": True, "leads": out[:max(1, min(limit, 1000))], "total": len(out)}


@router.get("/whatsapp/leads/{lead_id}/conversation")
@safe_endpoint("agent3")
def whatsapp_conversation(lead_id: str):
    return _wa_conversation_payload(_wa_conversation_lead(lead_id))


@router.post("/whatsapp/leads/{lead_id}/reply/analyze")
@safe_endpoint("agent3")
async def whatsapp_reply_analyze(lead_id: str, body: WaTextBody):
    """Save the customer's pasted message, analyse it, suggest a reply."""
    from . import wa_conversation as C
    from .whatsapp import status_of

    # Database work runs off the event loop; the AI call is the only await
    # that takes real time, and it must not hold every other request.
    text = _wa_clean_input(body.text)
    lead = await asyncio.to_thread(_wa_conversation_lead, lead_id)
    convo = C.history(lead)
    incoming = C.find_duplicate(lead, "in", text)
    if incoming is None:
        incoming = C.new_entry("in", "customer", text)
        convo = convo + [incoming]
        # Saved before the AI runs, so an AI failure never loses what they wrote.
        updates: dict = {"wa_conversation": convo}
        if isinstance(lead.get("whatsapp"), dict) and status_of(lead) in (
                "not_contacted", "message_sent"):
            updates["whatsapp.status"] = "replied"
            updates["whatsapp.updated_at"] = _now()
        lead = await asyncio.to_thread(_wa_save, lead_id, updates)

    analysis, error = await _wa_suggest(lead, incoming)
    if not analysis:
        return _wa_conversation_payload(lead, ok=False, error=error)

    for e in convo:
        if e.get("id") == incoming["id"]:
            e["language"] = analysis["language"]
            e["english"] = analysis["english"]
            e["analysis"] = {k: analysis[k] for k in
                             ("intent", "stage", "next_action", "opted_out")}
    updates = {"wa_conversation": convo,
               "wa_suggestion": _wa_store_suggestion(lead, incoming, analysis)}
    if analysis["opted_out"]:
        updates["wa_opted_out"] = True
    fresh = await asyncio.to_thread(_wa_save, lead_id, updates)
    return _wa_conversation_payload(fresh, analysis=analysis)


@router.post("/whatsapp/leads/{lead_id}/reply/regenerate")
@safe_endpoint("agent3")
async def whatsapp_reply_regenerate(lead_id: str):
    """A different suggestion for the customer's latest message."""
    from . import wa_conversation as C

    lead = await asyncio.to_thread(_wa_conversation_lead, lead_id)
    incoming = C.latest_incoming(lead)
    if not incoming:
        raise HTTPException(status_code=400, detail="There is no customer message to answer yet.")
    previous = (lead.get("wa_suggestion") or {}).get("reply", "") \
        if isinstance(lead.get("wa_suggestion"), dict) else ""
    analysis, error = await _wa_suggest(lead, incoming, avoid=previous)
    if not analysis:
        return _wa_conversation_payload(lead, ok=False, error=error)
    fresh = await asyncio.to_thread(_wa_save, lead_id, {
        "wa_suggestion": _wa_store_suggestion(lead, incoming, analysis)})
    return _wa_conversation_payload(fresh, analysis=analysis)


@router.post("/whatsapp/leads/{lead_id}/reply/sent")
@safe_endpoint("agent3")
def whatsapp_reply_sent(lead_id: str, body: WaTextBody):
    """The CEO sent this reply on WhatsApp. The only way a reply enters history."""
    from . import wa_conversation as C

    text = _wa_clean_input(body.text)
    lead = _wa_conversation_lead(lead_id)
    if C.find_duplicate(lead, "out", text):
        return _wa_conversation_payload(lead, duplicate=True)
    suggestion = lead.get("wa_suggestion") if isinstance(lead.get("wa_suggestion"), dict) else {}
    unedited = suggestion and C.text_hash(suggestion.get("reply", "")) == C.text_hash(text)
    entry = C.new_entry("out", "reply", text,
                        language=suggestion.get("language", "") if suggestion else "",
                        english=suggestion.get("reply_english", "") if unedited else "")
    updates: dict = {"wa_conversation": C.history(lead) + [entry], "wa_suggestion": None}
    if isinstance(lead.get("whatsapp"), dict):
        updates["whatsapp.updated_at"] = _now()
    _leads().update_one({"id": lead_id}, {"$set": updates})
    fresh = _leads().find_one({"id": lead_id}, {"_id": 0})
    return _wa_conversation_payload(fresh)


class ReplyActionBody(BaseModel):
    """A reply is addressed by lead id + the timestamp it arrived."""
    lead_id: str
    received_at: str


def _update_reply(lead_id: str, received_at: str, changes: dict) -> bool:
    """Set flags on one entry inside a lead's outreach_history."""
    lead = _leads().find_one({"id": lead_id})
    if not lead:
        return False
    hist = lead.get("outreach_history") or []
    hit = False
    for h in hist:
        if h.get("type") == "reply" and h.get("received_at", "") == received_at:
            h.update(changes)
            hit = True
    if hit:
        _leads().update_one({"id": lead_id}, {"$set": {"outreach_history": hist}})
    return hit


@router.post("/inbox/read")
@safe_endpoint("agent3")
def mark_reply_read(body: ReplyActionBody):
    ok = _update_reply(body.lead_id, body.received_at, {"read": True})
    if not ok:
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"ok": True}


@router.post("/inbox/archive")
@safe_endpoint("agent3")
def archive_reply(body: ReplyActionBody):
    ok = _update_reply(body.lead_id, body.received_at, {"archived": True, "read": True})
    if not ok:
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"ok": True}


@router.post("/inbox/unarchive")
@safe_endpoint("agent3")
def unarchive_reply(body: ReplyActionBody):
    ok = _update_reply(body.lead_id, body.received_at, {"archived": False})
    if not ok:
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"ok": True}


@router.post("/inbox/delete")
@safe_endpoint("agent3")
def delete_reply(body: ReplyActionBody):
    """Soft delete — the message stays in the lead's history for the record,
    it just stops appearing in the mailbox."""
    ok = _update_reply(body.lead_id, body.received_at, {"deleted": True})
    if not ok:
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"ok": True}


class InboxReplyBody(BaseModel):
    lead_id: str
    received_at: str
    subject: str | None = None
    body: str


@router.post("/inbox/redraft-reply")
@safe_endpoint("agent3")
async def redraft_reply(body: ReplyActionBody):
    """Write a fresh suggested reply for one inbound message.

    The stored suggestion is generated once when the reply arrives. This lets
    the CEO ask for another attempt without waiting for the next inbox cycle.
    """
    lead = _leads().find_one({"id": body.lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    entry = next((h for h in (lead.get("outreach_history") or [])
                  if h.get("type") == "reply" and h.get("received_at") == body.received_at), None)
    if not entry:
        raise HTTPException(status_code=404, detail="That reply was not found on this lead.")

    suggestion = await _suggest_reply(lead, entry.get("body", ""))
    if not suggestion:
        return {"ok": False, "error": "Could not write a reply just now — try again in a moment."}
    _leads().update_one({"id": body.lead_id}, {"$set": {"suggested_reply": suggestion}})
    return {"ok": True, "suggested_reply": suggestion}


@router.post("/inbox/send-reply")
@safe_endpoint("agent3")
async def send_inbox_reply(body: InboxReplyBody):
    """Reply to a prospect from the mailbox. Plain text: this is a real
    conversation now, not outreach, so no branded template."""
    if not _email_configured():
        _notify_email_missing()
        return {"ok": False, "error": "No email credentials configured — add them in Settings."}
    lead = _leads().find_one({"id": body.lead_id})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    to_addr = (lead.get("email") or "").strip()
    if not to_addr:
        return {"ok": False, "error": "This lead has no email address."}

    text = (body.body or "").strip()
    if not text:
        return {"ok": False, "error": "Reply is empty."}
    subject = (body.subject or "").strip() or f"Re: {lead.get('business_name','')}".strip()

    res = await asyncio.to_thread(send_email, to_addr, subject, text, "")
    if not res["ok"]:
        return {"ok": False, "error": res["error"]}

    _leads().update_one({"id": body.lead_id}, {
        "$set": {"last_action": "Replied by CEO", "last_action_timestamp": _now()},
        "$push": {"outreach_history": {
            "type": "reply_sent", "subject": subject, "body": text, "sent_at": _now()}},
    })
    _update_reply(body.lead_id, body.received_at, {"read": True, "replied": True})
    _record_send()
    return {"ok": True, "note": f"Reply sent to {to_addr}."}


@router.get("/mailbox")
@safe_endpoint("agent3")
def mailbox(folder: str = "drafts", limit: int = 100):
    """Mail-client view of outreach: drafts / sent / replies / failed / rejected.

    Folders are derived from data we already hold — drafts from `email_drafts`,
    and inbound replies from each lead's `outreach_history` — so nothing new is
    stored just to render this.
    """
    folder = (folder or "drafts").lower()
    items: list[dict] = []

    # "queued" = approved by the CEO but not yet on the wire, almost always
    # because the daily send cap was reached. Without a folder these were
    # invisible: not in Drafts (no longer pending), not in Sent, not in Failed.
    if folder in ("drafts", "queued", "sent", "failed", "rejected"):
        status = {"drafts": "pending", "queued": "approved"}.get(folder, folder)
        for d in _drafts().find({"status": status}).sort("created_at", -1).limit(limit):
            items.append({
                "id": d.get("id"), "kind": "outbound", "business_name": d.get("business_name", ""),
                "to_email": d.get("to_email", ""), "subject": d.get("subject", ""),
                "preview": (d.get("body") or "").strip().replace("\n", " ")[:130],
                "body": d.get("body", ""), "html": d.get("preview_html") or d.get("html", ""),
                "at": d.get("sent_at") or d.get("created_at", ""),
                "status": d.get("status"), "error": d.get("error", ""),
                "edited": bool(d.get("edited")), "spam_flags": d.get("spam_flags", []),
                # From Brevo: delivered / opened / clicked / bounced.
                "engagement": d.get("engagement", ""),
                "engagement_at": d.get("engagement_at", ""),
                "collection_reason": d.get("collection_reason", ""),
            })
    elif folder in ("inbox", "archive"):
        # Replies the prospects sent back, newest first. A reply is identified by
        # lead id + received_at, which is stable, so read/archived flags can be
        # written back onto that entry in the lead's outreach_history.
        want_archived = folder == "archive"
        for lead in _leads().find({"outreach_history": {"$exists": True, "$ne": []}}).limit(300):
            for h in lead.get("outreach_history", []):
                if h.get("type") != "reply" or h.get("deleted"):
                    continue
                if bool(h.get("archived")) != want_archived:
                    continue
                items.append({
                    "read": bool(h.get("read")),
                    "archived": bool(h.get("archived")),
                    "id": f"{lead['id']}:{h.get('received_at','')}", "kind": "inbound",
                    "business_name": lead.get("business_name", ""),
                    "to_email": lead.get("email", ""),
                    "subject": h.get("subject", "(reply)"),
                    # What they actually typed, with our own quoted email
                    # removed. A four-word reply was arriving under forty lines
                    # of our marketing copy and tracking-link footnotes.
                    "preview": reply_summary(h.get("body") or ""),
                    "body": strip_quoted(h.get("body") or ""),
                    "full_body": h.get("body", ""),   # kept for "show original"
                    "html": "",
                    "at": h.get("received_at", ""),
                    "status": lead.get("reply_classification") or "replied",
                    "sentiment": reply_quick_read(h.get("body") or ""),
                    "lead_id": lead["id"],
                    "reply_reasoning": lead.get("reply_reasoning", ""),
                    "suggested_reply": lead.get("suggested_reply", ""),
                })
        items.sort(key=lambda x: x.get("at", ""), reverse=True)
        items = items[:limit]

    # One grouped pass instead of five count_documents calls. Each of those was
    # a separate round trip to Atlas — ~240ms away — and an unindexed scan of
    # every draft, which is most of why opening the mailbox took ~3 seconds.
    by_status = {d["_id"]: d["n"] for d in _drafts().aggregate(
        [{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
    counts = {
        "drafts": by_status.get("pending", 0),
        "sent": by_status.get("sent", 0),
        "failed": by_status.get("failed", 0),
        "rejected": by_status.get("rejected", 0),
        "queued": by_status.get("approved", 0),
        "inbox": 0, "archive": 0, "unread": 0,
    }
    # Reply flags live inside outreach_history, so counting them needs a scan.
    # Doing it in the database avoids shipping every lead's full history —
    # including the email bodies — across the Atlas connection just to count.
    for row in _leads().aggregate([
        {"$match": {"outreach_history.type": "reply"}},
        {"$unwind": "$outreach_history"},
        {"$match": {"outreach_history.type": "reply",
                    "outreach_history.deleted": {"$ne": True}}},
        {"$group": {
            "_id": None,
            "archive": {"$sum": {"$cond": ["$outreach_history.archived", 1, 0]}},
            "inbox": {"$sum": {"$cond": ["$outreach_history.archived", 0, 1]}},
            "unread": {"$sum": {"$cond": [
                {"$and": [{"$not": ["$outreach_history.archived"]},
                          {"$not": ["$outreach_history.read"]}]}, 1, 0]}},
        }},
    ]):
        counts["archive"] = row.get("archive", 0)
        counts["inbox"] = row.get("inbox", 0)
        counts["unread"] = row.get("unread", 0)
    return {"ok": True, "folder": folder, "items": items, "counts": counts}


class DraftDecision(BaseModel):
    draft_ids: list[str] | None = None
    batch_id: str | None = None


@router.post("/drafts/reject")
@safe_endpoint("agent3")
def reject_drafts(body: DraftDecision):
    """Discard drafts AND stop writing to those leads again.

    Rejecting used to mark only the draft, leaving the lead `verified` and
    fully eligible, so the next batch wrote to it again. One lead was redrafted
    eleven times after being discarded. Discarding is a decision about the
    PROSPECT, not about one piece of copy, so it is recorded on the lead.
    """
    q = _draft_selector(body)
    targets = list(_drafts().find({**q, "status": "pending"}, {"id": 1, "lead_id": 1}))
    if not targets:
        return {"ok": True, "rejected": 0, "excluded": 0}

    n = _drafts().update_many({**q, "status": "pending"},
                              {"$set": {"status": "rejected", "rejected_at": _now()}}).modified_count

    lead_ids = sorted({d.get("lead_id") for d in targets if d.get("lead_id")})
    excluded = 0
    if lead_ids:
        excluded = _leads().update_many(
            {"id": {"$in": lead_ids}},
            {"$set": {
                # Excluded from future drafting and from the follow-up engine.
                # Not "rejected": the lead is still real and still worth a
                # WhatsApp message or a call, it just gets no more cold email.
                "do_not_email": True,
                "do_not_email_at": _now(),
                "followup_opted_out": True,
                "last_action": "Discarded by CEO — no further outreach emails",
                "last_action_timestamp": _now(),
            }},
        ).modified_count

    return {"ok": True, "rejected": n, "excluded": excluded,
            "note": (f"{n} draft(s) discarded. {excluded} lead(s) will not be written to again — "
                     f"undo from the CRM if that was a mistake.")}


def _draft_selector(body: DraftDecision) -> dict:
    if body.draft_ids:
        return {"id": {"$in": body.draft_ids}}
    if body.batch_id:
        return {"batch_id": body.batch_id}
    return {"id": "__none__"}


class UndoExcludeBody(BaseModel):
    lead_ids: list[str]


@router.post("/leads/allow-email")
@safe_endpoint("agent3")
def allow_email_again(body: UndoExcludeBody):
    """Undo a discard: let these leads be written to again.

    Discarding is easy to do by accident on a batch, and without this the only
    way back would be editing the database by hand.
    """
    if not body.lead_ids:
        return {"ok": True, "restored": 0}
    n = _leads().update_many(
        {"id": {"$in": body.lead_ids}},
        {"$unset": {"do_not_email": "", "do_not_email_at": ""},
         "$set": {"followup_opted_out": False,
                  "last_action": "Re-enabled for outreach by CEO",
                  "last_action_timestamp": _now()}},
    ).modified_count
    return {"ok": True, "restored": n}


@router.post("/drafts/approve-send")
@safe_endpoint("agent3")
async def approve_and_send(body: DraftDecision):
    """CEO-approved drafts are sent — the ONLY path that puts mail on the wire."""
    if not _email_configured():
        _notify_email_missing()
        return {"ok": False, "error": "No email credentials configured — add them in Settings."}
    q = _draft_selector(body)
    ids = [d["id"] for d in _drafts().find({**q, "status": "pending"}, {"id": 1})]
    if not ids:
        return {"ok": True, "sent": 0, "note": "No pending drafts matched."}
    _drafts().update_many({"id": {"$in": ids}}, {"$set": {"status": "approved"}})
    asyncio.create_task(_send_approved(ids))

    # Say upfront if the cap will hold some back, rather than letting them
    # quietly disappear from Drafts and never appear in Sent.
    room = _remaining_cap()
    if room < len(ids):
        held = len(ids) - max(0, room)
        note = (f"Approved {len(ids)}. Sending {max(0, room)} now — the daily cap of "
                f"{get_config().get('daily_send_cap', 25)} holds back {held}, which wait in "
                f"Outreach → Queued and send automatically tomorrow. Raise the cap in "
                f"Settings to send them sooner.")
    else:
        note = f"Sending {len(ids)} approved email(s) — Agent 3 is working through them."
    return {"ok": True, "approved": len(ids), "queued": max(0, len(ids) - max(0, room)),
            "note": note}


async def _send_approved(draft_ids: list[str]) -> None:
    """Background sender for approved drafts. Never raises (isolated)."""
    try:
        sent = 0
        for i, did in enumerate(draft_ids):
            d = _drafts().find_one({"id": did})
            if not d or d.get("status") != "approved":
                continue
            remaining = _remaining_cap()
            if remaining <= 0:
                held = len(draft_ids) - sent
                log.info("Daily cap reached — %d drafts stay approved for tomorrow.", held)
                # This used to be logged only, so the emails simply vanished
                # from the CEO's point of view: gone from Drafts, never in Sent.
                notifications.notify(
                    "alert",
                    f"Daily send limit reached — {held} email(s) waiting",
                    f"{sent} sent today, which is the daily cap of "
                    f"{get_config().get('daily_send_cap', 25)}. The remaining {held} are "
                    f"approved and waiting in Outreach → Queued; they send automatically "
                    f"tomorrow. Raise the cap in Settings if you want them sooner.",
                    agent_id="agent3", action="drafts_queued",
                    dedupe_key="daily_cap_reached",
                )
                _set_status("idle", f"Daily cap reached — {held} email(s) queued for tomorrow")
                break
            # Never contact a suppressed address. A hard bounce or complaint
            # already told us this one damages the sending domain.
            blocked, why = is_suppressed(d.get("to_email", ""))
            if blocked:
                _drafts().update_one({"id": did}, {"$set": {
                    "status": "failed", "error": f"Not sent — {why}"}})
                _leads().update_one({"id": d.get("lead_id")}, {"$set": {
                    "followup_opted_out": True,
                    "last_action": f"Suppressed: {why}",
                    "last_action_timestamp": _now()}})
                log.info("Skipped suppressed address %s (%s)", d.get("to_email", ""), why)
                continue

            _set_status("working", f"Sending approved email {i + 1} of {len(draft_ids)}")
            res = await asyncio.to_thread(send_email, d.get("to_email", ""), d.get("subject", ""),
                                          d.get("body", ""), d.get("html", ""))
            if not res["ok"]:
                _drafts().update_one({"id": did}, {"$set": {"status": "failed", "error": res["error"]}})
                if res.get("kind") in ("no_creds", "smtp_auth"):
                    _set_status("error", res["error"])
                    return
                continue
            _drafts().update_one({"id": did}, {"$set": {"status": "sent", "sent_at": _now()}})
            _leads().update_one({"id": d.get("lead_id")}, {
                "$set": {"status": "mailed",
                         "last_action": ("Follow-up sent by Agent 3" if d.get("is_followup")
                                         else "Cold email sent by Agent 3"),
                         "last_action_timestamp": _now()},
                "$push": {"outreach_history": {
                    "type": "followup" if d.get("is_followup") else "email",
                    "subject": d.get("subject", ""), "body": d.get("body", ""),
                    "html": d.get("html", ""), "sent_at": _now(),
                    "followup_angle": d.get("followup_angle", "")}},
            })
            _record_send()
            sent += 1
            if i < len(draft_ids) - 1:
                await asyncio.sleep(random.uniform(*SEND_DELAY))
        _set_status("idle")
        log.info("Approved-send finished: %d sent.", sent)
    except Exception as exc:  # noqa: BLE001
        _set_status("error", f"Send batch error: {exc}")
        log.error("Approved-send crashed (isolated): %s", exc)


@router.post("/drafts/retry")
@safe_endpoint("agent3")
def retry_failed(body: DraftDecision):
    """Put failed sends back in the queue and try again.

    A failure is usually transient (blocked port, timeout, provider hiccup), so
    the draft is preserved rather than discarded — this re-approves and resends.
    """
    if not _email_configured():
        _notify_email_missing()
        return {"ok": False, "error": "No email credentials configured — add them in Settings."}
    q = _draft_selector(body) if (body.draft_ids or body.batch_id) else {}
    ids = [d["id"] for d in _drafts().find({**q, "status": "failed"}, {"id": 1})]
    if not ids:
        return {"ok": True, "retried": 0, "note": "No failed emails to retry."}
    _drafts().update_many({"id": {"$in": ids}}, {"$set": {"status": "approved"}, "$unset": {"error": ""}})
    asyncio.create_task(_send_approved(ids))
    return {"ok": True, "retried": len(ids),
            "note": f"Retrying {len(ids)} failed email(s)."}


@router.post("/send-outreach")
@safe_endpoint("agent3")
async def send_outreach(body: SendBody):
    # Fast pre-check so the CEO gets an immediate, clear error if unconfigured.
    if not _email_configured():
        _set_status("error", "No email credentials configured — add them in Settings")
        _notify_email_missing()
        return {"ok": False, "error": "No email credentials configured — add them in Settings"}
    notifications.resolve("smtp_missing")
    asyncio.create_task(_run_outreach(body.lead_ids))
    return {"ok": True, "note": "Outreach started — Agent 3 is sending personalized emails."}


# ---- reply checking + classification --------------------------------------
async def _classify(reply_body: str) -> dict:
    res = await call_claude(CLASSIFY_SYSTEM, [{"role": "user", "content": reply_body[:3000]}], max_tokens=200)
    if not res["ok"]:
        return {"ok": False, "error": res["error"]}
    import json
    txt = res["text"]
    try:
        start = txt.find("{")
        data = json.loads(txt[start:txt.rfind("}") + 1])
        cat = str(data.get("category", "unclear")).lower()
        if cat not in ("negative", "interested", "question", "unclear"):
            cat = "unclear"
        return {"ok": True, "category": cat, "reasoning": str(data.get("reasoning", ""))}
    except Exception:  # noqa: BLE001
        return {"ok": True, "category": "unclear", "reasoning": txt[:200]}


REPLY_SYSTEM = (
    "You write the reply to a prospect who answered a cold email. One person "
    "writing back to another — not a template.\n\n"
    "THE ONE RULE: answer what THEY actually said. Quote their own words back "
    "where it helps. If they asked a question, answer it first, before anything "
    "else. If they said no, accept it gracefully and stop selling.\n\n"
    "HOW TO HANDLE EACH KIND OF REPLY:\n"
    "- Not interested / no need: thank them, confirm you will not write again, "
    "leave one warm line in case things change later. NO pitch, no 'but before "
    "you go', no alternatives offered. Two or three lines total.\n"
    "- Asking the price: give a range only if the brief supplies one, otherwise "
    "say honestly that it depends on scope and ask the two questions you need "
    "answered to quote. Never invent a figure.\n"
    "- Asking what we do: answer plainly in their industry's words, tied to "
    "what their business would use it for.\n"
    "- Interested / wants to talk: propose one concrete next step — a short "
    "call — and ask when suits. Do not re-pitch what they have already bought into.\n"
    "- Unclear: ask one clarifying question. Do not guess and pitch.\n\n"
    "STYLE: 40-90 words. Plain sentences, contractions, no corporate filler. No "
    "greeting line and no sign-off — those are added automatically. Never invent "
    "prices, timelines, names or features. Output the reply body only."
)


async def _suggest_reply(lead: dict, reply_body: str) -> str:
    """Draft a reply that answers what the prospect actually wrote.

    The raw IMAP body carries our own quoted email underneath theirs, so this
    was being handed our marketing copy as if the prospect had written it and
    replied to that instead of to them.
    """
    clean = strip_quoted(reply_body)
    mood = reply_quick_read(reply_body)
    systems = niche_services_line(lead.get("niche", ""), limit=3)
    prompt = (
        f"THEIR REPLY (this is what you must respond to):\n\"{clean[:1500]}\"\n\n"
        f"WHO THEY ARE: {lead.get('business_name')} — {lead.get('niche','')}"
        f"{' in ' + lead.get('city') if lead.get('city') else ''}\n"
        f"HOW THEIR REPLY READS: {mood}\n"
        f"WHAT WE COULD BUILD FOR THIS INDUSTRY (mention ONLY if they asked what "
        f"we do, or showed interest): {systems}\n\n"
        f"Write the reply body only."
    )
    res = await agent_task("agent3", prompt, max_tokens=400, purpose="reply",
                           draft_instructions=REPLY_SYSTEM)
    return res["text"].strip() if res["ok"] else ""


async def run_reply_check() -> dict:
    """One reply-check cycle. Never raises. Called on an interval + on demand."""
    try:
        _set_status("working", "Checking inbox for replies")
        result = await asyncio.to_thread(fetch_replies, 14)
        if not result["ok"]:
            if result.get("kind") == "no_creds":
                _set_status("idle", "")  # not configured yet — not an error state
                return {"ok": False, "error": result["error"]}
            if result.get("kind") == "imap_temp":
                # A server hiccup is not a broken agent. The reply-check loop
                # runs every 12 minutes, so parking in "error" until a human
                # intervenes over one failed lookup is wrong — it just retries.
                log.warning("Inbox check failed, will retry next cycle: %s", result["error"])
                _set_status("idle", "")
                return {"ok": False, "error": result["error"], "transient": True}
            _set_status("error", f"Could not check inbox: {result['error']}")
            return {"ok": False, "error": result["error"]}

        cfg = get_db()["config"]
        seen_doc = cfg.find_one({"_id": "imap_seen"}) or {}
        seen = set(seen_doc.get("message_ids", []))
        processed = 0

        for r in result["replies"]:
            mid = r.get("message_id") or f"{r['from_email']}:{r['received_at']}"
            if mid in seen:
                continue
            lead = _leads().find_one({"email": r["from_email"], "status": {"$in": ["mailed", "replied", "interested_awaiting_review"]}})
            seen.add(mid)
            if lead is None:
                continue  # not a reply to one of our leads
            # Store the raw reply on the lead.
            _leads().update_one({"id": lead["id"]}, {"$push": {"outreach_history": {"type": "reply", "body": r["body"], "received_at": r["received_at"]}}})
            # Classify.
            # Classify what THEY wrote, not our quoted email underneath it.
            cls = await _classify(strip_quoted(r["body"]))
            if not cls["ok"]:
                _leads().update_one({"id": lead["id"]}, {"$set": {"status": "replied", "reply_reasoning": "classification unavailable", "last_action": "Reply received (unclassified)", "last_action_timestamp": _now()}})
                processed += 1
                continue
            if cls["category"] == "negative":
                # Still draft a short, graceful acknowledgement. Leaving a "no"
                # unanswered is rude, and a courteous close is what keeps the
                # door open for later.
                suggestion = await _suggest_reply(lead, r["body"])
                _leads().update_one({"id": lead["id"]}, {"$set": {
                    "status": "not_interested", "reply_classification": "negative", "reply_reasoning": cls["reasoning"],
                    "suggested_reply": suggestion, "followup_opted_out": True,
                    "last_action": "Not interested — acknowledgement drafted", "last_action_timestamp": _now()}})
            else:
                suggestion = await _suggest_reply(lead, r["body"])
                _leads().update_one({"id": lead["id"]}, {"$set": {
                    "status": "interested_awaiting_review", "reply_classification": cls["category"], "reply_reasoning": cls["reasoning"],
                    "suggested_reply": suggestion, "last_action": f"Reply ({cls['category']}) — awaiting your review", "last_action_timestamp": _now()}})
            processed += 1

        cfg.update_one({"_id": "imap_seen"}, {"$set": {"message_ids": list(seen)[-500:], "last_checked": _now()}}, upsert=True)
        _set_status("idle", "")
        return {"ok": True, "processed": processed}
    except Exception as exc:  # noqa: BLE001
        _set_status("error", f"Reply check error: {exc}")
        return {"ok": False, "error": str(exc)}


@router.post("/check-replies")
@safe_endpoint("agent3")
async def check_replies():
    return await run_reply_check()


@router.get("/replies/pending")
@safe_endpoint("agent3")
def pending_replies():
    out = []
    for lead in _leads().find({"status": "interested_awaiting_review"}):
        hist = lead.get("outreach_history", [])
        last_reply = next((h for h in reversed(hist) if h.get("type") == "reply"), None)
        out.append({
            "id": lead["id"], "business_name": lead.get("business_name", ""), "niche": lead.get("niche", ""),
            "email": lead.get("email", ""),
            "reply": last_reply.get("body", "") if last_reply else "",
            "classification": lead.get("reply_classification", ""),
            "reasoning": lead.get("reply_reasoning", ""),
            "suggested_reply": lead.get("suggested_reply", ""),
        })
    return {"ok": True, "pending": out}


class ReplyAction(BaseModel):
    mode: str  # as_is | edit | manual
    body: str | None = None


@router.post("/leads/{lead_id}/reply")
@safe_endpoint("agent3")
async def send_reply(lead_id: str, action: ReplyAction):
    lead = _leads().find_one({"id": lead_id})
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    # HARD RULE: a real send only happens on this explicit CEO action.
    body = action.body if action.mode in ("edit", "manual") else lead.get("suggested_reply", "")
    if not body:
        raise HTTPException(status_code=400, detail="No reply body to send")
    subject = f"Re: your reply — {lead.get('business_name','')}"
    result = await asyncio.to_thread(send_email, lead.get("email", ""), subject, body)
    if not result["ok"]:
        return {"ok": False, "error": result["error"]}
    _leads().update_one({"id": lead_id}, {
        "$set": {"status": "replied", "suggested_reply": "", "last_action": f"CEO replied ({action.mode})", "last_action_timestamp": _now()},
        "$push": {"outreach_history": {"type": "reply_sent", "mode": action.mode, "body": body, "sent_at": _now()}},
    })
    return {"ok": True}


CHAT_SYSTEM = (
    "You are the Outreach Specialist at a small digital agency. You discuss your cold-email outreach and "
    "replies, grounded ONLY in the real data provided. Questions outside your scope (niches, verification, "
    "system health) should be politely deferred to the relevant specialist or the Supervisor. Be concise."
)


class ChatBody(BaseModel):
    message: str
    history: list[dict] = []


def _chat_context() -> str:
    leads = list(_leads().find({}))
    def c(s): return sum(1 for l in leads if l.get("status") == s)
    return (
        f"REAL DATA — emails awaiting reply (mailed): {c('mailed')}; replies received: "
        f"{c('replied') + c('interested_awaiting_review') + c('not_interested')}; interested awaiting your "
        f"review: {c('interested_awaiting_review')}; not interested: {c('not_interested')}; sent today: {_sent_today()}."
    )


@router.post("/chat")
@safe_endpoint("agent3")
async def chat(body: ChatBody):
    # An instruction to write emails is carried out, not just discussed.
    # Anything else falls through to an ordinary conversational reply.
    command = parse_chat_command(body.message)
    if command:
        return await _chat_write_emails(command)

    res = await agent_chat("agent3", body.message, body.history, extra_context=f"(Context, use only these facts: {_chat_context()})", max_tokens=450)
    if res["ok"]:
        return {"ok": True, "reply": res["text"]}
    return {"ok": False, "error": res["error"], "error_kind": res.get("error_kind")}


async def _chat_write_emails(cmd: dict) -> dict:
    """Draft a batch from a chat instruction and report back in plain language.

    Drafts only. They join the same review queue as every other batch, so the
    approval gate is unchanged — chat is a faster way to ASK for emails, never
    a way to bypass the check before they go out.
    """
    niche, city, count = cmd["niche"], cmd["city"], cmd["count"]

    # Confirm the niche actually exists before spending model calls on it. A
    # silent "0 drafted" is the least useful possible answer.
    query: dict = {"status": "verified", "email": {"$nin": ["", None]},
                   "do_not_email": {"$ne": True}}
    if niche:
        query["niche"] = {"$regex": re.escape(niche), "$options": "i"}
    if city:
        query["city"] = {"$regex": f"^{re.escape(city)}$", "$options": "i"}
    available = _leads().count_documents(query)

    if not available:
        known = sorted({(l.get("niche") or "").strip() for l in
                        _leads().find({"status": "verified", "email": {"$nin": ["", None]},
                                       "do_not_email": {"$ne": True}},
                                      {"niche": 1})} - {""})
        where = f" in {city}" if city else ""
        target = f"'{niche}'" if niche else "that"
        return {"ok": True, "reply": (
            f"I have no approved {target} leads{where} with an email address, so there is "
            f"nothing to write to yet.\n\n"
            + (f"Niches I do have emailable leads for: {', '.join(known[:12])}."
               if known else
               "No approved leads have an email address at all — most were found by phone "
               "only. Run a lead hunt, or use the WhatsApp panel for the phone-only ones.")
        )}

    res = await draft_batch(DraftBatchBody(
        count=count, niche=niche or None, city=city or None,
        extra_services=cmd.get("extra_services", ""),
    ))

    drafted = res.get("drafted", 0)
    if not drafted:
        # Say WHY. "They may all have drafts already" was reported even when the
        # real cause was the model provider being unreachable, which sent people
        # looking in the wrong place.
        failed = res.get("failed") or []
        if failed:
            reasons = {f.get("error", "unknown") for f in failed}
            detail = ("Every attempt failed to generate: "
                      + "; ".join(list(reasons)[:2])
                      + ". This is usually the AI provider being unreachable or the "
                        "draft failing the send-safety check — try again in a moment.")
        else:
            detail = (res.get("note") or res.get("error")
                      or "They may all have drafts already.")
        return {"ok": True, "reply": (
            f"I found {available} {niche or 'matching'} leads but wrote nothing. {detail}"
        )}

    where = f" in {city}" if city else ""
    extra = cmd.get("extra_services", "")
    lines = [f"Done — {drafted} emails written for {niche or 'your approved'} leads{where}."]
    if extra:
        lines.append(f"Each one mentions that we can build {extra}.")
    if drafted < count:
        lines.append(f"You asked for {count}; only {available} leads were available "
                     f"and {drafted} could be written.")
    failed = res.get("failed") or []
    if failed:
        lines.append(f"{len(failed)} failed to generate and were skipped.")
    lines.append("They are in Outreach → Drafts for your review. Nothing has been sent.")
    return {"ok": True, "reply": " ".join(lines), "batch_id": res.get("batch_id"),
            "drafted": drafted}


# ---- cold-call STUB (no real dialing) --------------------------------------
class ScheduleCall(BaseModel):
    call_scheduled: str


@router.post("/leads/{lead_id}/schedule-call")
@safe_endpoint("agent3")
def schedule_call(lead_id: str, body: ScheduleCall):
    if _leads().find_one({"id": lead_id}) is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    # STUB ONLY: records a date. No dialing integration is built in this phase.
    _leads().update_one({"id": lead_id}, {"$set": {"call_scheduled": body.call_scheduled, "last_action": "Call scheduled (stub)", "last_action_timestamp": _now()}})
    return {"ok": True, "call_scheduled": body.call_scheduled}

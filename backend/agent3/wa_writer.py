"""The first WhatsApp message to a business: written like a person, not a pitch.

The old writer worked to a single four-beat shape (who we are, the fault, what
it costs, a question, our website). Every lead got that same structure, so a
batch of messages to one trade read like a mail-merge, and owners treated them
as one: as adverts.

This module does the thinking before the model writes:

  * it picks a STRATEGY from the lead's evidence (no site, broken site, dated
    site, good site, or collected for a system such as booking or a CRM);
  * it lists only the facts we actually hold, so the model has nothing to
    embellish;
  * it varies the opening, length and formality per message;
  * after the model writes, `quality_issues` rejects what reads like an advert,
    invents a loss, or repeats a recent message, so the caller can regenerate.

Everything here is deterministic and model-free, so it is testable on its own.
"""

from __future__ import annotations

import random
import re

# ---------------------------------------------------------------------------
# The system prompt
# ---------------------------------------------------------------------------
WA_SYSTEM = (
    "You write the FIRST WhatsApp message from one business person to another. The reader "
    "is a local business owner who has never heard of us and reads this on a phone between "
    "customers.\n\n"
    "THE GOAL: it should read as if a real person noticed something relevant about THIS "
    "business and started a respectful conversation. It must not read like a marketing "
    "agency sending another copy-pasted pitch. Getting a reply matters more than selling "
    "anything in this message.\n\n"
    "HOW TO WRITE:\n"
    "- Short, natural sentences, the way people actually text. About 20 to 40 words is "
    "usually right; go a little longer only if the situation needs it.\n"
    "- Follow the STRATEGY in the brief. It was chosen from what we actually know about "
    "them.\n"
    "- Use ONLY the facts in the brief. Never invent a problem, a missing feature, lost "
    "customers, lost money, a statistic or a competitor.\n"
    "- Say who you are naturally (name and company), once, where it fits. Not a job title, "
    "not a company description.\n"
    "- Ask at most ONE easy question, one they can answer in a few words about their own "
    "business. Never ask for a meeting or a call in a first message.\n"
    "- Match the language and the level of formality named in the brief.\n\n"
    "NEVER:\n"
    "- Marketing words: solution(s), innovative, cutting-edge, leading, boost, grow your "
    "business, next level, digital presence, streamline, optimise, transform, the bare "
    "words ERP or CRM.\n"
    "- Urgency or pressure: limited time, today only, don't miss, act now, hurry.\n"
    "- Prices, discounts, offers, guarantees or 'free' anything.\n"
    "- Flattery as an opener ('your business looks amazing').\n"
    "- Filler: 'hope you are doing well', 'I wanted to reach out', 'I came across'.\n"
    "- Criticism. A broken site is asked about politely; a working site is never called "
    "bad.\n"
    "- Markdown, bullet points, hashtags, more than one emoji, or any link except our own "
    "website.\n\n"
    "BEFORE YOU ANSWER, check silently: Would a real person send this? Is it about THIS "
    "business? Is every fact in the brief? Does it sound like an advert? Is the question "
    "easy to answer? Is there any pressure? If any answer is wrong, rewrite it.\n\n"
    "OUTPUT: the finished message only, exactly as the owner will read it. No quotes, no "
    "labels, no plan, no word count, no notes."
)

# ---------------------------------------------------------------------------
# Evidence and strategy
# ---------------------------------------------------------------------------
_BROKEN = {"site_unreachable", "http_error"}

# A dated or weak site, said as an owner would see it. Each is something they
# can check on their own phone in ten seconds, which is what keeps it honest.
_DATED: tuple[tuple[str, str], ...] = (
    ("not_mobile_friendly", "their website does not adjust to a phone screen"),
    ("flash_content", "part of their website uses Flash, which no browser shows any more"),
    ("legacy_html", "their website is built with very old page code and looks dated"),
    ("table_layout", "their website uses an old table layout that does not fit phones"),
    ("outdated_cms", "their website runs an old WordPress version"),
    ("no_https", "their website shows a 'Not secure' warning in the browser"),
    ("very_slow", "their website takes a long time to open"),
    ("no_contact_route", "their website has no contact form, phone link or email link"),
)

# Collected because the business runs on a system we build.
_SYSTEM_PURPOSES = {"booking", "erp", "crm", "pos", "lms"}

# What the conversation is about, per system, as an owner would put it.
_PROCESS_TOPIC = {
    "booking": "how they take bookings and appointments",
    "erp": "how they keep track of orders and stock",
    "crm": "how they keep track of enquiries and follow-ups",
    "pos": "how they record daily sales and stock",
    "lms": "how they handle admissions, fees and attendance",
}

STRATEGIES = {
    "no_website": (
        "A - NO WEBSITE. Start a natural conversation about how customers find or contact "
        "them online today. You may mention, as a plain fact, that you could not find a "
        "website for them. Do not claim they are losing customers."
    ),
    "site_broken": (
        "B - WEBSITE NOT LOADING. Politely mention their website did not open when you "
        "tried, and ask whether it is down for maintenance or temporarily unavailable. Be "
        "helpful, not critical. Do not offer a rebuild in this message."
    ),
    "site_dated": (
        "C - WEBSITE LOOKS DATED. Mention the ONE specific observation from the facts, "
        "plainly and without judgement, and ask whether they have been thinking about "
        "updating it."
    ),
    "site_good": (
        "D - WEBSITE IS FINE. Do NOT suggest anything is wrong with their website. Open a "
        "conversation about something genuinely relevant to how this kind of business runs, "
        "using the topic in the brief, with a curious question."
    ),
    "systems": (
        "E - HOW THEY RUN THINGS. Start with a relevant, easy question about how they "
        "currently handle the topic in the brief. Do not pitch software or name a system; "
        "their answer is the conversation."
    ),
}

# How the message opens. Rotated so a batch to one trade never shares a shape.
_OPENINGS = (
    "Greet them, say who you are in half a sentence, then the observation and question.",
    "Greet them, go straight to the observation or question, and say who you are at the end.",
    "Greet them by the business name, then the observation, then who you are and the question.",
    "Greet them and open with the question itself, then one line on who you are and why you ask.",
)
_LENGTHS = ("about 20 to 30 words", "about 25 to 35 words", "about 30 to 40 words")


def _codes(lead: dict) -> set[str]:
    return {f.get("code") for f in (lead.get("site_audit") or {}).get("findings", []) or []
            if isinstance(f, dict)}


def dated_observation(lead: dict) -> str:
    """The one dated-site fact to mention, or "" if the site looks current."""
    codes = _codes(lead)
    for code, words in _DATED:
        if code in codes:
            return words
    return ""


def strategy_for(lead: dict, purposes: list[str]) -> str:
    """Which of the five approaches fits this lead, from evidence only."""
    if not (lead.get("website") or "").strip():
        return "no_website"
    if _codes(lead) & _BROKEN:
        return "site_broken"
    # Collected for a system: the site is not what we are here about, so the
    # conversation is about how they work, even if the site has a minor flaw.
    if purposes and purposes[0] in _SYSTEM_PURPOSES:
        return "systems"
    if dated_observation(lead):
        return "site_dated"
    return "site_good"


def verified_facts(lead: dict, strategy: str) -> list[str]:
    """Facts we actually hold about them. Nothing here is inferred."""
    facts: list[str] = []
    name = (lead.get("business_name") or "").strip()
    if name:
        facts.append(f"Business name: {name}")
    kind = (lead.get("category") or lead.get("niche") or "").strip()
    if kind:
        facts.append(f"Type of business: {kind}")
    rating, reviews = lead.get("rating"), lead.get("reviews_count")
    if rating and reviews:
        facts.append(f"Google Maps: {rating} stars from {reviews} reviews")
    elif reviews:
        facts.append(f"Google Maps: {reviews} reviews")
    if strategy == "no_website":
        facts.append("We could not find a website for them")
    elif strategy == "site_broken":
        facts.append(f"Their website ({lead.get('website')}) did not open when we tried it")
    elif strategy == "site_dated":
        facts.append(dated_observation(lead).capitalize())
    elif lead.get("website"):
        facts.append("They have a working website")
    return facts


def topic_for(lead: dict, purposes: list[str], services: list[str]) -> str:
    """What a D or E conversation is about."""
    for p in purposes or []:
        if p in _PROCESS_TOPIC:
            return _PROCESS_TOPIC[p]
    if services:
        return f"something like {services[0]}, if it fits how they work"
    return "how new customers usually reach them"


def formality_for(country: str) -> str:
    c = (country or "").lower()
    if any(k in c for k in ("united states", "usa", "australia", "new zealand", "canada",
                            "brazil", "brasil", "mexico", "philippines")):
        return "friendly and relaxed, like one owner texting another"
    if any(k in c for k in ("japan", "korea", "germany", "saudi", "emirates", "qatar",
                            "kuwait", "oman", "bahrain", "france", "turk")):
        return "polite and respectful, slightly formal"
    return "warm but businesslike"


def build_brief(lead: dict, *, purposes: list[str], services: list[str], audience: str,
                where: str, sender: str, company: str, website: str,
                language_line: str, recent: list[str] | None = None,
                rng: random.Random | None = None) -> tuple[str, str]:
    """The per-lead writing brief and the strategy chosen. Pure."""
    rng = rng or random.Random()
    strategy = strategy_for(lead, purposes)
    country = lead.get("country") or where
    parts = [
        language_line,
        f"WHO YOU ARE: {sender} from {company}.",
        f"WHO YOU ARE WRITING TO: {lead.get('business_name') or 'a local business'}, "
        f"in {where}.",
        "VERIFIED FACTS (the only facts you may state):\n- "
        + "\n- ".join(verified_facts(lead, strategy)),
        f"STRATEGY: {STRATEGIES[strategy]}",
    ]
    if strategy in ("site_good", "systems"):
        parts.append(f"TOPIC: {topic_for(lead, purposes, services)}.")
    if audience:
        parts.append(f"BACKGROUND, not a fact to state: their customers are probably "
                     f"{audience}.")
    parts += [
        f"OPENING: {rng.choice(_OPENINGS)}",
        f"LENGTH: {rng.choice(_LENGTHS)}.",
        f"TONE: {formality_for(country)}.",
        ("OUR WEBSITE: you may put " + website + " on its own last line if it helps them "
         "see we are real. Leave it out if the message reads more naturally without it.")
        if website else "Do not include any link.",
    ]
    if recent:
        parts.append("RECENT MESSAGES WE SENT OTHER BUSINESSES. Yours must not open or "
                     "read like these:\n- " + "\n- ".join(r[:140] for r in recent[:5]))
    return "\n\n".join(p for p in parts if p), strategy


# ---------------------------------------------------------------------------
# The check after writing
# ---------------------------------------------------------------------------
_ADVERT = re.compile(
    r"\b(innovative|cutting[- ]edge|state[- ]of[- ]the[- ]art|best[- ]in[- ]class|"
    r"world[- ]class|next level|game[- ]changer|skyrocket|boost your|grow your business|"
    r"take your business|digital presence|online presence|streamline|leverag\w+|"
    r"solutions?\b|revolutioni[sz]\w*|transform your|one[- ]stop|"
    r"we provide|we offer|we specialize|we specialise|our services|our team of experts|"
    r"leading (?:company|agency|provider))", re.I)
_PRESSURE = re.compile(
    r"\b(limited time|today only|act now|hurry|don'?t miss|last chance|"
    r"special offer|discount|free (?:of charge|consultation|audit|trial|demo)|guarantee\w*|"
    r"100% |risk[- ]free|book a call|schedule a (?:call|meeting)|hop on a call)", re.I)
_INVENTED_LOSS = re.compile(
    r"\b(losing|lost|lose|missing out on|miss out on)\s+(?:\w+\s+){0,2}"
    r"(customers?|clients?|patients?|money|sales|business|revenue|bookings?|enquir\w+|leads?)",
    re.I)
_CRITICISM = re.compile(
    r"\b(terrible|awful|bad website|poor website|ugly|outdated website|old-fashioned|"
    r"broken website|your site is bad)\b", re.I)
_SITE_IS_FINE_CLAIMS = re.compile(
    r"\b(outdated|dated|old|broken|not working|doesn'?t (?:work|load|open)|slow|"
    r"not mobile)\b", re.I)
_MONEY = re.compile(r"[$€£₹₨]|\b(?:rs\.?|pkr|usd|aed|sar|eur|inr|tl|r\$)\s*\d", re.I)
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?\s*%?")


def _allowed_numbers(lead: dict, website: str) -> set[str]:
    allowed = set()
    for value in (lead.get("rating"), lead.get("reviews_count")):
        if value not in (None, ""):
            allowed.add(str(value).rstrip("0").rstrip(".") if "." in str(value) else str(value))
            allowed.add(str(value))
    for text in (lead.get("business_name"), lead.get("website"), website,
                 lead.get("city"), lead.get("address")):
        allowed.update(re.findall(r"\d+(?:[.,]\d+)?", str(text or "")))
    return allowed


def _shingles(text: str, n: int = 3) -> set[tuple[str, ...]]:
    words = re.findall(r"\w+", (text or "").lower())
    return {tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def similarity(a: str, b: str) -> float:
    """Word-trigram overlap, 0..1. Names differ between leads, so a templated
    message still scores high because everything around the name repeats."""
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


TOO_SIMILAR = 0.5


def quality_issues(message: str, lead: dict, *, strategy: str, website: str = "",
                   recent: list[str] | None = None) -> list[str]:
    """Why this first message would read as an advert or a lie. Empty = fine.

    Runs after the existing safety gate (planning, placeholders, length), which
    still applies unchanged.
    """
    text = (message or "").strip()
    issues: list[str] = []
    if not text:
        return ["empty message"]
    if m := _ADVERT.search(text):
        issues.append(f"sounds like an advert ('{m.group(0)}')")
    if m := _PRESSURE.search(text):
        issues.append(f"puts pressure on them ('{m.group(0)}')")
    if m := _INVENTED_LOSS.search(text):
        issues.append(f"claims a loss we cannot verify ('{m.group(0)}')")
    if m := _CRITICISM.search(text):
        issues.append(f"criticises their business ('{m.group(0)}')")
    if strategy in ("site_good", "systems") and (m := _SITE_IS_FINE_CLAIMS.search(text)):
        if re.search(r"\b(site|website|page)\b", text, re.I):
            issues.append(f"suggests their working website has a problem ('{m.group(0)}')")
    if _MONEY.search(text):
        issues.append("mentions a price or money")
    allowed = _allowed_numbers(lead, website)
    for raw in _NUMBER.findall(text):
        num = raw.strip()
        bare = num.rstrip("%").strip()
        if num.endswith("%"):
            issues.append(f"states a percentage we cannot verify ({num})")
            break
        if bare not in allowed and bare.replace(",", ".") not in allowed:
            try:
                value = float(bare.replace(",", "."))
            except ValueError:
                continue
            if value > 10:
                issues.append(f"states a number that is not in our facts ({bare})")
                break
    if text.count("?") > 2:
        issues.append("asks too many questions")
    if text.count("!") > 2:
        issues.append("too many exclamation marks")
    words = len(text.split())
    if words > 70:
        issues.append(f"too long for a first message ({words} words)")
    for old in recent or []:
        if similarity(text, old) >= TOO_SIMILAR:
            issues.append("reads almost the same as a message we recently sent someone else")
            break
    return issues

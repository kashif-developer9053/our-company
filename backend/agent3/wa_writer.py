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
    "You write the FIRST WhatsApp message to a local business owner. It should read like "
    "a casual text from a real person who noticed one thing about their business and is "
    "curious, not like a company advertising itself.\n\n"
    "THE SHAPE: a short, casual greeting, ONE relevant observation about THIS business, "
    "and ONE simple question they can answer in a few words. That is the whole message. "
    "15 to 35 words.\n\n"
    "HOW TO WRITE:\n"
    "- Casual and natural, the way people really text. Plain everyday words. A greeting "
    "like 'Hi' or the local equivalent, never a formal one ('Dear Sir', 'Respected', "
    "'Greetings', 'I hope this message finds you well').\n"
    "- Follow the STRATEGY and OBSERVATION in the brief. They were chosen from what we "
    "actually know about them.\n"
    "- Use ONLY the facts in the brief. Never invent or assume a problem, a missing "
    "feature, lost customers, lost money, a statistic or a competitor.\n"
    "- Make the question feel natural and specific to them, not a scripted survey "
    "question.\n"
    "- Write in the language named in the brief, the way people there actually text.\n\n"
    "NEVER:\n"
    "- Introduce yourself. No name, no company name, no 'I'm from', no 'we are', no "
    "description of what we do. The conversation comes first; who we are can come later "
    "if they ask.\n"
    "- Any link, website or email address.\n"
    "- A sales pitch, an offer, or a request for a meeting or a call.\n"
    "- Marketing words: solution(s), innovative, cutting-edge, leading, boost, grow your "
    "business, next level, digital presence, streamline, optimise, transform, ERP, CRM.\n"
    "- Urgency or pressure, prices, discounts, guarantees or 'free' anything.\n"
    "- Flattery ('your business looks amazing') or filler ('I wanted to reach out', "
    "'I came across your business').\n"
    "- Criticism. A broken site is asked about kindly; a working site is never called bad.\n"
    "- More than one question, markdown, hashtags, or more than one emoji.\n\n"
    "BEFORE YOU ANSWER, check silently: Would a real person text this? Is it about THIS "
    "business? Is every fact in the brief? Is there any introduction, company name or "
    "link? Does it sound like an advert? Is the question easy to answer? If anything is "
    "wrong, rewrite it.\n\n"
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
        "A - NO WEBSITE FOUND. Start a natural conversation about how customers usually "
        "find or reach them. Do not claim or hint that they are losing customers."
    ),
    "site_broken": (
        "B - WEBSITE NOT LOADING. Kindly mention their website did not open when you tried, "
        "and ask whether it is down for maintenance. Helpful, never critical."
    ),
    "site_dated": (
        "C - WEBSITE LOOKS DATED. Mention the ONE observation from the facts plainly, "
        "without judgement, and ask a light question about it."
    ),
    "site_good": (
        "D - WEBSITE IS FINE. Do NOT suggest anything is wrong with their website. Ask "
        "something genuinely relevant to how this kind of business runs, using the topic."
    ),
    "systems": (
        "E - HOW THEY RUN THINGS. Ask a relevant, easy question about how they currently "
        "handle the topic. Do not pitch or name any software."
    ),
}

# The one thing the message is about, when the business itself (not its
# website) is the better opener. A missing website is a fact, not the only
# thing worth saying, and leading with it every time is what made batches
# read as the same template.
_BUSINESS_OBSERVATIONS = (
    "their Google reviews (use the exact rating or count from the facts)",
    "the kind of work they do, as a {kind} in {city}",
    "how busy a {kind} usually gets, phrased as a question rather than an assumption",
)

# How the message opens. Rotated so a batch to one trade never shares a shape.
_OPENINGS = (
    "A short casual greeting, then the observation, then the question.",
    "A short greeting using the business name, then the observation and question together.",
    "A short greeting, then go straight to the question with the observation folded into it.",
    "A short greeting, the question first, then the observation as the reason you ask.",
)
_LENGTHS = ("about 15 to 22 words", "about 20 to 28 words", "about 25 to 35 words")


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
    """Always casual; a touch more courteous where a bare 'Hi' reads as rude."""
    c = (country or "").lower()
    if any(k in c for k in ("japan", "korea", "germany", "saudi", "emirates", "qatar",
                            "kuwait", "oman", "bahrain", "france", "turk")):
        return "casual and friendly, with the everyday courtesy normal there (not formal)"
    return "casual and friendly, like one local business person texting another"


def observation_for(lead: dict, strategy: str, rng: random.Random) -> str:
    """The ONE thing this message is about.

    For a lead with no website, the website is mentioned only some of the
    time; otherwise the message is about the business itself.
    """
    kind = (lead.get("category") or lead.get("niche") or "business").strip()
    city = (lead.get("city") or "their area").strip()
    if strategy == "site_broken":
        return "their website did not open when you tried it"
    if strategy == "site_dated":
        return dated_observation(lead)
    if strategy == "no_website" and rng.random() < 0.4:
        return "you could not find a website for them (a plain fact, not a complaint)"
    choices = list(_BUSINESS_OBSERVATIONS)
    if not lead.get("reviews_count"):
        choices = choices[1:]
    return rng.choice(choices).format(kind=kind, city=city)


def build_brief(lead: dict, *, purposes: list[str], services: list[str], audience: str,
                where: str, sender: str, company: str, website: str,
                language_line: str, recent: list[str] | None = None,
                rng: random.Random | None = None) -> tuple[str, str]:
    """The per-lead writing brief and the strategy chosen. Pure.

    `sender`, `company` and `website` are accepted so the caller's signature
    stays stable, but none of them reach the model: the first message never
    introduces us or links anywhere. `quality_issues` enforces that.
    """
    rng = rng or random.Random()
    strategy = strategy_for(lead, purposes)
    country = lead.get("country") or where
    observation = observation_for(lead, strategy, rng)
    about_site = "website" in observation
    facts = verified_facts(lead, strategy)
    if not about_site and strategy in ("no_website", "site_good"):
        # The message is about the business this time; a website fact in
        # the list would pull the model straight back to it.
        facts = [f for f in facts if "website" not in f.lower()]
    parts = [
        language_line,
        f"WHO YOU ARE WRITING TO: {lead.get('business_name') or 'a local business'}, "
        f"in {where}.",
        "VERIFIED FACTS (the only facts you may state):\n- " + "\n- ".join(facts),
        f"STRATEGY: {STRATEGIES[strategy]}",
        f"THE ONE OBSERVATION TO MAKE: {observation}.",
    ]
    if not about_site:
        parts.append("Do not mention their website in this message.")
    if strategy in ("site_good", "systems"):
        parts.append(f"TOPIC FOR THE QUESTION: {topic_for(lead, purposes, services)}.")
    if audience:
        parts.append(f"BACKGROUND, not a fact to state: their customers are probably "
                     f"{audience}.")
    parts += [
        f"OPENING: {rng.choice(_OPENINGS)}",
        f"LENGTH: {rng.choice(_LENGTHS)}.",
        f"TONE: {formality_for(country)}.",
        "DO NOT introduce yourself, name yourself or any company, or include any link.",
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
# The first message never links anywhere.
_LINK = re.compile(
    r"https?://|\bwww\.|\b[\w-]+\.(?:com|net|org|io|co|pk|pro|biz|info|uk|ae|sa|tr|br|in)\b"
    r"|\b[\w.+-]+@[\w-]+\.\w+", re.I)
# Introducing ourselves, in English. Other languages are caught by the
# sender's and company's names, which an introduction always carries.
_INTRO = re.compile(
    r"\b(my name is|i'?m from|i am from|i work (?:at|for|with)|we are an?\b|we'?re an?\b|"
    r"our (?:company|agency|team|firm)|this is \w+ from)", re.I)
_FORMAL = re.compile(
    r"\b(dear (?:sir|madam|owner|team|valued)|respected (?:sir|madam)|greetings\b|"
    r"to whom it may concern|hope (?:this|my) message finds you|i hope you are doing well|"
    r"hope you(?:'re| are) (?:doing )?well)", re.I)
_QUESTION_MARKS = re.compile(r"[?؟？]")
MAX_WORDS = 42          # aim 15-35; a little slack so a good message is not lost


def _identity_words(sender: str, company: str) -> list[str]:
    """Words that would give away who we are: our names and company name."""
    words = [w for w in re.findall(r"\w+", sender or "") if len(w) >= 3]
    company = (company or "").strip()
    if company:
        words.append(company)
        first = company.split()[0]
        if len(first) >= 4:
            words.append(first)
    return words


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
                   recent: list[str] | None = None, sender: str = "",
                   company: str = "") -> list[str]:
    """Why this first message would read as an advert or a lie. Empty = fine.

    Runs after the existing safety gate (planning, placeholders, length), which
    still applies unchanged.
    """
    text = (message or "").strip()
    issues: list[str] = []
    if not text:
        return ["empty message"]
    if m := _LINK.search(text):
        issues.append(f"contains a link or address ('{m.group(0)}'); the first message has none")
    for word in _identity_words(sender, company):
        if re.search(rf"\b{re.escape(word)}\b", text, re.I):
            issues.append(f"introduces us ('{word}'); the first message names no one")
            break
    else:
        if m := _INTRO.search(text):
            issues.append(f"introduces us ('{m.group(0)}'); the first message names no one")
    if m := _FORMAL.search(text):
        issues.append(f"too formal ('{m.group(0)}'); keep it casual")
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
    if len(_QUESTION_MARKS.findall(text)) > 1:
        issues.append("asks more than one question")
    if text.count("!") > 2:
        issues.append("too many exclamation marks")
    words = len(text.split())
    if words > MAX_WORDS:
        issues.append(f"too long for a first message ({words} words; aim for 15-35)")
    for old in recent or []:
        if similarity(text, old) >= TOO_SIMILAR:
            issues.append("reads almost the same as a message we recently sent someone else")
            break
    return issues

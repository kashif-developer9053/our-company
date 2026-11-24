"""Continuous lead harvesting until a target number of QUALIFIED leads is met.

A lead only counts toward the target when BOTH are true:
  1. It has a real, verified way to contact them — an email actually published on
     their own site (never an `info@domain` guess) or a valid phone number.
  2. Its website has real, evidenced problems we can fix (site audit qualified).

The harvester runs several search rounds with varied query phrasings, because a
single search engine query caps out at ~20 results. It stops as soon as the
target is reached, the query variants run out, or the time budget expires — so
it never spins forever.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone

from shared.logger import get_logger

from .contact_enrichment import enrich_lead_emails
from .purposes import diagnose as diagnose_purposes
from .purposes import reason_line as purpose_reason
from .scraper import scrape_google_maps
from .service_targets import is_website_service
from .service_targets import qualifies as service_qualifies
from .site_auditor import audit_leads
from .social_miner import discover_social_businesses
from .website_miner import mine_business_websites

log = get_logger("agent1.harvester")




def _swept_niche(lead: dict, query: str = "") -> str:
    """What trade a swept business is, when no niche was searched for.

    A sweep asks about a place, so nothing names the trade. Maps puts it on
    the list card ("Solar energy company", "Furniture store") and the scraper
    already reads it — but that field also catches opening hours and phone
    numbers when the card shows no category, so anything of that shape is
    discarded rather than stored as a trade.
    """
    cat = str(lead.get("category") or "").strip()
    if not cat:
        return ""
    low = cat.lower()
    if any(x in low for x in ("open", "closes", "closed", "24 hours", "+", "·")):
        return ""
    if len(cat) > 60 or cat == (lead.get("business_name") or "").strip():
        return ""
    # The web crawler stores the SEARCH that found a business in `category`
    # (website_miner.py), so on a sweep that field reads "businesses in
    # Sialkot, Pakistan" — the query, not a trade. Maps is the only source
    # that puts a real category there.
    if query and cat.strip().lower() == query.strip().lower():
        return ""
    return cat

def _qualifies(service: str, lead: dict, sweep: bool) -> tuple[bool, str]:
    """Is this lead worth keeping, given what the hunt is looking for?"""
    if not sweep:
        # Not a sweep means the CEO named the service. A website hunt must
        # then return website leads only — see service_targets.qualifies.
        return service_qualifies(service, lead, allow_other=False)

    # A niche hunt asks for one trade, so what comes back is roughly right.
    # A sweep asks a whole town and gets software houses, chain branches and
    # government offices mixed in with the shops. Agent 2 would reject those
    # later anyway, so checking here only saves the audit — but it also keeps
    # the sweep's own count honest about what it actually found.
    from agent2.icp import classify
    verdict, why = classify(lead)
    if verdict != "keep":
        return False, why
    # An area sweep has no service to test against. The honest question is
    # whether the diagnosis found anything we could sell them — if it did not,
    # there is no message to write and the lead is worthless. A good website
    # is explicitly not a rejection here, which is the point of a sweep.
    if diagnose_purposes(lead):
        return True, ""
    return False, "nothing we can honestly sell them"

def _stamp_purpose(lead: dict, service: str) -> None:
    """Record WHY this lead was collected, so outreach can pitch the right thing.

    Every lead carries `purposes` — an ordered list of what we could honestly
    sell them, strongest first — and a plain-English `collection_reason` built
    from it. The outreach writers read `purposes`; nothing downstream has to
    re-derive the diagnosis from the audit, which is how messages about H1 tags
    used to reach businesses collected for CRM work.

    The service being hunted is passed as a bias, not a verdict: if it applies
    at all it leads the pitch, but a lead that only fits something else still
    gets pitched the thing that actually fits.
    """
    lead["service_target"] = service
    purposes = diagnose_purposes(lead, wanted=service)
    lead["purposes"] = purposes
    reason = purpose_reason(purposes, lead)
    # A website lead keeps the auditor's own summary, which names the actual
    # fault; for everything else the auditor has nothing useful to say.
    #
    # "Website hunt" is the service asked for, not necessarily what this lead
    # was kept for. A business with a sound site is now kept when we can sell
    # it something else, and handing it the audit summary labelled that lead
    # with a site fault it does not have — the exact mislabelling `purposes`
    # exists to prevent. Only use the audit when website really is the pitch.
    if (is_website_service(service) and purposes[:1] == ["website"]
            and (lead.get("site_audit") or {}).get("summary")):
        lead["collection_reason"] = lead["site_audit"]["summary"]
    elif reason:
        lead["collection_reason"] = reason

# Query shapes that surface different businesses for the same niche.
# An AREA SWEEP names no trade at all. The CEO asked for "a location, and all
# the niches there" — not furniture in Sialkot, then clothing in Sialkot, which
# is just a niche hunt wearing a hat.
#
# Maps answers a location-only query with whatever it has, mixed: on "businesses
# in Sialkot" it returned sports manufacturers, trading companies and
# enterprises together. The wording matters more than it looks. "shops in X"
# comes back full of shopping malls and Outfitters branches, and a bare "X"
# returns nothing at all, so both are avoided.
#
# The variety comes from asking the same place in different ways, and from
# naming the commercial districts where the small businesses actually are.
_AREA_TEMPLATES = (
    "businesses in {where}",
    "companies in {where}",
    "small businesses in {where}",
    "local business {where}",
    "family business {where}",
    "traders in {where}",
    "manufacturers in {where}",
    "suppliers in {where}",
    "services in {where}",
    "enterprises in {where}",
    # Proximity is how Maps ranks, so naming the commercial part of a town
    # surfaces businesses a centre-weighted search never reaches. These work
    # anywhere; the local district words come from _AREA_DISTRICTS below.
    "businesses main road {where}",
    "shops main market {where}",
    "businesses commercial area {where}",
    "businesses industrial area {where}",
    "businesses town centre {where}",
    "businesses high street {where}",
    "businesses old town {where}",
    "businesses station road {where}",
    "trading company {where}",
    "industries in {where}",
    "workshop {where}",
    "store {where} contact number",
    "office {where} phone number",
)

# District words are local. "Cantt", "Saddar" and "GT Road" name real
# commercial areas in Pakistan and return nothing in Trier; a sweep there was
# spending rounds on queries that could not match. Only the ones belonging to
# the country being swept are appended.
_AREA_DISTRICTS = {
    "pakistan": ("main bazar", "cantt", "saddar", "model town",
                 "satellite town", "civil lines", "gt road", "college road"),
    "india": ("main bazar", "civil lines", "mg road", "market road",
              "industrial estate"),
    "bangladesh": ("bazar", "new market", "industrial area"),
    "united arab emirates": ("industrial area", "souk", "deira", "free zone"),
    "saudi arabia": ("souq", "industrial city", "king fahd road"),
    "united kingdom": ("high street", "retail park", "industrial estate",
                       "trading estate"),
    "ireland": ("main street", "industrial estate", "retail park"),
    "germany": ("innenstadt", "gewerbegebiet", "hauptstrasse", "altstadt"),
    "united states": ("downtown", "main street", "business district"),
}


def _area_queries(country: str) -> tuple[str, ...]:
    """Location-only query templates, with the district words of that country.

    A sweep searches the PLACE, so the only variation available is how the
    place is described. Mixing in the wrong country's districts wastes rounds.
    """
    key = (country or "").strip().lower()
    local = ()
    # An empty country must not match: `"" in name` is true for every entry,
    # which quietly gave a sweep of an unnamed country Pakistani districts.
    if key:
        for name, words in _AREA_DISTRICTS.items():
            if key == name or key in name or name in key:
                local = words
                break
    return _AREA_TEMPLATES + tuple(
        "businesses " + w + " {where}" for w in local)

_QUERY_TEMPLATES = (
    "{niche} in {where}",
    "{niche} {where} contact",
    "best {niche} in {where}",
    "{niche} services {where}",
    "top {niche} companies {where}",
    "{niche} near {where}",
    "local {niche} {where}",
    "{niche} company {where} email",
    "affordable {niche} {where}",
    "{niche} {where} phone number",
    "list of {niche} in {where}",
    "{niche} directory {where}",
    "small {niche} business {where}",
    "{niche} {where} about us",
    # Maps ranks by proximity, so naming a sub-area surfaces businesses the
    # centre-weighted searches never return. This is the highest-yield way to
    # keep mining a niche the plain queries have exhausted.
    "{niche} main road {where}",
    "{niche} town centre {where}",
    "{niche} {where} branch",
    "new {niche} {where}",
    "{niche} clinic {where}",
    "private {niche} {where}",
    "{niche} centre {where}",
    "{niche} {where} opening hours",
    "family {niche} {where}",
    "{niche} specialist {where}",
    "24 hour {niche} {where}",
    "{niche} {where} reviews",
    "cheap {niche} {where}",
    "{niche} consultancy {where}",
)

# A round costs about 3-5 minutes, nearly all of it in Maps and the web
# crawler. At 30 minutes a hunt got through only ~6 rounds, which is not enough
# to reach a 20+ target once duplicates are excluded.
_DEFAULT_TIME_BUDGET = 3600  # seconds; a hard ceiling on one harvest run

# Consecutive rounds returning nothing new before we call a niche exhausted.
# This was 3, which quit far too early: once part of a niche is collected,
# every known business counts as "nothing new", so a niche that still had
# plenty left looked dead. The later query templates are the most
# differentiated, so it is worth pushing through a few empty rounds to reach
# them.
_BARREN_LIMIT = 6

# Businesses pulled per search round. Three filters run in series afterwards
# (already-known, verified contact, evidenced site problems), and they
# multiply, so a round wants as many businesses as it can afford.
#
# This was 40, on the reasoning that "one search returning 40 costs little
# more than one returning 20". Measured on the VPS, 2026-11-21, the same
# query at three sizes:
#
#     max_results=5  -> 147s, 5 leads
#     max_results=20 -> 249s, 20 leads
#     max_results=40 -> TIMED OUT at 336s, 0 leads
#
# It does not cost "little more". Maps delivers ten cards at a time and each
# batch needs a scroll and a settle, so the cost climbs with the count - and
# past some point the scrape never finishes at all. Asking for 40 was the one
# value that guaranteed a round produced nothing, which is why every round of
# a 30-minute hunt logged "Maps took too long" and found zero businesses while
# a bare 20-result scrape of the identical query worked fine.
#
# 20 is the largest size measured to complete, with 249s against a 300s
# ceiling. That margin is thinner than it looks, which is why the scraper now
# returns the cards it has when it runs short rather than discarding them -
# see _SCROLL_DEADLINE_S in scraper.py. Twenty businesses that arrive beat
# forty that do not.
_PER_ROUND = 20

# No single search may run longer than this. The time budget above is only
# tested BETWEEN rounds, so a round that never returns is never interrupted by
# it: a Maps scrape that hung took the whole hunt with it, and the CEO watched
# "Round 1: searching..." for thirty minutes. Each source now gets a ceiling,
# and a source that exceeds it is abandoned so the next template can run.
# 180s was still far too patient. Three sources run per round, so one round
# could legitimately take 9 minutes of total silence while the screen showed a
# single unchanged "Round N: searching..." line.
#
# This used to end: "A Maps scrape that is working finishes in well under a
# minute; one still going at 75s is wedged, not slow." That was measured from
# a developer machine, and it was wrong about the server. Six consecutive runs
# on the VPS, 2026-11-21, same query:
#
#     navigation:          2s, 4s, 29s, 31s, 48s, 58s
#     to a drawn feed:     59s, 61s, 69s
#
# All of them delivered businesses, with no HTTP error logged. A working Maps
# scrape on this machine routinely takes longer than the ceiling that was
# meant to catch a wedged one, so the ceiling was killing successes and the
# harvester reported them as empty markets.
#
# 120s sits above the slowest observed success (69s) plus the scraper's own
# retry headroom, and still well under the round budget. The variance is why
# it is not set near the mean: a limit near the average fails about half the
# time, and half the rounds of every hunt were the half that failed.
#
# Raised again after the scrape was measured working end to end: 115s, 118s,
# 121s and 126s for five leads on the VPS. 120s sat *below* three of those
# four successes, so the ceiling meant to catch a wedged source was instead
# discarding ordinary ones.
#
# 300s, matching the far-market ceiling. The distinction between home and
# distant queries was drawn when the difference was real (39s Lahore vs a
# 75s Memphis timeout), but the slowness measured since is the SERVER's, not
# the distance's: the scraper's own stages now sum to 250s in the worst case,
# and a Lahore scrape runs them too. A home ceiling below that would cancel
# a working Pakistani scrape - the market this business actually sells in.
# Raised from 300s on 2026-11-21. Measured on the production server the same
# day, the same query in both markets:
#
#     Lahore, Pakistan      260s  20 leads
#     Mississauga, Canada   254s  20 leads
#
# A 300s ceiling over a 254s scrape is 18% headroom, and the hunt log shows
# what that buys: "Maps took too long" at 307s and 340s on consecutive
# rounds, each one discarding a scrape that was nearly done. Until 2026-11-13
# there was no per-source timeout at all, which is when the 1,000-lead
# Tijuana list was collected - slow scrapes simply finished.
#
# The detail-lookup pass (see _DETAIL_BUDGET_S in scraper.py) adds up to 60s
# on top, so the ceiling has to cover scrape + enrichment with margin.
_SOURCE_TIMEOUT = 360  # seconds for one source in one round

# ...but 75s is measured from HERE. On 2026-11-18 a Memphis search timed out
# at 75s while a Lahore search returned five leads in 39s from the same
# server. The scraper was not wedged; the round trip to US results is simply
# longer, and 39s working leaves very little headroom. A hunt outside the home
# region was therefore failing on the clock, reporting it as an empty market.
#
# So distant work gets more time. With images blocked and detail pages read in
# parallel (see scraper.py) the usual case got much faster, and this ceiling is
# now only for the genuinely slow far-away query.
# Distant queries keep more headroom still: the figures above are for a US
# query from this server, which is already the "far" case, so 140s remains
# the right shape - comfortably above the 120s home ceiling.
# The measurements above ARE the far case - a US query from this server - so
# this is the number that governs in practice. 300s is roughly 2.4x the
# observed worst case, which is the right shape for a limit whose job is to
# catch a hang rather than to hurry a slow success.
_SOURCE_TIMEOUT_FAR = 360

# Where we are. Queries inside this country use the normal timeout; everything
# else gets the longer one, because distance to the result is the thing being
# paid for.
_HOME_COUNTRY = "pakistan"

# Consecutive rounds in which EVERY source timed out before we stop and say
# so. Two is enough to tell a blip from a pattern, and stopping there saves
# the four further rounds that taught us nothing about Memphis.
_TIMEOUT_ROUNDS_LIMIT = 2


def _timeout_for(where: str) -> int:
    """How long one source may take, given where we are searching."""
    return (_SOURCE_TIMEOUT if _HOME_COUNTRY in (where or "").lower()
            else _SOURCE_TIMEOUT_FAR)

# A whole round, all sources together. Even with each source under its own
# ceiling the round as a whole has to be bounded, or a slow-but-not-timing-out
# source on every one of 28 templates adds up to the full hour.
#
# This MUST stay above _SOURCE_TIMEOUT_FAR, or the round kills a source that
# is still inside its own allowance - and kills it at the moment it is about
# to answer, since the slow runs are the ones that queue behind the limit.
# At 150s against a 160s far-source ceiling that is exactly what happened:
# the source was permitted 160s by one rule and cut off at 150s by another.
#
# Maps alone can legitimately take 69s on this server (measured, see
# _SOURCE_TIMEOUT), so a round that also crawls websites and checks social
# pages needs real room. The time budget for the whole hunt, not this
# ceiling, is what stops a hunt running forever.
_ROUND_TIMEOUT = max(240, _SOURCE_TIMEOUT_FAR + 90)



# Below this many qualified leads a run is considered "thin" and tolerates far
# more empty rounds before giving up — the point at which persistence is worth
# most is precisely when little has been found.
_PERSIST_UNTIL = 20
# 12 was tuned for a city, where a barren round means "this phrasing missed"
# and the next template may still deliver. In a small town — Skardu has a few
# dozen hotels in total — barren means the place is genuinely exhausted, and
# sitting through 12 more rounds to prove it is how a hunt ran for an hour
# with nothing to show.
#
# Halving it to 6 on 2026-10-27 fixed Skardu and broke everything else,
# because _BARREN_LIMIT is also 6: the two were identical, so the "persist
# harder while the haul is thin" rule selected between two equal numbers and
# did nothing at all. A hunt for 50 leads that had found NONE gave up with
# exactly the same patience as one that had already found 40.
#
# Patience now scales with how empty the haul is, which is what the rule was
# always trying to express:
#
#     nothing found yet   -> _BARREN_LIMIT_EMPTY  (most stubborn)
#     under _PERSIST_UNTIL-> _BARREN_LIMIT_THIN
#     a decent pile       -> _BARREN_LIMIT
#
# Skardu still stops early: a few dozen hotels means the FIRST round returns
# businesses, so the hunt is not empty, and it falls to the thin limit rather
# than the stubborn one.
_BARREN_LIMIT_THIN = 7

# Nothing has qualified at all. Every remaining template is still untried
# against this market, and giving up here is what reports "no tattoo studios
# in Marseille" — a claim the hunt has not earned, since it never found any
# businesses to reject.
# Capped by the clock, not by taste: patience the budget cannot pay for is a
# promise the hunt breaks partway through. "Time budget reached after 13
# search rounds" was exactly that - the hunt wanted to keep going and ran out
# of hour. Derived so that raising a timeout can never silently re-create it.
_BARREN_LIMIT_EMPTY_WANTED = 12

# How many empty rounds a hunt that has found NOTHING will sit through.
# Twelve is what October allowed and what a city deserves, but it only counts
# if the clock can pay for it: at a 490s round, twelve rounds is 98 minutes
# against a 60-minute budget, so the hunt would stop at round 7 regardless of
# what the limit said. Derived from the budget so the two cannot disagree.
# Strictly less than the budget, not equal to it: a hunt whose last
# barren round ends exactly on the hour has no time left to report
# what it found, which is how a hunt ends in silence.
_BARREN_LIMIT_EMPTY = min(_BARREN_LIMIT_EMPTY_WANTED,
                          (_DEFAULT_TIME_BUDGET - _ROUND_TIMEOUT)
                          // _ROUND_TIMEOUT)

# A town is exhausted when searches keep returning businesses already seen.
# Once the first source in a round surfaces nothing new, running the other two
# over the same place usually costs minutes to find the same nothing — so the
# round is cut short and the next template tried instead.
_SKIP_EXTRA_SOURCES_WHEN_BARREN = True

# Consecutive web-crawl timeouts before the hunt stops asking it. See the
# comment in harvest_leads: a Seattle hunt spent 42 of 60 minutes on a crawler
# that timed out every single round.
_CRAWL_GIVE_UP_AFTER = 2

# The crawler used to get the same ceiling as Maps. It is not the same kind
# of source: Maps returns twenty businesses with phone numbers, while the
# crawler searches engines that have been answering 500 INKApi Error and 202
# throttled for days. In the Marseille hunt log it spent 11.5 MINUTES in
# round 1 and 2.3 more deciding it had found nothing, twice over, before the
# give-up rule fired - roughly 23 minutes of a 60-minute hunt, which is why
# that hunt ran out of time at 13 rounds instead of running out of patience.
#
# A round's budget belongs to the source that delivers. The crawler gets a
# quarter of it: enough to answer when it is working, not enough to spend the
# hunt when it is not.
_CRAWL_TIMEOUT_FRACTION = 0.25

# The Maps scraper is told to finish this long before its source ceiling, so
# it returns its businesses itself instead of being cancelled holding them.
# A Brisbane hunt on the server ran seven rounds of "Maps took too long" -
# each one a scrape that had read twenty businesses and was still checking
# their pages when the ceiling hit, and lost all twenty.
_SCRAPE_MARGIN_S = 20

# A hunt returning fewer than this has not really answered the question, so it
# escalates to nearby-area searches before reporting back.
_MIN_ACCEPTABLE = 20

# Used only for that escalation: same niche, deliberately looser geography.
_WIDEN_TEMPLATES = (
    "{niche} near {where}",
    "{niche} {country}",
    "best {niche} {country}",
    "{niche} services near {where}",
    "{niche} in {country} contact",
)
# Widening a sweep means the surrounding towns, not a broader trade. With an
# empty niche the templates above would render as " near Sialkot".
_AREA_WIDEN_TEMPLATES = (
    "businesses near {where}",
    "businesses in {country}",
    "small businesses {country}",
    "traders near {where}",
    "manufacturers in {country}",
)
_AUDIT_CONCURRENCY = 12      # sites audited in parallel (each is a light HTTP GET)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _site_domain(lead: dict) -> str:
    """The registrable-ish host of a lead's website, lowercased.

    Deliberately simple: strip scheme, www and path. Comparing hosts is enough
    to spot two branches sharing one site, and a full public-suffix parse would
    add a dependency for no gain here.
    """
    url = str(lead.get("website") or "").strip().lower()
    if not url:
        return ""
    url = re.sub(r"^https?://", "", url)
    url = url.split("/", 1)[0].split("?", 1)[0]
    if url.startswith("www."):
        url = url[4:]
    return url.strip(".")


def _mark_chain_branches(pool: dict, fresh: list[dict]) -> int:
    """Flag leads that are one location of a multi-branch group.

    When several DIFFERENT businesses in the same hunt publish the same
    website, they are branches of one organisation. The site belongs to the
    group, so the branch cannot commission work on it and a cold email reaches
    someone with no authority over what is being pitched.

    Counted across the WHOLE run, not one round: a Seattle search returned
    swedish.org and onemedical.com once each in any single round, but a hunt
    runs a dozen rounds and the same domains come back. `pool` is the running
    record of every business seen, which is why this is checked here rather
    than inside the scraper.

    Returns how many leads in `fresh` were newly flagged.
    """
    from agent2.icp import CHAIN_MIN_BRANCHES, mark_chain_branch

    # business-name -> domain, over everything seen so far plus this round.
    by_domain: dict[str, set] = {}
    for lead in list(pool.values()) + list(fresh):
        dom = _site_domain(lead)
        name = str(lead.get("business_name") or "").strip().lower()
        if dom and name:
            by_domain.setdefault(dom, set()).add(name)

    flagged = 0
    for lead in fresh:
        if lead.get("chain_branch"):
            continue
        dom = _site_domain(lead)
        others = by_domain.get(dom, set())
        if dom and len(others) >= CHAIN_MIN_BRANCHES:
            mark_chain_branch(
                lead,
                f"{len(others)} locations in this search share {dom} — a branch "
                f"of a larger group, so the website is not theirs to change")
            flagged += 1
    return flagged


def _lead_key(lead: dict) -> str:
    site = (lead.get("website") or "").strip().lower()
    if site:
        host = site.split("//")[-1].split("/")[0]
        return host[4:] if host.startswith("www.") else host
    return (lead.get("business_name") or "").strip().lower()


def has_real_contact(lead: dict) -> tuple[bool, str]:
    """A contact route we actually observed — never a guessed address.

    "Guessed" means `info@<domain>` invented purely because the domain resolves.
    Nobody checked that the mailbox exists, so these are the addresses that hard
    bounce, and bounce rate is what gets a sending domain filtered.

    This gate is about EMAILABILITY specifically. A listed phone number is a
    real contact route, but it does not make a guessed address safe to mail —
    an earlier version accepted the lead on the strength of the phone and then
    the outreach agent mailed the invented address anyway. A phone-only lead is
    therefore kept only when it carries no fabricated email to mail.
    """
    email = (lead.get("email") or "").strip()
    confidence = (lead.get("email_confidence") or "").strip().lower()
    source_url = (lead.get("email_source_url") or "").strip()

    if email:
        # Observed on the site, or reported by a miner that recorded where.
        if confidence in ("found", "published") or source_url:
            return True, f"published email {email}"
        if confidence == "verified_guess":
            # A pattern address the receiving mail server confirmed exists.
            return True, f"verified address {email}"
        if confidence == "guessed":
            return False, f"only a guessed address ({email}) — not verified, likely to bounce"
        # Blank confidence means nothing recorded the provenance. Treating that
        # as "published" is how invented addresses slipped through before, so
        # an unattributed address is not trusted.
        return False, f"email {email} has no recorded source — cannot confirm it is real"

    phone = (lead.get("phone") or "").strip()
    if phone:
        return True, f"listed phone {phone}"
    if lead.get("whatsapp"):
        return True, "WhatsApp contact"
    return False, "no verified contact method (guessed addresses don't count)"


def _count_wrong_contact(rejected: dict, why: str) -> None:
    """Count a contact-type rejection, and say which kind it was.

    "31 skipped — not the contact type you asked for" told the CEO nothing
    they could act on. Landline-only and no-email are different problems with
    different fixes, so they are counted apart.
    """
    rejected["wrong_contact_type"] += 1
    if "landline" in why or "no phone" in why:
        rejected["contact_landline"] = rejected.get("contact_landline", 0) + 1
    elif "no email" in why:
        rejected["contact_no_email"] = rejected.get("contact_no_email", 0) + 1


# A hunt whose prospects are all being thrown out for their contact type does
# not improve by searching longer: UK estate agents list landlines, and a
# business with no website rarely publishes an email. After this many such
# prospects with none kept, the hunt stops and says so instead of using the
# whole hour.
_CONTACT_MISMATCH_AFTER = 10


def _contact_word(want: str, article: bool = False) -> str:
    if (want or "").strip().lower() == "whatsapp":
        return "a mobile number" if article else "mobile number"
    return "an email address" if article else "email address"


def wanted_contact(lead: dict, want: str) -> tuple[bool, str]:
    """Does this lead have the kind of contact the CEO asked to collect?

    `want` is "both" (either will do), "email", or "whatsapp". Running an
    email campaign and collecting 213 phone-only businesses wastes the hunt;
    so does filling the WhatsApp desk with Tijuana switchboards when the plan
    was to email.

    "whatsapp" means a number that can actually hold an account — a landline
    cannot, so it is rejected here rather than collected and skipped later.
    """
    want = (want or "both").strip().lower()
    email = (lead.get("email") or "").strip()
    phone = (lead.get("phone") or "").strip()

    if want == "email":
        return (True, "") if email else (False, "no email address")

    if want == "whatsapp":
        if not phone and not lead.get("whatsapp"):
            return False, "no phone number"
        from agent3.whatsapp import mobile_certainty
        if mobile_certainty(phone) == "no":
            return False, f"{phone} is a landline — it cannot have WhatsApp"
        return True, ""

    return True, ""


def _merge(existing: dict[str, dict], incoming: list[dict]) -> int:
    """Merge new leads into the pool, filling blanks on duplicates. Returns
    how many genuinely new businesses were added."""
    added = 0
    for lead in incoming:
        key = _lead_key(lead)
        if not key:
            continue
        if key in existing:
            for field, value in lead.items():
                if value and not existing[key].get(field):
                    existing[key][field] = value
        else:
            existing[key] = dict(lead)
            added += 1
    return added


async def harvest_leads(
    niche: str,
    city: str = "",
    country: str = "",
    target: int = 50,
    time_budget: int = _DEFAULT_TIME_BUDGET,
    exclude_keys: set[str] | None = None,
    progress=None,
    service: str = "website",
    sweep: bool = False,
    contact: str = "both",
) -> dict:
    """Search repeatedly until `target` qualified leads are collected.

    `progress` is an optional callable(str) used to report live status.
    `exclude_keys` lets a follow-up run skip businesses already collected.

    `sweep` means an area sweep, where no service was chosen: the caller is
    asking "what is here and what does it need". The service test is wrong
    then — it would reject every business with a working website, which is
    most of them, and those are exactly the ones that need a till or a CRM.
    The question becomes whether we can honestly sell them anything at all.
    """
    where = ", ".join(x for x in (city, country) if x) or "your area"
    started = time.perf_counter()
    exclude = exclude_keys or set()

    pool: dict[str, dict] = {}       # every business seen this run
    qualified: dict[str, dict] = {}  # those meeting BOTH criteria
    rejected = {"no_contact": 0, "good_site": 0, "guessed_email_only": 0,
                "wrong_contact_type": 0, "chain_branch": 0,
                "contact_landline": 0, "contact_no_email": 0}
    contact_mismatch = False
    rounds_run = 0
    # The web crawler is allowed to fail twice before the hunt stops asking.
    #
    # Measured from a real Seattle hunt on 2026-11-19: the crawl timed out at
    # exactly _SOURCE_TIMEOUT_FAR (140s) on all 18 rounds and contributed
    # nothing. That is 42 minutes of a 60-minute hunt spent waiting for a
    # source that had already proved it could not answer this query.
    #
    # Two strikes rather than one: a single timeout can be a slow engine or a
    # throttle that clears. Two in a row is a pattern, and the remaining
    # rounds are better spent on Maps, which was returning 23-40 businesses
    # every time.
    crawl_timeouts = 0
    crawl_given_up = False
    barren_rounds = 0  # consecutive rounds that surfaced no new businesses
    # Consecutive rounds where EVERY source timed out, i.e. nothing was
    # searched at all. Counted separately from barren rounds because the two
    # mean opposite things: barren says the market is thin, this says our
    # scraper never got an answer. Conflating them is what produced "this
    # niche/area looks exhausted" for Memphis, a city full of clinics.
    timeout_rounds = 0

    # Distant searches are slower, so they get longer before we call it a
    # timeout. See _timeout_for: Memphis failing at 75s while Lahore worked at
    # 39s is what this exists for.
    _src_timeout = _timeout_for(where)

    def say(msg: str) -> None:
        log.info(msg)
        if progress:
            try:
                progress(msg)
            except Exception:  # noqa: BLE001
                pass

    # A sweep asks about the PLACE; a niche hunt asks about the trade.
    templates = _area_queries(country) if sweep else _QUERY_TEMPLATES
    # Pressing stop must not destroy the work. task.cancel() raises
    # CancelledError at whatever await is running, and nothing here used to
    # catch it, so `qualified` died with the task: a Calgary hunt stopped at
    # "27/50 qualified" stored zero leads, and the CEO was told the hunt had
    # found nothing. Twenty-five minutes of searching, discarded by the stop
    # button.
    #
    # Cancellation is turned into a normal return instead. The flag is read
    # below to mark the result, so the caller can say "stopped early" rather
    # than claiming the hunt completed.
    was_cancelled = False
    try:
        for template in templates:
            if len(qualified) >= target:
                break
            if time.perf_counter() - started > time_budget:
                say(f"Time budget reached after {rounds_run} search rounds.")
                break

            rounds_run += 1
            query = template.format(niche=niche, where=where)
            say(f"Round {rounds_run}: searching '{query}' ({len(qualified)}/{target} qualified so far)")

            fresh: list[dict] = []
            # Did any source actually ANSWER this round, or did they all time out?
            # "Answered with nothing" and "never answered" look identical in the
            # result list and mean opposite things, so they are counted apart.
            any_source_answered = False
            # 1) Google Maps (good for phone numbers + addresses)
            try:
                maps = await asyncio.wait_for(
                    scrape_google_maps(query, max_results=_PER_ROUND,
                                       country=country,
                                       deadline_s=_src_timeout - _SCRAPE_MARGIN_S),
                    timeout=_src_timeout)
                any_source_answered = True
                if maps.get("ok"):
                    got = maps.get("leads", [])
                    fresh.extend(got)
                    new_here = sum(1 for l in got if _lead_key(l)
                                   and _lead_key(l) not in exclude
                                   and _lead_key(l) not in pool)
                    say(f"Round {rounds_run}: Maps returned {len(got)} "
                        f"({new_here} new)")
                elif maps.get("blocked"):
                    say(f"Round {rounds_run}: Google is rate-limiting us — pausing this source.")
            except asyncio.TimeoutError:
                say(f"Round {rounds_run}: Maps took too long — moving on.")
            except Exception as exc:  # noqa: BLE001 - one source failing is survivable
                log.error("Maps round failed (isolated): %s", exc)
            # 2) Our own web crawler (good for published emails).
            #
            #    A sweep skips it. Maps answers a location query with ~12 results
            #    that carry a category and a review count; the crawler answers the
            #    same query from search results, with neither. On a sweep that
            #    matters: the size filter and the chain filter both need those
            #    numbers, and without them a sweep of Sialkot came back with eight
            #    businesses of unknown size, no trade, and mostly the weakest
            #    pitch we have. There are 30 area queries to work through instead,
            #    each returning real Maps data.
            # Maps found nothing we had not already seen. The crawler and the
            # social search ask the same question of the same small town, and
            # cost minutes to return the same nothing — so skip them and try the
            # next phrasing instead. This is what turned a dead town into an
            # hour of silence.
            maps_was_barren = bool(fresh) and not any(
                _lead_key(l) and _lead_key(l) not in exclude and _lead_key(l) not in pool
                for l in fresh)

            # Skip the crawler once Maps starts repeating itself — it asks the
            # same question of the same town and costs minutes to return the same
            # nothing. But never skip it on the FIRST round: Maps can repeat
            # itself immediately in a small town, and bailing out that early meant
            # the crawler never ran at all for the whole hunt.
            if not sweep and not crawl_given_up and not (
                    maps_was_barren and rounds_run > 1
                    and _SKIP_EXTRA_SOURCES_WHEN_BARREN):
                try:
                    say(f"Round {rounds_run}: checking published websites…")
                    mined = await asyncio.wait_for(
                        mine_business_websites(query, max_results=_PER_ROUND),
                        timeout=max(1, _src_timeout * _CRAWL_TIMEOUT_FRACTION))
                    any_source_answered = True
                    crawl_timeouts = 0          # it answered; forget past misses
                    if mined.get("ok"):
                        fresh.extend(mined.get("leads", []))
                except asyncio.TimeoutError:
                    crawl_timeouts += 1
                    if crawl_timeouts >= _CRAWL_GIVE_UP_AFTER:
                        crawl_given_up = True
                        say(f"Round {rounds_run}: the web crawler has timed out "
                            f"{crawl_timeouts} rounds running — skipping it for the "
                            f"rest of this hunt and spending the time on Maps "
                            f"instead.")
                    else:
                        say(f"Round {rounds_run}: web crawl took too long — moving on.")
                except Exception as exc:  # noqa: BLE001
                    log.error("Web mining round failed (isolated): %s", exc)
            # 3) Businesses that exist only on Facebook/Instagram. Maps and the web
            #    crawler both assume a website, so these were invisible — yet "no
            #    website at all" is the strongest pitch we have. Run once per hunt
            #    rather than per round: the queries do not vary by template and the
            #    engines throttle quickly.
            # A sweep has no trade to search social for, and "business in Sialkot"
            # on Facebook returns pages, not businesses.
            # The barren-Maps skip deliberately does NOT apply here. Maps
            # repeating itself means MAPS is exhausted; it says nothing about
            # Facebook, which is a different index answering a different
            # question. Gating this on it meant that in exactly the towns where
            # Maps runs dry, the one source that finds businesses with NO website
            # — the strongest website pitch we have — never ran at all, for the
            # whole hunt. That silently removed our best leads from every hunt in
            # a small town.
            if rounds_run == 1 and not sweep:
                try:
                    say("Checking businesses that only have a Facebook page…")
                    # Same engines as the crawler (DuckDuckGo, Yahoo), so the
                    # same share of the round: a Morocco hunt spent 230s here
                    # on five failed searches and found nothing.
                    social = await asyncio.wait_for(
                        discover_social_businesses(niche, where, max_results=_PER_ROUND),
                        timeout=max(1, _src_timeout * _CRAWL_TIMEOUT_FRACTION))
                    any_source_answered = True
                    if social.get("ok") and social.get("leads"):
                        fresh.extend(social["leads"])
                        say(f"Social search added {len(social['leads'])} businesses with no website.")
                except asyncio.TimeoutError:
                    say("Social search took too long — moving on.")
                except Exception as exc:  # noqa: BLE001
                    log.error("Social mining failed (isolated): %s", exc)

            # Drop anything already collected in a previous run or round.
            # Count the round as a timeout round only if NOTHING answered.
            timeout_rounds = 0 if any_source_answered else timeout_rounds + 1

            raw_count = len(fresh)
            fresh = [l for l in fresh if _lead_key(l) and _lead_key(l) not in exclude and _lead_key(l) not in pool]
            if not fresh:
                barren_rounds += 1
                say(f"Round {rounds_run}: all {raw_count} results were already known — nothing new.")
                # If several rounds in a row surface nothing new, this niche/area is
                # genuinely exhausted; stop rather than burning the whole budget.
                # Be far more stubborn while the haul is still thin. Quitting after
                # a few empty rounds is reasonable once there is a decent pile, but
                # when almost nothing has been found the remaining templates are
                # exactly what might work, so push on through the empty ones.
                if len(qualified) >= _PERSIST_UNTIL:
                    limit = _BARREN_LIMIT
                elif qualified:
                    limit = _BARREN_LIMIT_THIN
                else:
                    limit = _BARREN_LIMIT_EMPTY
                # A round where every source TIMED OUT is not evidence about the
                # market — it is evidence about our connection to it. Reporting
                # "this niche/area looks exhausted" after six such rounds told the
                # CEO there were no clinics in Memphis, which is false and is an
                # expensive thing to believe. Stop sooner, and say the true reason.
                if timeout_rounds >= _TIMEOUT_ROUNDS_LIMIT:
                    say(f"Every search source timed out on {timeout_rounds} rounds in a row — "
                        f"this is a speed problem on our side, NOT an empty market. "
                        f"Nothing was actually searched. Try again, or try a city "
                        f"closer to home if it keeps happening.")
                    break
                if barren_rounds >= limit:
                    say(f"{barren_rounds} rounds with no new businesses and "
                        f"{len(qualified)} qualified so far — this niche/area looks exhausted. "
                        f"Try widening the location or a different niche.")
                    break
                continue
            barren_rounds = 0
            _merge(pool, fresh)

            # 3) Audit their sites FIRST. For a website hunt this is the
            #    qualifying test; for CRM/ERP/booking it only answers "does
            #    their site work", which the purpose diagnosis needs - so it
            #    must not also claim the collection reason.
            #
            #    It used to run after the contact lookup. Measured 2026-11-22, a
            #    Morocco round: contact lookup 332s for 20 businesses, audit 11s,
            #    and then 14 of the 20 were rejected as "site already fine" -
            #    two thirds of the slowest step spent on businesses the cheapest
            #    step was about to discard. The two do not depend on each other.
            try:
                say(f"Round {rounds_run}: checking {len(fresh)} websites…")
                await asyncio.wait_for(
                    audit_leads(fresh, concurrency=_AUDIT_CONCURRENCY,
                                set_reason=is_website_service(service)),
                    timeout=_src_timeout)
            except asyncio.TimeoutError:
                say(f"Round {rounds_run}: website checks took too long — "
                    f"keeping what finished.")
            except Exception as exc:  # noqa: BLE001
                log.error("Audit failed (isolated): %s", exc)

            # 4) Find REAL published emails - only for the businesses that can
            #    still qualify. The rest are rejected below whatever their email.
            worth_enriching = []
            for lead in fresh:
                try:
                    if _qualifies(service, lead, sweep)[0]:
                        worth_enriching.append(lead)
                except Exception:  # noqa: BLE001 - unsure means look it up
                    worth_enriching.append(lead)
            if worth_enriching:
                try:
                    say(f"Round {rounds_run}: looking up contact details for "
                        f"{len(worth_enriching)} businesses…")
                    await asyncio.wait_for(
                        enrich_lead_emails(worth_enriching, concurrency=8),
                        timeout=_src_timeout)
                except asyncio.TimeoutError:
                    say(f"Round {rounds_run}: contact lookup took too long — "
                        f"keeping what it found.")
                except Exception as exc:  # noqa: BLE001
                    log.error("Enrichment failed (isolated): %s", exc)

            # 5) Apply BOTH gates.
            #
            # First mark branches of multi-location groups. A Seattle clinic hunt
            # returned ten of twenty results as branches (uwmedicine.org,
            # neighborcare.org, pacificmedicalcenters.org, sihb.org and
            # seattleroots.org, two each) and every one of them passed every gate,
            # which is why that hunt ran 13 rounds for zero leads.
            chain_flagged = _mark_chain_branches(pool, fresh)
            if chain_flagged:
                log.info("Round %d: %d chain branches flagged", rounds_run, chain_flagged)

            for lead in fresh:
                key = _lead_key(lead)
                if key in qualified:
                    continue
                if lead.get("chain_branch"):
                    rejected["chain_branch"] += 1
                    continue
                contact_ok, contact_desc = has_real_contact(lead)
                if not contact_ok:
                    rejected["no_contact"] += 1
                    if (lead.get("email_confidence") or "") == "guessed":
                        rejected["guessed_email_only"] += 1
                    continue
                # For website work the audit decides. For CRM/ERP/booking the
                # audit is the wrong test — a business with a perfect site may
                # still be running stock on paper — so size decides instead.
                # A sweep asks neither: it keeps whatever we can sell something to.
                #
                # This runs BEFORE the contact-type check. Emails are only
                # looked for on businesses that pass it, so checking "has an
                # email" first counted every good-site business as "not the
                # contact type you asked for" — an estate-agent hunt reported
                # 31 of those and 0 "site already fine".
                fits, why_not = _qualifies(service, lead, sweep)
                if not fits:
                    rejected["good_site"] += 1
                    continue
                # Only the kind of contact this campaign can actually use.
                type_ok, why_type = wanted_contact(lead, contact)
                if not type_ok:
                    _count_wrong_contact(rejected, why_type)
                    continue
                lead["contact_verified"] = contact_desc
                _stamp_purpose(lead, service)
                lead["niche"] = lead.get("niche") or niche or _swept_niche(lead, query)
                lead["city"] = lead.get("city") or city
                lead["country"] = lead.get("country") or country
                qualified[key] = lead
                if len(qualified) >= target:
                    break

            parts = [f"{rejected['no_contact']} no contact",
                     f"{rejected['good_site']} site already fine"]
            if rejected["chain_branch"]:
                parts.append(f"{rejected['chain_branch']} chain branches")
            if rejected["wrong_contact_type"]:
                parts.append(f"{rejected['wrong_contact_type']} wrong contact type")
            say(f"Round {rounds_run} done — {len(qualified)}/{target} qualified "
                f"({', '.join(parts)})")

            if (not qualified and (contact or "both").strip().lower() != "both"
                    and rejected["wrong_contact_type"] >= _CONTACT_MISMATCH_AFTER):
                contact_mismatch = True
                say(f"{rejected['wrong_contact_type']} businesses were good prospects but had "
                    f"no {_contact_word(contact)} — stopping rather than searching for an hour.")
                break

    except asyncio.CancelledError:
        # The CEO pressed stop. Everything already in `qualified` is real work
        # that passed every gate; it is returned normally so the route layer
        # can stage it for approval.
        was_cancelled = True
        log.info("Hunt cancelled by the CEO with %d qualified", len(qualified))

    # Still short after every template? The businesses are usually there, just
    # not ranking under this exact city wording. Retry with nearby-area phrasing
    # before giving up, rather than handing back a near-empty result and making
    # the CEO work out that "widen the location" was the missing step.
    if (not was_cancelled and not contact_mismatch
            and len(qualified) < min(target, _MIN_ACCEPTABLE)
            and city
            and time.perf_counter() - started < time_budget * 0.75):
        say(f"Only {len(qualified)} found in {where} — widening to the surrounding area.")
        for template in (_AREA_WIDEN_TEMPLATES if sweep else _WIDEN_TEMPLATES):
            if len(qualified) >= target or time.perf_counter() - started > time_budget:
                break
            rounds_run += 1
            query = template.format(niche=niche, where=where, country=country or where)
            say(f"Round {rounds_run} (widened): '{query}' ({len(qualified)}/{target})")
            wider: list[dict] = []
            try:
                mres = await asyncio.wait_for(
                    scrape_google_maps(query, max_results=_PER_ROUND,
                                       country=country,
                                       deadline_s=_src_timeout - _SCRAPE_MARGIN_S),
                    timeout=_src_timeout)
                if mres.get("ok"):
                    wider.extend(mres.get("leads", []))
            except Exception as exc:  # noqa: BLE001
                log.error("Widened maps round failed (isolated): %s", exc)
            try:
                # Honour the give-up decision made in the main loop. Without
                # this the widening phase re-asks a crawler already proven
                # dead, adding five more full-ceiling timeouts to a hunt that
                # had just stopped paying them.
                if not sweep and not crawl_given_up:
                    wres = await asyncio.wait_for(
                        mine_business_websites(query, max_results=_PER_ROUND),
                        timeout=_src_timeout)
                    if wres.get("ok"):
                        wider.extend(wres.get("leads", []))
            except asyncio.TimeoutError:
                crawl_timeouts += 1
                if crawl_timeouts >= _CRAWL_GIVE_UP_AFTER:
                    crawl_given_up = True
            except Exception as exc:  # noqa: BLE001
                log.error("Widened mining round failed (isolated): %s", exc)

            wider = [l for l in wider
                     if _lead_key(l) and _lead_key(l) not in exclude and _lead_key(l) not in pool]
            if not wider:
                continue
            _merge(pool, wider)
            try:
                await enrich_lead_emails(wider, concurrency=8)
                await audit_leads(wider, concurrency=_AUDIT_CONCURRENCY,
                                  set_reason=is_website_service(service))
            except Exception as exc:  # noqa: BLE001
                log.error("Widened enrichment/audit failed (isolated): %s", exc)
            for lead in wider:
                key = _lead_key(lead)
                if key in qualified:
                    continue
                contact_ok, contact_desc = has_real_contact(lead)
                if not contact_ok:
                    rejected["no_contact"] += 1
                    continue
                fits, why_not = _qualifies(service, lead, sweep)
                if not fits:
                    rejected["good_site"] += 1
                    continue
                type_ok, why_type = wanted_contact(lead, contact)
                if not type_ok:
                    _count_wrong_contact(rejected, why_type)
                    continue
                lead["contact_verified"] = contact_desc
                _stamp_purpose(lead, service)
                lead["niche"] = lead.get("niche") or niche or _swept_niche(lead, query)
                lead["city"] = lead.get("city") or city
                lead["country"] = lead.get("country") or country
                qualified[key] = lead
                if len(qualified) >= target:
                    break

    elapsed = int(time.perf_counter() - started)
    leads = list(qualified.values())
    leads.sort(key=lambda l: l.get("opportunity_score", 0), reverse=True)

    complete = len(leads) >= target
    if complete:
        message = f"Found {len(leads)} qualified leads for {niche} in {where}."
    else:
        # Explain WHICH constraint ran out, so the CEO knows what to change.
        if barren_rounds >= 3:
            why = (f"I ran out of new businesses — searches kept returning the same {len(pool)} "
                   f"companies I had already checked.")
        elif time.perf_counter() - started > time_budget:
            why = f"I hit the {time_budget // 60}-minute time limit for one hunt."
        else:
            why = (f"I used all {rounds_run} search phrasings I have for this niche and only "
                   f"{len(pool)} distinct businesses exist in these results.")
        # When a website hunt comes back thin because the businesses all have
        # working sites, the useful thing to say is not "try a wider area" —
        # it is that those businesses are still prospects, for something else.
        # Searching the same niche again for website work will return the same
        # nothing.
        advice = "To get more, try a wider location or another niche."
        if contact_mismatch:
            why = (f"{rejected['wrong_contact_type']} businesses were real prospects, but "
                   f"none had {_contact_word(contact, article=True)}"
                   + (f" ({rejected['contact_landline']} list only a landline, which "
                      f"cannot have WhatsApp)" if rejected.get("contact_landline") else "")
                   + (f" ({rejected['contact_no_email']} publish no email — businesses "
                      f"without a website rarely do)" if rejected.get("contact_no_email") else "")
                   + ".")
            advice = ('Run it again with contact set to "Either" to keep them — you '
                      'can still phone them.')
        if (not sweep and is_website_service(service)
                and rejected["good_site"] > max(len(leads), 3)):
            advice = (f"Most businesses here already have a working website, so there is "
                      f"no website work to sell them. Those {rejected['good_site']} are "
                      f"still real prospects for a booking, CRM or stock system — run "
                      f"this niche again with that service selected, or use an area "
                      f"sweep, which keeps a business whatever its website looks like.")
        message = (
            f"Found {len(leads)} of the {target} you asked for, in {niche} ({where}). {why} "
            f"Of the {len(pool)} businesses I examined, {rejected['no_contact']} had no verified "
            f"contact (guessed addresses don't count) and {rejected['good_site']} already have good "
            f"websites, so they aren't website prospects. {advice}"
        )

    return {
        "ok": True,
        "leads": leads,
        "found": len(leads),
        "target": target,
        # A stopped hunt is never "complete", however many it found - saying
        # otherwise would hide that more leads were available.
        #
        # Defensive, not load-bearing: in practice a hunt that reached its
        # target has already left the loop, so a stopped one is short of
        # target and `complete` is False anyway. Mutation testing could not
        # produce a case where removing this changes the result. It is kept
        # because the two conditions are independent and a future change to
        # the completion test should not silently resurrect the claim.
        "complete": complete and not was_cancelled,
        "cancelled": was_cancelled,
        "rounds": rounds_run,
        "examined": len(pool),
        "rejected": rejected,
        "elapsed_seconds": elapsed,
        "contact_mismatch": contact_mismatch,
        "niche": niche,
        "city": city,
        "country": country,
        "message": message,
        "harvested_at": _now(),
    }

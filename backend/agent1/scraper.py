"""Agent 1 real scraping — Google Maps business search via Playwright.

Respectful behavior: randomized delays, a capped batch per run, a realistic
user-agent, gradual scrolling, and graceful per-result failure handling. If
Google blocks/rate-limits or shows a consent/CAPTCHA wall, we detect it, stop
cleanly, and report it (the caller sets Agent 1 to "error").

Strategy: read the results feed for names, ratings, categories and phones,
then open each business's own Maps page - three at a time, under a budget -
to read its website. The page visit is what the October scraper did for every
result, and it is required: in the compact layout Google serves for many
searches the result cards carry no website link at all, so a card-only read
marks every business "no website". A lead whose page could not be opened is
flagged `website_unverified` and is never pitched as having no site.
"""

from __future__ import annotations

import asyncio
import random
import re
import time

from shared.logger import get_logger

log = get_logger("agent1.scraper")

# Fallback only. The real user agent is derived from the running browser by
# _ua_for(), below; this value is used only if the version string cannot be
# read, and is deliberately a plausible recent Chrome rather than a fixed old
# one.
_UA_FALLBACK = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)


def _ua_for(browser) -> str:
    """Claim the version of the browser that is actually running.

    This function exists because of a measured outage. The scraper used to
    send a hardcoded `Chrome/125.0.0.0` while the installed Chromium was 151 -
    about two years of drift, because the constant was written once and the
    browser is upgraded by `pip install playwright` on every deploy.

    Google reads that mismatch as automation. Measured on the VPS, same code,
    same query, three probes:

        stale UA (125), resources blocked -> FAIL, 60s timeout, 0 cards
        real  UA (151), resources blocked -> feed found, 10 cards
        real  UA (151), nothing blocked   -> feed found, 10 cards

    It had been returning zero businesses for every round of every hunt, which
    read as "this market has no businesses" rather than as a scraper fault.
    The same code kept working from a home connection, where a residential IP
    buys enough benefit of the doubt to survive the bad UA - so the bug only
    appeared in production.

    Deriving the string from `browser.version` means it cannot drift again:
    the claim is true by construction, whatever Playwright installs next.
    """
    try:
        # browser.version is like "151.0.7922.34" (Chromium) or
        # "Chrome/151.0.7922.34" depending on the channel.
        raw = (browser.version or "").strip()
        ver = raw.split("/")[-1]                    # drop any "Chrome/" prefix
        major = ver.split(".")[0]
        if major.isdigit():
            return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    f"AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{major}.0.0.0 Safari/537.36")
    except Exception:  # noqa: BLE001 - a UA is never worth failing a hunt for
        pass
    return _UA_FALLBACK


# Resource types refused in the Maps tab. Images, media and fonts are pure
# bytes we never read — blocking them is what let a Memphis search finish at
# all (it had been timing out at 75s).
#
# Stylesheets are NOT blocked, and that is measured, not assumed: blocking
# them cost 8s on average (50s vs 42s, three runs each). Maps lays the results
# feed out with CSS and the selectors here wait on that feed, so refusing
# stylesheets pays more in settling time than it saves in download. They were
# blocked in the first version of this change, which is what made a Lahore
# search slower than before the whole exercise started.
_BLOCKED_RESOURCES = {"image", "media", "font"}


# How long Maps is given to arrive, and then to draw its results.
#
# These were 45s and 12s, chosen on a developer machine where the whole page
# renders in about 7 seconds. Measured on the VPS, same code and query, six
# consecutive runs on 2026-11-21:
#
#     nav:   2s, 4s, 29s, 31s, 48s, 58s     (same URL, same minute)
#     full:  59s, 61s, 69s to a drawn feed
#
# Every one of those runs delivered the businesses. No HTTP error was logged
# on any of them - the page is simply slow to render from this machine, and
# the old ceilings cut it off mid-draw and reported "no results feed found",
# which the harvester passed on as an exhausted market.
#
# The variance is the point: a limit near the average fails about half the
# time. These are set above the slowest success observed, not near the mean.
# A hunt that waits 90s and finds 20 businesses beats one that gives up at
# 45s and finds nothing - the round is wasted either way, but only one of
# them produces leads.
#
# Updated with four more measurements once the scrape was working end to end
# on the VPS, 2026-11-21:
#
#     full scrape, 5 leads:  115s, 118s, 121s, 126s
#
# Consistent, unlike the earlier spread of 2-58s navigation times - that
# erraticism was partly the layout bug making some runs fail fast. The honest
# figure for this server is about two minutes for a working scrape.
#
# 90s + 45s allowed 135s in total, which cleared 126s by nine seconds. A
# margin that thin is not a margin: a hunt calls this dozens of times, so the
# slowest call of twenty decides whether the round produces leads, and the
# cost of being wrong is another round reported as an empty market.
# 110s. Navigation itself was measured at 2-58s on this server; 150s was
# padding on top of padding, and it came out of the budget the scroll loop
# needs to actually collect results. The three stages are sequential inside
# one source ceiling, so time given here is time taken from there.
_GOTO_TIMEOUT_MS = 110_000
_FEED_TIMEOUT_MS = 50_000

# How long the scroll-for-more-results loop may run before it settles for what
# it already has.
#
# Measured on the VPS, 2026-11-21, the same query at three sizes:
#
#     max_results=5  -> 147s, 5 leads
#     max_results=20 -> 249s, 20 leads
#     max_results=40 -> TIMED OUT at 336s, 0 leads
#
# Maps delivers ten cards per batch and each batch needs a scroll and a
# settle, so the cost climbs with the count. The 40-result run was killed by
# the harvester's ceiling mid-scroll and threw away every card it had already
# collected - nothing came back from a page that was holding thirty
# businesses.
#
# That is the part worth fixing. A size that is slightly too ambitious should
# cost a few fewer leads, not all of them. The loop now stops at this deadline
# and extracts whatever is on the page, so the failure mode is "fewer than you
# asked for" instead of "an empty market".
#
# 90s, not 120s: goto (150s) + feed (60s) + scroll must fit inside the
# harvester's 300s per-source ceiling, or the scrape is cancelled while
# holding its cards and the deadline never gets the chance to save them. At
# 120s the total was 330s - the same inner-limit-above-outer-limit fault this
# file's history is full of, caught here by the arithmetic check in
# test_timeouts_nest.py rather than by another empty hunt.
_SCROLL_DEADLINE_S = 90

# How long one business's own Maps page is given, and how many of them a single
# scrape will open.
#
# Until 2026-11-19 the scraper opened EVERY result's detail panel to read the
# phone and website from it. That is where the 1,000-lead Tijuana list came
# from, and why almost every row in it carries a dialable number. It was
# replaced by reading the results list alone, which is far faster but thinner:
# recent hunts reject businesses with "no verified contact" that October would
# have reached.
#
# Opening all 20 is not affordable here - a scrape already takes ~254s on the
# production server, and 20 detail visits would add minutes to that. So the
# detail page is opened only for the leads that actually need it: the ones
# whose card showed no phone and no website. Most cards show at least one, so
# this costs a handful of visits rather than twenty, and it recovers exactly
# the leads that would otherwise be discarded for having no contact.
#
# Revised the same day: every business is visited again, as October did. The
# card alone is not trustworthy for the claim that matters most. An empty
# website field becomes "No website at all" in the site audit - a qualified
# lead pitched on not having a site - and a card can simply not show the
# website button. Pitching "you have no website" to a business that has one is
# the fastest way to lose the reply, so that claim is now verified on the
# business's own page before it is made. Visits run in priority order (no
# website first, then no phone, then the rest) under a budget, so on a slow
# server the important checks happen and the rest keep their card data.
_DETAIL_TIMEOUT_MS = 30_000
_DETAIL_BUDGET_S = 90
_MAX_DETAIL_VISITS = 40

# Business pages opened at once. One at a time took ~10s each locally, so a
# 90s budget reached only 8 of 20 businesses and the rest went out with an
# unverified "no website". Three tabs in one context share the browser
# process, so this costs page memory rather than another Chromium.
_DETAIL_TABS = 3

# Time kept back from the caller's deadline (see `deadline_s`) for the stages
# that turn a loaded page into leads: reading the cards, and closing the
# browser. Without them the scrape would spend its whole allowance scrolling
# or checking pages and be cancelled holding everything.
_RESERVE_FOR_CARDS_S = 30
_CLOSE_RESERVE_S = 10
_MIN_DETAIL_S = 15


async def _pause(a: float = 1.0, b: float = 4.0) -> None:
    await asyncio.sleep(random.uniform(a, b))


async def _launch_browser(playwright):
    """Launch headless Chromium with the flags a server actually needs.

    website_miner's contact fallback has always imported this name, but it
    never existed, so every hunt logged "Browser contact fallback unavailable:
    cannot import name '_launch_browser'" and silently skipped rendering
    JavaScript-only contact pages. The flags below were already duplicated
    inline in scrape_google_maps; this is now the one definition both use.

    --no-sandbox / --disable-dev-shm-usage are required on a headless Linux
    server: the Chromium sandbox needs privileges a systemd service does not
    have, and the default /dev/shm is too small for Chromium.
    """
    return await playwright.chromium.launch(headless=True, args=[
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
    ])


async def scrape_google_maps(query: str, max_results: int = 20,
                             country: str = "",
                             deadline_s: float | None = None) -> dict:
    """Return {ok, blocked, message, leads:[...]}. Never raises.

    Runs on an event loop able to launch a browser - see shared.browser_loop
    for why a Windows backend under `uvicorn --reload` could not scrape at all.
    """
    from shared.browser_loop import run_browser_job
    return await run_browser_job(_scrape_google_maps, query, max_results, country,
                                 deadline_s)


async def _scrape_google_maps(query: str, max_results: int = 20,
                              country: str = "",
                              deadline_s: float | None = None) -> dict:
    """Return {ok, blocked, message, leads:[...]}. Never raises.

    `country` is used only to put phone numbers into international form. It is
    passed explicitly rather than read out of `query`, because matching a
    country name inside the query string is ambiguous: "Landscapers in
    Seattle, United States" contains one country, but a query naming two
    places would silently pick whichever the table happened to match first,
    and stamp a US number with a Pakistani code. Callers know the country;
    they should say it.
    """
    try:
        from playwright.async_api import async_playwright
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "blocked": False, "message": f"Playwright not available: {exc}", "leads": []}

    leads: list[dict] = []
    # The caller's own ceiling, as a point in time. Each stage below checks it
    # and stops in time to RETURN what it has. The harvester cancelling us
    # from outside instead loses every business already read - on the 2-core
    # server, a Brisbane hunt ran seven rounds that way and examined nothing.
    hard_stop = (time.monotonic() + deadline_s) if deadline_s else None

    def time_left() -> float:
        return (hard_stop - time.monotonic()) if hard_stop else float("inf")
    browser = None
    try:
        async with async_playwright() as pw:
            # --no-sandbox / --disable-dev-shm-usage are required on a headless
            # Linux server: the Chromium sandbox needs privileges a systemd
            # service doesn't have, and /dev/shm is too small by default.
            browser = await pw.chromium.launch(headless=True, args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ])
            context = await browser.new_context(
                user_agent=_ua_for(browser),
                viewport={"width": 1280, "height": 900}, locale="en-US")

            # Block everything we do not read. Maps is a MAP: it pulls down
            # tiles, photos, icons and fonts by the megabyte, and this scraper
            # wants four strings per business — name, phone, website, rating.
            # Measured from the VPS, a Lahore search took 39s with all of it
            # and a Memphis search never finished inside 75s at all, which is
            # what made worldwide hunting fail while the home market worked.
            #
            # The HTML and the scripts that build the results feed still load;
            # only the pixels are refused.
            async def _block_heavy(route) -> None:
                if route.request.resource_type in _BLOCKED_RESOURCES:
                    await route.abort()
                else:
                    await route.continue_()

            await context.route("**/*", _block_heavy)

            page = await context.new_page()
            await page.goto(f"https://www.google.com/maps/search/{query.replace(' ', '+')}",
                            wait_until="domcontentloaded",
                            timeout=int(max(1_000, min(_GOTO_TIMEOUT_MS, (time_left() - _RESERVE_FOR_CARDS_S) * 1000))))
            # Was 2-4s. The pause exists to look human and to let the feed
            # render; with images blocked the feed is ready sooner, and the
            # explicit feed.wait_for() below is what actually guarantees it.
            await _pause(1, 2)

            # Consent wall?
            if "consent.google.com" in page.url:
                try:
                    btn = page.get_by_role("button", name=re.compile("Accept all|I agree", re.I))
                    if await btn.count():
                        await btn.first.click()
                        await _pause(2, 3)
                except Exception:  # noqa: BLE001
                    pass

            # Block / unusual-traffic page?
            body_text = (await page.locator("body").inner_text())[:600].lower()
            if any(s in body_text for s in ("unusual traffic", "are you a robot", "captcha", "our systems have detected")):
                return {"ok": False, "blocked": True,
                        "message": "Scraping paused — possible rate limiting detected (Google challenge page).", "leads": []}

            feed = page.locator("div[role='feed']")
            try:
                await feed.wait_for(timeout=int(max(1_000, min(_FEED_TIMEOUT_MS, (time_left() - _RESERVE_FOR_CARDS_S) * 1000))))
            except Exception:  # noqa: BLE001
                if "google.com/maps" not in page.url:
                    return {"ok": False, "blocked": True, "message": "Scraping paused — redirected away from Maps (possible block).", "leads": []}
                return {"ok": True, "blocked": False, "message": "No results feed found (0 businesses).", "leads": []}

            # Collect the result cards. Each card is a direct child div of the
            # feed that contains a place link, and it carries EVERYTHING this
            # scraper needs already rendered: name, rating, review count,
            # category, address, phone and website.
            #
            # This replaced opening one detail page per business. Measured on
            # the VPS, 2026-11-19, Lahore, 5 results:
            #   search page + feed ready ......... 11s
            #   5 detail pages, 4 at a time ...... 30s  (24-28s EACH, in parallel)
            # Parallelism was already maxed out: every tab took the same ~25s,
            # so adding tabs could not help, which is why 2 tabs and 4 tabs
            # measured identically (56s vs 57s). The detail pages were not slow
            # because they queued; each one is just slow.
            #
            # They were also incomplete: only 3 of 5 detail panels exposed a
            # phone button, while all 8 cards in the feed showed a phone.
            #
            # One page load instead of one-per-business is what makes distant
            # hunting work. Distance is paid once, not N times.
            place_sel = "a[href*='/maps/place/']"
            seen = 0
            scroll_started = time.monotonic()
            for step in range(10):
                count = await feed.locator(place_sel).count()
                if count >= max_results:
                    break
                if count == seen and step > 2:
                    break
                # Settle for what is here rather than being killed holding it.
                # The harvester's per-source ceiling does not care that thirty
                # cards were already loaded; it cancels the task and the leads
                # go with it.
                if (time.monotonic() - scroll_started > _SCROLL_DEADLINE_S
                        or time_left() < _RESERVE_FOR_CARDS_S + _MIN_DETAIL_S):
                    log.info("Maps: stopping the scroll at %d businesses after "
                             "%.0fs (asked for %d) - returning what loaded.",
                             count, time.monotonic() - scroll_started,
                             max_results)
                    break
                seen = count
                await feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
                await _pause(0.7, 1.5)

            # Find the cards by what they ARE, not by where they sit.
            #
            # This was `feed.locator("> div")` - the feed's direct children -
            # and it returned zero leads for every hunt on the VPS while
            # working fine from a developer machine. Google serves more than
            # one Maps layout, and the two differ by one anonymous wrapper:
            #
            #   worked:   div[role=feed] > div[role=article]
            #   VPS:      div[role=feed] > div > div[role=article]
            #
            # Under the second layout "> div" matched that single wrapper,
            # which holds no place link of its own, so the loop skipped it and
            # every round reported no businesses. The harvester then said the
            # niche looked exhausted, which is how a selector bug came to read
            # as a market with no landscapers in Seattle.
            #
            # role="article" is the card's own identity and survives either
            # nesting. The descendant search is deliberate: it does not care
            # how many wrappers Google adds next.
            cards = feed.locator("div[role='article']")
            total = await cards.count()
            if not total:
                # Older or future layouts may not label the cards. Fall back to
                # the closest ancestor that actually contains a place link,
                # rather than returning nothing: a wrong-but-present card is
                # recoverable by _build_lead, an empty hunt is not.
                cards = feed.locator(f"div:has(> {place_sel})")
                total = await cards.count()
                if total:
                    log.info("Maps layout has no role=article cards; "
                             "fell back to place-link parents (%d).", total)
            needs_detail: list[tuple[dict, str]] = []
            for i in range(total):
                if len(leads) >= max_results:
                    break
                if time_left() < _RESERVE_FOR_CARDS_S / 2:
                    log.info("Maps: out of time reading cards - keeping %d.", len(leads))
                    break
                card = cards.nth(i)
                try:
                    link = card.locator(place_sel)
                    if not await link.count():
                        continue        # spacers and the "end of list" footer
                    name = ((await link.first.get_attribute("aria-label")) or "").strip()
                    if not name:
                        continue
                    card_text = await card.inner_text()
                    # The business website is an ordinary outbound link on the
                    # card. Exclude Google's own links (Directions, the place
                    # link itself) or we would record maps.google.com as the
                    # lead's website and audit Google instead of the prospect.
                    website = ""
                    out = card.locator("a[href^='http']:not([href*='google.'])")
                    if await out.count():
                        website = (await out.first.get_attribute("href")) or ""
                    phone = _phone_from_card(card_text)
                    lead = _build_lead(name, card_text, phone, "",
                                       country=country)
                    _set_website(lead, website)
                    # Not yet confirmed on the business's own page. In the
                    # compact Maps layout the cards carry NO website links at
                    # all, so an empty website here proves nothing.
                    lead["website_unverified"] = not lead.get("website")
                    # Every business's own page is opened afterwards, as the
                    # October scraper did - see _DETAIL_BUDGET_S for why.
                    href = (await link.first.get_attribute("href")) or ""
                    if href:
                        needs_detail.append((lead, href))
                    leads.append(lead)
                except Exception as exc:  # noqa: BLE001 - one bad card is survivable
                    log.warning("Skipping card %d: %s", i, exc)

            # Businesses whose card showed neither a phone nor a website
            # are the ones the harvester throws away as "no verified
            # contact". Their own Maps page usually has both. Opening it is
            # what October did for every result; here it is done only for
            # these, under a budget, so a slow server cannot turn a working
            # scrape into a timeout.
            if needs_detail:
                # Most valuable first, in case the budget runs out: a lead
                # about to be pitched "you have no website" must be checked
                # before anything else, then leads with no phone, then the
                # rest.
                needs_detail.sort(key=lambda item: (
                    bool(item[0].get("website")), bool(item[0].get("phone"))))
                await _fill_missing_contacts(
                    page, needs_detail, country,
                    budget_s=min(_DETAIL_BUDGET_S, time_left() - _CLOSE_RESERVE_S))

            # Stop intercepting before the context goes away. Requests still
            # in flight when the browser closes otherwise fire the handler
            # against a dead target, and Playwright prints a TargetClosedError
            # traceback for each one - alarming in the log, and easy to
            # mistake for a scrape failure when it is only shutdown noise.
            try:
                await context.unroute_all(behavior="ignoreErrors")
            except Exception:  # noqa: BLE001 - older Playwright lacks it
                pass

        return {"ok": True, "blocked": False, "message": f"Scraped {len(leads)} businesses.", "leads": leads}
    except Exception as exc:  # noqa: BLE001
        log.error("Scrape job failed: %s", exc)
        return {"ok": False, "blocked": False, "message": f"Scraping error: {exc}", "leads": []}
    finally:
        # A leaked Chromium is ~150MB that never comes back, and a hunt runs
        # dozens of rounds. Closing only on the success paths is what walked
        # the server's memory up until nothing could be served.
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                pass



async def _fill_missing_contacts(page, pending: list[tuple[dict, str]],
                                 country: str,
                                 budget_s: float = _DETAIL_BUDGET_S) -> None:
    """Open each business's own Maps page and read its phone and website.

    This is not optional enrichment. In the compact layout Google serves for
    many searches, the result cards carry no website link at all - measured on
    2026-11-22, Marseille and Lahore tattoo studios returned 40 "No website at
    all" leads from cards, and opening the pages found sites for KRONOS STUDIO,
    L'aiguille, Sparkle Ink and others. Only the business's own page says
    whether a website exists, which is what the October scraper read.

    Runs _DETAIL_TABS pages in parallel under one wall-clock budget, which
    also caps each visit's timeout, so the pass can never outlast the
    harvester's per-source ceiling and lose the leads it is holding. Never
    raises: a lead that could not be visited keeps `website_unverified`, and
    the auditor declines to call it "no website".
    """
    started = time.monotonic()
    queue = list(pending[:_MAX_DETAIL_VISITS])
    stats = {"visited": 0, "filled": 0}

    def remaining() -> float:
        return budget_s - (time.monotonic() - started)

    async def worker(tab) -> None:
        while queue and remaining() > 3:
            lead, href = queue.pop(0)
            try:
                await tab.goto(href, wait_until="domcontentloaded",
                               timeout=int(min(_DETAIL_TIMEOUT_MS, remaining() * 1000)))
                # The panel draws after the HTML arrives. Wait for the
                # business heading, briefly: a place with neither phone nor
                # site legitimately has neither button, and that is an answer.
                try:
                    await tab.locator("h1").first.wait_for(
                        timeout=int(min(8_000, max(1.0, remaining() - 1) * 1000)))
                except Exception:  # noqa: BLE001
                    pass
                await _pause(0.4, 1.0)
                phone = await _extract_phone(tab)
                website = await _extract_website(tab)
                stats["visited"] += 1
                lead["detail_checked"] = True
                lead["website_unverified"] = False
                if phone:
                    lead["phone"] = normalise_phone(phone, country)
                if website:
                    _set_website(lead, website)
                if phone or website:
                    stats["filled"] += 1
            except Exception as exc:  # noqa: BLE001 - one bad place is survivable
                log.warning("Detail lookup failed for '%s': %s",
                            (lead.get("business_name") or "?")[:40], exc)

    tabs = [page]
    try:
        for _ in range(_DETAIL_TABS - 1):
            tabs.append(await page.context.new_page())
    except Exception:  # noqa: BLE001 - fewer tabs is slower, not broken
        pass
    try:
        await asyncio.gather(*(worker(t) for t in tabs))
    finally:
        for t in tabs[1:]:
            try:
                await t.close()
            except Exception:  # noqa: BLE001
                pass
    log.info("Detail lookups: opened %d of %d business pages in %.0fs "
             "(%d showed a phone or website).", stats["visited"], len(pending),
             time.monotonic() - started, stats["filled"])


async def _extract_phone(page) -> str:
    """The phone button on a Maps place panel carries the number in its label."""
    try:
        btn = page.locator("button[data-item-id^='phone']")
        if await btn.count():
            label = (await btn.first.get_attribute("aria-label")) or ""
            # "(206) 608-2614" must keep its bracket: an October version of
            # this pattern started at a DIGIT, so it returned "206) 608-2614"
            # - a number that cannot be dialled and that normalise_phone
            # cannot regroup.
            m = re.search(r"(\+?\(?\d[\d\s().-]{6,}\d)", label)
            if m:
                return m.group(1).strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


async def _extract_website(page) -> str:
    """The 'authority' link is the business's own site, not a Google one."""
    try:
        a = page.locator("a[data-item-id='authority']")
        if await a.count():
            return (await a.first.get_attribute("href")) or ""
    except Exception:  # noqa: BLE001
        pass
    return ""


# Phone numbers as Google prints them on a result card, e.g.
# "+92 322 3368251", "+1 901-555-0134", "(901) 555-0134", "020 7946 0958".
#
# Strict about the start, because the card text is a jumble of digits: street
# numbers ("152 G1 Canal Rd"), ratings and review counts ("4.9(78)"), and
# opening hours ("Closes 6 PM") all share the line with the phone. A lead
# carrying an address fragment in its phone field is worse than one with no
# phone at all, because Agent 3 would try to dial it.
#
# A real card line looks like:
#   "Open · Closes 6 PM · +92 322 3368251"
# so filtering out whole segments that mention hours would have thrown away
# every phone number. The pattern carries the precision instead: a leading
# "+", a bracketed area code, or a trunk "0" is what separates a phone from
# the surrounding noise.
# The separator class includes U+2011 (non-breaking hyphen) on suspicion,
# not evidence: the captured Lahore cards used ordinary spaces and hyphens
# only. It costs nothing to accept and Maps does use typographic characters
# elsewhere in the feed, but do not read it as a measured requirement.
#
# An international number is "+", a country code, then 7-12 digits split
# into groups however that country writes them. Area codes range from ONE
# digit (+971 4 395 5591, Dubai) to four, so a fixed group size silently
# dropped whole countries - the UAE test below exists because {2,4} did.
_CARD_PHONE_RE = re.compile(
    r"""(?:
          \+\d{1,3}(?:[\s.‑-]?\d){7,12}
        | \(\d{3}\)[\s.‑-]?\d{3}[\s.‑-]?\d{4}
        | (?<![\d.])0\d{2,4}[\s.‑-]\d{3,4}[\s.‑-]?\d{3,4}
    )""",
    re.VERBOSE,
)


# Country dialling codes, for turning a locally-formatted number into one
# that can actually be dialled from anywhere.
#
# Maps prints phones the way the country writes them, and WHICH way depends on
# the layout Google serves. The same Seattle query gave "+1 206-608-2614" from
# one machine and "(206) 608-2614" from another, minutes apart. Nothing
# downstream normalised either, so a lead's phone reached the CRM and Agent 3
# in whatever shape it arrived.
#
# "(206) 608-2614" is not wrong, it is incomplete: it dials from inside the
# US and fails from Pakistan, which is where it would be dialled from. A
# number that cannot be rung is the same as no number for the one job the
# field has.
#
# Keyed by the country string the hunt already carries, so no lookup service
# and no guessing from the digits. Only the countries this app hunts in are
# listed; an unknown country leaves the number exactly as Maps printed it,
# which is no worse than today.
_DIAL_CODES = {
    "pakistan": "92",
    "united states": "1",
    "usa": "1",
    "us": "1",
    "canada": "1",
    "united kingdom": "44",
    "uk": "44",
    "united arab emirates": "971",
    "uae": "971",
    "saudi arabia": "966",
    "australia": "61",
    "india": "91",
    "bangladesh": "880",
    "germany": "49",
    "france": "33",
    "ireland": "353",
    "new zealand": "64",
    "south africa": "27",
    "singapore": "65",
    "malaysia": "60",
    "qatar": "974",
    "kuwait": "965",
    "oman": "968",
    "bahrain": "973",
    "turkey": "90",
}


def _dial_code_for(country: str) -> str:
    """The international dialling code for a country name, or ""."""
    key = (country or "").strip().lower()
    if not key:
        return ""
    if key in _DIAL_CODES:
        return _DIAL_CODES[key]
    # "Seattle, United States" and "United States of America" both arrive.
    for name, code in _DIAL_CODES.items():
        if name in key:
            return code
    return ""


def normalise_phone(phone: str, country: str = "") -> str:
    """Return the phone in international form when the country is known.

    Already-international numbers are left alone. A local number gains its
    country's code, with the trunk prefix dropped: a UK "020 7946 0958" is
    "+44 20 7946 0958", not "+44 020 ...". Anything unrecognised is returned
    unchanged - a slightly odd number is recoverable by a human, an empty
    field is not.
    """
    phone = (phone or "").strip()
    if not phone:
        return ""
    if phone.startswith("+"):
        return phone                     # already dialable from anywhere

    code = _dial_code_for(country)
    if not code:
        return phone                     # unknown country: do not invent one

    digits = re.sub(r"\D", "", phone)
    if not digits:
        return phone

    # Already carries the country code without the plus, e.g. "92 322 ...".
    if digits.startswith(code) and len(digits) > len(code) + 6:
        return f"+{code} {_regroup(phone, digits[len(code):])}"

    # Trunk prefix: the 0 that means "another city in this country" and is
    # replaced by the country code, never kept alongside it.
    local = digits.lstrip("0") if digits.startswith("0") else digits

    if len(local) < 6:                   # too short to be a real number
        return phone
    return f"+{code} {_regroup(phone, local)}"


def _regroup(original: str, digits: str) -> str:
    """Re-apply the original number's spacing to a digit string.

    Without this the result is "+1 2066082614" - dialable, but a wall of
    digits that a human has to parse character by character when checking a
    lead before Agent 3 calls it. Google already grouped the number the way
    its country reads, so that grouping is reused rather than invented:
    "(206) 608-2614" becomes "+1 206-608-2614".

    Falls back to the bare digits if the original's grouping does not fit what
    is left after a trunk prefix was removed, since a wrong grouping would be
    more confusing than none.
    """
    groups = re.findall(r"\d+", original or "")
    # Drop a leading trunk "0" group so the shapes line up.
    if groups and groups[0] == "0":
        groups = groups[1:]
    elif groups and groups[0].startswith("0") and len(groups[0]) > 1:
        groups = [groups[0].lstrip("0")] + groups[1:]

    if sum(len(g) for g in groups) != len(digits) or len(groups) < 2:
        return digits

    out, i = [], 0
    for g in groups:
        out.append(digits[i:i + len(g)])
        i += len(g)
    return "-".join(out)


def _phone_from_card(card_text: str) -> str:
    """Pull the phone out of a result card's visible text.

    Measured on the VPS 2026-11-19: all 8 cards in a Lahore search showed a
    phone here, while only 3 of 5 detail panels exposed a phone button. The
    card is both faster and more complete.
    """
    m = _CARD_PHONE_RE.search(card_text or "")
    if not m:
        return ""
    # Collapse whitespace runs; keep the separators Google chose.
    return re.sub(r"\s+", " ", m.group(0)).strip()


# Maps prints the score and review count together on the result card, e.g.
# "4.2 (89)" or "3.8(1,204)". Both were being thrown away, yet they are the
# only size-and-quality signal available without a paid data source: a business
# with 2,000 reviews has an agency already, one with 11 usually does not.
_RATING_RE = re.compile(r"\b([1-5][.,]\d)\s*\(\s*([\d,\s]+)\s*\)")


def _parse_rating(card_text: str) -> tuple[float | None, int | None]:
    m = _RATING_RE.search(card_text or "")
    if not m:
        return None, None
    try:
        rating = float(m.group(1).replace(",", "."))
        reviews = int(re.sub(r"\D", "", m.group(2)) or 0)
    except ValueError:
        return None, None
    return rating, reviews


# The category/address line of a result card, e.g.
#   "Dental clinic ·  · 152 G1 Canal Rd"
#   "Dental clinic · Shop #G-010, Packages Mall"
# The category is the first dot-separated field; the address is the rest. The
# middle field is often empty (a badge Maps left blank), so empty parts are
# dropped rather than counted as the address.
_CATEGORY_WORDS = ("clinic", "dentist", "doctor", "hospital", "centre", "center",
                   "shop", "store", "salon", "studio", "agency", "restaurant",
                   "cafe", "service", "contractor", "repair", "school", "gym")

_HOURS_PREFIX = ("open", "clos", "reopen", "temporarily", "permanently", "·")


# Maps renders badges (accessibility, "Open now", service icons) with an icon
# font, so the card text contains Private Use Area codepoints where a glyph
# was drawn. A real Lahore card gave:
#
#     address = '\ue934 152 G1 Canal Rd'
#
# which is not whitespace - str.strip() leaves it in place - and would reach
# the CRM and the outreach emails as a broken box. There is no Unicode name
# for these; the meaning lives only in Google's font, so the only correct
# handling is to drop them.
#
# U+E000-U+F8FF is the Basic Multilingual Plane's PUA block. The two
# supplementary PUA planes are included for completeness.
_PUA_RANGES = ((0xE000, 0xF8FF), (0xF0000, 0xFFFFD), (0x100000, 0x10FFFD))


def _strip_icon_glyphs(text: str) -> str:
    """Remove icon-font codepoints, then collapse the gaps they leave."""
    if not text:
        return ""
    out = []
    for ch in text:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _PUA_RANGES):
            out.append(" ")          # a space, so words do not run together
        else:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _category_and_address(card_text: str, name: str) -> tuple[str, str]:
    """Split the card's category line into (category, address).

    The previous version took "the first short line with letters", skipping
    only line 1 - but a card repeats the business name on lines 1 AND 2, so it
    returned the business name as the category for every lead. The address was
    never read at all: every lead was stored with address "".
    """
    lines = [l.strip() for l in (card_text or "").split("\n") if l.strip()]
    nm = (name or "").strip().lower()
    for line in lines[:6]:
        if line.lower() == nm or _RATING_RE.search(line):
            continue                      # the repeated name, and "4.9(78)"
        if "·" not in line:
            continue
        parts = [x.strip() for x in line.split("·")]
        parts = [x for x in parts if x]
        if not parts:
            continue
        head = parts[0]
        # Skip the hours line ("Open · Closes 6 PM · +92 322 3368251").
        if head.lower().startswith(_HOURS_PREFIX):
            continue
        category = _strip_icon_glyphs(head) if len(head) < 60 else ""
        address = _strip_icon_glyphs(" ".join(parts[1:]))[:200]
        return category, address
    # No dotted line: fall back to a short line that reads like a category.
    for line in lines[:6]:
        low = line.lower()
        if low != nm and len(line) < 40 and any(w in low for w in _CATEGORY_WORDS):
            return _strip_icon_glyphs(line), ""
    return "", ""



# Hosts that are a profile, not a website. A tattoo studio whose only "site" is
# an Instagram page has no website - it is the strongest pitch there is - but
# auditing instagram.com finds a page that loads fine and rejects the lead as
# "site already fine". Same rule the social miner already uses: website empty,
# the profile kept in social_url.
_SOCIAL_HOSTS = ("instagram.com", "facebook.com", "fb.com", "tiktok.com",
                 "linktr.ee", "wa.me", "whatsapp.com", "twitter.com", "x.com",
                 "youtube.com", "linkedin.com", "pinterest.com")


def _set_website(lead: dict, url: str) -> None:
    """Record a business's link as its website, or as a social profile."""
    url = (url or "").strip()
    if not url:
        return
    host = url.split("//")[-1].split("/")[0].split(":")[0].lower()
    if host.startswith("www."):
        host = host[4:]
    for social in _SOCIAL_HOSTS:
        if host == social or host.endswith("." + social):
            lead["social_url"] = url
            lead["social_platform"] = social.split(".")[0]
            lead["website"] = ""
            lead["appears_no_website"] = True
            return
    lead["website"] = url
    lead["appears_no_website"] = False

def _build_lead(name: str, card_text: str, phone: str, website: str,
                country: str = "") -> dict:
    # The name arrives from the card's aria-label rather than its text, but it
    # can carry the same icon-font glyphs. This is the field that goes into the
    # email greeting, so a broken box here is the most visible failure of all.
    name = _strip_icon_glyphs(name)
    category, address = _category_and_address(card_text, name)
    rating, reviews = _parse_rating(card_text)
    return {
        "business_name": name,
        "category": category,
        # Stored in international form so it can be dialled from here. Maps
        # prints it however the country writes it, and which way depends on
        # the layout served - the same Seattle query gave "+1 206-608-2614"
        # and "(206) 608-2614" minutes apart.
        "phone": normalise_phone(phone, country),
        "website": website,
        "address": address,
        "appears_no_website": not bool(website),
        "rating": rating,
        "reviews_count": reviews,
    }

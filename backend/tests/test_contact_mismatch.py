"""A hunt whose prospects only fail on contact type must say so, and stop.

On 2026-11-24 an "Estate agents" hunt ran its full hour:

    31 businesses examined, 10 search rounds
    0 rejected — site already fine
    31 skipped — not the contact type you asked for
    0 min

Three things were wrong with that report:

1. The contact-type check ran BEFORE the website check. Emails are only looked
   for on businesses that pass the website check, so in "Email only" mode a
   business with a perfectly good site was counted as "wrong contact type"
   instead of "site already fine". The 0 / 31 split was not a true picture.
2. Nothing said WHICH contact was missing: a landline (which cannot have
   WhatsApp) and no email are different problems with different fixes.
3. Searching longer could not help, because the setting was the problem, not
   the market. The hunt still used the whole hour, and the duration shown was
   "0 min" because the route hard-coded it.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent1 import agent1_routes as R  # noqa: E402
from agent1 import lead_harvester as H  # noqa: E402


def _agent(i: int, phone: str, website: str = "") -> dict:
    return {
        "business_name": f"Estate Agent {i}",
        "website": website,
        "phone": phone,
        "category": "Real estate agency",
        "address": f"{i} High St",
        "rating": 4.6,
        "reviews_count": 30,
    }


class _Stubbed(unittest.IsolatedAsyncioTestCase):
    """Runs a real harvest_leads with every network source replaced."""

    leads_per_round: list[list[dict]] = []

    async def asyncSetUp(self):
        self._orig = {n: getattr(H, n) for n in (
            "scrape_google_maps", "mine_business_websites",
            "discover_social_businesses", "enrich_lead_emails", "audit_leads")}
        rounds = iter(self.leads_per_round)

        async def scrape(query, max_results=20, country="", deadline_s=None):
            try:
                batch = next(rounds)
            except StopIteration:
                batch = []
            return {"ok": True, "blocked": False, "message": "",
                    "leads": [dict(l) for l in batch]}

        async def nothing(*a, **k):
            return {"ok": True, "leads": []}

        async def no_enrich(leads, **k):
            return leads

        async def audit(leads, **k):
            for lead in leads:
                has_site = bool(lead.get("website"))
                lead["site_audit"] = {
                    "qualified": not has_site,
                    "findings": [] if has_site else [
                        {"code": "no_website", "severity": "HIGH",
                         "evidence": "no website listed"}],
                }
                lead["opportunity_score"] = 0 if has_site else 80
            return leads

        H.scrape_google_maps = scrape
        H.mine_business_websites = nothing
        H.discover_social_businesses = nothing
        H.enrich_lead_emails = no_enrich
        H.audit_leads = audit

    async def asyncTearDown(self):
        for n, f in self._orig.items():
            setattr(H, n, f)


class LandlineOnlyMarketTests(_Stubbed):
    # UK estate agents: no website, every number a London landline.
    leads_per_round = [
        [_agent(i, f"+44 20 7946 {1000 + i}") for i in range(r * 8, r * 8 + 8)]
        for r in range(6)
    ]

    async def test_it_stops_early_and_says_why(self):
        res = await H.harvest_leads("estate agents", "London", "United Kingdom",
                                    target=50, contact="whatsapp")
        self.assertTrue(res["contact_mismatch"])
        self.assertEqual(res["found"], 0)
        self.assertLessEqual(res["rounds"], 2,
                             "the setting was the problem — more rounds cannot help")
        self.assertEqual(res["rejected"]["contact_landline"],
                         res["rejected"]["wrong_contact_type"])
        self.assertIn("landline", res["message"])
        self.assertIn("Either", res["message"])

    async def test_either_keeps_the_same_businesses(self):
        res = await H.harvest_leads("estate agents", "London", "United Kingdom",
                                    target=10, contact="both")
        self.assertFalse(res["contact_mismatch"])
        self.assertEqual(res["found"], 10)


class GoodSitesAreNotContactRejectsTests(_Stubbed):
    # Email-only hunt where every business already has a working site.
    leads_per_round = [
        [_agent(i, f"+61 7 3123 {4000 + i}", website=f"https://agent{i}.com.au")
         for i in range(r * 8, r * 8 + 8)]
        for r in range(2)
    ]

    async def test_a_good_site_is_counted_as_a_good_site(self):
        res = await H.harvest_leads("estate agents", "Brisbane", "Australia",
                                    target=50, contact="email",
                                    time_budget=1)
        self.assertGreater(res["rejected"]["good_site"], 0)
        self.assertEqual(res["rejected"]["wrong_contact_type"], 0,
                         "a business with a good site was blamed on its contact type")
        self.assertFalse(res["contact_mismatch"])


class RouteReportsTheRealPictureTests(unittest.TestCase):

    def test_either_is_offered_first_on_a_contact_mismatch(self):
        opts = R._next_options("estate agents", {
            "contact_mismatch": True, "rounds": 2, "examined": 16, "found": 0,
            "rejected": {"wrong_contact_type": 16}})
        self.assertEqual(opts[0]["action"], "contact_both")
        self.assertTrue(opts[0]["primary"])
        self.assertEqual(sum(1 for o in opts if o.get("primary")), 1)

    def test_no_either_option_otherwise(self):
        opts = R._next_options("estate agents", {"rounds": 2, "found": 0})
        self.assertNotIn("contact_both", [o["action"] for o in opts])

    def test_the_route_no_longer_reports_zero_minutes(self):
        src = open(R.__file__, encoding="utf-8").read()
        self.assertNotIn('"elapsed": 0,', src)
        self.assertIn('"elapsed_seconds": int(time.monotonic() - started)', src)


class RouteCountsWhatItFoundTests(unittest.IsolatedAsyncioTestCase):
    """A cleaning-companies hunt staged 1 lead and the page said "Found 0"."""

    async def test_found_and_complete_reach_the_page(self):
        from types import SimpleNamespace

        async def one_lead(niche, city="", country="", **k):
            return {"leads": [{"business_name": "Sparkle Cleaners",
                               "phone": "+44 7700 900123"}],
                    "rounds": 33, "examined": 96, "rejected": {}}

        orig = H.harvest_leads
        H.harvest_leads = one_lead
        try:
            body = SimpleNamespace(mode="niche", niche="Cleaning companies",
                                   service="website", city="Leeds",
                                   country="United Kingdom", contact="both")
            res = await R._hunt_across_niches(body, 100, "Leeds", set(),
                                              lambda m: None)
        finally:
            H.harvest_leads = orig
        self.assertEqual(res["found"], 1)
        self.assertFalse(res["complete"])
        res_full = dict(res, found=100, complete=True)
        self.assertTrue(res_full["complete"])


if __name__ == "__main__":
    unittest.main()

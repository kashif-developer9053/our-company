"""A "no website" pitch must be true.

Found 2026-11-22: in the compact Maps layout the result cards carry no
website link at all, so two website hunts read from cards returned 40 leads
marked "No website at all" - including studios with perfectly good sites.
And studios whose only "site" is Instagram were the opposite mistake: the
auditor fetched instagram.com, found a page that loads, and would reject the
strongest no-website prospect there is as "site already fine".
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent1.scraper import _set_website  # noqa: E402
from agent1 import site_auditor as A  # noqa: E402
from agent1.service_targets import qualifies  # noqa: E402


class SocialProfileIsNotAWebsiteTests(unittest.TestCase):

    def test_instagram_is_recorded_as_a_profile_not_a_site(self):
        lead = {}
        _set_website(lead, "https://www.instagram.com/tattoo_art_club_marseille")
        self.assertEqual(lead["website"], "")
        self.assertEqual(lead["social_platform"], "instagram")
        self.assertIn("instagram.com", lead["social_url"])

    def test_facebook_subdomains_count_too(self):
        lead = {}
        _set_website(lead, "https://web.facebook.com/rockinktattoolounge")
        self.assertEqual(lead["website"], "")
        self.assertEqual(lead["social_platform"], "facebook")

    def test_a_real_site_is_kept(self):
        lead = {}
        _set_website(lead, "https://www.kronosstudio-tattoo.com/")
        self.assertEqual(lead["website"], "https://www.kronosstudio-tattoo.com/")
        self.assertNotIn("social_url", lead)

    def test_a_site_merely_named_like_a_platform_is_not_social(self):
        lead = {}
        _set_website(lead, "https://myinstagram.com.pk/")
        self.assertEqual(lead["website"], "https://myinstagram.com.pk/")


class UnverifiedIsNotNoWebsiteTests(unittest.TestCase):

    def _audit(self, lead):
        asyncio.run(A.audit_leads([lead]))
        return lead["site_audit"]

    def test_an_unopened_listing_is_not_pitched_as_having_no_site(self):
        audit = self._audit({"business_name": "X", "website": "",
                             "website_unverified": True})
        codes = {f["code"] for f in audit["findings"]}
        self.assertNotIn("no_website", codes,
                         "the card hid the website; we do not know they have none")
        self.assertTrue(audit.get("unknown"))
        ok, why = qualifies("website", {"site_audit": audit})
        self.assertTrue(ok, "kept for a human glance, not thrown away")
        self.assertIn("confirm", why.lower() + audit["summary"].lower())

    def test_a_checked_listing_with_no_site_is_the_strong_pitch(self):
        audit = self._audit({"business_name": "X", "website": "",
                             "detail_checked": True,
                             "website_unverified": False})
        self.assertIn("no_website", {f["code"] for f in audit["findings"]})
        self.assertTrue(audit["qualified"])

    def test_social_only_evidence_names_the_profile(self):
        audit = self._audit({"business_name": "X", "website": "",
                             "website_unverified": False,
                             "social_url": "https://instagram.com/x",
                             "social_platform": "instagram"})
        evidence = audit["findings"][0]["evidence"]
        self.assertIn("Instagram", evidence)


if __name__ == "__main__":
    unittest.main(verbosity=2)

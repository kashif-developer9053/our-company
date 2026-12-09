"""Instagram and Facebook pages found by a hunt must survive being saved.

add_leads keeps a fixed list of fields; the social ones were never on it, so
every Instagram page a hunt found was thrown away on save.
"""

from __future__ import annotations

import os
import sys
import unittest

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from crm import leads_routes as L  # noqa: E402
from agent3.whatsapp import instagram_handle  # noqa: E402


class SocialSavedTests(unittest.TestCase):

    def setUp(self):
        self.col = mongomock.MongoClient().db.leads
        self._orig = L._col
        L._col = lambda: self.col

    def tearDown(self):
        L._col = self._orig

    def saved(self, **row):
        row = {"business_name": "Shop", "city": "London", "collection_reason": "no website",
               **row}
        L.add_leads([row], source="agent1_harvest")
        return self.col.find_one({"business_name": "Shop"}, {"_id": 0})

    def test_social_search_profile_is_kept(self):
        lead = self.saved(social_url="https://www.instagram.com/shop.uk/",
                          social_platform="instagram")
        self.assertEqual(lead["social_url"], "https://www.instagram.com/shop.uk/")
        self.assertEqual(lead["social_platform"], "instagram")
        self.assertEqual(instagram_handle(lead), "shop.uk")

    def test_links_from_their_own_site_are_kept(self):
        lead = self.saved(social_profiles={
            "instagram": ["https://instagram.com/shop.uk"],
            "facebook": ["https://facebook.com/shopuk"],
            "junk<script>": ["https://x.com/a"]})
        self.assertEqual(lead["social_profiles"]["instagram"], ["https://instagram.com/shop.uk"])
        self.assertNotIn("junk<script>", lead["social_profiles"])
        self.assertEqual(instagram_handle(lead), "shop.uk")

    def test_bad_values_are_dropped(self):
        lead = self.saved(social_url="javascript:alert(1)", social_platform="evil",
                          social_profiles={"instagram": [123, "not a url"]})
        self.assertNotIn("social_url", lead)
        self.assertNotIn("social_profiles", lead)

    def test_too_many_links_are_trimmed(self):
        lead = self.saved(social_profiles={
            "instagram": [f"https://instagram.com/shop{i}" for i in range(20)]})
        self.assertEqual(len(lead["social_profiles"]["instagram"]), 5)


if __name__ == "__main__":
    unittest.main()

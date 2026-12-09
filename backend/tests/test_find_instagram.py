"""Instagram pages: read from a business's own homepage.

Hunts read it from the homepage the site audit already downloads; the "Find
Instagram" button does the same for leads collected before that.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

import httpx
import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent1 import site_auditor  # noqa: E402
from agent1.social_links import handle_from_url, instagram_links  # noqa: E402
from agent3 import instagram_finder as F  # noqa: E402
from agent3 import agent3_routes as R  # noqa: E402

PAGE = """<html><head><title>Yildiz</title>
<script src="https://www.instagram.com/embed.js"></script></head><body>
<a href="https://www.instagram.com/yildiz.temizlik/">Instagram</a>
<a href="https://instagram.com/yildiz.temizlik?hl=tr"><i class="ig"></i></a>
<a href="https://www.instagram.com/p/Cx12ab/">our latest post</a>
<a href="https://www.instagram.com/explore/tags/temizlik/">#temizlik</a>
<script>var s={"ig":"https:\\/\\/www.instagram.com\\/yildiz_ikinci\\/"}</script>
</body></html>"""


class ParseTests(unittest.TestCase):

    def test_profiles_found_and_posts_ignored(self):
        links = instagram_links(PAGE)
        self.assertEqual(links[0], "https://www.instagram.com/yildiz.temizlik/")
        self.assertIn("https://www.instagram.com/yildiz_ikinci/", links)
        self.assertEqual(len(links), 2)   # no embed.js, post, or hashtag page

    def test_nothing_on_the_page(self):
        self.assertEqual(instagram_links("<a href='https://facebook.com/x'>fb</a>"), [])
        self.assertEqual(instagram_links(""), [])

    def test_handle_from_url(self):
        self.assertEqual(handle_from_url("https://www.instagram.com/shop.uk/"), "shop.uk")
        self.assertEqual(handle_from_url("https://www.instagram.com/reel/abc"), "")
        self.assertEqual(handle_from_url("https://www.instagram.com/instagram/"), "")


def transport(pages: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host not in pages:
            raise httpx.ConnectError("down", request=request)
        status, body = pages[host]
        return httpx.Response(status, text=body)
    return httpx.MockTransport(handler)


class HuntTests(unittest.TestCase):

    def test_hunt_saves_instagram_from_the_audit(self):
        lead = {"business_name": "Yildiz", "website": "https://yildiz.com.tr"}
        client = httpx.AsyncClient(transport=transport({"yildiz.com.tr": (200, PAGE)}))
        orig = site_auditor.httpx.AsyncClient
        site_auditor.httpx.AsyncClient = lambda *a, **k: client
        try:
            asyncio.run(site_auditor.audit_leads([lead]))
        finally:
            site_auditor.httpx.AsyncClient = orig
        self.assertIn("https://www.instagram.com/yildiz.temizlik/",
                      lead["social_profiles"]["instagram"])


class FinderTests(unittest.TestCase):

    def setUp(self):
        self.col = mongomock.MongoClient().db.leads
        base = {"status": "new", "created_at": "2026-12-01"}
        self.col.insert_many([
            {**base, "id": "tr1", "phone": "+90 532 555 0101", "website": "https://yildiz.com.tr",
             "created_at": "2026-12-08"},
            {**base, "id": "tr2", "phone": "+90 533 555 0102", "website": "https://down.com.tr"},
            {**base, "id": "tr3", "phone": "+90 534 555 0103", "website": "https://plain.com.tr"},
            {**base, "id": "uk1", "phone": "+44 7700 900123", "website": "https://shop.co.uk"},
            {**base, "id": "tr4", "phone": "+90 535 555 0104", "website": ""},
            {**base, "id": "tr5", "phone": "+90 536 555 0105", "website": "https://x.com.tr",
             "status": "rejected"},
        ])
        self._orig = F._leads
        F._leads = lambda: self.col
        self.pages = {"yildiz.com.tr": (200, PAGE), "plain.com.tr": (200, "<p>hi</p>"),
                      "shop.co.uk": (200, '<a href="https://instagram.com/shop.uk">ig</a>')}

    def tearDown(self):
        F._leads = self._orig
        F.JOB["running"] = False

    def go(self, scope="turkey", limit=50):
        client = httpx.AsyncClient(transport=transport(self.pages))
        return asyncio.run(F.run(scope, limit, client=client))

    def test_turkish_leads_only(self):
        job = self.go("turkey")
        self.assertEqual(job["total"], 3)          # tr1, tr2, tr3 — not uk1/tr4/tr5
        self.assertEqual(job["found"], 1)
        self.assertEqual(job["failed"], 1)         # down.com.tr
        lead = self.col.find_one({"id": "tr1"})
        self.assertIn("https://www.instagram.com/yildiz.temizlik/",
                      lead["social_profiles"]["instagram"])
        self.assertNotIn("instagram_check", self.col.find_one({"id": "uk1"}))
        self.assertNotIn("instagram_check", self.col.find_one({"id": "tr5"}))

    def test_every_checked_lead_is_marked_and_skipped_next_time(self):
        self.go("turkey")
        for lid in ("tr1", "tr2", "tr3"):
            self.assertIn("instagram_check", self.col.find_one({"id": lid}))
        again = self.go("turkey")
        self.assertEqual(again["total"], 0)
        self.assertIn("Nothing left", again["message"])

    def test_all_countries_newest_first_with_limit(self):
        job = self.go("all", limit=1)
        self.assertEqual(job["total"], 1)
        self.assertIn("instagram_check", self.col.find_one({"id": "tr1"}))   # newest

    def test_found_page_shows_on_the_desk(self):
        self.go("all")
        orig = R._leads
        R._leads = lambda: self.col
        try:
            rows = R.whatsapp_leads()["leads"]
        finally:
            R._leads = orig
        handles = {r["id"]: r["instagram"] for r in rows}
        self.assertEqual(handles["tr1"], "yildiz.temizlik")
        self.assertEqual(handles["uk1"], "shop.uk")
        self.assertEqual(handles["tr3"], "")

    def test_only_one_run_at_a_time(self):
        self.assertTrue(F.claim("turkey", 10)[0])
        self.assertFalse(F.claim("turkey", 10)[0])

    def test_button_endpoint_runs_the_search(self):
        async def press():
            r = await R.whatsapp_find_instagram(R.FindInstagramBody(scope="turkey", limit=5))
            await F._task
            return r
        orig_client = F.httpx.AsyncClient
        F.httpx.AsyncClient = lambda *a, **k: orig_client(transport=transport(self.pages))
        try:
            r = asyncio.run(press())
        finally:
            F.httpx.AsyncClient = orig_client
        self.assertTrue(r["ok"])
        status = R.whatsapp_find_instagram_status()
        self.assertFalse(status["running"])
        self.assertEqual(status["found"], 1)
        self.assertIn("instagram_check", self.col.find_one({"id": "tr1"}))


if __name__ == "__main__":
    unittest.main()

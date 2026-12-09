"""Instagram as a second manual channel on the WhatsApp desk.

The app writes the message, the CEO copies it and sends it in Instagram
themselves. Nothing here talks to Instagram. These tests cover finding the
profile, the message writer knowing it is an Instagram DM, and Mark sent
remembering which channel was used.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent3 import agent3_routes as R  # noqa: E402
from agent3.whatsapp import instagram_handle, serialize  # noqa: E402


class HandleTests(unittest.TestCase):

    def test_profile_from_social_url(self):
        self.assertEqual(instagram_handle(
            {"social_url": "https://www.instagram.com/sparkle.clean/"}), "sparkle.clean")
        self.assertEqual(instagram_handle(
            {"social_url": "instagram.com/sparkle_clean?igsh=abc"}), "sparkle_clean")

    def test_profile_from_their_own_site(self):
        self.assertEqual(instagram_handle(
            {"social_profiles": {"instagram": ["https://instagram.com/yildiz.temizlik"]}}),
            "yildiz.temizlik")

    def test_posts_reels_and_other_sites_are_not_profiles(self):
        for url in ("https://www.instagram.com/p/Cx12ab/", "https://instagram.com/reel/abc/",
                    "https://www.instagram.com/explore/tags/clean/",
                    "https://facebook.com/sparkle", "https://evil.com/instagram.com/x"):
            self.assertEqual(instagram_handle({"social_url": url}), "", url)

    def test_nothing_known(self):
        self.assertEqual(instagram_handle({}), "")
        self.assertEqual(instagram_handle({"social_profiles": {"facebook": ["x"]}}), "")

    def test_serialized_for_the_desk(self):
        row = serialize({"id": "a", "phone": "+44 7700 900123",
                         "social_url": "https://instagram.com/shop.uk"})
        self.assertEqual(row["instagram"], "shop.uk")
        self.assertEqual(row["channel"], "whatsapp")


class ChannelTests(unittest.TestCase):

    def setUp(self):
        self.col = mongomock.MongoClient().db.leads
        self.col.insert_one({
            "id": "i1", "business_name": "Shop UK", "niche": "cleaning", "city": "London",
            "country": "United Kingdom", "phone": "+44 7700 900123",
            "social_url": "https://www.instagram.com/shop.uk/",
            "whatsapp": {"status": "not_contacted", "message": "Hi, quick one about your page"}})
        self._orig = (R._leads, R.agent_task, R.company_profile.get_profile)
        R._leads = lambda: self.col
        R.company_profile.get_profile = lambda: {"sender_name": "Kashif",
                                                 "company_name": "Eldian Core"}
        self.prompts = []

        async def fake_task(agent, prompt, **kw):
            self.prompts.append(prompt)
            return {"ok": True, "text": "Hi, saw your cleaning page. Do most of your "
                                        "bookings come through Instagram messages or calls?"}
        R.agent_task = fake_task

    def tearDown(self):
        R._leads, R.agent_task, R.company_profile.get_profile = self._orig

    def test_writer_is_told_it_is_an_instagram_message(self):
        r = asyncio.run(R.whatsapp_message(R.WaMessageBody(lead_id="i1", channel="instagram")))
        self.assertTrue(r["ok"], r)
        self.assertIn("Instagram direct message", self.prompts[0])

    def test_whatsapp_is_the_default(self):
        asyncio.run(R.whatsapp_message(R.WaMessageBody(lead_id="i1")))
        self.assertNotIn("Instagram direct message", self.prompts[0])

    def test_mark_sent_on_instagram_is_remembered(self):
        R.whatsapp_update("i1", R.WaUpdateBody(status="message_sent", channel="instagram"))
        sent = R.whatsapp_sent()["leads"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["channel"], "instagram")
        self.assertEqual(sent[0]["instagram"], "shop.uk")
        convo = R.whatsapp_conversation("i1")
        self.assertEqual(convo["lead"]["channel"], "instagram")
        self.assertEqual(len(convo["entries"]), 1)   # the first message is in history

    def test_unknown_channel_is_ignored(self):
        R.whatsapp_update("i1", R.WaUpdateBody(status="message_sent", channel="sms"))
        self.assertEqual(R.whatsapp_sent()["leads"][0]["channel"], "whatsapp")

    def test_channel_only_saved_with_mark_sent(self):
        R.whatsapp_update("i1", R.WaUpdateBody(remarks="call later", channel="instagram"))
        self.assertNotIn("channel", self.col.find_one({"id": "i1"})["whatsapp"])


if __name__ == "__main__":
    unittest.main()

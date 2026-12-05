"""The first WhatsApp message reads like a person, not an advert.

Every lead used to get the same four-beat shape, so a batch to one trade read
as a mail-merge. Now the approach is chosen from the lead's evidence, only
verified facts reach the model, and a message that sounds like an advert,
invents a loss or copies a recent one is rewritten.
"""

from __future__ import annotations

import asyncio
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent3 import wa_writer as W  # noqa: E402


def lead(**kw):
    base = {"id": "l1", "business_name": "Yildiz Temizlik", "niche": "cleaning companies",
            "city": "Istanbul", "country": "Turkey", "phone": "+90 532 555 0101",
            "website": "", "rating": 4.6, "reviews_count": 38}
    base.update(kw)
    return base


def audit(*codes):
    return {"findings": [{"code": c} for c in codes]}


class StrategyTests(unittest.TestCase):

    def test_no_website(self):
        self.assertEqual(W.strategy_for(lead(), ["website"]), "no_website")

    def test_broken_site_is_asked_about(self):
        l = lead(website="http://x.com", site_audit=audit("site_unreachable"))
        self.assertEqual(W.strategy_for(l, ["website"]), "site_broken")
        l = lead(website="http://x.com", site_audit=audit("http_error"))
        self.assertEqual(W.strategy_for(l, ["website"]), "site_broken")

    def test_dated_site(self):
        l = lead(website="http://x.com", site_audit=audit("no_h1", "not_mobile_friendly"))
        self.assertEqual(W.strategy_for(l, ["seo"]), "site_dated")
        self.assertIn("phone screen", W.dated_observation(l))

    def test_good_site(self):
        l = lead(website="http://x.com", site_audit=audit("no_h1", "no_open_graph"))
        self.assertEqual(W.strategy_for(l, ["seo"]), "site_good")

    def test_collected_for_a_system(self):
        l = lead(website="http://x.com", site_audit=audit("not_mobile_friendly"))
        self.assertEqual(W.strategy_for(l, ["booking", "seo"]), "systems")
        # ...but a lead with no website is still about the website.
        self.assertEqual(W.strategy_for(lead(), ["booking"]), "no_website")


class BriefTests(unittest.TestCase):

    def brief(self, l, purposes, **kw):
        args = dict(purposes=purposes, services=["online booking"], audience="homeowners",
                    where="Istanbul, Turkey", sender="Kashif", company="Eldian Core",
                    website="www.eldiancore.com", language_line="LANGUAGE: Turkish",
                    rng=random.Random(1))
        args.update(kw)
        return W.build_brief(l, **args)

    def test_only_real_facts_reach_the_model(self):
        text, strategy = self.brief(lead(), ["website"])
        self.assertEqual(strategy, "no_website")
        self.assertIn("4.6 stars from 38 reviews", text)
        self.assertIn("LANGUAGE: Turkish", text)

    def test_a_missing_website_is_only_sometimes_the_subject(self):
        about_site = [("could not find a website" in self.brief(
            lead(), ["website"], rng=random.Random(i))[0]) for i in range(40)]
        self.assertTrue(any(about_site))
        self.assertFalse(all(about_site))
        # When the message is about the business, the website is kept out.
        for i, site in enumerate(about_site):
            if not site:
                text = self.brief(lead(), ["website"], rng=random.Random(i))[0]
                self.assertIn("Do not mention their website", text)
                self.assertNotIn("website for them", text)
                break

    def test_we_never_introduce_ourselves_or_link(self):
        for i in range(10):
            text, _ = self.brief(lead(), ["website"], rng=random.Random(i))
            self.assertNotIn("Kashif", text)
            self.assertNotIn("Eldian", text)
            self.assertNotIn("eldiancore.com", text)
            self.assertIn("DO NOT introduce yourself", text)

    def test_a_good_site_is_never_called_bad(self):
        l = lead(website="http://x.com", site_audit=audit("no_h1"))
        text, strategy = self.brief(l, ["seo"])
        self.assertEqual(strategy, "site_good")
        self.assertNotIn("did not open", text)
        self.assertIn("Do NOT suggest anything is wrong", text)

    def test_system_leads_get_a_process_topic(self):
        l = lead(website="http://x.com", niche="dental clinic")
        text, _ = self.brief(l, ["booking"])
        self.assertIn("how they take bookings", text)

    def test_missing_facts_are_left_out_not_guessed(self):
        l = lead(rating=None, reviews_count=None)
        text, _ = self.brief(l, ["website"])
        self.assertNotIn("stars", text)
        self.assertNotIn("reviews", text.split("VERIFIED FACTS")[1].split("STRATEGY")[0])

    def test_the_opening_varies_between_messages(self):
        openings = {self.brief(lead(), ["website"], rng=random.Random(i))[0]
                    .split("OPENING: ")[1].split("\n")[0] for i in range(30)}
        self.assertGreaterEqual(len(openings), 3)

    def test_broken_and_dated_sites_keep_their_observation(self):
        l = lead(website="http://x.com", site_audit=audit("site_unreachable"))
        self.assertIn("did not open", self.brief(l, ["website"])[0])
        l = lead(website="http://x.com", site_audit=audit("not_mobile_friendly"))
        self.assertIn("phone screen", self.brief(l, ["seo"])[0])

    def test_recent_messages_are_shown_to_avoid(self):
        text, _ = self.brief(lead(), ["website"], recent=["Merhaba, ben Kashif..."])
        self.assertIn("must not open or read like these", text)


class QualityTests(unittest.TestCase):

    def issues(self, text, strategy="no_website", **kw):
        return W.quality_issues(text, kw.pop("lead", lead()), strategy=strategy,
                                website="www.eldiancore.com", sender="Kashif Rehman",
                                company="Eldian Core", **kw)

    def test_a_natural_message_passes(self):
        for ok in ("Merhaba! 38 yorumda 4.6 puan, güzel. Yeni müşteriler size genelde "
                   "nereden ulaşıyor?",
                   "Hi Yildiz Temizlik, 4.6 stars from 38 reviews is solid. Do most of your "
                   "new customers come through word of mouth?"):
            with self.subTest(ok=ok):
                self.assertEqual(self.issues(ok), [])

    def test_any_introduction_fails(self):
        for bad in ("Hi, I'm Kashif. How do customers usually find you these days?",
                    "Merhaba, ben Kashif Rehman. Müşteriler size nereden ulaşıyor?",
                    "Hi there, quick question from Eldian Core: how do customers find you?",
                    "Hi, my name is Ali. How do customers usually reach your shop now?",
                    "Hi, we are a small team in Lahore. How do customers reach you now?"):
            with self.subTest(bad=bad):
                self.assertTrue(any("introduces us" in i for i in self.issues(bad)), bad)

    def test_any_link_fails(self):
        for bad in ("Hi, how do customers find you? www.eldiancore.com",
                    "Hi! See eldiancore.com, how do customers usually reach you?",
                    "Hi, how do customers reach you? Mail me at a@b.com"):
            with self.subTest(bad=bad):
                self.assertTrue(any("link" in i for i in self.issues(bad)), bad)

    def test_formal_greetings_fail(self):
        for bad in ("Dear Sir, how do your customers usually find your cleaning company?",
                    "Greetings! How do your customers usually find your cleaning company?",
                    "Hi, I hope you are doing well. How do customers usually find you?"):
            with self.subTest(bad=bad):
                self.assertTrue(any("formal" in i for i in self.issues(bad)), bad)

    def test_only_one_question(self):
        self.assertTrue(any("one question" in i for i in self.issues(
            "Hi! How do customers find you? And do you take bookings online?")))
        self.assertTrue(any("one question" in i for i in self.issues(
            "مرحبا، كيف يجدكم العملاء؟ وهل تستقبلون الحجوزات؟")))

    def test_long_messages_fail(self):
        long = "Hi there, " + "this is a long message about your business " * 6 + "ok?"
        self.assertTrue(any("too long" in i for i in self.issues(long)))

    def test_advert_language_fails(self):
        for bad in ("We provide innovative solutions for cleaning companies.",
                    "Let us take your business to the next level online.",
                    "Boost your sales with a website from us."):
            with self.subTest(bad=bad):
                self.assertTrue(any("advert" in i for i in self.issues(bad)))

    def test_pressure_fails(self):
        self.assertTrue(any("pressure" in i for i in
                            self.issues("Special offer this week only, book a call today.")))

    def test_invented_losses_fail(self):
        self.assertTrue(any("loss" in i for i in
                            self.issues("Without a website you are losing customers every day.")))

    def test_invented_numbers_fail(self):
        self.assertTrue(any("percentage" in i for i in
                            self.issues("Most firms see 40% more calls with a site.")))
        self.assertTrue(any("number" in i for i in
                            self.issues("About 300 people search for cleaners here weekly.")))

    def test_real_numbers_pass(self):
        self.assertEqual([], [i for i in self.issues(
            "Hi! You have 38 reviews and 4.6 stars but no website I could find. How do "
            "most customers reach you?") if "number" in i])

    def test_money_fails(self):
        self.assertTrue(any("money" in i for i in
                            self.issues("A site starts at $199, can I send details?")))

    def test_a_working_site_cannot_be_called_outdated(self):
        l = lead(website="http://x.com")
        got = self.issues("Hi, your website looks outdated. Want a new one?",
                          strategy="site_good", lead=l)
        self.assertTrue(any("working website" in i for i in got))

    def test_a_copy_of_a_recent_message_fails(self):
        recent = ["Merhaba, I'm Kashif from Eldian Core. I noticed you don't have a website "
                  "yet. How do new customers usually find your cleaning company these days?"]
        copy = ("Merhaba, I'm Kashif from Eldian Core. I noticed you don't have a website "
                "yet. How do new customers usually find your bakery these days?")
        self.assertTrue(any("recently sent" in i for i in self.issues(copy, recent=recent)))
        different = ("Hi! Quick question from Kashif at Eldian Core: when someone wants a "
                     "cleaner in Istanbul, do they mostly call you directly or message?")
        self.assertFalse(any("recently sent" in i for i in
                             self.issues(different, recent=recent)))



class EndpointTests(unittest.TestCase):
    """The endpoint rewrites an advert and keeps the safety gate."""

    def setUp(self):
        from agent3 import agent3_routes as R
        self.R = R
        self.saved = {}
        store = {"l1": lead()}
        saved = self.saved

        class Cursor(list):
            def sort(self, *a, **k):
                return self

            def limit(self, *a, **k):
                return self

        class FakeLeads:
            def find_one(self, q, *a, **k):
                return dict(store[q["id"]]) if q.get("id") in store else None

            def find(self, *a, **k):
                return Cursor([{"whatsapp": {"message": "Old message to another business."}}])

            def update_one(self, q, upd, *a, **k):
                saved.update(upd.get("$set", {}))

        self._orig = (R._leads, R.agent_task, R.company_profile.get_profile)
        R._leads = lambda: FakeLeads()
        R.company_profile.get_profile = lambda: {"sender_name": "Kashif",
                                                 "company_name": "Eldian Core",
                                                 "website": "www.eldiancore.com"}
        self.prompts = []

    def tearDown(self):
        self.R._leads, self.R.agent_task, self.R.company_profile.get_profile = self._orig

    def run_with(self, replies):
        replies = list(replies)

        async def fake_task(agent, prompt, **kw):
            self.prompts.append(prompt)
            return {"ok": True, "text": replies.pop(0)}

        self.R.agent_task = fake_task
        return asyncio.run(self.R.whatsapp_message(
            self.R.WaMessageBody(lead_id="l1", language="english")))

    def test_an_advert_is_rewritten(self):
        good = ("Hi Yildiz Temizlik, 4.6 stars from 38 reviews is a good sign. Out of "
                "interest, how do most new customers reach you at the moment?")
        res = self.run_with(["We provide innovative solutions to boost your business online "
                             "with a stunning website today, contact us for more details now.",
                             good])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["message"], good)
        self.assertEqual(res["strategy"], "no_website")
        self.assertIn("REJECTED", self.prompts[1])
        self.assertEqual(self.saved["whatsapp.message"], good)

    def test_gives_up_after_three_bad_attempts_and_saves_nothing(self):
        bad = ("We provide innovative solutions to boost your business online with a "
               "stunning website, contact us for more details right now please.")
        res = self.run_with([bad, bad, bad])
        self.assertFalse(res["ok"])
        self.assertEqual(len(self.prompts), 3)
        self.assertNotIn("whatsapp.message", self.saved)

    def test_the_old_safety_gate_still_applies(self):
        good = ("Hi Yildiz Temizlik, 4.6 stars from 38 reviews is a good sign. Out of "
                "interest, how do most new customers reach you at the moment?")
        res = self.run_with(["Line 1: Greeting\nLine 2: hook\n(40 words)", good])
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.prompts), 2)


if __name__ == "__main__":
    unittest.main()

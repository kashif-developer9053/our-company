"""WhatsApp conversation assistant: history, analysis and suggested replies.

The CEO pastes what a customer wrote; the assistant analyses it and suggests a
reply. Only an explicit Mark as Sent puts a reply into the history; a
suggestion never counts as sent. History belongs to one lead and never leaks
into another lead's prompt.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

import mongomock
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent3 import agent3_routes as R  # noqa: E402
from agent3 import wa_conversation as C  # noqa: E402


def analysis(**kw):
    base = {"language": "Turkish", "english": "How much does it cost?",
            "intent": "asking_price", "stage": "price_discussion",
            "next_action": "Find out what they need before quoting.",
            "reply": "Fiyat ihtiyacınıza göre değişiyor. Kaç sayfalık bir site düşünüyorsunuz?",
            "reply_english": "Price depends on what you need. How many pages are you thinking of?",
            "opted_out": False}
    base.update(kw)
    return json.dumps(base, ensure_ascii=False)


def run(coro):
    return asyncio.run(coro)


class Base(unittest.TestCase):

    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.col = self.db.leads
        self.col.insert_many([
            {"id": "t1", "business_name": "Yildiz Temizlik", "niche": "cleaning",
             "city": "Istanbul", "country": "Turkey", "phone": "+90 532 555 0101",
             "whatsapp": {"status": "not_contacted",
                          "message": "Merhaba, ben Eldian Core'dan Kashif.",
                          "language": "turkish"}},
            {"id": "b1", "business_name": "Limpeza Brilho", "niche": "cleaning",
             "city": "Sao Paulo", "country": "Brazil", "phone": "+55 11 98765-4321",
             "whatsapp": {"status": "message_sent", "message": "Olá, sou o Kashif.",
                          "sent_at": "2026-12-01T10:00:00+00:00"}},
            # A lead whose `whatsapp` is a list of links the website miner found.
            {"id": "m1", "business_name": "Mined Co", "phone": "+44 7700 900123",
             "whatsapp": [["447700900123", "https://wa.me/447700900123"]]},
        ])
        self._orig = (R._leads, R.agent_task, R.company_profile.get_profile)
        R._leads = lambda: self.col
        R.company_profile.get_profile = lambda: {
            "sender_name": "Kashif", "company_name": "Eldian Core",
            "website": "www.eldiancore.com", "services_offered": ["websites", "booking systems"]}
        self.prompts = []
        self.replies = []

        async def fake_task(agent, prompt, **kw):
            self.prompts.append(prompt)
            if not self.replies:
                return {"ok": False, "error": "AI down"}
            return {"ok": True, "text": self.replies.pop(0)}

        R.agent_task = fake_task

    def tearDown(self):
        R._leads, R.agent_task, R.company_profile.get_profile = self._orig

    def lead(self, lid):
        return self.col.find_one({"id": lid}, {"_id": 0})

    def mark_first_sent(self, lid="t1"):
        R.whatsapp_update(lid, R.WaUpdateBody(status="message_sent",
                                              message=self.lead(lid)["whatsapp"]["message"]))

    def analyze(self, lid, text):
        return run(R.whatsapp_reply_analyze(lid, R.WaTextBody(text=text)))


class MarkSentTests(Base):

    def test_a_draft_is_not_history(self):
        self.assertEqual(R.whatsapp_conversation("t1")["entries"], [])

    def test_mark_sent_records_the_first_message_once(self):
        self.mark_first_sent()
        self.mark_first_sent()   # double click
        entries = R.whatsapp_conversation("t1")["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "first_message")
        self.assertEqual(entries[0]["direction"], "out")
        self.assertEqual(entries[0]["language"], "turkish")
        self.assertTrue(entries[0]["created_at"])
        # The original endpoint still does its own job.
        wa = self.lead("t1")["whatsapp"]
        self.assertEqual(wa["status"], "message_sent")
        self.assertTrue(wa["sent_at"])

    def test_leads_sent_before_history_existed_get_it_backfilled(self):
        entries = R.whatsapp_conversation("b1")["entries"]
        self.assertEqual([e["text"] for e in entries], ["Olá, sou o Kashif."])
        self.assertEqual(entries[0]["created_at"], "2026-12-01T10:00:00+00:00")


class SentListTests(Base):

    def test_only_messaged_leads_are_listed_with_their_number(self):
        self.mark_first_sent()
        res = R.whatsapp_sent()
        ids = [l["id"] for l in res["leads"]]
        self.assertEqual(set(ids), {"t1", "b1"})
        t1 = next(l for l in res["leads"] if l["id"] == "t1")
        self.assertEqual(t1["number_display"], "+90 532 555 0101")
        self.assertEqual(t1["number"], "905325550101")

    def test_latest_activity_first(self):
        self.mark_first_sent()
        self.replies = [analysis()]
        self.analyze("b1", "Quanto custa?")
        self.assertEqual(R.whatsapp_sent()["leads"][0]["id"], "b1")
        top = R.whatsapp_sent()["leads"][0]
        self.assertEqual(top["last_direction"], "in")
        self.assertTrue(top["has_suggestion"])


class AnalyzeTests(Base):

    def setUp(self):
        super().setUp()
        self.mark_first_sent()

    def test_reply_is_analysed_and_suggested_but_not_sent(self):
        self.replies = [analysis()]
        res = self.analyze("t1", "Fiyat ne kadar?")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["analysis"]["intent"], "asking_price")
        self.assertEqual(res["analysis"]["english"], "How much does it cost?")
        entries = res["entries"]
        self.assertEqual([e["direction"] for e in entries], ["out", "in"])
        self.assertEqual(entries[1]["english"], "How much does it cost?")
        self.assertEqual(entries[1]["analysis"]["stage"], "price_discussion")
        # The suggestion is NOT in the history.
        self.assertIn("Fiyat", res["suggestion"]["reply"])
        self.assertFalse(any(e["kind"] == "reply" for e in entries))
        self.assertEqual(self.lead("t1")["whatsapp"]["status"], "replied")

    def test_the_whole_conversation_reaches_the_ai(self):
        self.replies = [analysis(), analysis(reply="Tamam, teşekkürler!",
                                             reply_english="OK, thanks!")]
        self.analyze("t1", "Fiyat ne kadar?")
        R.whatsapp_reply_sent("t1", R.WaTextBody(text="5 sayfalık bir site mi?"))
        self.analyze("t1", "Evet, 5 sayfa yeterli. Online randevu da istiyorum.")
        last = self.prompts[-1]
        self.assertIn("Merhaba, ben Eldian Core'dan Kashif.", last)
        self.assertIn("Fiyat ne kadar?", last)
        self.assertIn("5 sayfalık bir site mi?", last)
        self.assertIn("Online randevu", last.split("LATEST MESSAGE")[1])
        self.assertIn("booking systems", last)   # only our real services

    def test_another_leads_history_never_leaks_in(self):
        self.replies = [analysis(), analysis()]
        self.analyze("b1", "Quanto custa o site de vocês?")
        self.analyze("t1", "Fiyat ne kadar?")
        self.assertNotIn("Quanto custa", self.prompts[-1])
        self.assertNotIn("Olá, sou o Kashif", self.prompts[-1])
        self.assertEqual(len(R.whatsapp_conversation("t1")["entries"]), 2)

    def test_pasting_the_same_message_twice_adds_it_once(self):
        self.replies = [analysis(), analysis()]
        self.analyze("t1", "Fiyat ne kadar? Bir web sitesi için.")
        self.analyze("t1", "  Fiyat ne kadar?   Bir web sitesi için. ")
        ins = [e for e in R.whatsapp_conversation("t1")["entries"] if e["direction"] == "in"]
        self.assertEqual(len(ins), 1)

    def test_empty_and_oversized_input_is_refused(self):
        for bad in ("", "   ", "​​"):
            with self.subTest(bad=bad), self.assertRaises(HTTPException) as ctx:
                self.analyze("t1", bad)
            self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(HTTPException):
            self.analyze("t1", "x" * 5000)
        self.assertEqual(self.prompts, [])

    def test_unknown_lead(self):
        with self.assertRaises(HTTPException) as ctx:
            self.analyze("nope", "hello")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_ai_down_keeps_the_customer_message(self):
        self.replies = []
        res = self.analyze("t1", "Fiyat ne kadar?")
        self.assertFalse(res["ok"])
        self.assertIn("AI down", res["error"])
        self.assertEqual(res["entries"][-1]["text"], "Fiyat ne kadar?")
        self.assertIsNone(res["suggestion"])
        # Trying again analyses the same message instead of adding it twice.
        self.replies = [analysis()]
        res = self.analyze("t1", "Fiyat ne kadar?")
        self.assertTrue(res["ok"])
        self.assertEqual(len([e for e in res["entries"] if e["direction"] == "in"]), 1)

    def test_broken_ai_output_is_retried_then_reported(self):
        self.replies = ["not json at all", analysis()]
        self.assertTrue(self.analyze("t1", "Fiyat ne kadar?")["ok"])
        self.replies = ["nope", "{}", '{"reply": ""}']
        res = self.analyze("t1", "Ne zaman başlarsınız?")
        self.assertFalse(res["ok"])
        self.assertIn("Regenerate", res["error"])

    def test_an_invented_price_is_rejected(self):
        self.replies = [analysis(reply="Site 300$ tutar.", reply_english="It costs $300."),
                        analysis()]
        res = self.analyze("t1", "Fiyat ne kadar?")
        self.assertTrue(res["ok"])
        self.assertNotIn("$", res["suggestion"]["reply"])
        self.assertIn("price", self.prompts[-1])

    def test_opt_out_is_flagged(self):
        self.replies = [analysis(intent="opt_out", stage="not_interested",
                                 reply="Anladım, teşekkürler. İyi çalışmalar.",
                                 reply_english="Understood, thanks. All the best.")]
        res = self.analyze("t1", "Lütfen bana bir daha yazmayın.")
        self.assertTrue(res["opted_out"])
        self.assertEqual(res["analysis"]["stage"], "opted_out")

    def test_a_list_shaped_whatsapp_field_does_not_crash(self):
        self.replies = [analysis()]
        res = self.analyze("m1", "Who is this?")
        self.assertTrue(res["ok"], res)
        self.assertIsInstance(self.lead("m1")["whatsapp"], list)


class RegenerateAndSendTests(Base):

    def setUp(self):
        super().setUp()
        self.mark_first_sent()
        self.replies = [analysis()]
        self.analyze("t1", "Fiyat ne kadar?")

    def test_regenerate_gives_a_new_suggestion_and_adds_nothing(self):
        before = len(R.whatsapp_conversation("t1")["entries"])
        self.replies = [analysis(reply="Duruma göre değişir. Kısa bir görüşme yapalım mı?",
                                 reply_english="It depends. Shall we have a quick call?")]
        res = run(R.whatsapp_reply_regenerate("t1"))
        self.assertIn("görüşme", res["suggestion"]["reply"])
        self.assertIn("did not want", self.prompts[-1])     # told to write a different one
        self.assertEqual(len(res["entries"]), before)

    def test_regenerate_without_a_customer_message(self):
        with self.assertRaises(HTTPException):
            run(R.whatsapp_reply_regenerate("b1"))

    def test_only_mark_sent_adds_the_reply(self):
        edited = "Fiyat ihtiyaca göre değişiyor. Kaç sayfa düşünüyorsunuz?"
        res = R.whatsapp_reply_sent("t1", R.WaTextBody(text=edited))
        out = [e for e in res["entries"] if e["kind"] == "reply"]
        self.assertEqual([e["text"] for e in out], [edited])
        self.assertEqual(out[0]["language"], "Turkish")
        self.assertEqual(out[0]["english"], "")          # edited, so no stale meaning
        self.assertIsNone(res["suggestion"])

    def test_unedited_reply_keeps_its_english_meaning(self):
        reply = self.lead("t1")["wa_suggestion"]["reply"]
        res = R.whatsapp_reply_sent("t1", R.WaTextBody(text=reply))
        self.assertTrue(res["entries"][-1]["english"].startswith("Price depends"))

    def test_mark_sent_twice_records_once(self):
        reply = self.lead("t1")["wa_suggestion"]["reply"]
        R.whatsapp_reply_sent("t1", R.WaTextBody(text=reply))
        res = R.whatsapp_reply_sent("t1", R.WaTextBody(text=reply))
        self.assertTrue(res.get("duplicate"))
        self.assertEqual(len([e for e in res["entries"] if e["kind"] == "reply"]), 1)

    def test_empty_reply_cannot_be_marked_sent(self):
        with self.assertRaises(HTTPException):
            R.whatsapp_reply_sent("t1", R.WaTextBody(text="  "))


class ParseTests(unittest.TestCase):

    def test_json_inside_a_code_fence(self):
        got = C.parse_analysis("```json\n" + analysis() + "\n```")
        self.assertEqual(got["intent"], "asking_price")

    def test_unknown_labels_are_normalised(self):
        got = C.parse_analysis(analysis(intent="Wants Brochure", stage="???"))
        self.assertEqual(got["intent"], "other")
        self.assertEqual(got["stage"], "discussing_needs")

    def test_missing_reply_is_rejected(self):
        with self.assertRaises(C.BadAnalysis):
            C.parse_analysis(analysis(reply=""))

    def test_clean_text_strips_invisible_characters(self):
        self.assertEqual(C.clean_text("​Hi\u0007  there‮"), "Hi there")

    def test_short_messages_can_repeat_in_a_later_turn(self):
        lead = {"wa_conversation": [C.new_entry("in", "customer", "ok"),
                                    C.new_entry("out", "reply", "Great, I'll send details.")]}
        self.assertIsNone(C.find_duplicate(lead, "in", "ok"))
        self.assertIsNotNone(C.find_duplicate(lead, "out", "Great, I'll send details."))


if __name__ == "__main__":
    unittest.main()

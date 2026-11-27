"""Every country's leads are offered their own language and English.

Only ~25 countries and 5 languages were known, so a Turkish or Brazilian lead
was offered English alone. Now every country gets its local language first and
English second, and a lead with no country recorded is placed by its phone's
country code.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent3 import languages as L  # noqa: E402


class CountryLanguagesTests(unittest.TestCase):

    def test_the_requested_examples(self):
        self.assertEqual(L.languages_for("Turkey"), ["turkish", "english"])
        self.assertEqual(L.languages_for("Brazil"), ["portuguese_br", "english"])

    def test_existing_countries_are_unchanged(self):
        self.assertEqual(L.languages_for("Pakistan"), ["roman_urdu", "english"])
        self.assertEqual(L.languages_for("Saudi Arabia"), ["arabic", "english"])
        self.assertEqual(L.languages_for("Mexico"), ["spanish", "english"])
        self.assertEqual(L.languages_for("Morocco"), ["french", "arabic", "english"])
        self.assertEqual(L.languages_for("United Kingdom"), ["english"])

    def test_the_way_people_actually_type_countries(self):
        for typed in ("Türkiye", "turkiye", "  TURKEY ", "Republic of Turkey",
                      "Istanbul, Turkey"):
            with self.subTest(typed=typed):
                self.assertEqual(L.languages_for(typed)[0], "turkish")
        for typed in ("Brasil", "brazil", "São Paulo, Brazil"):
            with self.subTest(typed=typed):
                self.assertEqual(L.languages_for(typed)[0], "portuguese_br")
        self.assertEqual(L.languages_for("Côte d’Ivoire")[0], "french")
        self.assertEqual(L.languages_for("The Netherlands")[0], "dutch")

    def test_the_phone_code_places_a_lead_with_no_country(self):
        cases = {"+90 212 555 0101": "turkish", "+55 11 98765-4321": "portuguese_br",
                 "+971 4 123 4567": "arabic", "+92 300 1234567": "roman_urdu",
                 "+49 30 123456": "german", "+62 812 3456 789": "indonesian",
                 "0090 212 555 0101": "turkish"}
        for phone, first in cases.items():
            with self.subTest(phone=phone):
                self.assertEqual(L.languages_for("", "", phone)[0], first)

    def test_a_recorded_country_beats_the_phone(self):
        # A Dubai business with a Pakistani owner's mobile is still in the UAE.
        self.assertEqual(L.languages_for("United Arab Emirates", "", "+92 300 1234567"),
                         ["arabic", "english"])

    def test_a_local_number_says_nothing(self):
        self.assertEqual(L.languages_for("", "", "0212 555 0101"), ["english"])

    def test_the_city_is_the_last_resort(self):
        self.assertEqual(L.languages_for("", "Istanbul")[0], "turkish")
        self.assertEqual(L.languages_for("", "São Paulo")[0], "portuguese_br")

    def test_unknown_places_get_english(self):
        self.assertEqual(L.languages_for("Atlantis", "Nowhere"), ["english"])
        self.assertEqual(L.languages_for(), ["english"])

    def test_two_letter_codes_do_not_match_inside_words(self):
        # "us" must not turn "Belarus" or "Cyprus" into the United States.
        self.assertEqual(L.languages_for("Republic of Belarus")[0], "russian")
        self.assertEqual(L.languages_for("Northern Cyprus")[0], "greek")


class TableIntegrityTests(unittest.TestCase):

    def test_every_country_offers_english_and_a_known_language(self):
        for country, codes in L._BY_COUNTRY.items():
            with self.subTest(country=country):
                offered = L.languages_for(country)
                self.assertIn("english", offered)
                for code in codes:
                    self.assertIn(code, L.LANGUAGES, f"{country} names unknown {code}")

    def test_every_non_english_country_has_two_or_more(self):
        english_only = {k for k, v in L._BY_COUNTRY.items() if v == ("english",)}
        for country in set(L._BY_COUNTRY) - english_only:
            with self.subTest(country=country):
                self.assertGreaterEqual(len(L.languages_for(country)), 2)

    def test_every_dial_code_and_city_points_at_a_known_country(self):
        for code, country in L._DIAL_COUNTRY.items():
            self.assertIn(country, L._BY_COUNTRY, f"+{code}")
        for city, country in L._CITY_COUNTRY.items():
            self.assertIn(country, L._BY_COUNTRY, city)

    def test_dial_codes_are_prefix_free(self):
        # Real ITU codes never prefix one another; a typo here would send a
        # whole country to the wrong language.
        codes = list(L._DIAL_COUNTRY)
        for a in codes:
            for b in codes:
                if a != b:
                    self.assertFalse(b.startswith(a), f"+{a} is a prefix of +{b}")

    def test_saved_drafts_keep_their_language_codes(self):
        for code in ("english", "roman_urdu", "arabic", "spanish", "french"):
            self.assertIn(code, L.LANGUAGES)

    def test_every_language_has_a_label_and_an_instruction(self):
        for code, (label, instruction) in L.LANGUAGES.items():
            with self.subTest(code=code):
                self.assertTrue(label)
                self.assertGreater(len(instruction), 20)
                self.assertEqual(L.label_for(code), label)
                self.assertEqual(L.instruction_for(code), instruction)


class GreetingTests(unittest.TestCase):
    """The safety check finds the message inside a plan by its greeting.

    It only knew Salam/Hello/Hi, so a Turkish or Portuguese message that came
    back wrapped in planning notes would have been thrown away.
    """

    def test_local_greetings_are_recognised(self):
        from agent3.wa_safety import _GREETING_RE
        for line in ("Merhaba, ben Kashif", "Olá, sou o Kashif", "Hola, soy Kashif",
                     "Bonjour, je suis Kashif", "Salam, I'm Kashif", "Hi there",
                     "مرحبا أنا"):
            with self.subTest(line=line):
                self.assertTrue(_GREETING_RE.search(line))

    def test_ordinary_words_are_not_greetings(self):
        from agent3.wa_safety import _GREETING_RE
        for line in ("Hidden plan", "Oil prices", "Hint: keep it short"):
            with self.subTest(line=line):
                self.assertFalse(_GREETING_RE.search(line))

    def test_a_turkish_message_is_pulled_out_of_a_plan(self):
        from agent3.wa_safety import extract_message
        raw = "\n".join([
            "Here is the message:",
            "Merhaba, ben Eldian Core'dan Kashif.",
            "Web siteniz yok.",
            "www.eldiancore.com",
            "(38 words)",
        ])
        self.assertTrue(extract_message(raw).startswith("Merhaba"))


class CountryForTests(unittest.TestCase):

    def test_where_the_lead_is(self):
        self.assertEqual(L.country_for("", "", "+55 11 98765-4321"), "brazil")
        self.assertEqual(L.country_for("Türkiye"), "turkiye")
        self.assertEqual(L.country_for(), "")


if __name__ == "__main__":
    unittest.main()

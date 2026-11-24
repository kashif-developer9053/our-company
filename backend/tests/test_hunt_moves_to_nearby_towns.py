"""A city running dry must not end the hunt.

On 2026-11-24 a hunt asked for 50 cleaning companies, searched every phrasing
it had in one city (33 rounds, 96 businesses, 80 with good websites) and
stopped with 1 lead. The towns around that city were never searched. The hunt
now moves on to them, town by town, until the target is met, the CEO stops
it, or the overall time limit is reached.
"""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent1 import agent1_routes as R  # noqa: E402
from agent1 import lead_harvester as H  # noqa: E402


def _body(**kw):
    base = dict(mode="niche", niche="Cleaning companies", service="website",
                city="Leeds", country="United Kingdom", contact="both")
    base.update(kw)
    return SimpleNamespace(**base)


class _Hunt(unittest.IsolatedAsyncioTestCase):
    per_town: dict[str, int] = {}
    towns = ["Bradford", "Wakefield", "Harrogate", "Huddersfield"]
    extra: dict = {}

    async def asyncSetUp(self):
        self.calls: list[tuple[str, dict]] = []

        async def harvest(niche, city="", country="", target=50, **kw):
            self.calls.append((city, kw))
            n = min(self.per_town.get(city, 0), target)
            leads = [{"business_name": f"{city} Cleaner {i}", "phone": "+44 7700 900000"}
                     for i in range(n)]
            return {"leads": leads, "rounds": 3, "examined": 20,
                    "rejected": {"good_site": 15}, **self.extra.get(city, {})}

        async def towns(city, country):
            return list(self.towns)

        self._orig = (H.harvest_leads, R._nearby_towns)
        H.harvest_leads = harvest
        R._nearby_towns = towns

    async def asyncTearDown(self):
        H.harvest_leads, R._nearby_towns = self._orig

    async def hunt(self, target=50, **kw):
        return await R._hunt_across_niches(_body(**kw), target, "Leeds", set(),
                                           lambda m: None)


class KeepsGoingTests(_Hunt):
    per_town = {"Leeds": 1, "Bradford": 20, "Wakefield": 20, "Harrogate": 20,
                "Huddersfield": 20}

    async def test_a_dry_city_is_followed_by_its_neighbours(self):
        res = await self.hunt(target=50)
        self.assertEqual(res["found"], 50)
        self.assertTrue(res["complete"])
        self.assertEqual([c for c, _ in self.calls],
                         ["Leeds", "Bradford", "Wakefield", "Harrogate"],
                         "it must stop moving on once the target is met")

    async def test_each_town_gets_a_bounded_slice_of_time(self):
        await self.hunt(target=50)
        first_city_kw = self.calls[0][1]
        self.assertNotIn("time_budget", first_city_kw,
                         "the first city keeps the harvester's own limit")
        for town, kw in self.calls[1:]:
            self.assertLessEqual(kw["time_budget"], R._TOWN_BUDGET, town)

    async def test_no_move_when_the_city_already_delivered(self):
        self.per_town = {"Leeds": 50}
        res = await self.hunt(target=50)
        self.assertEqual(res["found"], 50)
        self.assertEqual(len(self.calls), 1)

    async def test_country_only_hunts_do_not_look_for_towns(self):
        res = await self.hunt(target=50, city="")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(res["found"], 0)


class StopsWhenItShouldTests(_Hunt):
    per_town = {"Leeds": 0, "Bradford": 20}

    async def test_a_stopped_hunt_does_not_move_on(self):
        self.extra = {"Leeds": {"cancelled": True}}
        res = await self.hunt()
        self.assertTrue(res["cancelled"])
        self.assertEqual([c for c, _ in self.calls], ["Leeds"])

    async def test_a_contact_mismatch_does_not_move_on(self):
        # The next town has the same landlines; the setting is the problem.
        self.extra = {"Leeds": {"contact_mismatch": True}}
        res = await self.hunt()
        self.assertTrue(res["contact_mismatch"])
        self.assertEqual([c for c, _ in self.calls], ["Leeds"])

    async def test_no_known_neighbours_ends_as_before(self):
        self.towns = []
        res = await self.hunt()
        self.assertEqual([c for c, _ in self.calls], ["Leeds"])
        self.assertEqual(res["found"], 0)

    async def test_the_city_itself_is_not_searched_twice(self):
        self.towns = ["leeds", "Bradford"]
        await self.hunt()
        self.assertEqual([c for c, _ in self.calls], ["Leeds", "Bradford"])


class NearbyTownsParsingTests(unittest.IsolatedAsyncioTestCase):

    async def _with_reply(self, reply):
        async def fake(*a, **k):
            return reply

        orig = R.agent_task
        R.agent_task = fake
        try:
            return await R._nearby_towns("Leeds", "United Kingdom")
        finally:
            R.agent_task = orig

    async def test_a_clean_list(self):
        got = await self._with_reply({"ok": True, "text": '["Bradford", "Wakefield"]'})
        self.assertEqual(got, ["Bradford", "Wakefield"])

    async def test_junk_is_dropped_and_duplicates_removed(self):
        got = await self._with_reply(
            {"ok": True, "text": '["Bradford", "bradford", 7, null, "", "Wakefield"]'})
        self.assertEqual(got, ["Bradford", "Wakefield"])

    async def test_a_failed_or_garbled_reply_is_an_empty_list(self):
        self.assertEqual(await self._with_reply({"ok": False, "error": "no key"}), [])
        self.assertEqual(await self._with_reply({"ok": True, "text": "sorry, no idea"}), [])

    async def test_never_more_than_the_cap(self):
        names = ", ".join(f'"Town {i}"' for i in range(20))
        got = await self._with_reply({"ok": True, "text": f"[{names}]"})
        self.assertEqual(len(got), R._MAX_TOWNS)


if __name__ == "__main__":
    unittest.main()

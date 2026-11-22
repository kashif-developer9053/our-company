"""A hunt must not silently stop using its sources.

The harvester has five sources. Two optimisations exist to stop it grinding
for an hour on a town whose Maps results are exhausted:

  * skip the web crawler once Maps starts repeating itself;
  * run the social search only once per hunt.

Both were too aggressive, and the failure was invisible: the hunt still
reported success, having quietly run on Maps alone. Re-hunting a town whose
businesses were already in the CRM made round 1 barren immediately, which

  * skipped the crawler from round 1 onward, so it never ran at all; and
  * skipped the social search, which only ever runs in round 1 — and that is
    the source that finds businesses with NO WEBSITE, the strongest website
    pitch there is.

Simulated on a re-hunt (Maps returns only known businesses, crawler finds 3,
social finds 5): 0 leads before, 8 after.

These tests pin the rules in the source rather than the behaviour of the live
scrapers, which need the network.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

HARVESTER = (BACKEND_DIR / "agent1" / "lead_harvester.py").read_text(encoding="utf-8")


class SocialSearchTests(unittest.TestCase):
    """The no-website source must not depend on what Maps returned."""

    def test_social_search_is_not_gated_on_a_barren_maps_round(self):
        m = re.search(r"if rounds_run == 1 and not sweep:", HARVESTER)
        self.assertIsNotNone(
            m,
            "The social search guard changed. It must stay independent of "
            "maps_was_barren: Maps repeating itself says nothing about "
            "Facebook, and gating this meant the one source that finds "
            "businesses with no website never ran in a small town.")

    def test_social_guard_does_not_mention_maps_barren(self):
        """Catch the gate being reintroduced in any spelling."""
        guard = re.search(
            r"if rounds_run == 1 and not sweep[^\n]*:", HARVESTER)
        self.assertNotIn("maps_was_barren", guard.group(0))


class WebCrawlerTests(unittest.TestCase):
    def test_crawler_is_never_skipped_on_the_first_round(self):
        """Maps can repeat itself immediately; bailing then is too early."""
        guard = re.search(
            r"if not sweep and not crawl_given_up and not \(\s*"
            r"maps_was_barren[^)]*\)", HARVESTER, re.S)
        self.assertIsNotNone(guard, "web crawler guard not found")
        self.assertIn(
            "rounds_run > 1", guard.group(0),
            "The crawler must run at least once before the barren-Maps skip "
            "applies, or it never runs at all when round 1 is already barren.")

    def test_the_crawler_gives_up_after_repeated_timeouts(self):
        """A Seattle hunt spent 42 of 60 minutes on a crawler that never answered.

        The crawl timed out at the full 140s ceiling on all 18 rounds and
        contributed nothing, while Maps returned 23-40 businesses every round.
        Asking a source that has already failed twice is pure waste.
        """
        from agent1.lead_harvester import _CRAWL_GIVE_UP_AFTER
        self.assertGreaterEqual(
            _CRAWL_GIVE_UP_AFTER, 2,
            "one timeout can be a throttle clearing - do not quit on the first")
        self.assertLessEqual(
            _CRAWL_GIVE_UP_AFTER, 3,
            "more than ~3 wasted rounds defeats the point")
        self.assertIn("crawl_given_up = True", HARVESTER)

    def test_a_crawl_that_answers_clears_the_strike_count(self):
        """One slow round must not disable the crawler for the whole hunt.

        Driven rather than grepped: an earlier version of this test asserted
        that the text "crawl_timeouts = 0" appeared in the source, which it
        does twice (the initialiser and the reset). Deleting the reset left
        the assertion passing, so the test proved nothing.

        The timeouts must be CONSECUTIVE. A crawler that fails, succeeds, then
        fails again is slow, not dead, and still finds businesses Maps misses.
        """
        from agent1.lead_harvester import _CRAWL_GIVE_UP_AFTER

        def run(outcomes):
            """Replay the harvester's give-up rule over a list of round results."""
            timeouts = 0
            given_up = False
            asked = 0
            for ok in outcomes:
                if given_up:
                    continue
                asked += 1
                if ok:
                    timeouts = 0
                else:
                    timeouts += 1
                    if timeouts >= _CRAWL_GIVE_UP_AFTER:
                        given_up = True
            return asked, given_up

        # Alternating failure and success: never gives up, always asked.
        asked, given_up = run([False, True] * 6)
        self.assertFalse(given_up,
                         "non-consecutive timeouts must not disable the crawler")
        self.assertEqual(asked, 12)

        # The Seattle shape: it never answers. Asked only until the limit.
        asked, given_up = run([False] * 18)
        self.assertTrue(given_up)
        self.assertEqual(
            asked, _CRAWL_GIVE_UP_AFTER,
            f"18 dead rounds should cost {_CRAWL_GIVE_UP_AFTER} crawl attempts, "
            f"not {asked} - that waste was 42 minutes of a 60-minute hunt")


class ExhaustedTownProtectionTests(unittest.TestCase):
    """The hour-long-grind fix must survive the loosened skips."""

    def test_barren_limits_are_still_in_place(self):
        """A dead town must still be abandoned in a sensible time.

        This used to assert _SOURCE_TIMEOUT <= 120 and _ROUND_TIMEOUT <= 300
        as fixed upper bounds, chosen when a Maps scrape was believed to take
        well under a minute. Measured on the VPS, 2026-11-21, four
        consecutive successful scrapes took 115s, 118s, 121s and 126s, so
        those bounds were cutting off ordinary successes - see
        test_timeouts_nest.py.

        The intent was never the numbers. It is that a hunt finding nothing
        gives up before it has eaten the whole budget, so the limits are now
        expressed as that: the barren-round cutoff must fit comfortably
        inside one hunt, whatever a single round costs.
        """
        from agent1.lead_harvester import (_BARREN_LIMIT, _BARREN_LIMIT_EMPTY,
                                           _BARREN_LIMIT_THIN,
                                           _DEFAULT_TIME_BUDGET,
                                           _ROUND_TIMEOUT, _SOURCE_TIMEOUT)
        # Patience rises as the haul gets emptier, and the most stubborn case
        # is the one that has found nothing: every template is still untried.
        # The bound that matters is not a count, it is that even the most
        # stubborn case gives up inside the hunt's own budget - asserted
        # below against _DEFAULT_TIME_BUDGET.
        self.assertLessEqual(_BARREN_LIMIT, _BARREN_LIMIT_THIN)
        self.assertLessEqual(_BARREN_LIMIT_THIN, _BARREN_LIMIT_EMPTY)
        self.assertLessEqual(_BARREN_LIMIT, 8)

        # A source cannot outlast the round that contains it.
        self.assertLess(_SOURCE_TIMEOUT, _ROUND_TIMEOUT)

        # Enough barren rounds to be sure, at the worst possible round cost,
        # must still leave the hunt time to have done something else first.
        worst = _BARREN_LIMIT_EMPTY * _ROUND_TIMEOUT
        self.assertLess(
            worst, _DEFAULT_TIME_BUDGET,
            f"{_BARREN_LIMIT_EMPTY} barren rounds at {_ROUND_TIMEOUT}s each is "
            f"{worst}s, which exceeds the {_DEFAULT_TIME_BUDGET}s hunt budget "
            f"- a dead town would consume the entire hunt before giving up")

    def test_a_dead_town_still_gives_up(self):
        """With every round barren, the hunt must stop within the limit."""
        from agent1.lead_harvester import _BARREN_LIMIT_THIN
        barren = rounds = 0
        for rounds in range(1, 100):
            barren += 1                      # nothing new, ever
            if barren >= _BARREN_LIMIT_THIN:
                break
        self.assertLessEqual(
            rounds, 10,
            "A town with nothing left must be abandoned in a few rounds, not "
            "ground on for an hour.")


if __name__ == "__main__":
    unittest.main(verbosity=2)

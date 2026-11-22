"""Browser work must run even under `uvicorn --reload` on Windows.

Found 2026-11-22: --reload puts the app on the Selector event loop on
Windows, which cannot start subprocesses, so Playwright's Chromium launch
raised a bare NotImplementedError. A UI hunt ran 12 rounds in under a minute
and examined 0 businesses, while the same scrape from a plain script returned
20. shared.browser_loop moves the work to a Proactor loop when needed.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.browser_loop import run_browser_job  # noqa: E402


async def _spawn_child() -> int:
    """What Playwright does first: start a subprocess."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "print('ok')",
        stdout=asyncio.subprocess.PIPE)
    out, _ = await proc.communicate()
    return len(out.strip())


class BrowserLoopTests(unittest.TestCase):

    @unittest.skipUnless(sys.platform == "win32", "Selector-loop limit is Windows-only")
    def test_the_selector_loop_really_cannot_start_a_subprocess(self):
        """Pins the cause, so the guard is not removed as superstition."""
        with self.assertRaises(NotImplementedError):
            asyncio.run(_spawn_child(), loop_factory=asyncio.SelectorEventLoop)

    @unittest.skipUnless(sys.platform == "win32", "Selector-loop limit is Windows-only")
    def test_browser_jobs_run_under_the_reload_loop(self):
        got = asyncio.run(run_browser_job(_spawn_child),
                          loop_factory=asyncio.SelectorEventLoop)
        self.assertEqual(got, 2)

    def test_browser_jobs_run_on_the_default_loop_unchanged(self):
        self.assertEqual(asyncio.run(run_browser_job(_spawn_child)), 2)

    def test_both_browser_launches_go_through_the_guard(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in (("agent1", "scraper.py"), ("agent1", "website_miner.py")):
            with open(os.path.join(root, *rel), encoding="utf-8") as fh:
                self.assertIn("run_browser_job", fh.read(), "/".join(rel))


if __name__ == "__main__":
    unittest.main(verbosity=2)

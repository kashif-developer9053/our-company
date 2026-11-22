"""Run browser work on an event loop that can actually start a browser.

Playwright launches Chromium as a subprocess. On Windows only the Proactor
event loop supports subprocesses; under the Selector loop the launch raises a
bare NotImplementedError, which the scraper reports as "Scraping error: " with
an empty message - in 0.3 seconds.

`uvicorn --reload` (and `--workers`) deliberately run the app on the Selector
loop on Windows. So a backend started the documented local way could not
scrape at all: a hunt for interior designers in Morocco ran 12 rounds in under
a minute and examined 0 businesses, while the identical scrape from a plain
script returned 20 in 86 seconds. The server runs Linux and never hit this,
which is why it only ever appeared on the developer machine.

When the running loop cannot start subprocesses, the browser work is moved to
a worker thread with its own Proactor loop. Everywhere else - Linux, or a
Windows process already on Proactor - it runs exactly as before.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any, Awaitable, Callable


def _needs_own_loop() -> bool:
    if sys.platform != "win32":
        return False
    loop = asyncio.get_running_loop()
    return not isinstance(loop, getattr(asyncio, "ProactorEventLoop", ()))


def _run_on_proactor(make: Callable[[], Awaitable[Any]]) -> Any:
    loop = asyncio.ProactorEventLoop()  # type: ignore[attr-defined]
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(make())
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


async def run_browser_job(fn: Callable[..., Awaitable[Any]], *args, **kwargs) -> Any:
    """Await fn(*args, **kwargs) on a loop able to launch a browser."""
    if not _needs_own_loop():
        return await fn(*args, **kwargs)
    # The coroutine is created inside the worker thread, on its own loop.
    # Cancelling the caller (a harvester timeout, the Stop button) stops
    # waiting for it; the thread then finishes within the scraper's own
    # bounded timeouts and closes its browser in its finally block.
    return await asyncio.to_thread(_run_on_proactor, lambda: fn(*args, **kwargs))

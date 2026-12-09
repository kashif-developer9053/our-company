"""Find Instagram pages for leads collected before hunts kept them.

Opens each lead's own homepage once (the same single request the site audit
makes) and saves any Instagram profile it links to. Newest leads first, and
optionally Turkish leads only. Runs in the background; the desk polls the
status. Every lead is marked checked, so a second run moves on to new ones.
"""

from __future__ import annotations

import asyncio
import ssl
from datetime import datetime, timezone

import httpx

from agent1.social_links import instagram_links
from shared.database import get_db
from shared.logger import get_logger

from .whatsapp import instagram_handle, serialize

log = get_logger("agent3.instagram_finder")

_UA = "Mozilla/5.0 (compatible; AI-Agency-SiteAudit/1.0)"
_TIMEOUT = 12
_CONCURRENCY = 6
_MAX_BYTES = 1_500_000
MAX_LIMIT = 1000

SCOPES = ("turkey", "all")

_TURKEY = {"$or": [{"phone": {"$regex": r"^\s*(\+|00)\s*90"}},
                   {"country": {"$regex": r"^\s*(turkey|t(ü|u)rkiye)\s*$", "$options": "i"}}]}

JOB: dict = {"running": False, "scope": "", "total": 0, "checked": 0, "found": 0,
             "failed": 0, "started_at": "", "finished_at": "", "message": ""}
_task: asyncio.Task | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _leads():
    return get_db()["leads"]


def candidates(scope: str, limit: int) -> list[dict]:
    """Leads on the desk with a website, no Instagram yet, never checked."""
    query: dict = {"website": {"$nin": ["", None]},
                   "phone": {"$nin": ["", None]},
                   "instagram_check": {"$exists": False},
                   "status": {"$nin": ["rejected", "undeliverable"]},
                   "do_not_email": {"$ne": True}}
    if scope == "turkey":
        query.update(_TURKEY)
    out: list[dict] = []
    rows = (_leads().find(query, {"_id": 0, "id": 1, "website": 1, "phone": 1,
                                  "social_url": 1, "social_profiles": 1, "country": 1})
            .sort("created_at", -1))
    for lead in rows:
        if instagram_handle(lead):
            continue
        if not serialize(lead)["usable"]:   # only leads the desk can show
            continue
        out.append(lead)
        if len(out) >= limit:
            break
    return out


def save(lead_id: str, links: list[str], error: str) -> None:
    updates: dict = {"instagram_check": {"at": _now(), "found": len(links),
                                         "error": error[:120]}}
    if links:
        updates["social_profiles.instagram"] = links
    _leads().update_one({"id": lead_id}, {"$set": updates})


async def fetch_links(client: httpx.AsyncClient, website: str) -> tuple[list[str], str]:
    """Instagram links on one homepage. Never raises: returns (links, error)."""
    url = website if "://" in website else f"https://{website}"
    error = ""
    for attempt in (url, "http://" + url[len("https://"):] if url.startswith("https://") else ""):
        if not attempt:
            continue
        try:
            r = await client.get(attempt)
        except Exception as exc:  # noqa: BLE001 - a dead site is just "not found"
            error = type(exc).__name__
            continue
        if r.status_code >= 400:
            return [], f"HTTP {r.status_code}"
        return instagram_links(r.text[:_MAX_BYTES]), ""
    return [], error


async def run(scope: str, limit: int, client: httpx.AsyncClient | None = None) -> dict:
    JOB.update(running=True, scope=scope, total=0, checked=0, found=0, failed=0,
               started_at=_now(), finished_at="", message="Choosing leads…")
    owns = client is None
    try:
        leads = await asyncio.to_thread(candidates, scope, limit)
        JOB.update(total=len(leads), message=f"Checking {len(leads)} websites…")
        if owns:
            client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True,
                                       headers={"user-agent": _UA},
                                       verify=ssl.create_default_context())
        sem = asyncio.Semaphore(_CONCURRENCY)

        async def one(lead: dict) -> None:
            async with sem:
                links, error = await fetch_links(client, lead["website"])
            try:
                await asyncio.to_thread(save, lead["id"], links, error)
            except Exception as exc:  # noqa: BLE001 - one bad write must not stop the rest
                log.warning("Could not save Instagram check for %s: %s", lead["id"], exc)
            JOB["checked"] += 1
            if links:
                JOB["found"] += 1
            elif error:
                JOB["failed"] += 1

        await asyncio.gather(*(one(l) for l in leads))
        JOB["message"] = (f"Done. Checked {JOB['checked']} websites and found "
                          f"{JOB['found']} Instagram pages.")
        if not leads:
            JOB["message"] = ("Nothing left to check: every lead with a website "
                              "here has been checked already.")
    except Exception as exc:  # noqa: BLE001
        log.error("Instagram finder failed: %s", exc)
        JOB["message"] = f"Stopped: {type(exc).__name__}. Try again."
    finally:
        if owns and client is not None:
            await client.aclose()
        JOB.update(running=False, finished_at=_now())
    return dict(JOB)


def claim(scope: str, limit: int) -> tuple[bool, str, int]:
    """Reserve the single run slot. (False, …) if a run is already going.

    The caller starts `run(scope, limit)` as a task and hands it to keep().
    """
    if JOB["running"]:
        return False, scope, limit
    scope = scope if scope in SCOPES else "turkey"
    limit = max(1, min(int(limit or 200), MAX_LIMIT))
    JOB.update(running=True, scope=scope, total=0, checked=0, found=0, failed=0,
               message="Starting…")   # before the task gets its first turn
    return True, scope, limit


def keep(task: asyncio.Task) -> None:
    """Hold a reference so the running task is not garbage-collected."""
    global _task
    _task = task


def status() -> dict:
    return dict(JOB)

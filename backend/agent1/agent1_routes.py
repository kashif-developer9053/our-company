"""Agent 1 (Researcher) — real Claude-backed niche finding + approval checkpoint.

IMPORTANT PHASE-3 BOUNDARY: approving a niche only RECORDS the decision. It does
NOT trigger any scraping or lead generation — that is Phase 4.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from shared.ai_context import agent_chat, agent_task
from shared.database import get_db
from shared.logger import get_logger
from shared.safe_wrapper import safe_endpoint
from supervisor.supervisor_routes import review_niches

from .collection_modes import describe as describe_mode
from .collection_modes import resolve as resolve_mode
from .niche_model import NicheRequest, parse_niches, parse_result, serialize

log = get_logger("agent1")


def _evidence_block() -> str:
    """What our own outreach already proved, fed into the niche prompt.

    Without this the model keeps re-suggesting niches we have already worked
    and rejected: it has no memory of the 45 emails to schools that produced
    one reply, or the solicitors whose leads were discarded 75% of the time.
    Our own results outrank any general reasoning about a market.
    """
    try:
        from .niche_performance import briefing
        text = briefing()
    except Exception as exc:  # noqa: BLE001 - never block niche generation
        log.warning("Could not build niche evidence (isolated): %s", exc)
        return ""
    if not text:
        return ""
    return ("EVIDENCE FROM OUR OWN OUTREACH — this outranks general market "
            "reasoning, because it is what actually happened to us:\n"
            f"{text}\n\n")
router = APIRouter(prefix="/agent1", tags=["agent1"])

SYSTEM = (
    "You are a market research specialist for a small digital agency that sells web development, "
    "CRM and ERP development services. Given an industry and country/region, identify 3 to 4 "
    "genuinely underserved, non-obvious niche opportunities \u2014 avoid generic suggestions like "
    "'dentists need websites'. Instead reason about specific, less-competitive angles: a particular "
    "sub-vertical, an operational pain point competitors miss, or an audience segment other agencies "
    "overlook. For each niche explain briefly WHY it's an opportunity, in plain language a business "
    "owner would understand.\n\n"
    "CRITICAL \u2014 a niche is a TYPE OF BUSINESS WE WOULD SELL TO, and it is used verbatim as a "
    "Google Maps search query. It must name businesses that BUY software, never businesses that "
    "SELL it, and never a solution description.\n"
    "  GOOD: 'dental clinics', 'textile mills', 'immigration solicitors', 'private "
    "physiotherapy clinics', 'wholesale pharmacy distributors'\n"
    "  BAD:  'ERP for small manufacturers', 'CRM solutions for clinics', 'custom software for "
    "retailers', 'digital transformation consultants'\n"
    "Anything phrased as 'X for Y', or naming ERP/CRM/software/web/IT/apps, is WRONG: searching it "
    "returns our own competitors, and we then cold-email software houses offering to build them "
    "software. Name the industry itself, as its owner would describe their own business.\n"
    "Each niche must be 2 to 4 words, plural, and searchable on a map."
)

CHAT_SYSTEM = (
    "You are Agent 1, the Researcher at a small digital agency. You can discuss your niche research, "
    "your reasoning, and your current task with the CEO. Be concise and friendly. For questions outside "
    "your role (system status, other agents, approvals), politely defer to the Supervisor."
)


def _set_status(status: str, task: str = "") -> None:
    """Update Agent 1's status board entry. `task` is the live one-line progress
    the office UI shows under the character (cleared when not working)."""
    get_db()["agents"].update_one({"id": "agent1"}, {"$set": {"status": status, "task": task}})


def _col():
    return get_db()["niche_suggestions"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_now_iso = _now

# Live hunt state, in memory. A hunt is a single long job whose progress only
# matters while it runs, so it does not need persisting — a restart cancels the
# hunt anyway, and any leads it already stored are safe in the database.
_HUNT_RUNS: dict[str, dict] = {}


# The asyncio task behind each run, so a hunt can be cancelled. Parallel to
# _HUNT_RUNS rather than inside it because that dict is returned to the UI as
# JSON, and a Task is not serialisable.
_HUNT_TASKS: dict[str, "asyncio.Task"] = {}


def _hunt_runs() -> dict[str, dict]:
    # Keep the most recent handful so a page refresh can still find the run.
    if len(_HUNT_RUNS) > 20:
        for key in sorted(_HUNT_RUNS,
                          key=lambda k: _HUNT_RUNS[k].get("started_at", ""))[:10]:
            _HUNT_RUNS.pop(key, None)
            _HUNT_TASKS.pop(key, None)
    return _HUNT_RUNS


class ChatBody(BaseModel):
    message: str
    history: list[dict] = []


@router.post("/find-niches")
@safe_endpoint("agent1")
async def find_niches(body: NicheRequest):
    _set_status("working")
    industry_in = (body.industry or "").strip()
    country_in = (body.country or "").strip()
    city_in = (body.city or "").strip()
    self_select = not industry_in or not country_in  # missing either => self-pick

    if not self_select:
        # ---- Path A: CEO supplied industry + country (unchanged behavior) ----
        where = f"{industry_in} in {city_in + ', ' if city_in else ''}{country_in}"
        prompt = (
            f"Industry/region: {where}.\n"
            f"{_evidence_block()}"
            "Return ONLY a JSON array of 3-4 objects, each exactly "
            '{"niche_name": string, "reasoning": string}. No text outside the JSON.'
        )
        res = await agent_task("agent1", prompt, task_hint=where, max_tokens=900, purpose="niche", activity=f"Generated niches for {where}")
        if not res["ok"]:
            _set_status("error")
            return {"ok": False, "error": res["error"], "error_kind": res.get("error_kind")}
        niches = parse_niches(res["text"])
        industry_used, country_used, selection_reasoning = industry_in, country_in, None
    else:
        # ---- Path B: Agent 1 self-selects the missing industry and/or country ----
        if not industry_in and not country_in:
            constraint = (
                "No specific industry or country was provided. Using your own market research "
                "judgment, choose ONE industry and ONE country/region that represents a genuinely "
                "promising, underserved opportunity for a small digital agency offering web "
                "development and CRM development services. Briefly explain why you chose this "
                "industry and country."
            )
        elif country_in and not industry_in:
            constraint = (
                f"The country/region is fixed as {country_in}. Using your own judgment, choose ONE "
                f"industry within {country_in} that is a genuinely promising, underserved opportunity "
                "for a small digital agency offering web + CRM development. Briefly explain why you "
                "chose that industry."
            )
        else:  # industry_in and not country_in
            constraint = (
                f"The industry is fixed as {industry_in}. Using your own judgment, choose ONE "
                f"country/region where {industry_in} is a genuinely promising, underserved opportunity "
                "for a small digital agency offering web + CRM development. Briefly explain why you "
                "chose that country."
            )
        prompt = (
            f"{constraint}\n\n"
            f"{_evidence_block()}"
            "Then, within that space, identify 3 to 4 non-obvious, underserved niche opportunities, "
            "each with a short explanation of why it's an opportunity.\n"
            "Every niche must name a TYPE OF BUSINESS THAT BUYS software (e.g. 'dental clinics', "
            "'textile mills'), never one that sells it, and never a solution phrase like 'ERP for "
            "manufacturers' \u2014 the niche is used directly as a Google Maps search, so a solution "
            "phrase returns our own competitors.\n"
            "Return ONLY a JSON object exactly: "
            '{"industry": string, "country": string, "selection_reasoning": string, '
            '"niches": [{"niche_name": string, "reasoning": string}, ...]}. No text outside the JSON.'
        )
        res = await agent_task("agent1", prompt, task_hint=constraint, max_tokens=1100, purpose="niche", activity="Self-selected a niche space")
        if not res["ok"]:
            _set_status("error")
            return {"ok": False, "error": res["error"], "error_kind": res.get("error_kind")}
        parsed = parse_result(res["text"])
        niches = parsed["niches"]
        # Respect any value the CEO did provide; fill the rest from Agent 1's pick.
        industry_used = industry_in or parsed["industry"] or "(unspecified)"
        country_used = country_in or parsed["country"] or "(unspecified)"
        selection_reasoning = parsed["selection_reasoning"] or "Agent 1 selected this space using its own judgment."

    if not niches:
        _set_status("idle")
        return {"ok": False, "error": "Agent 1 got a response but couldn't parse niche suggestions. Try again."}

    record = {
        "id": f"niche_{uuid.uuid4().hex[:8]}",
        "industry": industry_used, "country": country_used, "city": city_in,
        "selection_reasoning": selection_reasoning,
        "niches": niches, "status": "awaiting_supervisor_review",
        "supervisor_note": "", "approved_niche": "", "created_at": _now(),
    }
    _col().insert_one(dict(record))

    # Supervisor sanity-check runs automatically BEFORE the CEO sees anything.
    review = await review_niches(niches, industry_used, country_used)
    note = review["note"] if review["ok"] else f"Supervisor review unavailable: {review['error']}"
    _col().update_one({"id": record["id"]}, {"$set": {"supervisor_note": note, "status": "awaiting_ceo_approval"}})

    _set_status("idle")  # Agent 1 waits; the workflow sub-state lives on the record.
    return {"ok": True, "record": serialize(_col().find_one({"id": record["id"]}))}


@router.get("/niches/pending")
@safe_endpoint("agent1")
def pending_niches():
    docs = list(_col().find({"status": "awaiting_ceo_approval"}))
    docs.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    return {"ok": True, "pending": [serialize(d) for d in docs]}


@router.post("/niches/{niche_id}/approve")
@safe_endpoint("agent1")
def approve_niche(niche_id: str, body: dict):
    doc = _col().find_one({"id": niche_id})
    if doc is None:
        raise HTTPException(status_code=404, detail="Niche set not found")
    chosen = body.get("niche_name", "")
    names = [n["niche_name"] for n in doc["niches"]]
    if chosen not in names:
        raise HTTPException(status_code=400, detail="That niche is not part of this set")
    # Record the CEO's decision, then (Phase 4) automatically kick off the
    # background lead-generation pipeline for the approved niche.
    niches = [{**n, "selected": (n["niche_name"] == chosen)} for n in doc["niches"]]
    _col().update_one({"id": niche_id}, {"$set": {"niches": niches, "approved_niche": chosen, "status": "approved"}})
    record = _col().find_one({"id": niche_id})
    from pipeline.pipeline_routes import trigger_pipeline  # local import avoids cycle
    trigger_pipeline(record)
    log.info("CEO approved niche '%s' (set %s) — lead-gen pipeline started", chosen, niche_id)
    return {"ok": True, "approved_niche": chosen, "note": "Niche approved — lead generation has started."}


@router.post("/niches/{niche_id}/reject-all")
@safe_endpoint("agent1")
def reject_all(niche_id: str):
    doc = _col().find_one({"id": niche_id})
    if doc is None:
        raise HTTPException(status_code=404, detail="Niche set not found")
    _col().update_one({"id": niche_id}, {"$set": {"status": "rejected"}})
    _set_status("idle")
    return {"ok": True, "note": "All suggestions rejected. Request a new set when ready."}


@router.post("/chat")
@safe_endpoint("agent1")
async def chat(body: ChatBody):
    # Status is left as-is (frontend sets "in_ceo_office" while chatting).
    latest = list(_col().find({}))
    latest.sort(key=lambda d: d.get("created_at", ""), reverse=True)
    ctx = ""
    if latest:
        d = latest[0]
        ctx = (
            f"Your most recent niche research was for {d['industry']} in {d['country']}. "
            f"Suggestions: {', '.join(n['niche_name'] for n in d['niches'])}. Status: {d['status']}."
        )
    res = await agent_chat("agent1", body.message, body.history, extra_context=f"(Context: {ctx})" if ctx else None)
    if res["ok"]:
        return {"ok": True, "reply": res["text"]}
    return {"ok": False, "error": res["error"], "error_kind": res.get("error_kind")}


class HarvestBody(BaseModel):
    niche: str
    city: str = ""
    country: str = ""
    target: int = 50
    exclude_existing: bool = True   # skip businesses already in the CRM
    # True when the CEO pressed "find more in this niche". The target then
    # counts leads ALREADY held for the niche, so a second run tops the pile up
    # to `target` instead of trying to find `target` more from scratch.
    continue_niche: bool = False
    # What we are selling: website | crm | erp | booking | lms | pos.
    # Anything but "website" changes the qualification test, because a site
    # audit cannot tell you whether a business needs a CRM.
    service: str = "website"
    # How to choose who to search for — see agent1/collection_modes.py.
    #   niche   : the CEO named the business type (the original behaviour)
    #   purpose : the CEO named only what we sell; the hunt walks the business
    #             types that inherently run on it
    #   area    : neither; sweep a town's ordinary trades and let the
    #             diagnosis decide what each one needs
    # Empty falls back to "niche" when a niche was given, "purpose" otherwise,
    # so an older client that does not send the field keeps working.
    mode: str = ""
    # Which contact route this campaign needs: both | email | whatsapp.
    # An email campaign that collects phone-only businesses wastes the hunt,
    # and a WhatsApp campaign that collects landlines fills the desk with
    # numbers nobody can message.
    contact: str = "both"


@router.post("/stop-hunt/{run_id}")
@safe_endpoint("agent1")
def stop_hunt(run_id: str):
    """Call off a running hunt.

    Leads already found are NOT lost: whatever the hunt had qualified before
    the stop is staged as a pending batch, exactly as a finished hunt would.
    Stopping is a decision to take what is there, not to throw it away.
    """
    run = _hunt_runs().get(run_id)
    if not run:
        return {"ok": False, "error": "That hunt is not running — it may have "
                                      "already finished, or the API restarted."}
    if run.get("status") != "running":
        return {"ok": True, "status": run.get("status"),
                "message": "That hunt has already finished."}

    task = _HUNT_TASKS.get(run_id)
    if task is None or task.done():
        run["status"] = "stopped"
        run["message"] = "Hunt stopped."
        return {"ok": True, "status": "stopped", "message": "Hunt stopped."}

    # Mark it before cancelling: _run_hunt's handler reads this to tell a
    # deliberate stop apart from a crash.
    run["stop_requested"] = True
    task.cancel()
    return {"ok": True, "status": "stopping",
            "message": "Stopping the hunt — leads already found will be kept."}


@router.post("/stop-all-hunts")
@safe_endpoint("agent1")
def stop_all_hunts():
    """Call off every running hunt. The panic button."""
    stopped = []
    for rid, run in list(_hunt_runs().items()):
        if run.get("status") != "running":
            continue
        run["stop_requested"] = True
        task = _HUNT_TASKS.get(rid)
        if task is not None and not task.done():
            task.cancel()
        stopped.append(rid)
    return {"ok": True, "stopped": len(stopped), "run_ids": stopped,
            "message": (f"Stopping {len(stopped)} running hunt(s)."
                        if stopped else "No hunts are running.")}


@router.get("/active-hunt")
@safe_endpoint("agent1")
def active_hunt():
    """The hunt currently running, if any.

    A reload loses the run id, which lived only in the page's state — so the
    leads page came back blank while a hunt was still going, and the only
    sign of it was the dashboard's status line. This lets the page find its
    own hunt again and resume following it.

    Returns the most recently started running hunt; hunts are sequential in
    practice, and the newest is the one the CEO just started.
    """
    running = [r for r in _hunt_runs().values() if r.get("status") == "running"]
    if not running:
        return {"ok": True, "running": False}
    run = max(running, key=lambda r: r.get("started_at") or "")
    return {"ok": True, "running": True, **run}


@router.get("/hunt-status/{run_id}")
@safe_endpoint("agent1")
def hunt_status(run_id: str):
    """Progress of a background lead hunt.

    The hunt no longer blocks the request, so this is how the UI follows it.
    """
    run = _hunt_runs().get(run_id)
    if not run:
        # The run store is in memory, so an API restart loses it — and the
        # hunt's asyncio task died with the old process. The UI polling this
        # run_id would otherwise keep asking forever and sit on a spinner, so
        # answer definitively: this hunt is over.
        #
        # `status: "gone"` rather than ok:False, because the page needs to
        # leave its busy state, not show a transient error and keep waiting.
        return {"ok": True, "id": run_id, "status": "gone", "found": 0, "added": 0,
                "complete": False,
                "message": ("That hunt is no longer running — the server "
                            "restarted while it was working. Any leads it had "
                            "already staged are saved; start a new hunt to "
                            "collect more.")}
    return {"ok": True, **run}


@router.get("/services")
@safe_endpoint("agent1")
def services():
    """What we can sell, and which niches buy each one.

    Website work is found by auditing a site. Everything else has to be
    targeted by industry, because no scan reveals that a business is running
    its stock on paper.
    """
    from .service_targets import SERVICES
    return {"ok": True, "services": [
        {"key": k, "label": v["label"], "signal": v["signal"],
         "niches": v["niches"], "pain": v["pain"]}
        for k, v in SERVICES.items()
    ]}


@router.get("/locations")
@safe_endpoint("agent1")
def locations():
    """Cities the hunt form can suggest, with the country each one is in.

    Served once and cached by the form, so typing a city fills the country in
    without a round trip per keystroke. This is what stops "Islamabad, India"
    being possible to type at all.
    """
    from .locations import CITY_COUNTRY, known_cities
    return {"ok": True, "cities": known_cities(),
            "map": {c.title(): v for c, v in CITY_COUNTRY.items()}}


@router.get("/niche-performance")
@safe_endpoint("agent1")
def niche_performance():
    """What our own outreach proved about each niche we have worked.

    Exposed so the verdicts are inspectable rather than just silently shaping
    the next suggestion — if the system stops recommending a niche, the reason
    should be visible.
    """
    from .niche_performance import avoid_list, proven_list, ranked
    return {"ok": True, "ranked": ranked(),
            "proven": proven_list(), "avoid": avoid_list()}


@router.post("/harvest-leads")
@safe_endpoint("agent1")
async def harvest_leads_route(body: HarvestBody):
    """Search continuously until `target` QUALIFIED leads are found.

    Qualified = has a verified (never guessed) contact method AND a website with
    real, evidenced problems. Results are staged as a pending batch for the CEO
    to approve — nothing enters the working CRM automatically.
    """
    import uuid as _uuid

    from crm.leads_routes import add_leads
    from shared import notifications

    from .lead_harvester import harvest_leads

    target = max(1, min(body.target, 200))
    where = ", ".join(x for x in (body.city, body.country) if x) or "your area"
    mode = resolve_mode(body.mode, body.niche, body.service)
    what = describe_mode(mode, body.niche, body.service, where)

    # Purpose and area hunts choose their own niches, so the only thing they
    # genuinely need is somewhere to look.
    if mode != "niche" and not (body.city or body.country):
        return {"ok": False, "error": ("Tell me where to look — a city or a country. "
                                       "This mode picks the business types itself.")}
    if mode == "niche" and not body.niche.strip():
        return {"ok": False, "error": "Name a business type, or switch to another mode."}

    # A city/country pair that cannot be right. The form fills the country in
    # as you type, so this should be unreachable from the UI — it is here for
    # the API, for an older cached page, and for the saved search that pins a
    # mistake in place. Searching "Islamabad, India" does not fail loudly: it
    # quietly returns nothing, and "no leads in Islamabad" is a false
    # conclusion that is expensive to believe.
    if body.city and body.country:
        from .locations import mismatch
        problem = mismatch(body.city, body.country)
        if problem:
            return {"ok": False, "error": problem}

    # "Find more" tops up toward the target rather than restarting from zero.
    already = 0
    if body.continue_niche and mode == "niche":
        nq: dict = {"niche": {"$regex": f"^{re.escape(body.niche)}$", "$options": "i"},
                    "status": {"$ne": "rejected"}}
        if body.city:
            nq["city"] = {"$regex": f"^{re.escape(body.city)}$", "$options": "i"}
        already = await asyncio.to_thread(
            get_db()["leads"].count_documents, nq)
        remaining = target - already
        if remaining <= 0:
            _set_status("idle")
            return {"ok": True, "added": 0, "batch_id": "", "found": 0,
                    "target": target, "already_held": already, "complete": True,
                    "message": (f"You already have {already} leads for '{body.niche}' in {where}, "
                                f"which meets the target of {target}. Raise the target or change "
                                f"niche to collect more."),
                    "next_options": _next_options(body.niche, {"complete": True})}
        target = remaining

    # Don't re-collect businesses we already hold.
    exclude: set[str] = set()
    if body.exclude_existing:
        # Only block re-discovery of leads we actually still hold. Excluding
        # rejected ones too meant 141 businesses could never be found again —
        # including those rejected for "no contact", which is a verdict that
        # changes as soon as the web crawler turns up a published address.
        # Competitors and blocked entries stay excluded: those verdicts are
        # about what the business IS, so re-finding them only wastes rounds.
        # Reading every lead is a SYNCHRONOUS round trip to Atlas, and pymongo
        # blocks the event loop while it runs. Done inline here it froze the
        # whole API the moment the CEO pressed "find leads" — the login page
        # itself stopped loading, which is what "the backend stopped
        # responding" actually was. Hand it to a worker thread instead.
        exclude = await asyncio.to_thread(_existing_lead_keys)

    # A hunt can legitimately run up to an hour, but nginx closes an idle
    # proxied connection after 600s — which is exactly the 504 the CEO was
    # seeing. Worse, the work carried on server-side afterwards, so the hunt
    # succeeded invisibly behind an error page. Run it as a background job and
    # return a run id immediately; the UI polls for progress.
    run_id = f"hunt_{uuid.uuid4().hex[:8]}"
    _hunt_runs()[run_id] = {
        "id": run_id, "status": "running", "niche": body.niche, "where": where,
        "mode": mode, "what": what,
        "target": target, "already_held": already, "found": 0,
        "message": f"Hunting {target} qualified leads: {what}",
        "started_at": _now_iso(),
    }
    # Keep the task handle. Discarding it meant a hunt could not be called
    # off once started: the only way to stop one was restarting the API, which
    # takes the whole app down with it.
    _HUNT_TASKS[run_id] = asyncio.create_task(
        _run_hunt(run_id, body, target, already, where, exclude))
    return {"ok": True, "run_id": run_id, "status": "running", "mode": mode,
            "message": (f"Hunting {target} qualified leads: {what}. "
                        f"This runs in the background and can take several minutes — "
                        f"progress appears below."),
            "already_held": already}



def _existing_lead_keys() -> set[str]:
    """Businesses we already hold, as website hosts or lowercase names.

    Runs in a worker thread (see the caller): it is a full scan of the leads
    collection over a remote connection, and pymongo is synchronous, so on the
    event loop it stalls every other request including authentication.
    """
    keep_out = {"competitor", "blocked", "junk"}
    keys: set[str] = set()
    for d in get_db()["leads"].find(
            {}, {"business_name": 1, "website": 1, "status": 1, "rejection_reason": 1}):
        # Only block re-discovery of leads we actually still hold. Excluding
        # rejected ones too meant 141 businesses could never be found again —
        # including those rejected for "no contact", a verdict that changes as
        # soon as the crawler turns up a published address. Competitors and
        # blocked entries stay out: those verdicts are about what the business
        # IS, so re-finding them only wastes rounds.
        if d.get("status") == "rejected" and d.get("rejection_reason") not in keep_out:
            continue
        site = (d.get("website") or "").strip().lower()
        if site:
            host = site.split("//")[-1].split("/")[0]
            keys.add(host[4:] if host.startswith("www.") else host)
        elif d.get("business_name"):
            keys.add(d["business_name"].strip().lower())
    return keys


# The whole hunt, across every town it moves on to. The first city keeps the
# harvester's own one-hour limit; nearby towns share what is left.
_HUNT_TOTAL_BUDGET = 2 * 60 * 60
# Each nearby town gets this long. Most of what a town has turns up in its
# first few searches; a cleaning-companies hunt found 96 businesses in 33
# rounds, the large majority in the early ones.
_TOWN_BUDGET = 20 * 60
_MAX_TOWNS = 8


async def _nearby_towns(city: str, country: str) -> list[str]:
    """Towns and suburbs near `city`, nearest first. Empty if unknown.

    Never raises: a hunt that cannot find neighbours simply ends as before.
    """
    from .niche_model import _load_json
    where = ", ".join(x for x in (city, country) if x)
    prompt = (
        f"List up to {_MAX_TOWNS} real towns, cities or large suburbs within about "
        f"50 km of {where}, nearest first, each with its own local businesses. "
        f"Same country only. Do not include {city} itself.\n\n"
        'Respond with ONLY a raw JSON array of names, e.g. ["Town A", "Town B"].'
    )
    try:
        res = await agent_task("agent1", prompt, task_hint=f"nearby towns: {where}",
                               max_tokens=300, purpose="task")
        if not res.get("ok"):
            log.warning("Nearby towns for %s unavailable: %s", where, res.get("error"))
            return []
        raw = _load_json(res["text"])
    except Exception as exc:  # noqa: BLE001
        log.warning("Nearby towns for %s failed (isolated): %s", where, exc)
        return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = item.strip() if isinstance(item, str) else ""
        if name and len(name) <= 60 and name.lower() not in {o.lower() for o in out}:
            out.append(name)
    return out[:_MAX_TOWNS]


async def _hunt_across_niches(body: "HarvestBody", target: int, where: str,
                              exclude: set, progress) -> dict:
    """Run the hunt over however many niches the mode calls for.

    A niche hunt searches one; a purpose hunt walks the business types that
    run on what we are selling; an area sweep walks a town's ordinary trades.
    Each niche is a separate harvest, and the walk stops as soon as the target
    is met — so a long list costs nothing when the first niche delivers.

    One niche failing never ends the hunt. A search engine timing out on
    "tuition academies" should not lose the leads already found, which is why
    each round is isolated.
    """
    from .collection_modes import drop_chains, is_small_business, plan
    from .lead_harvester import harvest_leads

    mode = resolve_mode(body.mode, body.niche, body.service)
    niches = plan(mode, body.niche, body.service, target)
    if not niches:
        return {"leads": [], "examined": 0, "rounds": 0, "elapsed_seconds": 0,
                "rejected": {}, "niches_searched": []}

    started = time.monotonic()
    leads: list[dict] = []
    seen = set(exclude)
    examined = rounds = 0
    contact_mismatch = False
    message = ""
    rejected: dict[str, int] = {}
    searched: list[str] = []
    towns_searched: list[str] = []
    too_big = 0
    cancelled = False

    async def walk(town: str, walk_niches: list[str], budget: int | None) -> None:
        """Search every niche in one town, adding what qualifies to `leads`."""
        nonlocal examined, rounds, contact_mismatch, message, too_big, cancelled
        town_started = time.monotonic()
        for i, niche in enumerate(walk_niches, 1):
            if len(leads) >= target or cancelled or contact_mismatch:
                return
            left = None if budget is None else int(budget - (time.monotonic() - town_started))
            if left is not None and left < 60:
                return
            remaining = target - len(leads)
            if mode != "niche" and niche:
                progress(f"[{i}/{len(walk_niches)}] {niche} in {town or body.country} "
                         f"— {len(leads)}/{target} so far")
            kwargs = {} if left is None else {"time_budget": left}
            try:
                res = await harvest_leads(
                    niche, town, body.country, target=remaining,
                    exclude_keys=seen, progress=progress,
                    # A sweep chose no service, so the "website" the UI left in
                    # the field must not bias the diagnosis or the size test.
                    service="" if mode == "area" else body.service,
                    sweep=(mode == "area"),
                    contact=body.contact,
                    **kwargs,
                )
            except asyncio.CancelledError:
                # Reaching here means the cancellation landed on an await OUTSIDE
                # harvest_leads, which now handles its own stop and returns its
                # qualified leads normally. This path therefore loses only the
                # niche in flight, not the ones already walked.
                cancelled = True
                return
            except Exception as exc:  # noqa: BLE001 - one dead niche never ends a sweep
                log.error("Niche '%s' in '%s' failed (isolated): %s", niche, town, exc)
                continue

            # harvest_leads caught the stop itself and returned what it had.
            # Without this the walk would carry on to the next niche, and the CEO
            # would watch a hunt they stopped keep running.
            if res.get("cancelled"):
                cancelled = True
            if res.get("contact_mismatch"):
                contact_mismatch = True
            message = res.get("message") or message

            rounds += res.get("rounds", 0)
            examined += res.get("examined", 0)
            for k, v in (res.get("rejected") or {}).items():
                rejected[k] = rejected.get(k, 0) + v

            fresh = res.get("leads") or []
            if mode == "area":
                # A sweep returns whatever is on the road. The niche modes get
                # their size test from the service definition; this mode has to
                # apply its own or it fills up with branches of chains.
                kept = []
                for lead in fresh:
                    ok, why = is_small_business(lead)
                    if ok:
                        kept.append(lead)
                    else:
                        too_big += 1
                        rejected["too_big_for_sweep"] = rejected.get("too_big_for_sweep", 0) + 1
                fresh = kept

            for lead in fresh:
                key = (lead.get("website") or lead.get("business_name") or "").strip().lower()
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                # A sweep has no niche to stamp; the scraper's own category is
                # what the business actually is, so keep that instead of blank.
                if niche:
                    lead.setdefault("niche", niche)
                elif lead.get("category"):
                    lead.setdefault("niche", str(lead["category"])[:60])
                leads.append(lead)
            if fresh and niche and niche not in searched:
                searched.append(niche)
            if fresh and town and town not in towns_searched:
                towns_searched.append(town)

    await walk(body.city, niches, None)

    # A city running dry is not the end of the hunt. A cleaning-companies
    # hunt asked for 50, searched every phrasing in its city, and stopped
    # with 1 - while the towns around it had never been searched at all.
    # Keep going, town by town, until the target is met, the CEO stops it,
    # or the overall time limit is reached.
    if (body.city and len(leads) < target and not cancelled and not contact_mismatch
            and time.monotonic() - started < _HUNT_TOTAL_BUDGET - 120):
        towns = await _nearby_towns(body.city, body.country)
        towns = [t for t in towns if t.strip().lower() != body.city.strip().lower()]
        if not towns:
            progress(f"{body.city} has run dry and I could not work out which towns "
                     f"are near it - try widening the location.")
        # Niches that already produced leads go first: they are what this
        # area actually has.
        town_niches = searched + [n for n in niches if n not in searched]
        for town in towns:
            if len(leads) >= target or cancelled or contact_mismatch:
                break
            left = _HUNT_TOTAL_BUDGET - (time.monotonic() - started)
            if left < 120:
                progress(f"Time limit reached at {len(leads)}/{target}.")
                break
            progress(f"{len(leads)}/{target} so far - {body.city} has run dry, "
                     f"moving on to {town}")
            await walk(town, town_niches, int(min(_TOWN_BUDGET, left)))

    if mode == "area":
        # Only visible across the whole sweep: the same name in four places is
        # a chain, however small each branch looks on its own.
        leads, dropped = drop_chains(leads)
        if dropped:
            rejected["chain_branches"] = rejected.get("chain_branches", 0) + dropped

    # This used to hard-code the elapsed time to 0, and nothing else set it, so
    # every finished hunt read "0 min" — including one that ran for an hour.
    # "found" and "complete" were never returned, so the run kept the 0 it was
    # created with: a hunt with a lead waiting read "Found 0 qualified leads",
    # and _next_options treated every hunt as having found nothing.
    return {"leads": leads[:target], "examined": examined, "rounds": rounds,
            "found": min(len(leads), target), "complete": len(leads) >= target,
            "elapsed_seconds": int(time.monotonic() - started),
            "rejected": rejected, "niches_searched": searched,
            "towns_searched": towns_searched,
            "mode": mode, "cancelled": cancelled,
            "contact_mismatch": contact_mismatch, "harvest_message": message}


async def _run_hunt(run_id: str, body: "HarvestBody", target: int, already: int,
                    where: str, exclude: set) -> None:
    """The actual hunt, off the request path. Never raises (isolated)."""
    import uuid as _uuid

    from crm.leads_routes import add_leads
    from shared import notifications

    from .lead_harvester import harvest_leads

    runs = _hunt_runs()

    loop = asyncio.get_running_loop()

    # Status-board writes are throttled to this interval (see progress()).
    _BOARD_WRITE_EVERY = 5.0
    _last_board_write = 0.0

    def progress(msg: str) -> None:
        """Report live hunt progress without stalling the whole server.

        This is called from inside the harvester on every round and every
        narration line, and the harvester is awaited — so anything slow here
        runs ON the event loop and blocks every other request in the process.
        A synchronous Atlas write per progress line is what made logging in
        time out with a 504 while a hunt was running.

        The in-memory run state is what the leads page polls, so it is updated
        inline (a dict write, instant). The status-board write to Mongo is for
        the office UI and is allowed to lag, so it is handed to a thread and
        not waited on.
        """
        if run_id in runs:
            runs[run_id]["message"] = msg[:200]
        # THROTTLE. The line above is what the leads page actually reads, and
        # it is a dict write, so the page stays live at full detail. The Mongo
        # write below only feeds the office avatar's caption, which no one
        # reads at 150 updates a hunt.
        #
        # Unthrottled this was ~150 Atlas writes per hunt. None of them blocked
        # the loop (they run in the executor), but during the 2026-11-16 outage
        # each one occupied a pool thread for the full socket timeout, and 150
        # of those exhaust the executor — at which point work that genuinely
        # needs a thread waits behind narration nobody is looking at. One write
        # every few seconds carries the same information at ~20 writes a hunt.
        nonlocal _last_board_write
        now = time.monotonic()
        if now - _last_board_write < _BOARD_WRITE_EVERY:
            return
        _last_board_write = now
        try:
            loop.run_in_executor(None, _set_status, "working", msg[:120])
        except RuntimeError:
            pass  # loop closing — progress narration is not worth an error

    what = describe_mode(body.mode, body.niche, body.service, where)
    _set_status("working", f"Hunting {target} qualified leads: {what}")
    try:
        result = await _hunt_across_niches(
            body, target, where, exclude, progress)
    except asyncio.CancelledError:
        # Both layers below now convert a stop into a normal return carrying
        # their leads, so this is the narrow remaining case: the cancellation
        # landed between them, on an await that holds no leads of its own.
        #
        # It used to be the common case, and it reported "added": 0 for every
        # stopped hunt - which is how a Calgary hunt showing "27/50 qualified"
        # stored nothing at all.
        _set_status("idle")
        runs[run_id] = {**runs.get(run_id, {}), "status": "stopped", "added": 0,
                        "message": ("Hunt stopped. Any leads already staged "
                                    "are safe; nothing was staged from this "
                                    "run."),
                        "finished_at": _now_iso()}
        log.info("Hunt %s cancelled by the CEO (between stages)", run_id)
        return
    except Exception as exc:  # noqa: BLE001
        _set_status("error", f"Lead hunt failed: {exc}")
        log.error("Harvest failed (isolated): %s", exc)
        runs[run_id] = {**runs.get(run_id, {}), "status": "error",
                        "message": f"Lead hunt failed: {exc}", "finished_at": _now_iso()}
        return

    stopped = bool(result.get("cancelled") or runs.get(run_id, {}).get("stop_requested"))

    leads = result["leads"]
    if not leads:
        _set_status("idle")
        runs[run_id] = {**runs.get(run_id, {}),
                        "status": "stopped" if stopped else "done", "added": 0,
                        "batch_id": "", **result, "finished_at": _now_iso(),
                        # The harvester's own summary says WHY nothing
                        # qualified; the last progress line only says what
                        # it was doing when it finished.
                        "message": ("Hunt stopped — nothing had qualified yet."
                                    if stopped else
                                    result.get("harvest_message")
                                    or runs.get(run_id, {}).get("message", "")),
                        "next_options": _next_options(body.niche, result)}
        return

    # Stage as a pending batch awaiting CEO approval.
    batch_id = f"harvest_{_uuid.uuid4().hex[:8]}"
    for lead in leads:
        lead["status"] = "pending_approval"
        lead["batch_id"] = batch_id
    # add_leads does a dedupe find_one plus an insert_one PER LEAD. For an
    # 80-lead hunt that is 160 synchronous Atlas round trips, and on the event
    # loop every one of them freezes the API. The hunt already runs in the
    # background; this keeps its database work off the loop too.
    stored = await asyncio.to_thread(
        add_leads, leads, "agent1_harvest", f"Harvested by Agent 1 ({what})")

    notifications.notify(
        "approval",
        f"{stored['added']} qualified leads ready for review",
        f"Agent 1 examined {result['examined']} businesses across {result['rounds']} searches: "
        f"{what}. Every lead has a verified contact and a stated reason we can sell to them.",
        agent_id="agent1", action="leads_pending", ref_id=batch_id,
    )
    _set_status("idle")
    runs[run_id] = {**runs.get(run_id, {}),
                    "status": "stopped" if stopped else "done",
                    # Without this the last progress line survives, so a
                    # stopped hunt still reads "still searching...".
                    "message": (f"Hunt stopped — keeping the {stored['added']} "
                                f"leads found so far." if stopped else
                                f"{stored['added']} leads ready for review."),
                    "batch_id": batch_id, **stored, **result,
                    "already_held": already,
                    "niche_total": already + len(leads),
                    "finished_at": _now_iso(),
                    "next_options": _next_options(body.niche, result)}


@router.get("/niche-progress")
@safe_endpoint("agent1")
def niche_progress(niche: str, city: str = "", country: str = ""):
    """How many leads we already hold for a niche, and what has been tried.

    This is what makes "find more in this niche" meaningful: the target is a
    RUNNING TOTAL across every hunt for that niche, not a per-run figure. Before
    this, each hunt started from zero, so a niche that had already given up its
    easy leads looked like it was only ever producing three or four.
    """
    q: dict = {"niche": {"$regex": f"^{re.escape(niche)}$", "$options": "i"}}
    if city:
        q["city"] = {"$regex": f"^{re.escape(city)}$", "$options": "i"}
    col = get_db()["leads"]
    total = col.count_documents(q)
    return {
        "ok": True,
        "niche": niche,
        "city": city,
        "country": country,
        "collected": total,
        "pending_approval": col.count_documents({**q, "status": "pending_approval"}),
        "approved": col.count_documents({**q, "status": {"$in": ["verified", "mailed"]}}),
        "rejected": col.count_documents({**q, "status": "rejected"}),
    }


def _next_options(niche: str, result: dict) -> list[dict]:
    """What Agent 1 offers to do next once a harvest finishes.

    "Find more in this niche" is deliberately FIRST and always present: the
    common case is liking a niche and wanting to keep mining it, and having to
    re-pick a niche to do that was the single most annoying part of the flow.
    """
    exhausted = result.get("rejected", {}).get("exhausted") or (
        result.get("rounds", 0) > 0 and not result.get("complete")
        and result.get("examined", 0) > 0
        and result.get("found", 0) == 0
    )
    options = [
        {"action": "more_same_niche",
         "label": f"Find more in '{niche}'",
         "primary": True,
         "hint": ("I'll keep going on this niche and skip everything already collected."
                  if not exhausted else
                  "I found nothing new last round, so this may return little — "
                  "widening the location usually helps more.")},
        {"action": "widen_location",
         "label": "Widen the location",
         "hint": "Same niche, bigger area — usually the best move when a city runs dry."},
        {"action": "different_niche",
         "label": "Change niche",
         "hint": "Pick a different type of business and start a fresh hunt."},
        {"action": "stop",
         "label": "Stop here",
         "hint": "Review and approve what I've found."},
    ]
    if result.get("contact_mismatch"):
        # Searching again, wider or in another niche, finds more of the same
        # landline-only or email-less businesses. The setting is the problem.
        rej = result.get("rejected") or {}
        options[0]["primary"] = False
        options.insert(0, {
            "action": "contact_both",
            "label": "Hunt again with contact: Either",
            "primary": True,
            "hint": (f"{rej.get('wrong_contact_type', 0)} good prospects were skipped only "
                     f"because of the contact type. 'Either' keeps them with their phone."),
        })
    return options


class GenerateLeadsBody(BaseModel):
    niche: str
    city: str = ""
    country: str = ""
    count: int = 7


@router.post("/generate-leads")
@safe_endpoint("agent1")
async def generate_leads(body: GenerateLeadsBody):
    """Agent 1 researches leads for a niche and writes them DIRECTLY into the CRM
    leads table (deduped), instead of only printing them in chat."""
    from .niche_model import _load_json
    from crm.leads_routes import add_leads

    n = max(1, min(body.count, 25))
    where = ", ".join(x for x in (body.city, body.country) if x) or "the target region"
    prompt = (
        f"Generate {n} realistic potential B2B lead companies for the niche '{body.niche}' in {where}. "
        "These are prospects a digital agency (web + CRM development) could sell to. "
        "Put the primary pain point and any contact-source hint in 'notes'. "
        "Leave website as \"\" if unknown. Do not invent phone numbers or emails.\n\n"
        "CRITICAL OUTPUT RULE: Respond with ONLY a raw JSON array and NOTHING else — no reasoning, "
        "no preamble, no explanation, no markdown fences. Your entire reply must start with '[' and end with ']'. "
        "Each element is an object with exactly these keys: "
        "business_name, niche, city, country, website, notes.\n"
        "Example: [{\"business_name\":\"Acme Corp\",\"niche\":\"" + body.niche + "\",\"city\":\"" + (body.city or "") +
        "\",\"country\":\"" + (body.country or "") + "\",\"website\":\"\",\"notes\":\"pain point here\"}]"
    )
    res = await agent_task("agent1", prompt, task_hint=f"lead research: {body.niche} {where}",
                           max_tokens=2200, purpose="task", activity=f"Researched leads for {body.niche} in {where}")
    if not res["ok"]:
        return {"ok": False, "error": res["error"], "error_kind": res.get("error_kind")}

    raw = _load_json(res["text"])
    rows = raw if isinstance(raw, list) else (raw.get("leads") if isinstance(raw, dict) else None)
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "error": "Agent 1 did not return parseable lead data. Try again or reduce the count.",
                "raw": res["text"][:500]}

    # Normalize + fill niche/city/country defaults from the request.
    prepared = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        prepared.append({
            "business_name": r.get("business_name") or r.get("company_name") or r.get("name") or "",
            "niche": r.get("niche") or body.niche,
            "city": r.get("city") or body.city,
            "country": r.get("country") or body.country,
            "website": r.get("website") or "",
            "notes": r.get("notes") or r.get("primary_pain_point") or "",
            "status": "new",
        })
    # HARD RULE: never store a lead without a documented reason. Audit every
    # candidate's website; drop the ones whose site is already fine (they are not
    # prospects for web/SEO work) and attach the evidence to the rest.
    from .site_auditor import audit_leads
    _set_status("working", f"Auditing {len(prepared)} websites")
    try:
        await audit_leads(prepared)
    except Exception as exc:  # noqa: BLE001 - audit failure must not store blind leads
        _set_status("idle")
        log.error("Lead audit failed (isolated): %s", exc)
        return {"ok": False, "error": f"Could not audit these leads, so none were saved: {exc}"}

    qualified = [l for l in prepared if l.get("site_audit", {}).get("qualified")]
    dropped = len(prepared) - len(qualified)
    # Belt-and-braces: anything still missing a reason is never stored.
    qualified = [l for l in qualified if l.get("collection_reason")]

    if not qualified:
        _set_status("idle")
        return {"ok": True, "added": 0, "skipped": 0, "dropped_no_reason": dropped,
                "note": (f"Checked {len(prepared)} businesses — none qualified. Their websites are "
                         "already in good shape, so there is no problem for us to solve."),
                "niche": body.niche, "city": body.city, "country": body.country}

    result = add_leads(qualified, source="agent1", last_action=f"Researched + audited by Agent 1 ({body.niche})")
    _set_status("idle")
    return {"ok": True, **result, "dropped_no_reason": dropped,
            "niche": body.niche, "city": body.city, "country": body.country}

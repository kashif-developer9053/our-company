"use client";

import { useEffect, useState } from "react";
import * as api from "@/lib/api";
import type { NextOption } from "@/lib/api";

interface Result {
  found: number; target: number; complete: boolean; rounds: number; examined: number;
  elapsed_seconds: number; added: number; message: string; next_options: NextOption[];
  rejected: { no_contact?: number; good_site?: number; guessed_email_only?: number;
              too_big_for_sweep?: number; chain_branches?: number;
              wrong_contact_type?: number; contact_landline?: number;
              contact_no_email?: number };
  // Purpose and area hunts walk several business types; these say which ones
  // actually produced something, so the next hunt can be aimed better.
  nichesSearched: string[];
  // Running totals for the niche, so "find more" reads as progress toward the
  // target rather than each hunt looking like it only found three or four.
  alreadyHeld: number; nicheTotal: number;
}

// Agent 1's lead hunt: keeps searching until it has `target` leads that BOTH
// have a verified (never guessed) contact AND evidenced website problems. When
// it finishes it asks the CEO what to do next.
export default function LeadHunter({ onDone }: { onDone?: () => void }) {
  const [niche, setNiche] = useState("");
  const [city, setCity] = useState("");
  const [country, setCountry] = useState("");
  // City -> country, so typing a city fills the country in. The CEO asked for
  // this after a hunt ran on "Islamabad, India": a pair like that returns
  // nothing and reads as "no market here", which is a costly thing to believe.
  // Suggesting the country as the city is typed removes the mistake instead of
  // reporting it afterwards.
  const [cityMap, setCityMap] = useState<Record<string, string>>({});
  const [cityList, setCityList] = useState<string[]>([]);
  // True while the country shown was filled in by us rather than typed. Only
  // our own suggestion may be overwritten by a later one — once the CEO edits
  // the field by hand it is his, and we leave it alone.
  const [autoCountry, setAutoCountry] = useState(false);
  const [target, setTarget] = useState(50);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  // The niche the last hunt actually ran on, so "find more" continues that
  // one even if the input box has since been edited.
  const [lastNiche, setLastNiche] = useState("");
  const [live, setLive] = useState("");
  // What we are selling. Website work is judged by the site audit; everything
  // else is judged by industry and size, because no scan reveals that a
  // business is tracking stock on paper.
  const [service, setService] = useState("website");
  // How the hunt picks who to search for. "niche" is the original behaviour;
  // the other two exist so finding leads does not depend on the CEO thinking
  // of the right business type every morning.
  const [mode, setMode] = useState<"niche" | "purpose" | "area">("niche");
  // Which contact route this campaign needs. Collecting phone-only businesses
  // for an email campaign wastes the hunt, and collecting landlines for a
  // WhatsApp campaign fills the desk with numbers nobody can message.
  const [contact, setContact] = useState<"both" | "email" | "whatsapp">("both");
  const [services, setServices] = useState<api.ServiceTarget[]>([]);
  // The hunt currently running, so it can be called off. Before this the
  // only way to stop a hunt was restarting the API.
  const [runId, setRunId] = useState<string | null>(null);
  const [stopping, setStopping] = useState(false);
  // Set only when the page rejoined a hunt it did not start, so the busy box
  // can say what is being hunted — the form fields are empty after a reload.
  const [resumed, setResumed] = useState<string>("");
  useEffect(() => {
    api.getServices().then((r) => setServices(r.services ?? [])).catch(() => {});
    // Fetched once, then held in memory: the country fills in on every
    // keystroke with no request per character. Failing is harmless — both
    // fields stay plain text boxes and the backend still refuses a pair it
    // knows is wrong.
    api.getLocations()
      .then((r) => { setCityMap(r.map ?? {}); setCityList(r.cities ?? []); })
      .catch(() => {});
  }, []);
  const chosen = services.find((s) => s.key === service);

  // Typing a city fills the country in. Matching is case- and
  // spacing-insensitive, so "  lahore" works as well as "Lahore".
  const onCityChange = (value: string) => {
    setCity(value);
    const key = value.trim().toLowerCase().replace(/\s+/g, " ");
    const hit = Object.keys(cityMap).find((c) => c.toLowerCase() === key);
    const found = hit ? cityMap[hit] : "";
    // Fill an empty country, or replace one WE filled in. A country the CEO
    // typed himself is never overwritten: he may be hunting an area this
    // small gazetteer has never heard of, and silently "correcting" him would
    // send the hunt somewhere he did not ask for.
    if (found && (!country.trim() || autoCountry)) {
      setCountry(found);
      setAutoCountry(true);
    }
  };

  // A pair the gazetteer says cannot be right. Shown as a warning under the
  // form; the backend refuses it outright, so this is the early, friendlier
  // half of the same check.
  const cityKey = city.trim().toLowerCase().replace(/\s+/g, " ");
  const cityHit = Object.keys(cityMap).find((c) => c.toLowerCase() === cityKey);
  const trueCountry = cityHit ? cityMap[cityHit] : "";
  const countryMismatch = Boolean(
    trueCountry && country.trim() &&
    trueCountry.toLowerCase() !== country.trim().toLowerCase());

  // Agent 1 publishes its progress to the status board while hunting; poll it
  // so a multi-round hunt shows what it is doing instead of a bare spinner.
  useEffect(() => {
    if (!busy) { setLive(""); return; }
    let on = true;
    const t = setInterval(async () => {
      try {
        const agents = await api.getAgents();
        const a1 = agents.find((a) => a.id === "agent1");
        if (on && a1?.task) setLive(a1.task);
      } catch { /* status board unavailable — keep the spinner */ }
    }, 3000);
    return () => { on = false; clearInterval(t); };
  }, [busy]);

  const run = async (opts?: { niche?: string; city?: string; country?: string; continueNiche?: boolean;
                              contact?: "both" | "email" | "whatsapp" }) => {
    const n = (opts?.niche ?? niche).trim();
    // Only a niche hunt needs a niche. The other two modes need a place,
    // because they choose the business types themselves.
    if (busy) return;
    if (mode === "niche" && !n) return;
    if (mode !== "niche" && !city.trim() && !country.trim()) {
      setErr("Tell me where to look — a city or a country.");
      return;
    }
    // Keep the previous result on screen while hunting. Clearing it here
    // removed the "find more in this niche" button the moment it was
    // pressed, and an empty hunt then left nothing to click at all.
    setBusy(true); setErr(null);
    try {
      const r = await api.harvestLeads({
        niche: n,
        city: opts?.city ?? city.trim(),
        country: opts?.country ?? country.trim(),
        target,
        continue_niche: opts?.continueNiche ?? false,
        service,
        mode,
        // setContact has not applied yet when "Hunt again with Either" runs.
        contact: opts?.contact ?? contact,
      });
      if (!r.ok) { setErr(r.error || "Hunt failed."); return; }
      setLastNiche(n);

      // The hunt now runs in the background: nginx closes a proxied request
      // after 600s and a hunt can run far longer, which was the 504. Poll
      // until it finishes instead of holding the connection open.
      if (r.run_id) {
        setRunId(r.run_id);
        try { await pollHunt(r.run_id, n); }
        finally { setRunId(null); setStopping(false); }
        return;
      }
      setResult({
        found: r.found ?? 0, target: r.target ?? target, complete: !!r.complete,
        rounds: r.rounds ?? 0, examined: r.examined ?? 0, elapsed_seconds: r.elapsed_seconds ?? 0,
        added: r.added ?? 0, message: r.message ?? "", next_options: r.next_options ?? [],
        rejected: r.rejected ?? {},
        alreadyHeld: r.already_held ?? 0,
        nicheTotal: r.niche_total ?? (r.added ?? 0),
        nichesSearched: [],
      });
      onDone?.();
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); }
  };

  const stop = async () => {
    if (!runId || stopping) return;
    setStopping(true);
    try {
      const r = await api.stopHunt(runId);
      if (!r.ok) setErr(r.error || "Could not stop the hunt.");
      else setLive(r.message || "Stopping…");
    } catch (e) { setErr((e as Error).message); setStopping(false); }
  };

  const pollHunt = async (runId: string, n: string) => {
    // A blip should not kill the hunt view, but it must not spin forever
    // either. This loop used to `continue` on every failure with no limit, so
    // if the API restarted or the network dropped, the page sat on "Hunting…"
    // for good with no error and no way back — the stuck spinner.
    let failures = 0;
    const MAX_FAILURES = 5;                   // ~20s of silence at 4s a poll
    for (;;) {
      await new Promise((r) => setTimeout(r, 4000));
      let st;
      try {
        st = await api.getHuntStatus(runId);
        failures = 0;                         // a good answer clears the streak
      } catch {
        if (++failures >= MAX_FAILURES) {
          setErr("Lost contact with the server while hunting. The hunt may "
                 + "still be running — reload the page to pick it back up.");
          return;
        }
        continue;
      }
      if (!st.ok) { setErr(st.error || "Lost track of that hunt."); return; }
      if (st.message) setLive(st.message);
      if (st.status === "running") continue;
      if (st.status === "error") { setErr(st.error || st.message || "Hunt failed."); return; }
      // The API restarted mid-hunt, so the run — and its background task — are
      // gone. Falling through to setResult would report "0 leads found", which
      // is not what happened; say so plainly and release the spinner.
      if (st.status === "gone") { setErr(st.message || "That hunt is no longer running."); return; }

      setResult({
        found: st.found ?? 0, target: st.target ?? target, complete: !!st.complete,
        rounds: st.rounds ?? 0, examined: st.examined ?? 0,
        elapsed_seconds: st.elapsed_seconds ?? 0, added: st.added ?? 0,
        message: st.message ?? "", next_options: st.next_options ?? [],
        rejected: st.rejected ?? {},
        alreadyHeld: st.already_held ?? 0,
        nicheTotal: st.niche_total ?? (st.added ?? 0),
        nichesSearched: st.niches_searched ?? [],
      });
      onDone?.();
      return;
    }
  };

  // Rejoin a hunt that is already running. Everything the page knew about it
  // — the run id, the spinner, the progress line — lived in state that a
  // reload throws away, so the leads page came back looking idle while Agent
  // 1 was still working. Only the dashboard, which reads the shared status
  // board, showed any sign of it. Ask the backend what is running and pick
  // the hunt back up, including its stop button.
  useEffect(() => {
    let on = true;
    (async () => {
      try {
        const a = await api.getActiveHunt();
        if (!on) return;
        if (!a.ok || !a.running || !a.id) {
          // No run to rejoin. The status board can still say Agent 1 is
          // working — it lives in the database while the run store lives in
          // memory, so an API restart leaves the board stale. Say so plainly
          // instead of showing a spinner that will never finish.
          try {
            const agents = await api.getAgents();
            const a1 = agents.find((x) => x.id === "agent1");
            if (on && a1?.status === "working") {
              setErr("The status board still shows Agent 1 working, but no hunt "
                     + "is running — the backend restarted mid-hunt. Any leads it "
                     + "had already found are saved. Start a new hunt when ready.");
            }
          } catch { /* board unreachable — nothing useful to say */ }
          return;
        }
        setBusy(true);
        setRunId(a.id);
        if (a.niche) setLastNiche(a.niche);
        if (a.message) setLive(a.message);
        setResumed(a.what || [a.niche, a.where].filter(Boolean).join(" in ") || "a hunt");
        if (a.niche) setNiche(a.niche);
        try { await pollHunt(a.id, a.niche || ""); }
        finally { if (on) { setBusy(false); setRunId(null); setStopping(false); setResumed(""); } }
      } catch { /* nothing running, or the API is down — leave the form idle */ }
    })();
    return () => { on = false; };
    // Deliberately once, on mount: this is recovery, not a subscription.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const choose = (action: string) => {
    if (action === "stop") { setResult(null); return; }
    // Keep mining the same niche, counting toward the same target.
    if (action === "more_same_niche") { run({ niche: lastNiche || niche, continueNiche: true }); return; }
    if (action === "widen_location") { setCity(""); run({ niche: lastNiche || niche, city: "", continueNiche: true }); return; }
    if (action === "different_niche") { setResult(null); setNiche(""); return; }
    if (action === "contact_both") { setContact("both"); run({ niche: lastNiche || niche, continueNiche: true, contact: "both" }); return; }
  };

  return (
    <div className="settings-card">
      <div className="settings-card-head">
        <h2>Agent 1 · Lead hunt</h2>
      </div>
      <p className="pending-sub" style={{ color: "#8a93a6" }}>
        Agent 1 keeps searching until it has the number of leads you ask for. A lead only counts if it has a
        <strong> real contact we actually found</strong> (published email or listed phone — never a guessed
        address) <strong>and</strong> a website with real problems we can fix.
      </p>

      <div className="hunt-service">
        <label className="build-label">How should Agent 1 choose who to search for?</label>
        <div className="hunt-modes">
          {([
            { k: "niche", t: "I know the business type",
              d: "You name it — dentists, furniture makers. Exact control." },
            { k: "purpose", t: "I know what I'm selling",
              d: "Name only the service. Agent 1 walks the business types that run on it." },
            { k: "area", t: "Just find me small businesses",
              d: "Name only a place. Agent 1 asks what is there — every trade, mixed — and works out what each one needs." },
          ] as const).map((m) => (
            <button key={m.k} type="button" disabled={busy}
              className={`hunt-mode ${mode === m.k ? "on" : ""}`}
              onClick={() => setMode(m.k)}>
              <strong>{m.t}</strong>
              <span>{m.d}</span>
            </button>
          ))}
        </div>

        {mode !== "area" && (
          <>
            <label className="build-label">What contact do you need?</label>
        <div className="hunt-contact">
          {([
            { k: "both", t: "Either", d: "Email or phone — collect whatever they publish." },
            { k: "email", t: "Email only", d: "Skip businesses with no address. For mail campaigns." },
            { k: "whatsapp", t: "WhatsApp only", d: "Mobiles only. Landlines are skipped, not collected." },
          ] as const).map((c) => (
            <button key={c.k} type="button" disabled={busy}
              className={`hunt-mode ${contact === c.k ? "on" : ""}`}
              onClick={() => setContact(c.k)}>
              <strong>{c.t}</strong>
              <span>{c.d}</span>
            </button>
          ))}
        </div>

        <label className="build-label">What are you selling?</label>
            <select className="af-input" value={service} disabled={busy}
              onChange={(e) => setService(e.target.value)}>
              {services.map((s) => (
                <option key={s.key} value={s.key}>{s.label}</option>
              ))}
            </select>
          </>
        )}
        {mode === "area" && (
          <p className="hunt-hint">
            No niche and no service: Agent 1 searches the place itself — main bazar,
            commercial area, industrial estate — and takes back whatever mix of trades
            is there, working out what each one needs. A website for the shop with none,
            stock tracking for the manufacturer. Chains, branches and anything too big
            are skipped, so what comes back is owner-run businesses.
          </p>
        )}
        {mode === "purpose" && chosen && chosen.niches.length > 0 && (
          <p className="hunt-hint">
            Agent 1 will search these itself, in order, until it has enough:{" "}
            <strong>{chosen.niches.slice(0, 5).join(", ")}</strong>
            {chosen.niches.length > 5 && ` and ${chosen.niches.length - 5} more`}.
          </p>
        )}
        {mode === "niche" && chosen && chosen.signal !== "site_defect" && (
          <p className="hunt-hint">
            Looks for businesses where <strong>{chosen.pain}</strong> — their website
            is not the test, so a company with a good site still counts. Big chains
            are skipped: they already run this software.
            {chosen.niches.length > 0 && (
              <>
                <br />Try a niche like:{" "}
                {chosen.niches.slice(0, 6).map((n) => (
                  <button key={n} type="button" className="hunt-nichechip"
                    onClick={() => setNiche(n)}>{n}</button>
                ))}
              </>
            )}
          </p>
        )}
      </div>

      <div className="hunt-form">
        {mode === "niche" && (
          <input className="af-input" placeholder="Niche (e.g. dental clinic)" value={niche}
            onChange={(e) => setNiche(e.target.value)} disabled={busy} />
        )}
        <input className="af-input" list="hunt-cities"
          placeholder={mode === "niche" ? "City (optional)" : "City (e.g. Gujranwala)"}
          value={city} onChange={(e) => onCityChange(e.target.value)} disabled={busy} />
        <datalist id="hunt-cities">
          {cityList.map((c) => <option key={c} value={c} />)}
        </datalist>
        <input className="af-input"
          placeholder={mode === "niche" ? "Country (optional)" : "Country"}
          value={country} onChange={(e) => { setCountry(e.target.value); setAutoCountry(false); }}
          disabled={busy} />
        <input className="af-input" type="number" min={1} max={200} style={{ width: 90 }} value={target}
          onChange={(e) => setTarget(Number(e.target.value))} disabled={busy} title="How many qualified leads" />
        <button className="btn-mini primary" onClick={() => run()}
          disabled={busy || countryMismatch
            || (mode === "niche" ? !niche.trim() : !city.trim() && !country.trim())}>
          {busy ? "Hunting…" : `Find ${target} leads`}
        </button>
      </div>

      {countryMismatch && (
        // Blocks the hunt rather than warning and running it anyway. A hunt on
        // the wrong country burns several minutes and comes back empty, and an
        // empty result looks like a verdict on the market rather than a typo.
        <p className="hunt-note" style={{ color: "#f2c14e" }}>
          {city.trim()} is in {trueCountry}, not {country.trim()}.{" "}
          <button className="btn-mini" style={{ marginLeft: 6 }}
            onClick={() => { setCountry(trueCountry); setAutoCountry(true); }}>
            Use {trueCountry}
          </button>
        </p>
      )}

      {busy && (
        <div className="hunt-busy">
          <span className="spinner" />{" "}
          {resumed
            ? `Agent 1 is still hunting: ${resumed}. This carried on while the page was closed.`
            : "Agent 1 is searching, checking contacts and auditing websites. This can take several minutes for large targets."}
          {live && <div className="hunt-live">{live}</div>}
          {runId && (
            <div className="hunt-stoprow">
              <button type="button" className="btn-mini danger"
                      onClick={stop} disabled={stopping}>
                {stopping ? "Stopping…" : "Stop this hunt"}
              </button>
              <span className="muted small">
                Leads already found are kept — stopping does not throw them away.
              </span>
            </div>
          )}
        </div>
      )}

      {err && <div className="team-error" style={{ marginTop: 10 }}>⚠ {err}</div>}

      {result && (
        <div className="hunt-result">
          <div className={`hunt-headline ${result.complete ? "ok" : "partial"}`}>
            {result.complete ? "✅" : "⚠"} Found {result.found} qualified leads this round
            {result.alreadyHeld > 0 && (
              <span className="hunt-running"> · {result.nicheTotal} total for this niche</span>
            )}
          </div>
          <p className="muted small">{result.message}</p>
          {result.nichesSearched.length > 0 && (
            <p className="hunt-hint">
              Found leads in:{" "}
              {result.nichesSearched.map((n) => (
                <button key={n} type="button" className="hunt-nichechip"
                  title="Hunt this business type on its own"
                  onClick={() => { setMode("niche"); setNiche(n); }}>{n}</button>
              ))}
            </p>
          )}
          <div className="hunt-stats">
            <span>{result.examined} businesses examined</span>
            <span>{result.rounds} search rounds</span>
            <span>{result.rejected.no_contact ?? 0} rejected — no verified contact</span>
            <span>{result.rejected.good_site ?? 0} rejected — site already fine</span>
            {!!result.rejected.too_big_for_sweep && (
              <span>{result.rejected.too_big_for_sweep} skipped — too big or too new</span>
            )}
            {!!result.rejected.wrong_contact_type && (
              <span>{result.rejected.wrong_contact_type} skipped — not the contact type you asked for
                {!!result.rejected.contact_landline && ` (${result.rejected.contact_landline} landline only)`}
                {!!result.rejected.contact_no_email && ` (${result.rejected.contact_no_email} no email)`}
              </span>
            )}
            {!!result.rejected.chain_branches && (
              <span>{result.rejected.chain_branches} skipped — branches of chains</span>
            )}
            <span>{Math.round(result.elapsed_seconds / 60)} min</span>
          </div>
          {result.added > 0 && (
            <div className="pending-msg" style={{ marginTop: 10 }}>
              {result.added} leads are waiting for your approval below — nothing is in the CRM yet.
            </div>
          )}

          <div className="hunt-next">
            <div className="build-label">What should Agent 1 do next?</div>
            {result.next_options.map((o) => (
              <button key={o.action}
                className={`hunt-option${o.primary ? " primary-opt" : ""}`}
                onClick={() => choose(o.action)} disabled={busy}>
                <span className="hunt-option-label">{o.label}</span>
                <span className="hunt-option-hint">{o.hint}</span>
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

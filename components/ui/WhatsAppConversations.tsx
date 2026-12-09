"use client";

import { useCallback, useEffect, useState } from "react";
import * as api from "@/lib/api";
import type { WaConversation, WaSentLead } from "@/lib/api";
import { copyAndOpenInstagram, instagramProfileUrl } from "@/lib/instagram";

// Sent messages: every lead we have messaged, titled by its number so it can
// be matched against the chat list in WhatsApp. Click one to see the
// conversation, paste what they replied, and get a suggested answer.
// Nothing is sent from here — the CEO sends in WhatsApp, then marks it sent.

const nice = (s: string) => s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

const when = (iso: string) => {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const today = new Date().toDateString() === d.toDateString();
  return today
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { day: "numeric", month: "short" }) + " " +
      d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
};

const STATUS_BADGE: Record<string, string> = {
  message_sent: "", replied: "", interested: "green", not_interested: "red",
};

export default function WhatsAppConversations(
  { openChat }: { openChat: (number: string, text: string) => void },
) {
  const [leads, setLeads] = useState<WaSentLead[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [search, setSearch] = useState("");
  const [openId, setOpenId] = useState<string | null>(null);
  const [convo, setConvo] = useState<WaConversation | null>(null);
  const [pasted, setPasted] = useState("");
  const [reply, setReply] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const loadList = useCallback(async () => {
    try {
      const r = await api.getWhatsAppSent();
      setLeads(r.leads);
    } catch { /* backend down */ }
    finally { setLoaded(true); }
  }, []);
  useEffect(() => { loadList(); }, [loadList]);

  const show = (c: WaConversation) => {
    setConvo(c);
    setReply(c.suggestion?.reply ?? "");
    if (!c.ok && c.error) setMsg(`⚠ ${c.error}`);
  };

  const open = async (id: string) => {
    if (openId === id) { setOpenId(null); setConvo(null); return; }
    setOpenId(id); setConvo(null); setPasted(""); setReply(""); setMsg(null);
    setBusy("load");
    try { show(await api.getWhatsAppConversation(id)); }
    catch (e) { setMsg(`⚠ ${(e as Error).message}`); }
    finally { setBusy(null); }
  };

  const run = async (what: string, fn: () => Promise<WaConversation>, after?: () => void) => {
    setBusy(what); setMsg(null);
    try {
      const c = await fn();
      show(c);
      if (c.ok) after?.();
      loadList();
    } catch (e) { setMsg(`⚠ ${(e as Error).message}`); }
    finally { setBusy(null); }
  };

  const analyze = (id: string) => {
    if (!pasted.trim()) { setMsg("⚠ Paste the customer's message first."); return; }
    run("analyze", () => api.analyzeWhatsAppReply(id, pasted), () => setPasted(""));
  };

  const copy = async () => {
    try { await navigator.clipboard.writeText(reply); setMsg("✓ Copied. Paste it in the chat."); }
    catch { setMsg("⚠ Could not copy — select the text and copy it by hand."); }
  };

  const markSent = (id: string) => {
    if (!reply.trim()) { setMsg("⚠ There is no reply to mark as sent."); return; }
    run("sent", () => api.markWhatsAppReplySent(id, reply), () => {
      setReply("");
      setMsg("✓ Saved to the conversation.");
    });
  };

  const q = search.trim().toLowerCase();
  const shown = q
    ? leads.filter((l) => (l.number + l.number_display + l.business_name + l.city + (l.instagram || ""))
        .toLowerCase().replace(/[\s+-]/g, "").includes(q.replace(/[\s+-]/g, "")))
    : leads;

  // The analysis belongs to the customer's latest message.
  const lastIn = convo ? [...convo.entries].reverse().find((e) => e.direction === "in") : undefined;

  return (
    <div>
      <div className="wa-filters">
        <input className="af-input" value={search} onChange={(e) => setSearch(e.target.value)}
          placeholder="Search number, @instagram or business…" style={{ minWidth: 240 }} />
        <button className="btn-mini" type="button" onClick={loadList}>Refresh</button>
        <span className="muted small" style={{ marginLeft: "auto" }}>
          {shown.length} chat{shown.length === 1 ? "" : "s"} · latest first
        </span>
      </div>

      {msg && !openId && <div className="pending-msg">{msg}</div>}

      {loaded && shown.length === 0 ? (
        <p className="muted small">
          {q ? "No chat matches that search." :
            "No sent messages yet. When you press ✓ Mark sent on a new lead, it appears here."}
        </p>
      ) : (
        <div className="wa-sentlist">
          {shown.map((l) => (
            <div key={l.id} className={`wa-sentcard${openId === l.id ? " open" : ""}`}>
              <button type="button" className="wa-senthead" onClick={() => open(l.id)}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div className="wa-number">
                    {l.channel === "instagram" && l.instagram ? `📷 @${l.instagram}` : l.number_display}
                  </div>
                  <div className="wa-sentmeta">
                    {l.channel === "instagram" ? `Instagram · ${l.number_display} · ` : ""}
                    {l.business_name}{l.city ? ` · ${l.city}` : ""} · {l.messages} message
                    {l.messages === 1 ? "" : "s"} · {when(l.last_at)}
                  </div>
                  <div className="wa-sentlast">
                    {l.last_direction === "in" ? "Them: " : "You: "}{l.last_text}
                  </div>
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 4, alignItems: "flex-end" }}>
                  <span className={`wa-badge ${STATUS_BADGE[l.status] ?? ""}`}>{nice(l.status)}</span>
                  {l.opted_out && <span className="wa-badge red">Asked not to be contacted</span>}
                  {!l.opted_out && l.last_direction === "in" &&
                    <span className="wa-badge green">Your turn to reply</span>}
                </div>
                <span className="muted">{openId === l.id ? "▲" : "▼"}</span>
              </button>

              {openId === l.id && (
                <div className="wa-convo">
                  {busy === "load" && <p className="muted small">Loading conversation…</p>}
                  {convo && convo.lead.id === l.id && (
                    <>
                      {l.instagram && (
                        <div className="wa-ig">
                          <a href={instagramProfileUrl(l.instagram)} target="_blank" rel="noreferrer">
                            📷 @{l.instagram} on Instagram ↗
                          </a>
                        </div>
                      )}
                      <div className="wa-thread">
                        {convo.entries.length === 0 && (
                          <p className="muted small">No messages recorded yet.</p>
                        )}
                        {convo.entries.map((e) => (
                          <div key={e.id} className={`wa-bubble ${e.direction}`}>
                            {e.text}
                            {e.english && e.english !== e.text && (
                              <span className="en">English: {e.english}</span>
                            )}
                            <span className="when">
                              {e.direction === "out"
                                ? `You · ${when(e.created_at)} · ✓ Sent`
                                : `Customer · ${when(e.created_at)}`}
                            </span>
                          </div>
                        ))}
                      </div>

                      {convo.opted_out && (
                        <div className="draft-flags">
                          ⚠ They asked not to be contacted. Send at most a short thank-you, then stop.
                        </div>
                      )}

                      <div className="draft-edit" style={{ marginTop: 0 }}>
                        <textarea className="af-input" rows={3} value={pasted} maxLength={4000}
                          onChange={(e) => setPasted(e.target.value)}
                          placeholder="Paste the customer's new reply here…" />
                        <div>
                          <button className="btn-mini primary" disabled={busy !== null}
                            onClick={() => analyze(l.id)}>
                            {busy === "analyze" ? "Analyzing…" : "Analyze Reply & Generate Response"}
                          </button>
                        </div>
                      </div>

                      {msg && <div className="pending-msg">{msg}</div>}

                      {lastIn?.analysis && (
                        <dl className="wa-analysis">
                          <dt>Customer said</dt><dd>{lastIn.text}</dd>
                          <dt>Language</dt><dd>{lastIn.language || "—"}</dd>
                          <dt>English</dt><dd>{lastIn.english || "—"}</dd>
                          <dt>Intent</dt><dd>{nice(lastIn.analysis.intent)}</dd>
                          <dt>Sales stage</dt><dd>{nice(lastIn.analysis.stage)}</dd>
                          <dt>Next step</dt><dd>{lastIn.analysis.next_action}</dd>
                        </dl>
                      )}

                      {convo.suggestion && (
                        <div className="wa-suggest">
                          <span className="muted small">Suggested reply — edit it if you like:</span>
                          <textarea className="af-input" rows={3} value={reply}
                            onChange={(e) => setReply(e.target.value)} />
                          {convo.suggestion.reply_english && (
                            <span className="meaning">
                              English: {convo.suggestion.reply_english}
                              {reply.trim() !== convo.suggestion.reply.trim() ? " (before your edit)" : ""}
                            </span>
                          )}
                          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                            <button className="btn-mini" disabled={!reply.trim()} onClick={copy}>Copy</button>
                            {/* Reply where the chat is. */}
                            {l.channel === "instagram" ? (
                              <button className="btn-mini wa-igbtn" disabled={!reply.trim()}
                                onClick={() => setMsg(copyAndOpenInstagram(
                                  l.instagram || "", reply, l.business_name, l.city))}>
                                📷 Send on Instagram
                              </button>
                            ) : (
                              <button className="btn-mini" disabled={!reply.trim()}
                                onClick={() => openChat(l.number, reply)}>💬 Send on WhatsApp</button>
                            )}
                            <button className="btn-mini" disabled={busy !== null}
                              onClick={() => run("regen", () => api.regenerateWhatsAppReply(l.id))}>
                              {busy === "regen" ? "Writing…" : "Regenerate"}
                            </button>
                            <button className="btn-mini primary" disabled={busy !== null || !reply.trim()}
                              onClick={() => markSent(l.id)}>
                              {busy === "sent" ? "Saving…" : "✓ Mark as Sent"}
                            </button>
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

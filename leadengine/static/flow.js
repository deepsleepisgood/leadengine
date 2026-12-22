/* Phases 4-5 in the dashboard.
   - The company side panel (FlowUI.panel): progress steps, the booked call, every email both ways, the next
     draft waiting for approval, handoffs and the automation controls, all for one company in one place.
   - Pipeline: every company in outreach, one row each. Calendar: a week grid of booked calls.
   - Review queue and Handoffs (under More), the urgent banner, and the System pop-over (service health,
     global pause, autopilot switches).
   The dashboard (dashboard.html) owns the nav and the drawer; this file fills its sections and the panel.
   Uses data-fl* attributes so the dashboard's own click handler never fires on these controls. */
(() => {
  "use strict";
  const VIEWS = ["pipeline", "calendar", "review", "handoffs"];
  const FILTERS = [["", "All"], ["needs", "Needs you"], ["waiting", "Waiting on them"], ["booked", "Call booked"],
                   ["unsent", "Not sent yet"], ["closed", "Closed"]];
  const F = { view: null, filter: "", flow: null, inbox: null, today: null, health: null, review: null, handoffs: null,
              calls: null, progress: null, panel: null, week: 0 };
  const q = (s, el = document) => el.querySelector(s);
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const when = iso => { if (!iso) return ""; const d = new Date(iso); return isNaN(d) ? esc(iso) :
    d.toLocaleDateString([], {day: "numeric", month: "short"}) + " " + d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}); };
  const nextAct = a => a && a !== "none" ? a : null;
  const human = s => esc(String(s ?? "").replace(/_/g, " "));
  const pct = x => x == null ? "–" : Math.round(x * 100) + "%";
  const myTz = () => F.calls?.my_tz || undefined;

  async function api(path, opts = {}) {
    if (opts.body && typeof opts.body !== "string") { opts.body = JSON.stringify(opts.body); opts.headers = {"Content-Type": "application/json"}; }
    const r = await fetch(path, opts);
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }
  function toast(msg, err) {
    const t = document.createElement("div"); t.className = "fl-toast" + (err ? " err" : ""); t.textContent = msg;
    document.body.appendChild(t); setTimeout(() => t.remove(), err ? 6000 : 2500);
  }
  async function act(path, body, okMsg, method = "POST") {
    try { const r = await api(path, {method, body: body || {}}); if (okMsg) toast(okMsg); await refresh(true); return r; }
    catch (e) { toast(e.message, true); return null; }
  }

  // --- where a lead is: labels and the 7 progress steps ---------------------------------------------
  const STATE_LABEL = {drafted: "Draft ready", sent: "Emailed", awaiting_reply: "Emailed", follow_up_due: "Follow-up due",
    conversing: "In conversation", interested: "Interested", slots_offered: "Slots offered", slot_nudge_due: "Slots offered",
    reschedule_offered: "Rescheduling", booked: "Call booked", change_pending: "Call change asked", call_held: "Call held",
    no_show: "No-show", handed_to_human: "With you", paused: "Paused", closed_not_interested: "Closed · not interested",
    closed_no_response: "Closed · no response", closed_wrong_person: "Closed · wrong person", closed_cancelled: "Closed · cancelled",
    suppressed: "Do not email"};
  const SCOPE_LABEL = {first_touch: "First touch via the engine", follow_ups: "Follow-ups", slot_nudges: "Slot reminders",
    conversation_replies: "Replies to questions", booked_call_changes: "Booked-call changes"};
  const STEPS = ["Drafted", "Sent", "Replied", "Talking", "Slots offered", "Call booked", "Call held"];
  const STEP_OF = {drafted: 0, sent: 1, awaiting_reply: 1, follow_up_due: 1, conversing: 3, interested: 3, slots_offered: 4,
    slot_nudge_due: 4, reschedule_offered: 4, booked: 5, change_pending: 5, no_show: 5, call_held: 6};
  const isClosed = s => /^closed_|^suppressed$/.test(s || "");
  function stepOf(t) {
    // Progress only moves forward: it shows the furthest step actually reached (a reply in, slots sent,
    // a call booked), so a Resume, a handoff or a re-offer never makes the bar jump back.
    const prev = t.raw?.st?.prev;
    let i = STEP_OF[t.state] ?? STEP_OF[prev] ?? 1;
    const msgs = t.messages || [];
    if (msgs.some(m => m.direction === "in")) i = Math.max(i, 2);
    if (msgs.some(m => m.direction === "out" && /^(slot_offer|slot_nudge)$/.test(m.kind || ""))) i = Math.max(i, 4);
    else if (msgs.filter(m => m.direction === "in").length >= 2) i = Math.max(i, 3);
    const b = t.booking;
    if (b && ["booked", "moved"].includes(b.status)) i = Math.max(i, new Date(b.end_utc) < new Date() && t.state === "call_held" ? 6 : 5);
    if (t.state === "call_held") i = 6;
    return i;
  }
  function stepper(i, flags = {}) {
    return `<ol class="fl-steps${flags.closed ? " closed" : ""}">${STEPS.map((s, n) => `<li class="${n < i ? "done" : n === i ? "now" : ""}">
      <i></i><span>${s}</span></li>`).join("")}</ol>`;
  }

  // --- mount: sections in <main>, urgent banner -----------------------------------------------------
  function mount() {
    const main = q("main"); if (!main) return false;
    const top = document.createElement("div"); top.className = "fl-top"; top.id = "fl-top";
    main.parentNode.insertBefore(top, main);
    const footer = q("#foot");
    for (const v of VIEWS) {
      const sec = document.createElement("section"); sec.id = "fl-v-" + v; sec.hidden = true; sec.className = "fl-view";
      main.insertBefore(sec, footer || null);
    }
    return true;
  }
  function show(v) {
    F.view = VIEWS.includes(v) ? v : null;
    render();
  }

  // --- data ------------------------------------------------------------------------------------------
  async function refresh(force) {
    try {
      const [inbox, today, health, review, handoffs, calls, progress] = await Promise.all([
        api("/api/flow/inbox"), api("/api/flow/today"), api("/api/flow/health"), api("/api/flow/review"),
        api("/api/flow/handoffs"), api("/api/flow/calls?past_days=90"), api("/api/progress")]);
      Object.assign(F, {inbox, today, health, review, handoffs, calls, progress, offline: null});
    } catch (e) { F.offline = e.message; }
    renderUrgent(); renderSystem(); badges();
    if (!force && editing()) return;   // never wipe text the user is typing
    if (F.view) render();
    if (typeof window.renderTop === "function" && !q("#v-top")?.hidden) window.renderTop();
    if (F.panel) loadPanel(F.panel.companyId, F.panel.el, true);
  }
  function editing() {
    const a = document.activeElement;
    if (a && a.closest && (a.closest(".fl-view") || a.closest("#drawer")) && /^(INPUT|TEXTAREA)$/.test(a.tagName)) return true;
    return [...document.querySelectorAll("[data-flsubj], [data-flbody]")].some(x => x.value !== x.defaultValue);
  }
  function badges() {
    const needs = pipelineRows().filter(r => r.bucket === "needs").length;
    const n = {pipeline: needs, calendar: F.calls?.upcoming?.length, review: F.review?.count, handoffs: F.handoffs?.count};
    document.querySelectorAll("#nav [data-v]").forEach(b => { const s = q(".fl-badge", b); if (s) s.textContent = n[b.dataset.v] || ""; });
    const more = q("[data-more] .fl-badge"); if (more) more.textContent = (n.review || 0) + (n.handoffs || 0) || "";
  }

  // --- top: urgent banner + System pop-over -----------------------------------------------------------
  function countdown(iso) {
    if (!iso) return "";
    let s = Math.round((new Date(iso) - Date.now()) / 1000); const past = s < 0; s = Math.abs(s);
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    const t = d ? `${d}d ${h}h` : h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m ${String(s % 60).padStart(2, "0")}s`;
    return past ? `started ${t} ago` : `in ${t}`;
  }
  function renderUrgent() {
    const top = q("#fl-top"); if (!top) return;
    const urgent = (F.today?.urgent || []);
    top.innerHTML = urgent.length ? `<div class="fl-urgent-wrap">${urgent.map(u => `<div class="fl-urgent"><b>Urgent</b>
      <span>${esc(u.company || "No thread")}${u.kind && u.kind !== "urgent" ? " · " + human(u.kind) : ""}${u.reason ? " · " + esc(u.reason) : ""}</span>
      ${u.call_at ? `<span class="fl-count" data-flcount="${esc(u.call_at)}">${countdown(u.call_at)}</span>` : ""}
      <span class="spacer"></span>${u.flow_id ? `<button class="btn" data-flopen="${esc(u.flow_id)}">Open</button>` : ""}
      ${u.queue_id ? `<button class="btn" data-flqres="${u.queue_id}">Resolve</button>` : ""}</div>`).join("")}</div>` : "";
  }
  function renderSystem() {
    const btn = q("#sysBtn"), svc = q("#sysSvc"), auto = q("#sysAuto"); if (!btn) return;
    const label = q("#sysLabel");
    if (F.offline) { btn.dataset.level = "bad"; label.textContent = "Engine offline"; if (svc) svc.innerHTML = `<div class="block">${esc(F.offline)}</div>`; return; }
    const h = F.health; if (!h) return;
    const bad = h.services.filter(s => s.status !== "ok");
    const gp = h.global_pause.on, onScopes = h.scopes.filter(sc => h.autopilot[sc]).length;
    btn.dataset.level = gp ? "bad" : bad.some(s => s.needs_reconnect) ? "bad" : bad.length || h.crm_warnings.length ? "warn" : "ok";
    label.textContent = gp ? "Paused" : bad.length ? `${bad[0].service}: ${bad[0].needs_reconnect ? "reconnect" : bad[0].status === "open" ? "paused" : bad[0].label || bad[0].status}`
      : h.crm_warnings.length ? "CRM sync failing" : onScopes ? `All good · autopilot ${onScopes}/${h.scopes.length}` : "All good";
    if (svc) svc.innerHTML = h.services.map(s => {
      const cls = s.status === "open" ? "paused" : s.status;
      return `<div class="pop-row"><span class="fl-svc ${esc(cls)}" title="${esc(s.last_error || "")}"><i class="dot"></i>${esc(s.service)}</span>
        <span class="small muted">${s.status === "ok" ? "ok" : s.status === "open" && s.open_until ? "paused until " + when(s.open_until) : esc(s.label || s.status)}</span>
        ${s.needs_reconnect ? `<button class="btn" data-flreauth="${esc(s.service)}">Reconnect</button>` : ""}</div>`; }).join("")
      + (h.crm_warnings.length ? `<div class="warn" title="${esc(h.crm_warnings.map(w => w.last_error).join("\n"))}">CRM sync: ${h.crm_warnings.length} failing</div>` : "");
    if (auto) auto.innerHTML = `<div class="pop-row"><span>Global pause <span class="small faint">stops all email and booking</span></span>
        <button class="ap danger${gp ? " on" : ""}" data-flpause="${gp ? 1 : 0}"><i></i><span>${gp ? "ON" : "off"}</span></button></div>
      <div class="pop-h">Autopilot after the first email</div>
      ${h.scopes.map(sc => {
        const locked = sc === "conversation_replies" && !h.autopilot[sc] && !h.conversation_unlock.unlocked;
        return `<div class="pop-row"><span>${esc(SCOPE_LABEL[sc] || sc)}${locked ? ` <span class="small faint" title="${esc(h.conversation_unlock.reason)}">locked</span>` : ""}</span>
          <button class="ap${h.autopilot[sc] ? " on" : ""}${locked ? " locked" : ""}" data-flscope="${esc(sc)}" data-on="${h.autopilot[sc] ? 1 : 0}"
            title="${locked ? esc(h.conversation_unlock.reason) : "Autopilot for " + human(sc)}"><i></i><span>${h.autopilot[sc] ? "on" : "off"}</span></button></div>`; }).join("")}`;
  }
  setInterval(() => document.querySelectorAll("[data-flcount]").forEach(el => el.textContent = countdown(el.dataset.flcount)), 1000);

  // --- views -----------------------------------------------------------------------------------------
  function render() {
    if (!F.view) return;
    const sec = q("#fl-v-" + F.view); if (!sec) return;
    sec.innerHTML = F.view === "pipeline" ? renderPipeline() : F.view === "calendar" ? renderCalendar()
      : F.view === "review" ? renderReview() : renderHandoffs();
  }

  // Pipeline: one row per company, from first draft to closed.
  function nextCall(companyId) {
    return (F.calls?.upcoming || []).find(c => c.company_id === companyId) || null;
  }
  function callTime(iso, tz) {
    const d = new Date(iso); if (isNaN(d)) return esc(iso);
    try { return d.toLocaleString([], {weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: tz || myTz()}); }
    catch { return d.toLocaleString(); }
  }
  function pipelineRows() {
    const flows = new Map((F.inbox?.rows || []).map(r => [r.company_id, r]));
    const prog = new Map((F.progress?.rows || []).map(r => [r.company_id, r]));
    const ids = [...new Set([...prog.keys(), ...flows.keys()])];
    return ids.map(id => {
      const f = flows.get(id), p = prog.get(id) || {};
      const call = nextCall(id);
      let label, bucket;
      if (f) {
        label = STATE_LABEL[f.state] || human(f.state);
        bucket = f.bucket === "closed" ? "closed" : f.bucket === "needs_me" ? "needs" : f.bucket === "booked" ? "booked" : "waiting";
      } else {
        const st = p.stage === "drafted" && (p.held_reason || p.note) ? "held" : p.stage;
        label = {drafted: "Draft ready", held: "Draft held", edited: "Draft edited", discarded: "Discarded", sent: "Emailed", delivered: "Emailed",
                 replied: "Replied", bounced: "Bounced", complained: "Complaint", failed: "Send failed", unsubscribed: "Unsubscribed"}[st] || human(st || "–");
        bucket = ["sent", "delivered", "replied"].includes(st) ? "waiting" : st === "discarded" ? "closed" : "unsent";
      }
      const lm = f?.last_message || (p.last_send ? {dir: "out", at: p.last_send.sent_at, snippet: p.last_send.subject || "First email"} : null);
      return {company_id: id, company: f?.company || p.company, contact: f?.contact || p.poc?.name, title: f?.contact_title || p.poc?.title,
              score: f?.score ?? p.score, tier: f?.tier, state: f?.state, label, bucket, call, lm, flow: f,
              needs_what: f ? (f.drafts_waiting ? `${f.drafts_waiting} draft to approve` : f.owner === "human" ? "handed to you" : f.open_items ? "item to resolve" : "")
                            : bucket === "unsent" ? "review and send the first email" : "",
              updated: f?.updated_at || p.last_send?.sent_at || p.updated_at || ""};
    }).sort((a, b) => (a.bucket === "needs" ? 0 : 1) - (b.bucket === "needs" ? 0 : 1) || String(b.updated).localeCompare(String(a.updated)));
  }
  function renderPipeline() {
    const all = pipelineRows();
    const count = k => k ? all.filter(r => r.bucket === k).length : all.length;
    const rows = all.filter(r => !F.filter || r.bucket === F.filter);
    const filters = FILTERS.map(([k, l]) => `<button class="${F.filter === k ? "on" : ""}" data-flfilter="${k}">${l}<b>${count(k)}</b></button>`).join("");
    const t = F.today || {};
    const stats = `<div class="fl-kpis">
      <div class="fl-click" data-flfilt="needs"><b class="num">${count("needs")}</b><span>need you</span></div>
      <div class="fl-click" data-flgo="review"><b class="num">${t.drafts_waiting ?? 0}</b><span>drafts to approve</span></div>
      <div><b class="num">${t.replies_waiting ?? 0}</b><span>replies waiting</span></div>
      <div class="fl-click" data-flgo="calendar"><b class="num">${F.calls?.upcoming?.length ?? 0}</b><span>calls booked</span></div></div>`;
    const table = rows.length ? `<table class="fl-pipe"><thead><tr><th>Company</th><th>Stage</th><th>Last activity</th><th>Next</th><th>Meeting</th></tr></thead><tbody>${rows.map(r => `
      <tr data-id="${r.company_id}"><td><b>${esc(r.company || "company " + r.company_id)}</b>${r.tier ? ` <span class="small faint">${esc(r.tier)}${r.score != null ? " · " + esc(r.score) : ""}</span>` : ""}
          <div class="small muted">${esc(r.contact || "")}${r.title ? " · " + esc(r.title) : ""}</div></td>
        <td><span class="chip ${esc(r.state || r.bucket)}">${esc(r.label)}</span>${r.needs_what ? `<div class="small fl-needs">${esc(r.needs_what)}</div>` : ""}</td>
        <td>${r.lm ? `<div class="small muted">${r.lm.dir === "in" ? "↙ They wrote" : "↗ You sent"} · ${when(r.lm.at)}</div><div class="fl-snip">${esc(r.lm.snippet || r.lm.subject || "")}</div>` : '<span class="faint">–</span>'}</td>
        <td class="small">${r.flow && nextAct(r.flow.next_action) ? human(r.flow.next_action) + `<div class="faint">${when(r.flow.next_action_at)}</div>` : '<span class="faint">–</span>'}</td>
        <td class="small">${r.call ? `<b>${esc(callTime(r.call.start_utc))}</b><div class="faint" data-flcount="${esc(r.call.start_utc)}">${countdown(r.call.start_utc)}</div>` : '<span class="faint">–</span>'}</td></tr>`).join("")}</tbody></table>`
      : `<div class="list"><div class="empty">${F.filter ? "Nothing here." : "No outreach yet. Open a lead and send its first email."}</div></div>`;
    return `<h1>Pipeline</h1><div class="sub">Every company you are reaching out to. Click a row to see the whole conversation.</div>
      ${stats}<div class="fl-filters">${filters}</div>${table}
      <div class="btns"><a class="btn" href="/api/flow/crm.csv">Export CRM CSV</a></div>`;
  }

  // Calendar: a week grid of booked calls in my time zone, plus the list.
  function zparts(iso, tz) {
    const f = new Intl.DateTimeFormat("en-CA", {timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
    const p = Object.fromEntries(f.formatToParts(new Date(iso)).map(x => [x.type, x.value]));
    return {date: `${p.year}-${p.month}-${p.day}`, h: +p.hour % 24, m: +p.minute};
  }
  const addDays = (ymd, n) => { const d = new Date(ymd + "T00:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
  function renderCalendar() {
    const d = F.calls || {upcoming: [], past: []}, tz = d.my_tz || Intl.DateTimeFormat().resolvedOptions().timeZone;
    const today = zparts(new Date().toISOString(), tz).date;
    const dow = (new Date(today + "T00:00:00Z").getUTCDay() + 6) % 7;            // Monday = 0
    const monday = addDays(today, -dow + 7 * F.week);
    const days = [...Array(7)].map((_, i) => addDays(monday, i));
    const all = [...d.upcoming, ...d.past];
    const inWeek = all.map(c => ({...c, p: zparts(c.start_utc, tz), mins: Math.max(15, Math.round((new Date(c.end_utc) - new Date(c.start_utc)) / 60000))}))
      .filter(c => days.includes(c.p.date));
    let h0 = 8, h1 = 23;
    inWeek.forEach(c => { h0 = Math.min(h0, c.p.h); h1 = Math.max(h1, c.p.h + Math.ceil((c.p.m + c.mins) / 60)); });
    const HP = 44, hours = [...Array(h1 - h0)].map((_, i) => h0 + i);
    const now = zparts(new Date().toISOString(), tz);
    const label = ymd => new Date(ymd + "T00:00:00Z").toLocaleDateString([], {weekday: "short", day: "numeric", month: "short", timeZone: "UTC"});
    const cols = days.map(ymd => {
      const ev = inWeek.filter(c => c.p.date === ymd).map(c => `<button class="fl-ev ${esc(c.outcome)}" data-id="${c.company_id}"
          style="top:${((c.p.h - h0) + c.p.m / 60) * HP}px;height:${Math.max(38, c.mins / 60 * HP - 2)}px"
          title="${esc(c.company || "")} · ${esc(c.contact || "")} · ${esc(callTime(c.start_utc, tz))}">
          <b>${esc(c.company || "Call")}</b><span>${String(c.p.h).padStart(2, "0")}:${String(c.p.m).padStart(2, "0")} · ${esc(c.contact || "")}</span></button>`).join("");
      const nowLine = ymd === now.date && now.h >= h0 && now.h < h1 ? `<div class="fl-now" style="top:${((now.h - h0) + now.m / 60) * HP}px"></div>` : "";
      return `<div class="fl-day${ymd === today ? " today" : ""}" style="height:${hours.length * HP}px">${hours.map(() => `<div class="fl-hr"></div>`).join("")}${nowLine}${ev}</div>`;
    }).join("");
    const grid = `<div class="fl-cal">
      <div class="fl-cal-h"><div></div>${days.map(ymd => `<div class="${ymd === today ? "today" : ""}">${esc(label(ymd))}</div>`).join("")}</div>
      <div class="fl-cal-b"><div class="fl-gut">${hours.map(h => `<div style="height:${HP}px">${String(h).padStart(2, "0")}:00</div>`).join("")}</div>${cols}</div></div>`;
    const list = (rows, empty) => rows.length ? `<table><thead><tr><th>When (${esc(tz)})</th><th>Company</th><th>Status</th><th></th></tr></thead>
      <tbody>${rows.map(c => callRow(c, tz)).join("")}</tbody></table>` : `<div class="list"><div class="empty">${empty}</div></div>`;
    return `<h1>Calendar</h1><div class="sub">Calls booked with you. Times in ${esc(tz)}. Click a call to open the company.</div>
      <div class="fl-cal-nav"><button class="btn" data-flweek="-1">←</button><button class="btn" data-flweek="0">This week</button>
        <button class="btn" data-flweek="1">→</button><span class="small muted">${esc(label(days[0]))} – ${esc(label(days[6]))}</span></div>
      ${grid}
      <h2 class="fl-h2">Upcoming</h2>${list(d.upcoming, "No upcoming calls yet. They appear as soon as a lead picks a slot.")}
      <h2 class="fl-h2">Recent</h2>${list(d.past.slice(0, 20), "No calls in the last 90 days.")}`;
  }
  function callRow(c, tz) {
    const mins = Math.round((new Date(c.end_utc) - new Date(c.start_utc)) / 60000);
    const theirs = c.lead_tz && c.lead_tz !== tz ? `<div class="small muted">${esc(callTime(c.start_utc, c.lead_tz))} their time</div>` : "";
    const chip = {upcoming: c.moved ? '<span class="chip booked">moved</span>' : '<span class="chip booked">booked</span>',
                  held: '<span class="chip call_held">held</span>', no_show: '<span class="chip no_show">no-show</span>',
                  cancelled: '<span class="chip closed_cancelled">cancelled</span>', done: '<span class="chip">done</span>'}[c.outcome] || "";
    const soon = c.outcome === "upcoming" ? `<div class="small faint" data-flcount="${esc(c.start_utc)}">${esc(countdown(c.start_utc))}</div>` : "";
    const link = c.meeting_link && c.outcome === "upcoming" ? `<a class="btn" href="${esc(c.meeting_link)}" target="_blank" rel="noopener">Join</a>` : "";
    return `<tr data-id="${c.company_id}"><td><b>${esc(callTime(c.start_utc, tz))}</b> <span class="small muted">· ${mins} min</span>${theirs}${soon}</td>
      <td><b>${esc(c.company || "company " + c.company_id)}</b><div class="small muted">${esc(c.contact || "")}${c.contact_title ? " · " + esc(c.contact_title) : ""}</div></td>
      <td>${chip}<div class="small faint">${c.real_calendar ? "on Google Calendar" : "pretend calendar (demo)"}</div></td>
      <td class="fl-actions">${link}</td></tr>`;
  }

  // --- the company side panel --------------------------------------------------------------------------
  async function loadPanel(companyId, el, quiet) {
    if (!el || !el.isConnected) { F.panel = null; return null; }
    F.panel = {companyId, el};
    if (!quiet) el.innerHTML = `<div class="muted small">Loading the conversation…</div>`;
    let t;
    try { t = await api(`/api/flow/company/${encodeURIComponent(companyId)}`); }
    catch (e) { el.innerHTML = `<div class="block">Conversation unavailable: ${esc(e.message)}</div>`; return null; }
    if (!F.panel || F.panel.companyId !== companyId || !el.isConnected) return t;
    if (quiet && editing()) return t;
    F.flow = t.flow_id; F.panel.t = t;
    el.innerHTML = renderPanel(t, companyId);
    return t;
  }
  function renderPanel(t, companyId) {
    if (!t.flow_id) {
      const p = (F.progress?.rows || []).find(r => r.company_id === +companyId);
      return `${stepper(p ? 0 : -1)}<div class="small muted" style="margin-top:6px">${p ? "Review the first email below and send it. Everything after that (their replies, follow-ups, slots, the booking) shows up here."
        : "No email drafted yet."}</div>`;
    }
    const b = t.booking && ["booked", "moved"].includes(t.booking.status) ? t.booking : null;
    const closed = isClosed(t.state);
    const meeting = b ? `<div class="fl-meet"><div><div class="k">Call booked</div><b>${esc(callTime(b.start_utc))}</b>
        <span class="muted small">· ${Math.round((new Date(b.end_utc) - new Date(b.start_utc)) / 60000)} min · <span data-flcount="${esc(b.start_utc)}">${countdown(b.start_utc)}</span></span>
        <div class="small faint">${String(b.calendar_event_id || "").startsWith("fev_") ? "pretend calendar (demo)" : "on Google Calendar"}${b.status === "moved" ? " · moved" : ""}</div></div>
        ${b.meeting_link ? `<a class="btn primary" href="${esc(b.meeting_link)}" target="_blank" rel="noopener">Join</a>` : ""}</div>` : "";
    const auto = t.owner !== "human" && t.state !== "paused" && !closed;
    const status = `<div class="fl-status"><span class="chip ${esc(t.state)}">${esc(STATE_LABEL[t.state] || human(t.state))}</span>
        ${t.owner === "human" ? '<span class="chip human">with you</span>' : ""}${t.urgent ? '<span class="chip urgent">urgent</span>' : ""}
        <span class="small muted">${nextAct(t.next_action.action) ? "Next: " + human(t.next_action.action) + (t.next_action.at ? " · " + when(t.next_action.at) : "") : ""}</span>
        <span class="spacer"></span>${t.crm ? `<span class="small faint">CRM: ${esc(t.crm.stage || "–")}</span>` : ""}</div>
      <div class="btns" style="margin-top:8px">${closed ? "" : auto ? `<button class="btn" data-flact="pause">Pause</button><button class="btn" data-flact="take_over">Take over</button>`
        : `<button class="btn primary" data-flact="resume">Resume automation</button>`}${closed ? "" : `<button class="btn" data-flact="close">Mark closed</button>`}</div>`;
    const canBook = !b && !closed && !["booked", "change_pending", "drafted"].includes(t.state);
    const tmr = new Date(Date.now() + 864e5); tmr.setHours(16, 0, 0, 0);
    const pad = n => String(n).padStart(2, "0");
    const defAt = `${tmr.getFullYear()}-${pad(tmr.getMonth() + 1)}-${pad(tmr.getDate())}T16:00`;
    const bookBox = canBook ? `<details class="fl-bookbox"><summary class="small">Agreed a time yourself? Book it here</summary>
        <div class="btns" style="margin-top:6px"><input type="datetime-local" step="1800" data-flbookat value="">
        <button class="btn primary" data-flbook="1">Book this time</button></div>
        <div class="small faint" style="margin-top:4px">Your time (${esc(F.calls?.my_tz || "IST")}). Checks your calendar is free, creates the invite, then the agent drafts the confirmation email for you to send.</div></details>` : "";
    const ho = t.handoff;
    let hs = {}; try { hs = ho ? JSON.parse(ho.summary_json || "{}") : {}; } catch { hs = {}; }
    const tomorrow = new Date(Date.now() + 7 * 864e5).toISOString().slice(0, 10);
    const handoff = ho ? `<div class="fl-handoff"><div><b>Handed to you</b> · ${human(ho.reason)}</div>
        ${hs.headline ? `<div class="small" style="margin-top:4px">${esc(hs.headline)}</div>` : ""}
        ${hs.suggested_next_move ? `<div class="small muted" style="margin-top:4px">Suggested: ${esc(hs.suggested_next_move)}</div>` : ""}
        <div class="btns"><button class="btn primary" data-flho="${ho.id}" data-res="convince">Let the agent reply</button>
          <span class="fl-park"><input type="date" data-flparkdate="${ho.id}" value="${tomorrow}"><button class="btn" data-flho="${ho.id}" data-res="park">Park</button></span>
          <button class="btn" data-flho="${ho.id}" data-res="close">Close</button></div></div>` : "";
    const items = (t.queue || []).filter(i => i.kind !== "handoff" || !ho).map(i => `<div class="warn">${human(i.kind)}: ${esc(i.reason || "")} <button class="btn" data-flqres="${i.id}">Resolve</button></div>`).join("");
    const name = t.contact?.name ? t.contact.name.split(" ")[0] : "them";
    const msgs = t.messages.map(m => {
      const out = m.direction === "out", text = (m.body_clean || m.body || "").trim();
      const long = text.length > 1200;
      return `<div class="fl-bub ${out ? "out" : "in"}"><div class="fl-bh"><b>${out ? "You" : esc(name)}</b>
          ${out && m.kind ? `<span class="chip">${human(m.kind)}</span>` : ""}
          ${!out && m.classified_intent ? `<span class="chip ${esc(m.classified_intent)}">${human(m.classified_intent)}${m.confidence != null ? " · " + pct(m.confidence) : ""}</span>` : ""}
          <span class="spacer"></span><span class="faint">${when(m.at)}</span></div>
        ${m.subject ? `<div class="small"><b>${esc(m.subject)}</b></div>` : ""}
        ${long ? `<details><summary><pre>${esc(text.slice(0, 900))}…</pre></summary><pre>${esc(text)}</pre></details>` : `<pre>${esc(text)}</pre>`}</div>`;
    }).join("");
    const waiting = t.drafts.find(d => ["review", "held"].includes(d.status));
    const queued = t.drafts.find(d => ["queued", "approved"].includes(d.status));
    const next = waiting ? `<div class="fl-next"><div class="fl-bh"><b>Next email, waiting for your OK</b><span class="chip review">${human(waiting.kind)}</span></div>${reviewCard(waiting, true)}</div>`
      : queued ? `<div class="fl-bub out pending"><div class="fl-bh"><b>You</b><span class="chip">${human(queued.kind)}</span><span class="spacer"></span><span class="faint">sending on the next pass</span></div>
          <div class="small"><b>${esc(queued.subject || "")}</b></div><pre>${esc(queued.body || "")}</pre></div>` : "";
    const c = t.classifier;
    const under = `<details class="fold"><summary>Under the hood: classifier, why each email was sent, flow card</summary>
        ${c ? `<div class="card" style="margin-top:12px"><h3>Last reply, as the classifier read it</h3><div><b>${human(c.intent || "–")}</b> <span class="muted small">${c.confidence != null ? pct(c.confidence) + " confidence" : ""}${c.model ? " · " + esc(c.model) : ""}</span></div>
          ${c.output && c.output.summary ? `<div class="small muted" style="margin-top:6px">${esc(c.output.summary)}</div>` : ""}</div>` : ""}
        ${renderWhy(t)}${renderCard(t)}</details>`;
    return `${stepper(stepOf(t), {closed})}${meeting}${status}${bookBox}${handoff}${items}
      <div class="fl-conv"><h4>Conversation</h4>${msgs || '<div class="muted small">No messages yet.</div>'}${next}</div>${under}`;
  }

  function renderWhy(t) {
    if (!t.why.length) return "";
    return `<div class="sec"><h4>Why did it send this?</h4><div class="card">${t.why.map(w => `<div class="fl-why">
      <b>${human(w.kind)}</b> <span class="muted">${when(w.at)} · ${esc(w.subject || "")}</span>
      <div class="small muted">${w.prompt ? "Prompt " + esc(w.prompt) : "No draft linked"}${w.event ? ` · sent by ${esc(w.event.actor)}, ${esc(w.event.from_state || "")} → ${esc(w.event.to_state || "")}` : ""}</div>
      ${w.validation.length ? `<div class="fl-checks">${w.validation.map(v => `<span class="${v.passed ? "" : "bad"}" title="${esc(v.detail || "")}">${esc(v.check)}</span>`).join("")}</div>` : ""}</div>`).join("")}</div></div>`;
  }
  function renderCard(t) {
    const rows = t.card.map(f => `<tr><th>${esc(f.facet)}</th><td>${f.cells
      ? `<div class="fl-cells">${f.cells.map(([k, v]) => `<div><span>${esc(k)}</span> <b>${esc(v)}</b></div>`).join("")}</div>`
      : `<table class="fl-sub"><tr>${f.cols.map(c => `<th>${esc(c)}</th>`).join("")}</tr>${f.rows.map(r => `<tr>${r.map(x => `<td>${esc(x)}</td>`).join("")}</tr>`).join("")}</table>`}</td></tr>`).join("");
    const tl = t.events.map(e => `<div class="${esc(e.actor)}"><span class="t">${when(e.at)}</span><b>${human(e.event_type)}</b>
      ${e.from_state || e.to_state ? ` <span class="muted">${human(e.from_state)} → ${human(e.to_state)}</span>` : ""}${e.reason ? ` <span class="faint">· ${esc(e.reason)}</span>` : ""} <span class="faint">· ${esc(e.actor)}</span></div>`).join("");
    return `<div class="sec fl-card"><h4>Flow card <span class="faint">${esc(t.flow_id)} · rev ${t.rev}</span></h4>
      ${rows ? `<table class="fl-matrix"><tbody>${rows}</tbody></table>` : `<div class="muted small">Empty state.</div>`}
      <div class="card" style="margin-top:12px"><h3>Event timeline</h3><div class="fl-tl">${tl || '<span class="muted small">No events.</span>'}</div></div></div>`;
  }

  function reviewCard(d, inThread) {
    const checks = d.validation.length ? `<div class="fl-checks">${d.validation.map(v => `<span class="${v.passed ? "" : "bad"}" title="${esc(v.detail || "")}">${v.passed ? "✓" : "✕"} ${esc(v.check)}</span>`).join("")}</div>` : "";
    const failed = d.checks_failed.length ? `<div class="block">Held: ${esc(d.hold_reason || d.checks_failed.join(", "))}</div>` : (d.hold_reason ? `<div class="warn">${esc(d.hold_reason)}</div>` : "");
    return `<div class="card fl-item" data-fldraft="${d.id}">
      ${inThread ? "" : `<div class="fl-ih"><b>${esc(d.company || d.flow_id)}</b><span class="chip ${esc(d.status)}">${esc(d.status)}</span><span class="chip">${human(d.kind)}</span>
        <span class="small muted">${esc(d.contact || "")} · ${when(d.created_at)}</span>
        <span class="spacer"></span><button class="btn" data-flopen="${esc(d.flow_id)}">Open company</button></div>`}
      <input class="field" data-flsubj value="${esc(d.subject || "")}" placeholder="Subject">
      <textarea class="field" data-flbody style="margin-top:8px;min-height:170px">${esc(d.body || "")}</textarea>
      ${failed}${checks}
      <div class="btns"><button class="btn primary" data-flapprove="${d.id}" data-failed="${d.checks_failed.length}">Send</button>
        <button class="btn" data-fledit="${d.id}">Save edit</button><button class="btn" data-flregen="${d.id}">Regenerate</button>
        <button class="btn" data-fldiscard="${d.id}">Discard</button>${d.edited ? '<span class="small faint">edited by you</span>' : ""}</div></div>`;
  }
  function renderReview() {
    const rows = F.review?.rows || [];
    return `<h1>Review queue</h1><div class="sub">Every AI email waiting for your OK, across all companies. The same drafts also appear in each company's side panel.</div>
      <div style="height:22px"></div>${rows.length ? rows.map(d => reviewCard(d)).join("") : `<div class="list"><div class="empty">Nothing to review.</div></div>`}`;
  }
  function list(v) { return Array.isArray(v) && v.length ? `<ul>${v.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : esc(v || "–"); }
  function renderHandoffs() {
    const rows = F.handoffs?.rows || [];
    const tomorrow = new Date(Date.now() + 7 * 864e5).toISOString().slice(0, 10);
    return `<h1>Handoffs</h1><div class="sub">Threads the agent handed to you, with its summary.</div>
      <div style="height:22px"></div>${rows.length ? rows.map(h => { const s = h.summary || {}; return `<div class="card fl-item">
        <div class="fl-ih"><b>${esc(s.headline || h.company || h.flow_id)}</b><span class="chip">${human(s.handoff_reason || h.reason)}</span>
          <span class="small muted">${esc(h.company || "")} · ${when(h.created_at)}</span><span class="spacer"></span>
          <button class="btn" data-flopen="${esc(h.flow_id)}">Open company</button></div>
        <div class="fl-sum"><span class="k">Who</span><span>${esc(s.who || h.contact || "–")}</span>
          <span class="k">Why qualified</span><span>${list(s.why_qualified)}</span>
          <span class="k">Where it stands</span><span>${esc(s.where_it_stands || "–")}</span>
          <span class="k">Last message</span><span>${esc(s.last_message || "–")}</span>
          <span class="k">Suggested next move</span><span>${esc(s.suggested_next_move || "–")}</span>
          <span class="k">Do not</span><span>${list(s.do_not)}</span></div>
        <div class="btns"><button class="btn primary" data-flho="${h.id}" data-res="convince">Let the agent reply</button>
          <span class="fl-park"><input type="date" data-flparkdate="${h.id}" value="${tomorrow}"><button class="btn" data-flho="${h.id}" data-res="park">Park</button></span>
          <button class="btn" data-flho="${h.id}" data-res="close">Close</button></div></div>`; }).join("")
      : `<div class="list"><div class="empty">No handoffs waiting.</div></div>`}`;
  }

  // --- events ----------------------------------------------------------------------------------------
  function openFlow(flowId) {
    const r = (F.inbox?.rows || []).find(x => x.flow_id === flowId);
    if (r && typeof window.openCompany === "function") window.openCompany(r.company_id);
  }
  document.addEventListener("click", async e => {
    const el = e.target.closest("[data-flgo],[data-flfilt],[data-flweek],[data-flopen],[data-flfilter],[data-flact],[data-flapprove],[data-fledit],[data-flregen],[data-fldiscard],[data-flho],[data-flqres],[data-flreauth],[data-flpause],[data-flscope],[data-flbook]");
    if (!el) return;
    e.stopPropagation();
    const d = el.dataset;
    if (el.tagName === "BUTTON") {                 // one click = one request (a double-click used to fire twice)
      if (el.dataset.busy) return;
      el.dataset.busy = "1"; el.disabled = true;
      setTimeout(() => { delete el.dataset.busy; el.disabled = false; }, 5000);
    }
    if (d.flbook) {
      const v = (el.closest(".fl-bookbox")?.querySelector("[data-flbookat]") || {}).value;
      if (!v) { toast("Pick a date and time", true); return; }
      const when_ = new Date(v).toLocaleString(undefined, {weekday: "long", day: "numeric", month: "long", hour: "numeric", minute: "2-digit"});
      if (!confirm(`Book the call for ${when_} (your time)?\n\nThis creates the calendar invite now. The confirmation email waits for you to send.`)) return;
      await act(`/api/flow/${encodeURIComponent(F.flow)}/book`, {start: v}, "Booked. The confirmation email is waiting for you below."); return;
    }
    if (d.flopen) { openFlow(d.flopen); return; }
    if (d.flgo) { if (typeof window.showView === "function") window.showView(d.flgo); return; }
    if (d.flfilt) { F.filter = d.flfilt; render(); return; }
    if ("flweek" in d) { F.week = +d.flweek === 0 ? 0 : F.week + +d.flweek; render(); return; }
    if ("flfilter" in d) { F.filter = d.flfilter; render(); return; }
    if (d.flact) {
      if (d.flact === "close" && !confirm("Mark this conversation closed? Automation stops for this lead.")) return;
      await act(`/api/flow/${encodeURIComponent(F.flow)}/${d.flact}`, {}, human(d.flact) + ": done"); return;
    }
    const card = el.closest("[data-fldraft]");
    if (d.flapprove) {
      const override = +d.failed > 0;
      if (override && !confirm("Some checks failed. Send anyway, as your decision?")) return;
      if (card && card.querySelector("[data-flbody]").value !== card.querySelector("[data-flbody]").defaultValue
               || card && card.querySelector("[data-flsubj]").value !== card.querySelector("[data-flsubj]").defaultValue) {
        if (!await act(`/api/flow/review/${d.flapprove}`, {subject: card.querySelector("[data-flsubj]").value, body: card.querySelector("[data-flbody]").value}, null, "PUT")) return;
      }
      await act(`/api/flow/review/${d.flapprove}/approve`, {override}, "Approved: it goes out within a minute"); return;
    }
    if (d.fledit) { await act(`/api/flow/review/${d.fledit}`, {subject: card.querySelector("[data-flsubj]").value, body: card.querySelector("[data-flbody]").value}, "Saved", "PUT"); return; }
    if (d.flregen) { el.disabled = true; el.textContent = "Regenerating…"; await act(`/api/flow/review/${d.flregen}/regenerate`, {}, "New draft ready"); return; }
    if (d.fldiscard) { if (confirm("Discard this draft?")) await act(`/api/flow/review/${d.fldiscard}/discard`, {}, "Discarded"); return; }
    if (d.flho) {
      const body = {resolution: d.res};
      if (d.res === "park") body.until = (q(`[data-flparkdate="${d.flho}"]`) || {}).value;
      if (d.res === "close" && !confirm("Close this lead?")) return;
      await act(`/api/flow/handoffs/${d.flho}/resolve`, body, d.res === "convince" ? "The agent will draft a reply" : "Handoff " + d.res);
      return;
    }
    if (d.flqres) { await act(`/api/flow/queue/${d.flqres}/resolve`, {resolution: "done"}, "Resolved"); return; }
    if (d.flreauth) { await act(`/api/flow/health/${d.flreauth}/reset_auth`, {}, "Reconnect requested for " + d.flreauth); return; }
    if ("flpause" in d) {
      const on = d.flpause !== "1";
      if (on && !confirm("Pause ALL outbound email and booking now?")) return;
      await act("/api/flow/global_pause", {on}, on ? "Global pause on" : "Global pause off"); return;
    }
    if (d.flscope) { await act("/api/flow/autopilot", {scope: d.flscope, on: d.on !== "1"}, "Autopilot updated"); return; }
  });

  // --- public: the dashboard calls these ---------------------------------------------------------------
  window.FlowUI = {
    show,
    panel: (companyId, el) => loadPanel(+companyId, el),
    closePanel: () => { F.panel = null; },
    refresh: () => refresh(true),
    // Leads list, right column: the call if one is booked, else where the conversation stands.
    leadStatus(companyId) {
      const call = nextCall(+companyId);
      if (call) return `<span class="chip booked">Call · ${esc(callTime(call.start_utc))}</span>`;
      const f = (F.inbox?.rows || []).find(r => r.company_id === +companyId);
      if (!f) return "";
      const needs = f.drafts_waiting ? '<div class="small fl-needs">draft to approve</div>' : f.owner === "human" ? '<div class="small fl-needs">with you</div>' : "";
      return `<span class="chip ${esc(f.state)}">${esc(STATE_LABEL[f.state] || human(f.state))}</span>${needs}`;
    },
  };

  function start() {
    if (!mount()) return;
    refresh();
    setInterval(() => { if (!document.hidden) refresh(); }, 5000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();

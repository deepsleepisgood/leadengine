/* Demo day board (D109): one live page with the whole loop. Reads /api/demo/board every 4 s while open.
   Sending goes through the existing endpoints, so every guard (demo redirect, checks, exactly-once) still applies. */
(function () {
  const TZ = "Asia/Kolkata";
  const E = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const U = u => /^https?:\/\//i.test(u || "") ? E(u) : "#";
  const hms = iso => iso ? new Date(iso).toLocaleTimeString("en-GB", {timeZone: TZ, hour: "2-digit", minute: "2-digit", second: "2-digit"}) : "";
  const when = iso => iso ? new Date(iso).toLocaleString("en-GB", {timeZone: TZ, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"}) : "";
  const KIND = {first_touch: "First email", slot_offer: "Meeting times", slot_nudge: "Nudge", reply: "Reply", confirmation: "Confirmation",
    booked_change: "Call update", follow_up: "Follow-up", clarify: "Clarifying question", win_back: "Last try (asks why)", inbound: "Reply"};
  async function call(path, opts) {
    const r = await fetch(path, opts);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(j.detail || r.statusText), {status: r.status});
    return j;
  }
  const json = (method, body) => ({method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});

  const st = {data: null, sel: null, thread: null, threadKey: "", rev: 0, editing: false, busy: false, msg: null, timer: null, open: false};
  const root = () => document.getElementById("demoday");

  function shell() {
    root().innerHTML = `<div class="dd">
      <div class="dd-head"><div><h2>Sprinto outreach agent - live results</h2><div class="who" id="ddWho"></div></div>
        <div class="dd-live" id="ddLive"><i></i><span>Live - updates without refresh</span></div></div>
      <div class="dd-steps">
        <button data-ddgo="ddIcp"><span class="dd-n">1</span>ICP-fit companies</button>
        <button data-ddgo="ddReview"><span class="dd-n">2</span>Review and send</button>
        <button data-ddgo="ddConv"><span class="dd-n">3</span>Live conversations and results</button></div>
      <div class="dd-row dd-r1">
        <div class="dd-card" id="ddIcp"></div>
        <div class="dd-card" id="ddReview"></div></div>
      <div class="dd-row"><div class="dd-card" id="ddCounters"></div></div>
      <div class="dd-row dd-r3">
        <div class="dd-card" id="ddConv"></div>
        <div class="dd-card" id="ddChain"></div>
        <div class="dd-card" id="ddReading"></div></div>
      <div class="dd-row dd-r4">
        <div class="dd-card" id="ddLog"></div>
        <div class="dd-card" id="ddMeet"></div>
        <div class="dd-card" id="ddDis"></div></div>
    </div>`;
  }

  // 1 · ICP-fit companies
  function renderIcp(d) {
    const rows = d.icp.map(c => `<tr>
        <td class="co">${E(c.name)}</td>
        <td>${E(c.why.text)}. ${c.why.links.map(l => `<a href="${U(l.url)}" target="_blank" rel="noopener">${E(l.label)}</a>`).join(", ")}</td>
        <td>${E(c.contact || "—")}</td><td>${E(c.title || "")}</td>
        <td class="mail">${E(c.email || "no email")}${c.demo_only ? ` <span class="dd-badge">Demo only</span>` : ""}</td></tr>`).join("");
    document.getElementById("ddIcp").innerHTML = `<h3><span class="dd-n">1</span>ICP-fit companies (minimum 3)<small>${d.icp.length} found</small></h3>
      ${d.icp.length ? `<table><thead><tr><th>Company</th><th>Why it fits (with sources)</th><th>Contact</th><th>Designation</th><th>Email ID</th></tr></thead>
      <tbody>${rows}</tbody></table>` : `<div class="dd-empty">No ICP-fit companies yet. Press Run now.</div>`}`;
  }

  // 2 · Review and send
  function current(d) {
    if (!d.review.length) return null;
    st.rev = Math.min(st.rev, d.review.length - 1);
    return d.review[st.rev];
  }
  function renderReview(d, force) {
    const box = document.getElementById("ddReview");
    if (st.editing && !force) return;                    // never wipe what the person is typing
    const it = current(d), to = d.header.redirect;
    const pager = d.review.length > 1 ? `<div class="dd-pager"><button data-ddrev="-1">‹</button>${st.rev + 1} of ${d.review.length}<button data-ddrev="1">›</button></div>` : "";
    let inner;
    if (!it) inner = `<div class="dd-empty">Nothing waiting for review. New drafts appear here on their own.</div>`;
    else if (it.type === "new") inner = `
        <div class="dd-k">Next ICP-fit company</div><div class="dd-v"><b>${E(it.company)}</b> · ${E(it.contact || "")}</div>
        <div class="dd-note">No first email drafted yet. The agent writes one from this company's evidence.</div>
        <div class="dd-acts"><button class="dd-btn gold" data-ddact="draft">Draft first email</button>${pager}</div>`;
    else {
      const what = it.type === "first" ? "First email" : (KIND[it.kind] || "Reply");
      inner = `
        <div class="dd-k">To (hard-coded)</div><div class="dd-v">${E(to || "the contact (no demo redirect set)")}</div>
        <div class="dd-k">Subject (company name included) · ${E(what)} for ${E(it.contact || it.company)}</div>
        ${st.editing ? `<input class="dd-in" id="ddSubj" value="${E(it.subject)}">` : `<div class="dd-v"><b>${E(it.company)}</b> - ${E((it.subject || "").replace(it.company, "").replace(/^[\s:+\-–]+/, "") || it.subject)}</div>`}
        ${st.editing ? `<textarea id="ddBody">${E(it.body)}</textarea>` : `<div class="dd-msg">${E(it.body)}</div>`}
        ${it.checks_failed.length ? `<div class="dd-err">Held by checks: ${E(it.checks_failed.join(", "))}${it.hold_reason ? " · " + E(it.hold_reason) : ""}</div>` : ""}
        <div class="dd-acts">
          ${st.editing ? `<button class="dd-btn" data-ddact="cancel">Cancel</button>` : `<button class="dd-btn" data-ddact="edit">Edit</button>`}
          <button class="dd-btn gold" data-ddact="send">${st.editing ? "Save, approve and send" : "Approve and send"}</button>${pager}</div>`;
    }
    const msg = st.msg ? `<div class="${st.msg.ok ? "dd-ok" : "dd-err"}">${E(st.msg.text)}</div>` : "";
    box.innerHTML = `<h3><span class="dd-n">2</span>Review and send</h3>${inner}${msg}
      <div class="dd-note">Nothing is sent until a person clicks Send${to ? ` · every email goes to ${E(to)}` : ""}</div>`;
    box.querySelectorAll("button").forEach(b => b.disabled = st.busy && !b.dataset.ddrev);
  }
  async function act(kind) {
    const it = current(st.data); if (!it && kind !== "edit") return;
    if (kind === "edit") { st.editing = true; st.msg = null; return renderReview(st.data, true); }
    if (kind === "cancel") { st.editing = false; return renderReview(st.data, true); }
    st.busy = true; st.msg = null; renderReview(st.data, true);
    try {
      if (kind === "draft") {
        await call(`/api/companies/${it.company_id}/draft`, {method: "POST"});
        st.msg = {ok: true, text: `Drafted the first email to ${it.company}. Review it, then send.`};
      } else if (kind === "send") {
        const subj = st.editing ? document.getElementById("ddSubj").value : it.subject;
        const body = st.editing ? document.getElementById("ddBody").value : it.body;
        if (it.type === "reply") {
          if (st.editing) await call(`/api/flow/review/${it.id}`, json("PUT", {subject: subj, body}));
          try { await call(`/api/flow/review/${it.id}/approve`, json("POST", {override: false})); }
          catch (e) {
            if (e.status === 400 && /Checks failed/.test(e.message) && confirm(e.message + "\n\nSend anyway?"))
              await call(`/api/flow/review/${it.id}/approve`, json("POST", {override: true}));
            else throw e;
          }
          st.msg = {ok: true, text: `Approved. The reply to ${it.company} is on its way (it sends in a few seconds).`};
        } else {
          if (st.editing) await call(`/api/drafts/${it.id}`, json("PUT", {subject: subj, body}));
          // after an edit the draft gets a new id (a new human version): send the current one
          const cur = st.editing ? (await call(`/api/companies/${it.company_id}/outreach`)).draft : it;
          try { await call(`/api/drafts/${cur.id}/send`, json("POST", {})); }
          catch (e) {
            if (e.status === 400 && /override/i.test(e.message) && confirm(e.message + "\n\nSend anyway?"))
              await call(`/api/drafts/${cur.id}/send`, json("POST", {override_pattern: true, override_facts: true}));
            else throw e;
          }
          st.msg = {ok: true, text: `Sent the first email to ${it.contact || it.company}.`};
        }
        st.editing = false;
      }
    } catch (e) { st.msg = {ok: false, text: e.message}; }
    st.busy = false;
    await refresh(true);
  }

  // 3 · Counters
  function secs(s) {
    if (s == null) return "—";
    if (s < 60) return `${Math.round(s)} s`;
    if (s < 3600) return `${(s / 60).toFixed(1)} min`;
    return `${(s / 3600).toFixed(1)} h`;
  }
  function renderCounters(d) {
    const c = d.counters;
    document.getElementById("ddCounters").innerHTML = `<h3><span class="dd-n">3</span>Counters</h3><div class="dd-tiles">
      <div class="dd-tile"><b>${c.emails_sent}</b><span>Emails sent</span></div>
      <div class="dd-tile"><b>${c.replies}</b><span>Replies received</span></div>
      <div class="dd-tile"><b>${c.meetings}</b><span>Meetings booked</span></div>
      <div class="dd-tile" title="From the moment the agent picked a reply up to its answer being ready (${c.reply_samples} replies)"><b>${secs(c.avg_reply_seconds)}</b><span>Average agent reply time</span></div></div>`;
  }

  // 4 · Conversations + full chain
  function renderConv(d) {
    if (!st.sel && d.conversations.length) st.sel = d.conversations[0].flow_id;
    document.getElementById("ddConv").innerHTML = `<h3><span class="dd-n">4</span>Conversations</h3>${
      d.conversations.map(c => `<div class="dd-conv ${c.flow_id === st.sel ? "on" : ""}" data-ddflow="${E(c.flow_id)}">
        <div><b>${E(c.company)}</b><small>${E(c.contact || "")} · ${c.emails} email${c.emails === 1 ? "" : "s"}</small></div>
        <span class="dd-label ${E(c.label_key)}">${E(c.label)}</span></div>`).join("") || `<div class="dd-empty">No conversations yet. Send a first email.</div>`}
      <div class="dd-note">New replies appear on their own</div>`;
  }
  async function loadThread(force) {
    if (!st.sel) { renderChain(null); renderReading(null); return; }
    const t = await call(`/api/demo/thread/${encodeURIComponent(st.sel)}`).catch(() => null);
    const key = t ? JSON.stringify([t.chain.length, t.reading && t.reading.reader, t.reading && t.reading.label]) : "";
    if (!force && key === st.threadKey) return;
    st.threadKey = key; st.thread = t;
    renderChain(t); renderReading(t);
  }
  function renderChain(t) {
    const box = document.getElementById("ddChain");
    if (!t) { box.innerHTML = `<h3><span class="dd-n">4</span>Full email chain</h3><div class="dd-empty">Pick a conversation.</div>`; return; }
    box.innerHTML = `<h3><span class="dd-n">4</span>Full email chain - ${E(t.company)}</h3><div class="dd-chain">${
      t.chain.map(m => `<div class="dd-bubble ${m.direction === "in" ? "in" : ""}">
        <div class="meta"><span>${m.direction === "in" ? "Prospect to agent" : "Agent to prospect"} · ${E(KIND[m.kind] || m.kind)}</span><span>${hms(m.at)}</span></div>
        <div class="txt">${E(m.body || "")}</div></div>`).join("")}</div>`;
    const ch = box.querySelector(".dd-chain"); if (ch) ch.scrollTop = ch.scrollHeight;
  }
  // 5 · Agent's reading of the last reply
  function renderReading(t) {
    const box = document.getElementById("ddReading"), r = t && t.reading;
    if (!r) { box.innerHTML = `<h3><span class="dd-n">5</span>Agent's reading of the last reply</h3><div class="dd-empty">No reply yet in this conversation.</div>`; return; }
    const rd = r.reader;
    box.innerHTML = `<h3><span class="dd-n">5</span>Agent's reading of the last reply</h3>
      <div class="dd-k">Label</div><div class="dd-v"><span class="dd-label ${E(r.label_key)}">${E(r.label)}</span>
        <span class="dd-note" style="margin-left:6px">confidence ${Math.round((r.confidence || 0) * 100)}%</span></div>
      <div class="dd-k">Other labels</div><div class="dd-v">${r.others.map(o => `<span class="dd-label ${E(o.toLowerCase().replace(/ /g, "_"))} dim">${E(o)}</span>`).join(" ")}</div>
      <div class="dd-k">Reason</div><div class="dd-v">${E(r.reason || "—")}</div>
      <div class="dd-k">Exact words that decided it</div><div class="dd-quote">"${E(r.quote)}"</div>
      <div class="dd-k">Second reader</div><div class="dd-v">${rd ? `${E(rd.label)} (${rd.judge === "model" ? "independent model reading" : "keyword rules"})${rd.score != null ? ` · disagreement ${rd.score.toFixed(2)}` : ""}` : "reading…"}</div>`;
  }

  // 6 · Action log, 7 · Meetings
  function renderLog(d) {
    document.getElementById("ddLog").innerHTML = `<h3><span class="dd-n">6</span>Action log</h3>${d.actions.length ? `<ul class="dd-log">${
      d.actions.map(a => `<li><time>${hms(a.at)}</time><span>${a.strong ? E(a.text).replace(/(Deliberately did not reply)/, "<b>$1</b>") : E(a.text)}</span></li>`).join("")}</ul>`
      : `<div class="dd-empty">Nothing yet.</div>`}`;
  }
  function renderMeet(d) {
    document.getElementById("ddMeet").innerHTML = `<h3><span class="dd-n">7</span>Meetings</h3>${d.meetings.length ? `<table>
      <thead><tr><th>Company</th><th>Time (IST)</th><th>Invite</th></tr></thead><tbody>${
      d.meetings.map(m => `<tr><td class="co">${E(m.company)}${m.status !== "booked" ? `<div class="dd-note">${E(m.status)}</div>` : ""}</td><td>${E(when(m.start))}</td>
        <td><span class="dd-label ${m.invite === "Sent" ? "sent" : "waiting"}">${E(m.invite)}</span></td></tr>`).join("")}</tbody></table>`
      : `<div class="dd-empty">No meetings booked yet.</div>`}
      <div class="dd-note">Shows who, what time, and whether the invite went out</div>`;
  }

  // 8 · Disagreement score
  function renderDis(d) {
    const g = d.disagreement, P = g.points;
    const W = 300, H = 150, L = 28, R = 10, T = 10, B = 30, iw = W - L - R, ih = H - T - B;
    const x = i => L + (P.length > 1 ? i * iw / (P.length - 1) : iw / 2), y = v => T + ih - v * ih;
    let chart = "";
    if (P.length) {
      const path = P.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.score).toFixed(1)}`).join("");
      chart = `<svg class="dd-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Disagreement per reply">
        <line class="grid" x1="${L}" x2="${W - R}" y1="${y(1)}" y2="${y(1)}"/>
        <line class="axis" x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}"/><line class="axis" x1="${L}" x2="${L}" y1="${T}" y2="${y(0)}"/>
        <line class="ref" x1="${L}" x2="${W - R}" y1="${y(.5)}" y2="${y(.5)}"/><text class="reflab" x="${W - R}" y="${y(.5) - 4}" text-anchor="end">Review line 0.5</text>
        <text x="${L - 5}" y="${y(1) + 3}" text-anchor="end">1.0</text><text x="${L - 5}" y="${y(0) + 3}" text-anchor="end">0</text>
        <path class="line" d="${path}"/>
        ${P.map((p, i) => `<circle class="pt ${p.score > .5 ? "high" : ""}" cx="${x(i)}" cy="${y(p.score)}" r="4.5"/>
          <text x="${x(i)}" y="${y(0) + 13}" text-anchor="middle">${p.n}</text>
          <rect class="hit" data-ddtip="${i}" x="${x(i) - 12}" y="${T}" width="24" height="${ih + 4}"/>`).join("")}
        <text x="${L + iw / 2}" y="${H - 3}" text-anchor="middle">Reply number</text></svg>`;
    }
    const high = P.filter(p => p.score > .5).map(p => p.n);
    const avg = g.average == null ? "—" : g.average.toFixed(2);
    document.getElementById("ddDis").innerHTML = `<h3><span class="dd-n">8</span>Disagreement score</h3>
      <div><span class="dd-big">${avg}</span> <span class="dd-note">average across ${P.length} repl${P.length === 1 ? "y" : "ies"}${g.pending ? ` · ${g.pending} being read` : ""}</span></div>
      ${chart || `<div class="dd-empty">${g.pending ? "The second reader is reading the replies…" : "No replies yet."}</div>`}
      <div class="dd-note">How far an independent second model's reading of each reply differs from the agent's label. 0 = same, 1 = opposite.
        ${high.length ? `Repl${high.length > 1 ? "ies" : "y"} ${high.join(", ")} ${high.length > 1 ? "are" : "is"} the one${high.length > 1 ? "s" : ""} to review.` : "Nothing above the review line."}</div>`;
  }

  function renderAll(d) {
    const h = d.header;
    document.getElementById("ddWho").innerHTML = `${E(h.sender_name)} · sending as <b>${E(h.sender_email || "not set")}</b>${h.redirect ? ` · all emails go to ${E(h.redirect)}` : ""}`;
    renderIcp(d); renderReview(d); renderCounters(d); renderConv(d); renderLog(d); renderMeet(d); renderDis(d);
  }

  async function refresh(forceReview) {
    try {
      const d = await call("/api/demo/board");
      st.data = d;
      renderAll(d);
      if (forceReview) renderReview(d, true);
      document.getElementById("ddLive").classList.remove("stale");
      await loadThread(false);
    } catch (e) {
      const live = document.getElementById("ddLive"); if (live) live.classList.add("stale");
    }
  }

  function bind() {
    const r = root();
    r.addEventListener("click", e => {
      const go = e.target.closest("[data-ddgo]");
      if (go) { document.getElementById(go.dataset.ddgo).scrollIntoView({behavior: "smooth", block: "start"}); return; }
      const fl = e.target.closest("[data-ddflow]");
      if (fl) { st.sel = fl.dataset.ddflow; renderConv(st.data); loadThread(true); return; }
      const rv = e.target.closest("[data-ddrev]");
      if (rv && st.data) { const n = st.data.review.length; st.rev = (st.rev + +rv.dataset.ddrev + n) % n; st.editing = false; st.msg = null; renderReview(st.data, true); return; }
      const a = e.target.closest("[data-ddact]");
      if (a && !st.busy) act(a.dataset.ddact);
    });
    let tip = null;
    r.addEventListener("mousemove", e => {
      const h = e.target.closest("[data-ddtip]");
      if (!h || !st.data) { if (tip) { tip.remove(); tip = null; } return; }
      const p = st.data.disagreement.points[+h.dataset.ddtip];
      if (!tip) { tip = document.createElement("div"); tip.className = "dd-tip"; document.body.appendChild(tip); }
      tip.innerHTML = `Reply ${p.n} · ${E(p.company || "")}<br>Agent: ${E(p.agent.replace(/_/g, " "))} · second reader: ${E((p.reader || "").replace(/_/g, " "))}<br>Disagreement ${p.score.toFixed(2)}`;
      tip.style.left = (e.clientX + 12) + "px"; tip.style.top = (e.clientY + 12) + "px";
    });
    r.addEventListener("mouseleave", () => { if (tip) { tip.remove(); tip = null; } });
  }

  window.DemoDay = {
    show(on) {
      st.open = on;
      document.body.classList.toggle("dd-wide", on);
      clearInterval(st.timer);
      if (!on) return;
      if (!root().firstChild) { shell(); bind(); }
      refresh(false);
      st.timer = setInterval(() => { if (!document.hidden) refresh(false); }, 4000);
    },
  };
})();

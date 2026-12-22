"""Demo day board: one live page with the whole outreach loop (D109).

GET /api/demo/board        ICP-fit companies, the review queue, counters, conversations, action log, meetings,
                           and the disagreement score between the agent's label and a second reader.
GET /api/demo/thread/{id}  the full email chain for one conversation and the agent's reading of the last reply.

The second reader (flow/prompts/second_reader.md) labels each inbound reply on its own, without seeing the agent's
label. Disagreement = the distance between the two labels on one scale (interested 1, needs more info 0.67,
unclear 0.5, hesitant 0.33, not interested 0): 0 = same reading, 1 = opposite. With no model configured, a small
keyword reader stands in (marked "rules"). Readings are stored once per message in `reply_readings`, computed in
a background thread so the page never waits on the model.

Everything here reads existing data; the only write is `reply_readings`. Sending still goes through the
existing review/approve and draft/send endpoints, so every guard (demo redirect, checks, exactly-once) applies."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException

from . import config, db

router = APIRouter()

LABEL = {"interested": "Interested", "needs_more_info": "Needs more info", "hesitant": "Hesitant",
         "not_interested": "Not interested", "unclear": "Unclear", "wrong_person": "Wrong person",
         "auto_reply": "Auto-reply"}
MAIN = ["interested", "needs_more_info", "hesitant", "not_interested"]
POS = {"interested": 1.0, "needs_more_info": 2 / 3, "unclear": 0.5, "hesitant": 1 / 3, "not_interested": 0.0}
AGENT = {"interested": "interested", "confirm_slot": "interested", "reschedule": "interested",
         "change_booked_call": "interested", "missed_call": "interested", "question": "needs_more_info",
         "objection": "hesitant", "unclear": "unclear", "not_interested": "not_interested",
         "unsubscribe": "not_interested", "wrong_person": "wrong_person", "auto_reply": "auto_reply"}
KIND = {"first_touch": "first email", "slot_offer": "meeting times", "slot_nudge": "a nudge about times",
        "reply": "a reply", "confirmation": "the meeting confirmation", "booked_change": "an update to the call",
        "follow_up": "a follow-up", "clarify": "a clarifying question",
        "win_back": "one last note asking what made it a no"}

SCHEMA = """CREATE TABLE IF NOT EXISTS reply_readings (
    message_id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    confidence REAL,
    reason TEXT,
    quote TEXT,
    judge TEXT,
    created_at TEXT NOT NULL
)"""
_ready: set = set()
_worker_lock = threading.Lock()
_running = False


def _ensure() -> None:
    key = ("pg", config.DATABASE_URL) if db.using_postgres() else ("sqlite", str(config.DB_PATH))
    if key not in _ready:
        with db.connect() as c:
            c.execute(SCHEMA)
        _ready.add(key)


def _rows(sql, params=()):
    with db.connect() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# --- the second reader ------------------------------------------------------------------------------------------
_RULES = [
    ("not_interested", r"\b(not interested|no thanks|no thank you|unsubscribe|remove me|stop (emailing|contacting)|"
                       r"please don'?t|not a fit|we'?ll pass|pass on this)\b"),
    ("hesitant", r"\b(not now|maybe|later|next (quarter|year|month)|already (use|using|have)|looked at (a few|other)|"
                 r"budget|not sure|send (me )?(a )?deck|circle back|busy)\b"),
    ("needs_more_info", r"(\?|\b(how|what|which|pricing|price|cost|details|more info|explain|example|case study)\b)"),
    ("interested", r"\b(yes|sure|sounds good|let'?s|works|interested|book|happy to|okay|ok|great|perfect|confirm)\b"),
]


def _rules_reading(text: str) -> dict:
    low = (text or "").lower()
    for label, pat in _RULES:
        m = re.search(pat, low)
        if m:
            start = max(0, low.rfind(".", 0, m.start()) + 1)
            end = low.find(".", m.end())
            quote = text[start:end + 1 if end >= 0 else len(text)].strip()
            return {"label": label, "confidence": 0.5, "reason": f"keyword rule: '{m.group(0).strip()}'",
                    "quote": quote[:160], "judge": "rules"}
    return {"label": "unclear", "confidence": 0.3, "reason": "no clear signal", "quote": "", "judge": "rules"}


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


_GREETING = re.compile(r"^(hi|hello|hey|dear|thanks|thank you|best|regards|cheers)\b[^.?!]{0,40}[,!.]?$", re.I)


def _in_text(quote: str, text: str) -> str:
    """The quote if it is the lead's own words (D118: compared with whitespace collapsed, because Gmail hard-wraps
    lines), never a bare greeting or sign-off; else ""."""
    q = re.sub(r"\s+", " ", quote or "").strip()
    if not q or _GREETING.match(q) or _flat(q) not in _flat(text):
        return ""
    return q


def _deciding_sentence(text: str) -> str:
    """Fallback quote: the first sentence that proposes a time or asks something, else the first that isn't a greeting."""
    flat = re.sub(r"^(hi|hello|hey|dear)\b[^,.!?]{0,40}[,!]\s*", "", re.sub(r"\s+", " ", text or "").strip(), flags=re.I)
    sents = [s.strip() for s in re.split(r"(?<=[.?!])\s+", flat) if s.strip()]
    sents = [s for s in sents if not _GREETING.match(s)]
    for s in sents:
        if re.search(r"\b(\d{1,2}(:\d{2})?\s*(am|pm)|call|meet|meeting|available|works?)\b|\?", s, re.I):
            return s[:160]
    return (sents[0] if sents else "")[:160]


def _check(res) -> str | None:
    if not isinstance(res, dict) or res.get("label") not in MAIN:
        return "label must be one of " + ", ".join(MAIN)
    if not isinstance(res.get("quote", ""), str) or not isinstance(res.get("reason", ""), str):
        return "quote and reason must be strings"
    return None


def read_reply(text: str) -> dict:
    from .flow import prompts, resilience
    try:
        version, tmpl = prompts.load("second_reader")
    except prompts.PromptError:
        return _rules_reading(text)
    res = resilience.llm_json("second_reader", version, f"{tmpl}\n\n<reply>\n{text[:4000]}\n</reply>",
                              flow_id=None, schema_check=_check, temperature=0.0)
    if not res or _check(res):
        return _rules_reading(text)
    quote = _in_text((res.get("quote") or "").strip().strip('"'), text)   # the lead's own words, or nothing
    return {"label": res["label"], "confidence": float(res.get("confidence") or 0), "reason": res.get("reason") or "",
            "quote": quote, "judge": "model"}


def _pending() -> list[dict]:
    return _rows("SELECT m.id, COALESCE(m.body_clean, m.body) AS text FROM messages m LEFT JOIN reply_readings r "
                 "ON r.message_id=m.id WHERE m.direction='in' AND m.classified_intent IS NOT NULL "
                 "AND m.classified_intent NOT IN ('bounce') AND r.message_id IS NULL ORDER BY m.at LIMIT 20")


def _work() -> None:
    global _running
    try:
        for m in _pending():
            r = read_reply(m["text"] or "")
            with db.connect() as c:
                c.execute("INSERT OR IGNORE INTO reply_readings(message_id,label,confidence,reason,quote,judge,created_at)"
                          " VALUES (?,?,?,?,?,?,?)", (m["id"], r["label"], r["confidence"], r["reason"], r["quote"],
                                                       r["judge"], _now()))
    except Exception:  # noqa: BLE001 - the board must keep working without readings
        pass
    finally:
        with _worker_lock:
            _running = False


def _kick() -> bool:
    """Start the background reader if replies are waiting for a second reading. Returns True if it is running."""
    global _running
    if config.DEMO or not _pending():
        return _running
    with _worker_lock:
        if not _running:
            _running = True
            threading.Thread(target=_work, name="second-reader", daemon=True).start()
    return True


# --- board helpers ----------------------------------------------------------------------------------------------
def _source_label(url: str, key: str) -> str:
    u = url.lower()
    for word, label in (("career", "careers page"), ("job", "job post"), ("linkedin", "LinkedIn"),
                        ("techcrunch", "press"), ("news.google", "news"), ("press", "press release"),
                        ("blog", "blog post"), ("g2.com", "G2"), ("wellfound", "Wellfound"), ("indeed", "Indeed"),
                        ("security", "security page"), ("trust", "trust page"), ("pricing", "pricing page")):
        if word in u:
            return label
    host = urlparse(url).netloc.removeprefix("www.")
    return "website" if key in ("b2b_software", "enterprise_focus") else host or "source"


def _why(c: dict) -> dict:
    b, ev = c.get("breakdown") or {}, c.get("evidence") or {}
    keys = sorted((k for k, r in b.items() if (r or {}).get("points")), key=lambda k: -b[k]["points"])
    links, seen = [], set()
    for k in keys:
        item = ev.get("compliance" if k == "compliance_gap" else k) or {}
        for e in item.get("evidence") or []:
            u = e.get("url")
            if u and u not in seen:
                seen.add(u)
                links.append({"label": _source_label(u, k), "url": u})
                break
        if len(links) >= 2:
            break
    if not links and c.get("source_url"):
        links.append({"label": "funding news", "url": c["source_url"]})
    if len(links) < 2 and c.get("website") and c["website"] not in seen:
        links.append({"label": "website", "url": c["website"]})
    bits = [x for x in [c.get("funding_stage"), (b.get("company_size") or {}).get("value")]
            if x and "unknown" not in str(x)]
    text = ", ".join(bits + [r for r in (c.get("reasons") or [])][:2])
    return {"text": text or c.get("one_liner") or "", "links": links[:2]}


def _icp() -> list[dict]:
    seen, out = set(), []
    rows = [c for c in db.list_companies() if c.get("icp_fit") and c.get("rank")]
    for c in sorted(rows, key=lambda c: -(c.get("run_id") or 0)):
        k = (c.get("norm_name") or c.get("name") or "").lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(c)
    out.sort(key=lambda c: -(c.get("score") or 0))
    from .outreach import settings
    demo = bool(settings.DEMO_REDIRECT_TO)
    res = []
    for c in out:
        p = c.get("poc") or {}
        res.append({"id": c["id"], "name": c["name"], "score": c.get("score"), "tier": c.get("tier"), "why": _why(c),
                    "contact": p.get("name"), "title": p.get("title"), "email": p.get("email"),
                    "email_status": p.get("email_status"), "demo_only": demo or p.get("email_status") == "example"})
    return res


def _flows() -> dict[str, dict]:
    rows = _rows("SELECT t.flow_id, t.company_id, t.contact_id, t.state, t.intent_last, t.updated_at, c.name AS company, "
                 "k.name AS contact, k.title AS title FROM threads t LEFT JOIN companies c ON c.id=t.company_id "
                 "LEFT JOIN contacts k ON k.id=t.contact_id")
    return {r["flow_id"]: r for r in rows}


def _readings() -> dict[int, dict]:
    return {r["message_id"]: r for r in _rows("SELECT * FROM reply_readings")}


def _replies(readings) -> list[dict]:
    rows = _rows("SELECT id, flow_id, at, classified_intent, confidence FROM messages WHERE direction='in' AND "
                 "classified_intent IS NOT NULL AND classified_intent NOT IN ('bounce') ORDER BY at")
    out = []
    for m in rows:
        agent = AGENT.get(m["classified_intent"], "unclear")
        rd = readings.get(m["id"])
        score = None
        if rd and agent in POS and rd["label"] in POS:
            score = round(abs(POS[agent] - POS[rd["label"]]), 2)
        out.append({"message_id": m["id"], "flow_id": m["flow_id"], "at": m["at"], "agent": agent,
                    "reader": rd["label"] if rd else None, "judge": rd["judge"] if rd else None, "score": score})
    return out


def _review_queue(flows: dict) -> list[dict]:
    from .flow import api as flow_api
    from .outreach import store
    items = []
    for d in flow_api.review()["rows"]:
        items.append({"type": "reply", "id": d["id"], "company": d.get("company"), "contact": d.get("contact"),
                      "kind": d.get("kind"), "subject": d.get("subject"), "body": d.get("body"),
                      "checks_failed": d.get("checks_failed") or [], "status": d.get("status"),
                      "hold_reason": d.get("hold_reason")})
    started = {f["company_id"] for f in flows.values()}
    for c in _icp():
        if c["id"] in started or not c.get("email"):
            continue
        cur = store.current_draft(c["id"])
        if cur and cur["status"] in ("draft", "edited", "approved"):
            items.append({"type": "first", "id": cur["id"], "company_id": c["id"], "company": c["name"],
                          "contact": c["contact"], "kind": "first_touch", "subject": cur["subject"],
                          "body": cur["body"], "checks_failed": [], "status": cur["status"]})
        else:
            items.append({"type": "new", "id": None, "company_id": c["id"], "company": c["name"],
                          "contact": c["contact"], "kind": "first_touch", "subject": None, "body": None,
                          "checks_failed": [], "status": "not drafted"})
    return items


def _actions(flows: dict, limit: int = 40) -> list[dict]:
    ev = _rows("SELECT flow_id, at, event_type, reason, actor, payload_json FROM thread_events "
               "WHERE event_type IN ('sent','inbound','slots_offered','booked','agent_reply','human','booking_changed',"
               "'handoff','closed','call_held') ORDER BY at DESC, seq DESC LIMIT ?", (limit * 2,))
    out, last = [], None
    for e in ev:
        f = flows.get(e["flow_id"]) or {}
        co, who = f.get("company") or "a lead", f.get("contact") or "the lead"
        t, r = e["event_type"], e["reason"] or ""
        if t == "sent":
            text = (f"Sent first email to {who} ({co})" if r == "first_touch"
                    else f"Sent {KIND.get(r, r.replace('_', ' '))} to {co}")
        elif t == "inbound":
            lab = AGENT.get(r, "unclear")
            text = f"Read {co} reply: {LABEL.get(lab, r)}"
            if lab == "not_interested":
                text += ". Deliberately did not reply (clear no)"
        elif t == "slots_offered":
            text = f"Found free times on the calendar for {co}"
        elif t == "booked":
            text = f"Booked the call with {co} and sent the invite"
        elif t == "agent_reply":
            text = f"Drafted a reply to {co}"
        elif t == "human":
            if r in ("resume", "add_sender"):
                continue
            text = f"You: {r.replace('_', ' ')} on {co}"
        elif t == "handoff":
            text = f"Handed {co} to you: {r}" if r else f"Handed {co} to you"
        else:
            text = f"{t.replace('_', ' ').capitalize()}: {co}" + (f" ({r})" if r else "")
        if text == last:
            continue
        last = text
        out.append({"at": e["at"], "text": text, "strong": "Deliberately" in text})
        if len(out) >= limit:
            break
    return out


def _meetings(flows: dict) -> list[dict]:
    rows = _rows("SELECT flow_id, start_utc, end_utc, status, calendar_event_id, meeting_link, attendee_email "
                 "FROM bookings ORDER BY start_utc")
    out = []
    for b in rows:
        f = flows.get(b["flow_id"]) or {}
        out.append({"company": f.get("company"), "contact": f.get("contact"), "start": b["start_utc"],
                    "end": b["end_utc"], "status": b["status"], "link": b["meeting_link"],
                    "invite": "Sent" if b["calendar_event_id"] else "Not sent"})
    return out


def _counters() -> dict:
    with db.connect() as c:
        sent = c.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND COALESCE(flow_id,'')<>''").fetchone()[0]
        replies = c.execute("SELECT COUNT(*) FROM messages WHERE direction='in' AND COALESCE(flow_id,'')<>'' AND "
                            "(classified_intent IS NULL OR classified_intent NOT IN ('bounce','auto_reply'))"
                            ).fetchone()[0]
        booked = c.execute("SELECT COUNT(DISTINCT flow_id) FROM bookings WHERE status NOT IN ('cancelled','canceled')"
                           ).fetchone()[0]
        drafts = c.execute("SELECT d.flow_id, d.created_at, m.at FROM flow_drafts d JOIN messages m "
                           "ON m.id=d.last_inbound_id WHERE d.kind<>'first_touch'").fetchall()
        seen = c.execute("SELECT flow_id, at FROM thread_events WHERE event_type='inbound'").fetchall()
    picked: dict[str, list] = {}
    for fid, at in seen:
        if _ts(at):
            picked.setdefault(fid, []).append(_ts(at))
    secs = []
    for fid, created, msg_at in drafts:
        done, sent_at = _ts(created), _ts(msg_at)
        if not done or not sent_at:
            continue
        # the reply was picked up at the first inbound event after it arrived; the agent's time starts there
        start = min((t for t in picked.get(fid, []) if sent_at <= t <= done), default=sent_at)
        secs.append((done - start).total_seconds())
    return {"emails_sent": sent, "replies": replies, "meetings": booked,
            "avg_reply_seconds": round(sum(secs) / len(secs), 1) if secs else None, "reply_samples": len(secs)}


@router.get("/api/demo/board")
def board():
    _ensure()
    from .outreach import settings
    flows = _flows()
    readings = _readings()
    replies = _replies(readings)
    by_flow: dict[str, list] = {}
    for r in replies:
        by_flow.setdefault(r["flow_id"], []).append(r)
    counts = {r["flow_id"]: r["n"] for r in _rows("SELECT flow_id, COUNT(*) AS n FROM messages GROUP BY flow_id")}
    last_at = {r["flow_id"]: r["at"] for r in _rows("SELECT flow_id, MAX(at) AS at FROM messages GROUP BY flow_id")}
    convs = []
    for fid, f in flows.items():
        last = (by_flow.get(fid) or [None])[-1]
        lab = last["agent"] if last else None
        convs.append({"flow_id": fid, "company": f["company"], "contact": f["contact"], "emails": counts.get(fid, 0),
                      "label": LABEL.get(lab) if lab else ("Booked" if f["state"] in ("booked", "change_pending")
                                                          else "Awaiting reply"),
                      "label_key": lab or ("booked" if f["state"] in ("booked", "change_pending") else "waiting"),
                      "state": f["state"], "last_at": last_at.get(fid) or f["updated_at"]})
    convs.sort(key=lambda x: x["last_at"] or "", reverse=True)
    scored = [r for r in replies if r["score"] is not None]
    reading_now = _kick()
    return {
        "header": {"sender_name": settings.SENDER_NAME, "sender_email": settings.SENDER_EMAIL,
                   "redirect": settings.DEMO_REDIRECT_TO or None},
        "icp": _icp(), "review": _review_queue(flows), "counters": _counters(), "conversations": convs,
        "actions": _actions(flows), "meetings": _meetings(flows),
        "disagreement": {"points": [{"n": i + 1, **r, "company": (flows.get(r["flow_id"]) or {}).get("company")}
                                    for i, r in enumerate(scored)],
                         "average": round(sum(r["score"] for r in scored) / len(scored), 2) if scored else None,
                         "pending": len(replies) - len(scored), "reading": reading_now},
        "now": _now(),
    }


def _strip_banner(body: str | None) -> str:
    text = (body or "").strip()
    if text.startswith("[DEMO REDIRECT]"):
        text = text.split("\n\n", 1)[1] if "\n\n" in text else ""
    return text.strip()


def _clean_inbound(body: str | None) -> str:
    text = (body or "").replace("\r\n", "\n")
    m = re.search(r"\n\s*On .{5,200}wrote:", text, re.S)
    return (text[:m.start()] if m else text).strip()


@router.get("/api/demo/thread/{flow_id}")
def thread(flow_id: str):
    _ensure()
    flows = _flows()
    if flow_id not in flows:
        raise HTTPException(404, "No such conversation")
    msgs = _rows("SELECT id, direction, kind, at, subject, body, body_clean, classified_intent, confidence "
                 "FROM messages WHERE flow_id=? ORDER BY at, id", (flow_id,))
    chain = [{"id": m["id"], "direction": m["direction"], "kind": m["kind"], "at": m["at"], "subject": m["subject"],
              "body": (m["body_clean"] or _clean_inbound(m["body"])) if m["direction"] == "in" else _strip_banner(m["body"])}
             for m in msgs]
    last = next((m for m in reversed(msgs) if m["direction"] == "in" and m["classified_intent"]
                 and m["classified_intent"] != "bounce"), None)
    reading = None
    if last:
        agent = AGENT.get(last["classified_intent"], "unclear")
        dec = _rows("SELECT output_json FROM decisions WHERE flow_id=? AND prompt_name='classifier' AND created_at>=? "
                    "ORDER BY created_at LIMIT 1", (flow_id, last["at"]))
        out = json.loads(dec[0]["output_json"]) if dec and dec[0]["output_json"] else {}
        also_asked = False
        if last["classified_intent"] == "question" and out.get("secondary_intent") == "interested":
            # D118: "question + wants the call" is routed as a question (so it gets answered first), but the lead
            # IS interested: show that, with the question as a note.
            agent, also_asked = "interested", True
        rd = (_rows("SELECT * FROM reply_readings WHERE message_id=?", (last["id"],)) or [None])[0]
        text = last["body_clean"] or _clean_inbound(last["body"])
        quote = _in_text(out.get("quote") or "", text) or _in_text((rd or {}).get("quote") or "", text)
        score = round(abs(POS[agent] - POS[rd["label"]]), 2) if rd and agent in POS and rd["label"] in POS else None
        reading = {"label": LABEL.get(agent, agent), "label_key": agent, "raw_intent": last["classified_intent"],
                   "confidence": last["confidence"],
                   "others": [LABEL[k] for k in MAIN if k != agent],
                   "reason": (out.get("summary") or "") + (" (also asked a question; the agent answers it first)"
                                                           if also_asked else ""),
                   "quote": quote or _deciding_sentence(text),
                   "quote_from": "model" if quote else "the deciding sentence",
                   "reader": {"label": LABEL.get(rd["label"]), "reason": rd["reason"], "judge": rd["judge"],
                              "score": score} if rd else None}
    f = flows[flow_id]
    return {"flow_id": flow_id, "company": f["company"], "contact": f["contact"], "state": f["state"],
            "chain": chain, "reading": reading}

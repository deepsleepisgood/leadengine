"""Dashboard API for phases 4-5 (section 9): inbox, thread view + flow card, review queue, handoffs,
the person queue, service health, today counts, CRM export, and the human actions.

Read-only endpoints are plain SQL on the fixed schema (flow/schema.py). Actions that need another
agent's module import it lazily inside the handler and answer HTTP 503 with a clear message when that
module or function isn't available yet. Mounted by web.py (wave 2): `app.include_router(flow_router)`."""
from __future__ import annotations

import difflib
import importlib
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from .. import db
from . import config as fcfg

router = APIRouter()

TERMINAL = {"call_held", "closed_not_interested", "closed_no_response", "closed_wrong_person", "closed_cancelled",
            "suppressed"}
BOOKED = {"booked", "change_pending", "reschedule_offered"}
HUMAN_STATES = {"handed_to_human", "paused", "no_show"}
FLOW_ACTIONS = {"pause", "take_over", "resume", "close", "park"}
SERVICES = ["llm", "gmail_send", "gmail_read", "calendar", "hunter", "crm", "network"]
# Settings-table keys shared with the engine / watchdog (outreach `settings` table, JSON values).
SCOPES_KEY = "autopilot_scopes"          # {"first_touch": false, "follow_ups": false, ...}
GLOBAL_PAUSE_KEY = "global_pause"        # true/false, or {"on": bool, "reason": str, "at": iso}
PURPOSE_FOR_KIND = {"win_back": "conversation", "follow_up": "follow_up", "conversation": "conversation", "reply": "conversation",
                    "clarify": "conversation", "slot_offer": "slots", "slot_nudge": "slots",
                    "booked_change": "booked_change", "handoff_summary": "handoff", "closing": "conversation",
                    "courtesy_close": "conversation"}


# --- helpers -------------------------------------------------------------------------------------
def _now() -> datetime:
    try:
        from . import clock
        return clock.now()
    except Exception:
        return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_iso() -> str:
    return _iso(_now())


def _load(module: str):
    """Import leadengine.flow.<module>. Separate function so tests can patch it."""
    return importlib.import_module(f"leadengine.flow.{module}")


def _need(module: str, func: str):
    try:
        mod = _load(module)
    except ImportError as e:
        raise HTTPException(503, f"flow.{module} is not available yet ({e}); this action needs flow.{module}.{func}()")
    fn = getattr(mod, func, None)
    if not callable(fn):
        raise HTTPException(503, f"flow.{module}.{func}() is not available yet")
    return fn


def _optional(module: str, func: str):
    try:
        fn = getattr(_load(module), func, None)
    except ImportError:
        return None
    return fn if callable(fn) else None


def _j(v, default):
    if v in (None, ""):
        return default
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


def _rows(sql: str, args=()) -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute(sql, args)]


def _one(sql: str, args=()) -> dict | None:
    with db.connect() as c:
        r = c.execute(sql, args).fetchone()
    return dict(r) if r else None


def _setting(key: str, default=None):
    r = _one("SELECT value FROM settings WHERE key=?", (key,))
    return _j(r["value"], default) if r else default


def _set_setting(key: str, value) -> None:
    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES (?,?,?)",
                  (key, json.dumps(value), _now_iso()))


def _flow_row(flow_id: str) -> dict:
    r = _one("SELECT * FROM flow_state WHERE flow_id=?", (flow_id,))
    if not r:
        raise HTTPException(404, "flow not found")
    r["state"] = _j(r.pop("state_json"), {})
    return r


def _companies(ids) -> dict:
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    return {r["id"]: r for r in _rows(f"SELECT id, name, domain, score, tier FROM companies WHERE id IN ({marks})", ids)}


def _contacts(ids) -> dict:
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    return {r["id"]: r for r in _rows(f"SELECT id, name, title, email FROM contacts WHERE id IN ({marks})", ids)}


def _human_event(action: str, **data) -> dict:
    return {"type": "human", "at": _now_iso(), "actor": "human",
            "data": {"action": action, **{k: v for k, v in data.items() if v not in (None, "")}}}


def _apply_human(flow_id: str, event: dict) -> dict:
    """Prefer the engine (it also runs the effects through the outbox); else flowstore.step."""
    run = _optional("engine", "apply_human")
    if run:
        res = run(flow_id, event)
    else:
        res = _need("flowstore", "step")(flow_id, event)
    state, effects = (res if isinstance(res, tuple) else (res, []))
    return {"ok": True, "state": ((state or {}).get("st") or {}).get("state"), "effects": effects,
            "effects_run": bool(run)}


def _sync_crm(flow_id: str) -> None:
    try:
        from .crm.sync import sync_flow
        sync_flow(flow_id)
    except Exception:
        pass   # never blocks a human action


# --- read: inbox ---------------------------------------------------------------------------------
def _inbox_rows() -> list[dict]:
    flows = _rows("SELECT f.flow_id, f.company_id, f.contact_id, f.rev, f.active, f.state_json, f.updated_at, "
                  "t.intent_last, t.last_inbound_at, t.last_outbound_at FROM flow_state f "
                  "LEFT JOIN threads t ON t.flow_id = f.flow_id ORDER BY f.updated_at DESC")
    cos = _companies(f["company_id"] for f in flows)
    cts = _contacts(f["contact_id"] for f in flows)
    last = {r["flow_id"]: r for r in _rows(
        "SELECT m.flow_id, m.direction, m.at, m.subject, m.kind, COALESCE(m.body_clean, m.body) AS text FROM messages m "
        "JOIN (SELECT flow_id, MAX(at) AS at FROM messages GROUP BY flow_id) x ON x.flow_id=m.flow_id AND x.at=m.at")}
    open_q = {r["flow_id"]: r["n"] for r in _rows(
        "SELECT flow_id, COUNT(*) AS n FROM queue_items WHERE resolved_at IS NULL AND flow_id IS NOT NULL GROUP BY flow_id")}
    drafts = {r["flow_id"]: r["n"] for r in _rows(
        "SELECT flow_id, COUNT(*) AS n FROM flow_drafts WHERE status IN ('review','held') GROUP BY flow_id")}
    out = []
    for f in flows:
        s = _j(f["state_json"], {})
        st = s.get("st") or {}
        state = st.get("state") or ""
        lm = last.get(f["flow_id"])
        co, ct = cos.get(f["company_id"]) or {}, cts.get(f["contact_id"]) or {}
        needs_me = (st.get("owner") == "human" or state in HUMAN_STATES or open_q.get(f["flow_id"], 0) > 0
                    or drafts.get(f["flow_id"], 0) > 0)
        if state in TERMINAL:
            bucket = "closed"
        elif needs_me:
            bucket = "needs_me"
        elif state in BOOKED:
            bucket = "booked"
        else:
            bucket = "waiting"
        out.append({"flow_id": f["flow_id"], "company_id": f["company_id"], "company": co.get("name"),
                    "score": co.get("score"), "tier": co.get("tier") or (s.get("who") or {}).get("tier"),
                    "contact": ct.get("name") or (s.get("who") or {}).get("name"), "contact_title": ct.get("title"),
                    "state": state, "owner": st.get("owner") or "agent", "urgent": bool(st.get("urgent")),
                    "next_action_at": st.get("next_at"), "next_action": st.get("next_act"),
                    "intent_last": f.get("intent_last"), "rev": f["rev"], "active": bool(f["active"]),
                    "open_items": open_q.get(f["flow_id"], 0), "drafts_waiting": drafts.get(f["flow_id"], 0),
                    "bucket": bucket, "updated_at": f["updated_at"],
                    "last_message": ({"dir": lm["direction"], "at": lm["at"], "subject": lm["subject"], "kind": lm["kind"],
                                      "snippet": (lm["text"] or "").strip().replace("\n", " ")[:140]} if lm else None)})
    return out


@router.get("/api/flow/inbox")
def inbox(filter: str | None = None):
    rows = _inbox_rows()
    counts = {k: sum(1 for r in rows if r["bucket"] == k) for k in ("needs_me", "waiting", "booked", "closed")}
    if filter:
        if filter not in counts:
            raise HTTPException(400, "filter must be needs_me, waiting, booked or closed")
        rows = [r for r in rows if r["bucket"] == filter]
    return {"rows": rows, "counts": counts, "total": sum(counts.values())}


# --- read: review / handoffs / queue / health / today / csv (before /{flow_id}) -------------------
def _validation(draft_ids) -> dict:
    ids = sorted(set(draft_ids))
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    out: dict = {}
    for v in _rows(f"SELECT draft_id, check_name, passed, detail, created_at FROM validation_results "
                   f"WHERE draft_id IN ({marks}) ORDER BY id", ids):
        out.setdefault(v["draft_id"], []).append({"check": v["check_name"], "passed": bool(v["passed"]),
                                                  "detail": v["detail"]})
    return out


def _draft_out(d: dict, val: dict) -> dict:
    d = dict(d)
    d["model_json"] = _j(d.get("model_json"), {})
    d["claims"] = _j(d.pop("claims_json", None), [])
    d["slots"] = _j(d.pop("slots_json", None), [])
    d["validation"] = val.get(d["id"], [])
    d["checks_failed"] = [v["check"] for v in d["validation"] if not v["passed"]]
    d["edited"] = bool(d.get("ai_body")) and (d.get("ai_body") != d.get("body") or d.get("ai_subject") != d.get("subject"))
    return d


@router.get("/api/flow/review")
def review():
    drafts = _rows("SELECT d.*, f.company_id, f.contact_id FROM flow_drafts d LEFT JOIN flow_state f ON f.flow_id=d.flow_id "
                   "WHERE d.status IN ('review','held') ORDER BY d.created_at")
    val = _validation(d["id"] for d in drafts)
    cos, cts = _companies(d["company_id"] for d in drafts), _contacts(d["contact_id"] for d in drafts)
    rows = []
    for d in drafts:
        o = _draft_out(d, val)
        o["company"] = (cos.get(d["company_id"]) or {}).get("name")
        o["contact"] = (cts.get(d["contact_id"]) or {}).get("name")
        rows.append(o)
    return {"rows": rows, "count": len(rows)}


@router.get("/api/flow/handoffs")
def handoffs(include_resolved: bool = False):
    where = "" if include_resolved else "WHERE h.resolved_at IS NULL"
    hs = _rows(f"SELECT h.*, f.company_id, f.contact_id, f.state_json FROM handoffs h "
               f"LEFT JOIN flow_state f ON f.flow_id=h.flow_id {where} ORDER BY h.created_at DESC")
    cos, cts = _companies(h["company_id"] for h in hs), _contacts(h["contact_id"] for h in hs)
    rows = []
    for h in hs:
        s = _j(h.pop("state_json"), {})
        rows.append({**h, "summary": _j(h.pop("summary_json"), {}), "company": (cos.get(h["company_id"]) or {}).get("name"),
                     "contact": (cts.get(h["contact_id"]) or {}).get("name"), "state": (s.get("st") or {}).get("state")})
    return {"rows": rows, "count": len(rows)}


@router.get("/api/flow/queue")
def queue():
    items = _rows("SELECT q.*, f.company_id FROM queue_items q LEFT JOIN flow_state f ON f.flow_id=q.flow_id "
                  "WHERE q.resolved_at IS NULL ORDER BY q.urgent DESC, (q.due_at IS NULL), q.due_at, q.created_at")
    cos = _companies(i["company_id"] for i in items)
    rows = [{**i, "urgent": bool(i["urgent"]), "payload": _j(i.pop("payload_json"), {}),
             "company": (cos.get(i["company_id"]) or {}).get("name")} for i in items]
    return {"rows": rows, "count": len(rows), "urgent": sum(1 for r in rows if r["urgent"])}


def autopilot_scopes() -> dict:
    stored = _setting(SCOPES_KEY, {}) or {}
    return {s: bool(stored.get(s, False)) for s in fcfg.AUTOPILOT_SCOPES}


def global_pause() -> dict:
    v = _setting(GLOBAL_PAUSE_KEY, False)
    if isinstance(v, dict):
        return {"on": bool(v.get("on")), "reason": v.get("reason"), "at": v.get("at")}
    return {"on": bool(v), "reason": None, "at": None}


def conversation_unlock() -> dict:
    """conversation_replies stays locked until enough agent replies were reviewed with a low edit rate (section 6)."""
    rows = _rows("SELECT subject, body, ai_subject, ai_body FROM flow_drafts WHERE kind IN ('conversation','reply') "
                 "AND status IN ('approved','queued','sent')")
    edited = sum(1 for r in rows if r["ai_body"] and (r["ai_body"] != r["body"]))
    rate = edited / len(rows) if rows else None
    need = fcfg.CONVERSATION_UNLOCK_REVIEWED
    ok = len(rows) >= need and rate is not None and rate <= 0.3
    return {"reviewed": len(rows), "needed": need, "edit_rate": rate, "unlocked": ok,
            "reason": None if ok else f"needs {need} reviewed agent replies with an edit rate of 30% or less "
                                      f"({len(rows)} reviewed so far)"}


@router.get("/api/flow/health")
def health():
    stored = {r["service"]: r for r in _rows("SELECT * FROM service_health")}
    now = _now_iso()
    services = []
    for name in list(dict.fromkeys(SERVICES + list(stored))):
        r = stored.get(name) or {"service": name, "status": "ok"}
        status = r.get("status") or "ok"
        if status == "open" and r.get("open_until") and r["open_until"] <= now:
            status = "half_open"
        label = {"ok": "ok", "needs_reauth": "needs reconnect", "half_open": "retrying soon"}.get(
            status, f"paused until {r.get('open_until')}" if r.get("open_until") else "paused")
        services.append({**r, "service": name, "status": status, "label": label,
                         "needs_reconnect": status == "needs_reauth"})
    crm_warn = _rows("SELECT company_id, crm_system, attempts, last_error, next_retry_at, last_synced_at FROM crm_links "
                     "WHERE last_error IS NOT NULL ORDER BY company_id")
    return {"services": services, "global_pause": global_pause(), "autopilot": autopilot_scopes(),
            "scopes": fcfg.AUTOPILOT_SCOPES, "conversation_unlock": conversation_unlock(), "crm_warnings": crm_warn,
            "crm_provider": fcfg.CRM_PROVIDER}


@router.get("/api/flow/today")
def today():
    now = _now()
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + timedelta(days=1)
    week0 = day0 - timedelta(days=day0.weekday())
    week1 = week0 + timedelta(days=7)
    rows = _inbox_rows()
    replies = sum(1 for r in rows if r["last_message"] and r["last_message"]["dir"] == "in" and r["state"] not in TERMINAL)
    drafts = _one("SELECT COUNT(*) AS n FROM flow_drafts WHERE status IN ('review','held')")["n"]
    fu_due = sum(1 for r in rows if r["state"] not in TERMINAL and r["next_action_at"]
                 and "follow_up" in (r["next_action"] or "") and r["next_action_at"] < _iso(day1))
    calls = _rows("SELECT b.flow_id, b.start_utc, b.end_utc, b.status, f.company_id FROM bookings b "
                  "LEFT JOIN flow_state f ON f.flow_id=b.flow_id WHERE b.status IN ('booked','moved') "
                  "AND b.start_utc >= ? AND b.start_utc < ? ORDER BY b.start_utc", (_iso(week0), _iso(week1)))
    # Urgent banner: open urgent queue items and flows flagged urgent, with the call time for a countdown.
    q_urgent = _rows("SELECT id, flow_id, kind, reason, due_at, created_at FROM queue_items "
                     "WHERE resolved_at IS NULL AND urgent=1 ORDER BY (due_at IS NULL), due_at, created_at")
    flagged = [r for r in rows if r["urgent"] and r["state"] not in TERMINAL]
    fids = {u["flow_id"] for u in q_urgent if u["flow_id"]} | {r["flow_id"] for r in flagged}
    call_at = {}
    if fids:
        marks = ",".join("?" for _ in fids)
        for b in _rows(f"SELECT flow_id, start_utc FROM bookings WHERE flow_id IN ({marks}) AND status IN ('booked','moved') "
                       f"ORDER BY start_utc", sorted(fids)):
            call_at.setdefault(b["flow_id"], b["start_utc"])
    names = {r["flow_id"]: r["company"] for r in rows}
    urgent = [{"queue_id": u["id"], "flow_id": u["flow_id"], "kind": u["kind"], "reason": u["reason"],
               "company": names.get(u["flow_id"]), "call_at": call_at.get(u["flow_id"]) or u["due_at"]} for u in q_urgent]
    seen = {u["flow_id"] for u in urgent}
    urgent += [{"queue_id": None, "flow_id": r["flow_id"], "kind": "urgent", "reason": r["next_action"] or r["state"],
                "company": r["company"], "call_at": call_at.get(r["flow_id"])} for r in flagged if r["flow_id"] not in seen]
    cos = _companies(c["company_id"] for c in calls)
    return {"replies_waiting": replies, "drafts_waiting": drafts, "followups_due_today": fu_due,
            "calls_this_week": len(calls), "now": _iso(now),
            "calls": [{**c, "company": (cos.get(c["company_id"]) or {}).get("name")} for c in calls],
            "urgent": urgent}


@router.get("/api/flow/calls")
def calls(past_days: int = 14):
    """Booked calls for the Calls tab: upcoming first (soonest at the top), then the last `past_days` days."""
    now = _now()
    since = _iso(now - timedelta(days=max(0, min(int(past_days), 90))))
    rows = _rows("SELECT b.id, b.flow_id, b.start_utc, b.end_utc, b.status, b.meeting_link, b.calendar_event_id, "
                 "f.company_id, f.contact_id, f.state_json FROM bookings b LEFT JOIN flow_state f ON f.flow_id=b.flow_id "
                 "WHERE b.status IN ('booked','moved','cancelled') AND b.end_utc >= ? ORDER BY b.start_utc", (since,))
    cos = _companies(r["company_id"] for r in rows)
    cts = _contacts(r["contact_id"] for r in rows)
    now_s = _iso(now)
    out = []
    for r in rows:
        st = _j(r.pop("state_json"), {}) or {}
        co, ct = cos.get(r["company_id"]) or {}, cts.get(r["contact_id"]) or {}
        flow_state = (st.get("st") or {}).get("state")
        outcome = ("cancelled" if r["status"] == "cancelled" else
                   "held" if flow_state == "call_held" else "no_show" if flow_state == "no_show" else
                   "upcoming" if r["end_utc"] >= now_s else "done")
        out.append({**r, "company": co.get("name"), "domain": co.get("domain"), "tier": co.get("tier"),
                    "score": co.get("score"), "contact": ct.get("name") or (st.get("who") or {}).get("name"),
                    "contact_title": ct.get("title"), "lead_tz": (st.get("who") or {}).get("tz"),
                    "flow_state": flow_state, "moved": r["status"] == "moved", "outcome": outcome,
                    "real_calendar": bool(r["calendar_event_id"]) and not str(r["calendar_event_id"]).startswith("fev_")})
    upcoming = [r for r in out if r["outcome"] == "upcoming"]
    past = sorted((r for r in out if r["outcome"] != "upcoming"), key=lambda r: r["start_utc"], reverse=True)
    return {"now": now_s, "my_tz": fcfg.MY_TZ, "upcoming": upcoming, "past": past}


@router.get("/api/flow/crm.csv")
def crm_csv():
    from .crm.local import export_csv
    return Response(export_csv(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=crm.csv"})


# --- read: thread view + flow card ---------------------------------------------------------------
def _cell(v) -> str:
    if v is None:
        return "–"
    if isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) for x in v):
        return f"{v[0]}/{v[1]}"
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"))
    return str(v)


def card_matrix(state: dict) -> list[dict]:
    """The flow state as rows: facet, then key/value cells; table facets (slots, msgs) keep cols+rows."""
    out = []
    for facet in ("who", "st", "n", "book", "facts", "risk", "crm"):
        v = state.get(facet)
        if isinstance(v, dict) and v:
            out.append({"facet": facet, "cells": [[k, _cell(x)] for k, x in v.items()]})
    for facet in ("slots", "msgs"):
        v = state.get(facet)
        if isinstance(v, dict) and v.get("rows"):
            out.append({"facet": facet, "cols": v.get("cols") or [], "rows": [[_cell(x) for x in r] for r in v["rows"]]})
    if state.get("obj"):
        out.append({"facet": "obj", "cols": ["t", "n", "done"],
                    "rows": [[_cell(o.get("t")), _cell(o.get("n")), _cell(o.get("done"))] for o in state["obj"]
                             if isinstance(o, dict)]})
    return out


@router.get("/api/flow/company/{company_id}")
def company_thread(company_id: int):
    """The company's conversation for the side panel: its active flow (else the latest one), or flow_id None
    while no first email has been sent."""
    r = _one("SELECT flow_id FROM flow_state WHERE company_id=? ORDER BY active DESC, updated_at DESC LIMIT 1",
             (company_id,))
    return thread(r["flow_id"]) if r else {"flow_id": None, "company_id": company_id}


@router.get("/api/flow/{flow_id}")
def thread(flow_id: str):
    f = _flow_row(flow_id)
    state = f["state"]
    st = state.get("st") or {}
    company = db.get_company(f["company_id"]) or {}
    contact = _contacts([f["contact_id"]]).get(f["contact_id"]) or company.get("poc")
    messages = _rows("SELECT id, direction, kind, from_addr, to_addr, subject, body, body_clean, at, draft_id, "
                     "classified_intent, confidence, model FROM messages WHERE flow_id=? ORDER BY at, id", (flow_id,))
    events = _rows("SELECT seq, at, event_type, from_state, to_state, reason, actor, payload_json FROM thread_events "
                   "WHERE flow_id=? ORDER BY seq", (flow_id,))
    for e in events:
        e["payload"] = _j(e.pop("payload_json"), {})
    decisions = _rows("SELECT * FROM decisions WHERE flow_id=? ORDER BY id DESC LIMIT 50", (flow_id,))
    for d in decisions:
        d["output"] = _j(d.pop("output_json"), d.get("output_json"))
        d["cached"] = bool(d["cached"])
    drafts = _rows("SELECT * FROM flow_drafts WHERE flow_id=? ORDER BY id DESC", (flow_id,))
    val = _validation(d["id"] for d in drafts)
    last_in = next((m for m in reversed(messages) if m["direction"] == "in"), None)
    cls_dec = next((d for d in decisions if (d.get("prompt_name") or "").startswith("classifier")), None)
    classifier = None
    if last_in or cls_dec:
        out = cls_dec["output"] if cls_dec and isinstance(cls_dec["output"], dict) else {}
        classifier = {"message_id": last_in["id"] if last_in else None,
                      "intent": (last_in or {}).get("classified_intent") or out.get("intent"),
                      "confidence": (last_in or {}).get("confidence") if (last_in or {}).get("confidence") is not None
                      else out.get("confidence"),
                      "model": (last_in or {}).get("model") or (cls_dec or {}).get("model"), "output": out}
    claims = set((state.get("facts") or {}).get("claims") or [])
    evidence = []
    for key, ev in (company.get("evidence") or {}).items():
        if isinstance(ev, dict):
            for n, item in enumerate(ev.get("evidence") or []):
                evidence.append({"key": key, "text": item.get("text"), "url": item.get("url"),
                                 "used": key in claims or f"{key}#{n}" in claims})
    # "Why did it send this?": for every outbound message, the draft and the decisions behind it.
    why = []
    for m in messages:
        if m["direction"] != "out":
            continue
        d = next((x for x in drafts if x["id"] == m["draft_id"]), None)
        why.append({"message_id": m["id"], "at": m["at"], "kind": m["kind"], "subject": m["subject"],
                    "draft_id": m["draft_id"], "prompt": f"{d['prompt_name']} v{d['prompt_version']}" if d and d.get("prompt_name") else None,
                    "validation": val.get(m["draft_id"], []),
                    "decisions": [x for x in decisions if d and x.get("prompt_name") == d.get("prompt_name")][:3],
                    "event": next((e for e in events if e["event_type"] == "sent"
                                   and (e["payload"] or {}).get("msg_id") == m["id"]), None)})
    return {
        "flow_id": flow_id, "rev": f["rev"], "active": bool(f["active"]), "created_at": f["created_at"],
        "updated_at": f["updated_at"],
        "company": {k: company.get(k) for k in ("id", "name", "domain", "website", "score", "tier", "one_liner")},
        "contact": contact, "state": st.get("state"), "owner": st.get("owner") or "agent", "urgent": bool(st.get("urgent")),
        "next_action": {"at": st.get("next_at"), "action": st.get("next_act")},
        "messages": messages, "classifier": classifier, "evidence": evidence,
        "card": card_matrix(state), "raw": state, "events": events, "decisions": decisions, "why": why,
        "drafts": [_draft_out(d, val) for d in drafts],
        "booking": _one("SELECT * FROM bookings WHERE flow_id=? ORDER BY id DESC LIMIT 1", (flow_id,)),
        "handoff": _one("SELECT * FROM handoffs WHERE flow_id=? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1", (flow_id,)),
        "queue": _rows("SELECT * FROM queue_items WHERE flow_id=? AND resolved_at IS NULL ORDER BY id", (flow_id,)),
        "crm": _one("SELECT * FROM crm_records WHERE company_id=?", (f["company_id"],)),
    }


# --- actions -------------------------------------------------------------------------------------
class FlowActionIn(BaseModel):
    until: str | None = None
    note: str | None = None


class DraftEditIn(BaseModel):
    subject: str
    body: str


class ApproveIn(BaseModel):
    override: bool = False


class ResolveIn(BaseModel):
    resolution: str
    until: str | None = None
    note: str | None = None


class ToggleIn(BaseModel):
    on: bool
    reason: str | None = None


class ScopeIn(BaseModel):
    scope: str
    on: bool


@router.post("/api/flow/{flow_id}/send_now")
def send_now(flow_id: str):
    """Thread-view "Send now": approve the newest draft waiting for this flow."""
    _flow_row(flow_id)
    d = _one("SELECT id FROM flow_drafts WHERE flow_id=? AND status IN ('review','held','approved') ORDER BY id DESC LIMIT 1",
             (flow_id,))
    if not d:
        raise HTTPException(400, "No draft is waiting for this flow")
    return approve(d["id"], ApproveIn())


class BookIn(BaseModel):
    start: str                 # "2026-12-23T16:00" (local, in `tz`) or a full ISO time with offset
    tz: str | None = None      # default: MY_TZ


@router.post("/api/flow/{flow_id}/book")
def book_by_hand(flow_id: str, body: BookIn):
    """Panel "Book a time": a person agreed a time by hand; book it and let the agent confirm it (D103)."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    _flow_row(flow_id)
    try:
        d = datetime.fromisoformat(body.start.strip().replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZoneInfo(body.tz or fcfg.MY_TZ))
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Give the time as YYYY-MM-DDTHH:MM")
    run = _need("engine", "book_time")
    res = run(flow_id, d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if not res.get("ok"):
        raise HTTPException(400, res.get("reason") or "could not book")
    _sync_crm(flow_id)
    return res


@router.post("/api/flow/{flow_id}/{action}")
def flow_action(flow_id: str, action: str, body: FlowActionIn | None = None):
    if action not in FLOW_ACTIONS:
        raise HTTPException(404, f"unknown action {action}")
    _flow_row(flow_id)
    body = body or FlowActionIn()
    if action == "park" and not body.until:
        raise HTTPException(400, "Park needs a date (until)")
    res = _apply_human(flow_id, _human_event(action, until=body.until, note=body.note))
    _sync_crm(flow_id)
    return res


def _draft(draft_id: int) -> dict:
    d = _one("SELECT * FROM flow_drafts WHERE id=?", (draft_id,))
    if not d:
        raise HTTPException(404, "draft not found")
    return d


@router.post("/api/flow/review/{draft_id}/approve")
def approve(draft_id: int, body: ApproveIn | None = None):
    d = _draft(draft_id)
    if d["status"] not in ("review", "held", "approved"):
        raise HTTPException(400, f"This draft is already {d['status']}")
    failed = [v["check"] for v in _validation([draft_id]).get(draft_id, []) if not v["passed"]]
    if failed and not (body and body.override):
        raise HTTPException(400, "Checks failed: " + ", ".join(failed) + ". Edit the draft, or approve with override.")
    engine_approve = _optional("engine", "approve_draft")
    if engine_approve:   # captures the edit (AI text vs final text) and sets the Message-ID for threading
        try:
            res = engine_approve(draft_id, actor="human_override" if failed else "human")
        except ValueError as e:
            raise HTTPException(400, str(e))
        _wake_engine()
        return res
    enqueue = _need("outbox", "enqueue")
    oid = enqueue(d["flow_id"], d["step_key"], d["kind"], draft_id)
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET status=?, hold_reason=NULL, updated_at=? WHERE id=?",
                  ("queued" if oid else "approved", _now_iso(), draft_id))
        c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, final_action, validators_passed, created_at) "
                  "VALUES (?,?,?,?,?,?)", (d["flow_id"], d.get("prompt_name"), d.get("prompt_version"),
                                           "human_approved" + ("_override" if failed else ""), int(not failed), _now_iso()))
    _wake_engine()
    return {"ok": True, "outbox_id": oid, "status": "queued" if oid else "approved",
            "note": None if oid else "an outbox row for this step already exists (exactly-once)"}


def _wake_engine() -> None:
    """D118: send an approved email on the next pass right away (the serve loop), not after the poll interval."""
    try:
        from .. import web
        web.wake()
    except Exception:  # noqa: BLE001
        pass


@router.put("/api/flow/review/{draft_id}")
def edit(draft_id: int, body: DraftEditIn):
    d = _draft(draft_id)
    if d["status"] not in ("review", "held", "approved"):
        raise HTTPException(400, f"This draft is already {d['status']}")
    if not body.subject.strip() or not body.body.strip():
        raise HTTPException(400, "Subject and body cannot be empty")
    ai_subject, ai_body = d.get("ai_subject") or d.get("subject"), d.get("ai_body") or d.get("body")
    a, b = (ai_body or "").split(), body.body.split()
    ops = difflib.SequenceMatcher(None, a, b).get_opcodes()
    summary = {"words_added": sum(j2 - j1 for t, i1, i2, j1, j2 in ops if t in ("insert", "replace")),
               "words_removed": sum(i2 - i1 for t, i1, i2, j1, j2 in ops if t in ("delete", "replace")),
               "subject_changed": body.subject.strip() != (ai_subject or "").strip(),
               "ratio": round(difflib.SequenceMatcher(None, a, b).ratio(), 3)}
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET subject=?, body=?, ai_subject=?, ai_body=?, status='review', updated_at=? WHERE id=?",
                  (body.subject.strip(), body.body, ai_subject, ai_body, _now_iso(), draft_id))
        c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, output_json, final_action, created_at) "
                  "VALUES (?,?,?,?,?,?)", (d["flow_id"], d.get("prompt_name"), d.get("prompt_version"),
                                           json.dumps({"edit_summary": summary}), "human_edit", _now_iso()))
    revalidated = _revalidate(draft_id)
    return {"ok": True, "edit_summary": summary, "revalidated": revalidated,
            "draft": _draft_out(_draft(draft_id), _validation([draft_id]))}


def _revalidate(draft_id: int) -> bool:
    """Re-run the code checks on edited text when validators + context are available. False = old results kept."""
    validate = _optional("validators", "validate") or _optional("writers", "validate")
    context_for = _optional("state", "context_for")
    if not (validate and context_for):
        return False
    d = _draft(draft_id)
    try:
        ctx = context_for(_flow_row(d["flow_id"])["state"], PURPOSE_FOR_KIND.get(d["kind"], "conversation"))
        draft = {**_j(d.get("model_json"), {}), "subject": d["subject"], "body": d["body"],
                 "claims_used": _j(d.get("claims_json"), [])}
        checks = validate(draft, ctx)
    except Exception:
        return False
    now = _now_iso()
    with db.connect() as c:
        c.execute("DELETE FROM validation_results WHERE draft_id=?", (draft_id,))
        for x in checks:
            c.execute("INSERT INTO validation_results(draft_id, check_name, passed, detail, created_at) VALUES (?,?,?,?,?)",
                      (draft_id, x.get("check"), int(bool(x.get("passed"))), x.get("detail"), now))
    return True


@router.post("/api/flow/review/{draft_id}/discard")
def discard(draft_id: int):
    d = _draft(draft_id)
    if d["status"] in ("sent", "discarded", "queued"):
        raise HTTPException(400, f"This draft is already {d['status']}" + (" (pause the flow to stop it)" if d["status"] == "queued" else ""))
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET status='discarded', updated_at=? WHERE id=?", (_now_iso(), draft_id))
        c.execute("INSERT INTO decisions(flow_id, prompt_name, final_action, created_at) VALUES (?,?,?,?)",
                  (d["flow_id"], d.get("prompt_name"), "human_discarded", _now_iso()))
    return {"ok": True}


@router.post("/api/flow/review/{draft_id}/regenerate")
def regenerate(draft_id: int):
    d = _draft(draft_id)
    if d["status"] in ("sent", "queued"):
        raise HTTPException(400, f"This draft is already {d['status']}")
    engine_regen = _optional("engine", "regenerate_draft")
    if engine_regen:
        try:
            new_id = engine_regen(draft_id)
        except ValueError as e:   # engine.RegenerateRefused: limit reached or draft already sent/queued
            raise HTTPException(400, str(e))
        return {"ok": True, "draft_id": new_id,
                "note": None if new_id else "deferred: the model is unavailable right now; try again later"}
    write = _need("writers", "write")
    context_for = _need("state", "context_for")
    f = _flow_row(d["flow_id"])
    ctx = context_for(f["state"], PURPOSE_FOR_KIND.get(d["kind"], "conversation"))
    new = write(d["kind"], ctx)
    if not new:
        raise HTTPException(503, "The writer returned nothing (model unavailable and no template); try later")
    validate = _optional("writers", "validate") or _optional("validators", "validate")
    checks = validate(new, ctx) if validate else []
    now = _now_iso()
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET status='discarded', updated_at=? WHERE id=?", (now, draft_id))
        new_id = c.execute(
            "INSERT INTO flow_drafts(flow_id, kind, step_key, based_on_rev, last_inbound_id, subject, body, ai_subject, ai_body, "
            "model_json, claims_json, status, hold_reason, prompt_name, prompt_version, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["flow_id"], d["kind"], d["step_key"], f["rev"], d.get("last_inbound_id"), new.get("subject"), new.get("body"),
             new.get("subject"), new.get("body"), json.dumps(new.get("model_json") or {}),
             json.dumps(new.get("claims_used") or []),
             "held" if any(not x.get("passed") for x in checks) else "review",
             None, new.get("prompt_name"), new.get("prompt_version"), now, now)).lastrowid
        for x in checks:
            c.execute("INSERT INTO validation_results(draft_id, check_name, passed, detail, created_at) VALUES (?,?,?,?,?)",
                      (new_id, x.get("check"), int(bool(x.get("passed"))), x.get("detail"), now))
    return {"ok": True, "draft_id": new_id}


@router.post("/api/flow/handoffs/{handoff_id}/resolve")
def resolve_handoff(handoff_id: int, body: ResolveIn):
    h = _one("SELECT * FROM handoffs WHERE id=?", (handoff_id,))
    if not h:
        raise HTTPException(404, "handoff not found")
    if h["resolved_at"]:
        raise HTTPException(400, "This handoff is already resolved")
    if body.resolution not in ("convince", "park", "close"):
        raise HTTPException(400, "resolution must be convince, park or close")
    if body.resolution == "park" and not body.until:
        raise HTTPException(400, "Park needs a date (until)")
    res = _apply_human(h["flow_id"], _human_event(body.resolution, until=body.until, note=body.note))
    now = _now_iso()
    with db.connect() as c:
        c.execute("UPDATE handoffs SET resolved_at=?, resolution=? WHERE id=?", (now, body.resolution, handoff_id))
        c.execute("UPDATE queue_items SET resolved_at=?, resolution=? WHERE flow_id=? AND kind='handoff' AND resolved_at IS NULL",
                  (now, body.resolution, h["flow_id"]))
    _sync_crm(h["flow_id"])
    return res


@router.post("/api/flow/queue/{item_id}/resolve")
def resolve_queue(item_id: int, body: ResolveIn):
    q = _one("SELECT * FROM queue_items WHERE id=?", (item_id,))
    if not q:
        raise HTTPException(404, "queue item not found")
    if q["resolved_at"]:
        raise HTTPException(400, "This item is already resolved")
    fn = _optional("flowstore", "resolve_queue_item")
    if fn:
        fn(item_id, body.resolution)
    else:
        with db.connect() as c:
            c.execute("UPDATE queue_items SET resolved_at=?, resolution=? WHERE id=?", (_now_iso(), body.resolution, item_id))
    return {"ok": True}


@router.post("/api/flow/global_pause")
def set_global_pause(body: ToggleIn):
    fn = _need("watchdog", "set_global_pause")
    try:
        fn(body.on, reason=body.reason or "dashboard")
    except TypeError:
        fn(body.on)
    return {"ok": True, "global_pause": global_pause()}


@router.post("/api/flow/autopilot")
def set_scope(body: ScopeIn):
    if body.scope not in fcfg.AUTOPILOT_SCOPES:
        raise HTTPException(400, f"scope must be one of {', '.join(fcfg.AUTOPILOT_SCOPES)}")
    if body.on and global_pause()["on"]:
        raise HTTPException(400, "Global pause is on; turn it off first")
    if body.scope == "conversation_replies" and body.on:
        lock = conversation_unlock()
        if not lock["unlocked"]:
            raise HTTPException(400, "conversation_replies is locked: " + lock["reason"])
    scopes = autopilot_scopes()
    scopes[body.scope] = body.on
    _set_setting(SCOPES_KEY, scopes)
    return {"ok": True, "autopilot": scopes}


@router.post("/api/flow/health/{service}/reset_auth")
def reset_auth(service: str):
    if service not in SERVICES:
        raise HTTPException(400, f"unknown service {service}")
    _need("resilience", "reset_auth")(service)
    return {"ok": True, "service": service}

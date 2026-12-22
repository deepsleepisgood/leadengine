"""The loop cannot stall or run away (10.5), circuit breakers (10.6), global pause and autopilot scopes.

The watchdog only ever moves flows TOWARD a person (handoff / queue items) and pauses switches. It never
sends mail, never drafts and never calls a model."""
from __future__ import annotations

import json
import os
from datetime import timedelta

from .. import db
from . import clock, config, state as S

GLOBAL_PAUSE_KEY = "global_pause"          # bool, or {"on": bool, "reason": str, "at": iso} (shared with flow.api)
SCOPES_KEY = "autopilot_scopes"            # {scope name: bool}
CONVERSATION_MAX_EDIT_RATE = float(os.getenv("CONVERSATION_MAX_EDIT_RATE", "0.2") or 0.2)
BREAKER_HELD_DRAFTS_PER_HOUR = int(os.getenv("BREAKER_HELD_DRAFTS_PER_HOUR", "3") or 3)
BREAKER_BOUNCE_RATE = float(os.getenv("BREAKER_BOUNCE_RATE", "0.05") or 0.05)
BREAKER_LAST_SENDS = 20

# which autopilot switch a message kind belongs to
SCOPE_OF_KIND = {"win_back": "conversation_replies", "first_touch": "first_touch", "follow_up": "follow_ups", "closing": "follow_ups",
                 "slot_nudge": "slot_nudges", "reply": "conversation_replies", "conversation": "conversation_replies",
                 "courtesy": "conversation_replies", "clarify": "conversation_replies",
                 "slot_offer": "conversation_replies", "booked_change": "booked_call_changes",
                 "confirmation": "booked_call_changes"}


# --- settings: global pause and autopilot scopes (all default OFF) --------------------------------------------
def _get(key, default):
    from ..outreach import store
    return store.get_setting(key, default)


def _set(key, value):
    from ..outreach import store
    store.set_setting(key, value)


def global_pause() -> bool:
    v = _get(GLOBAL_PAUSE_KEY, False)
    if isinstance(v, dict):
        return bool(v.get("on"))
    return bool(v)


def global_pause_info() -> dict:
    v = _get(GLOBAL_PAUSE_KEY, False)
    return dict(v) if isinstance(v, dict) else {"on": bool(v), "reason": None, "at": None}


def set_global_pause(on: bool, reason: str | None = None) -> None:
    _set(GLOBAL_PAUSE_KEY, {"on": bool(on), "reason": reason, "at": clock.now_iso()})


def _scope_map() -> dict:
    v = _get(SCOPES_KEY, {})
    return dict(v) if isinstance(v, dict) else {}


def _set_scope_raw(scope: str, on: bool) -> None:
    m = _scope_map()
    m[scope] = bool(on)
    _set(SCOPES_KEY, m)


def conversation_reviewed_stats() -> tuple[int, float]:
    """(reviewed conversation replies, edit rate among them). A reply counts as reviewed once a person
    approved, sent or discarded it; it counts as edited when the final text differs from the model's."""
    with db.connect() as c:
        rows = c.execute("SELECT subject, body, ai_subject, ai_body FROM flow_drafts WHERE kind IN "
                         "('reply','conversation') AND status IN ('approved','queued','sent','discarded')").fetchall()
    if not rows:
        return 0, 0.0
    edited = sum(1 for r in rows if (r["ai_body"] or "") and (r["body"] or "").strip() != (r["ai_body"] or "").strip())
    return len(rows), edited / len(rows)


def conversation_unlocked() -> bool:
    n, rate = conversation_reviewed_stats()
    return n >= config.CONVERSATION_UNLOCK_REVIEWED and rate <= CONVERSATION_MAX_EDIT_RATE


def scope_enabled(scope: str) -> bool:
    if scope not in config.AUTOPILOT_SCOPES or global_pause():
        return False
    if scope == "conversation_replies" and not conversation_unlocked():
        return False
    return bool(_scope_map().get(scope, False))


def set_scope(scope: str, on: bool) -> bool:
    """Turn a switch on/off. Returns the resulting effective value (conversation_replies stays locked)."""
    if scope not in config.AUTOPILOT_SCOPES:
        raise ValueError(f"unknown autopilot scope {scope!r}")
    if on and scope == "conversation_replies" and not conversation_unlocked():
        _set_scope_raw(scope, False)
        return False
    _set_scope_raw(scope, on)
    return scope_enabled(scope)


def scopes() -> dict:
    return {s: scope_enabled(s) for s in config.AUTOPILOT_SCOPES}


# --- invariants (10.5) -----------------------------------------------------------------------------------
def check_invariants(state: dict, now=None) -> list[str]:
    """Pure checks 1, 3, 5 from state.invariant_errors, plus (when `now` is given) dwell time (4) and the
    agent owing a reply for too long (6)."""
    out = S.invariant_errors(state)
    if now is None:
        return out
    now = clock.parse(now) if isinstance(now, str) else now
    st = state["st"]
    name = st["state"]
    dwell = config.MAX_DWELL_DAYS.get(name)
    since = clock.parse(st.get("since"))
    if dwell and since and st.get("owner") != "human" and now - since > timedelta(days=dwell):
        out.append(f"dwell: {name} for more than {dwell} days")
    last_in = clock.parse(st.get("last_in"))
    if st.get("owes") and last_in and name not in S.TERMINAL and st.get("owner") != "human" and \
            now - last_in > timedelta(hours=config.AGENT_OWES_REPLY_ALERT_HOURS):
        out.append(f"agent owes a reply for more than {config.AGENT_OWES_REPLY_ALERT_HOURS} h")
    return out


def _owes_only(problems: list[str]) -> bool:
    return all(p.startswith("agent owes") for p in problems)


def run_watchdog(now=None) -> list[dict]:
    """Check every open flow. Violations move the flow to a person; an owed reply raises an alert.
    Also: a human-owned flow without an open queue item gets one. Never sends."""
    from . import flowstore, outbox
    now = clock.parse(now) if isinstance(now, str) else (now or clock.now())
    now_iso = clock.iso(now)
    report = []
    for st in flowstore.open_flows():
        fid = st["id"]
        problems = check_invariants(st, now)
        if st["st"].get("owner") == "human" and st["st"]["state"] == "handed_to_human" and \
                not flowstore.open_queue_items(flow_id=fid):
            flowstore.add_queue_item("watchdog", "with a person but nothing in the queue", flow_id=fid)
            report.append({"flow_id": fid, "action": "queued", "problems": ["no open queue item"]})
        if not problems:
            continue
        if _owes_only(problems):
            flowstore.add_queue_item("watchdog", problems[0], flow_id=fid, urgent=bool(st["st"].get("urgent")))
            report.append({"flow_id": fid, "action": "alert", "problems": problems})
            continue
        if st["st"].get("owner") == "human":
            flowstore.add_queue_item("watchdog", "; ".join(problems)[:300], flow_id=fid)
            report.append({"flow_id": fid, "action": "queued", "problems": problems})
            continue
        event = {"type": "watchdog", "at": now_iso, "actor": "system", "data": {"reason": "watchdog: " + "; ".join(problems)[:250]}}
        try:
            _new, effects = flowstore.step(fid, event)
        except Exception as e:                       # cannot write: still tell a person
            flowstore.add_queue_item("watchdog", f"could not hand over: {type(e).__name__}", flow_id=fid, urgent=True)
            report.append({"flow_id": fid, "action": "error", "problems": problems})
            continue
        for eff in effects:                          # only person-ward effects are executed here
            if eff["do"] == "queue":
                flowstore.add_queue_item(eff["kind"], eff["reason"], flow_id=fid, urgent=eff.get("urgent", False))
            elif eff["do"] == "cancel_outbox":
                outbox.cancel(fid)
        report.append({"flow_id": fid, "action": "handed_to_human", "problems": problems})
    report.extend({"breaker": t} for t in circuit_breakers(now))
    return report


# --- circuit breakers (10.6) -----------------------------------------------------------------------------
def _pause_scope(scope: str) -> None:
    _set_scope_raw(scope, False)


def circuit_breakers(now=None) -> list[dict]:
    """Pause the affected autopilot switch and alert a person when, in the last hour: >= 3 drafts were held
    by validators (per switch); any hostile reply arrived; any send_unknown occurred; or more than 5 % of the
    last 20 sends bounced or drew a complaint (pauses every switch)."""
    from . import flowstore
    now = clock.parse(now) if isinstance(now, str) else (now or clock.now())
    hour_ago = clock.iso(now - timedelta(hours=1))
    trips: list[dict] = []
    with db.connect() as c:
        held = c.execute("SELECT kind, COUNT(*) FROM flow_drafts WHERE status='held' AND "
                         "COALESCE(updated_at, created_at)>=? GROUP BY kind", (hour_ago,)).fetchall()
        unknown = c.execute("SELECT kind, COUNT(*) FROM outbox WHERE status='send_unknown' AND updated_at>=? "
                            "GROUP BY kind", (hour_ago,)).fetchall()
        inbound = c.execute("SELECT payload_json FROM thread_events WHERE event_type='inbound' AND at>=?",
                            (hour_ago,)).fetchall()
        sends = c.execute("SELECT flow_id, updated_at FROM outbox WHERE status='sent' ORDER BY updated_at DESC, id DESC "
                          "LIMIT ?", (BREAKER_LAST_SENDS,)).fetchall()
        bounced = 0
        for s in sends:
            r = c.execute("SELECT 1 FROM thread_events WHERE flow_id=? AND event_type IN ('bounce','complaint') "
                          "AND at>=? LIMIT 1", (s["flow_id"], s["updated_at"])).fetchone()
            bounced += 1 if r else 0

    held_by_scope: dict[str, int] = {}
    for kind, n in held:
        sc = SCOPE_OF_KIND.get(kind, "conversation_replies")
        held_by_scope[sc] = held_by_scope.get(sc, 0) + n
    for sc, n in held_by_scope.items():
        if n >= BREAKER_HELD_DRAFTS_PER_HOUR:
            trips.append({"reason": f"drafts held by validators ({sc})", "count": n, "scopes": [sc]})
    for kind, n in unknown:
        trips.append({"reason": f"send result unknown ({kind})", "count": n,
                      "scopes": [SCOPE_OF_KIND.get(kind, "conversation_replies")]})
    hostile = 0
    for (payload,) in inbound:
        try:
            d = (json.loads(payload or "{}").get("data") or {})
        except ValueError:
            continue
        flags = set(d.get("risk_flags") or [])
        if d.get("hostile") or flags & {"hostile", "legal", "legal_threat"}:
            hostile += 1
    if hostile:
        trips.append({"reason": "hostile or legal reply", "count": hostile,
                      "scopes": ["conversation_replies", "follow_ups", "slot_nudges"]})
    if sends and bounced / len(sends) > BREAKER_BOUNCE_RATE:
        trips.append({"reason": "bounce or complaint rate too high", "count": bounced,
                      "scopes": list(config.AUTOPILOT_SCOPES)})

    for t in trips:
        for sc in t["scopes"]:
            _pause_scope(sc)
        flowstore.add_queue_item("service", "circuit breaker: " + t["reason"], urgent=True,
                                 payload={"paused": t["scopes"], "count": t["count"]})
    return trips

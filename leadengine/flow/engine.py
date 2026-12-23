"""The flow engine (phases 4-5): one `tick()` carries every open flow one step further.

One pass, in this order (each phase is cheap to skip):
  1. global pause -> nothing at all happens (no reads, no model calls, no sends, no booking);
  2. ingest replies (skipped while gmail_read is unavailable), then for each new reply the 2A rule 7
     sequence: resolve -> lease -> stop rule / classify -> reducer -> effects -> release;
  3. deferred work whose retry time has come (flow_pending);
  4. due timers (follow-ups, nudges, resumes, holds);
  5. expire calendar holds; 6. the outbox, with the 10.4 send-time checks; 7. CRM retries;
  8. the watchdog (at most hourly) and a daily snapshot drift check.

Resilience (the user's explicit request): before a step that needs a service (LLM, calendar, Gmail) the
engine asks `resilience.available()` (a database read, no network). If the service is down the step is
DEFERRED: the flow is not changed, no attempt is counted, its retry time is the breaker's open_until, and
the rest of this pass does not call that service again. A model that answers nothing never makes the engine
loop: at most one call per step, cached answers are free, and the hold timer hands a stuck step to a person.

The model proposes, code decides: every draft passes validators.validate (code) and, only if those pass,
validators.verify (second model call). Anything unclear is held for a person; nothing is "sent anyway"."""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import timedelta

from .. import db
from ..outreach import settings as osettings
from ..outreach import store as ostore
from . import booking, classifier, clock, config, flowstore, inbound, outbox, resilience, validators, watchdog, writers
from . import state as S

log = logging.getLogger("leadengine.flow")

# --- settings (module constants, read from the environment; reported to the lead) ------------------------
OWNER = f"engine-{os.getpid()}"
LEASE_S = 120
MAX_DUE_PER_TICK = int(os.getenv("FLOW_MAX_DUE_PER_TICK", "50") or 50)    # timers fired per pass
MAX_REGENERATIONS = 3                                                    # per step, from the review queue
PROMPT_SHADOW = os.getenv("PROMPT_SHADOW", "").strip()                   # "name:version" -> shadow drafts
INBOX_OVERLAP_MIN = 10                                                   # re-read window; dedupe drops repeats
WATCHDOG_EVERY_MIN = 60
MAX_DEPTH = 8                                                            # effects -> events -> effects

WRITER_KIND = {"follow_up": "follow_up", "reply": "conversation", "slot_offer": "slot_offer",
               "slot_nudge": "slot_nudge", "closing": "closing", "courtesy": "courtesy_close",
               "booked_change": "booked_change", "confirmation": "confirmation", "clarify": "conversation",
               "win_back": "win_back"}
PURPOSE_OF = {"win_back": "conversation", "follow_up": "follow_up", "closing": "follow_up", "reply": "conversation", "courtesy": "conversation",
              "clarify": "conversation", "slot_offer": "slots", "slot_nudge": "slots",
              "booked_change": "booked_change", "confirmation": "booked_change"}
BC_OUTCOME = {"accepted": "accepted", "countered": "countered", "missed": "missed_call", "ack_only": "ack_only",
              "cancel": "cancel_ack", "join_help": "join_help"}
STATE_GOAL = {"follow_up": "a short follow-up with one new angle and one small ask",
              "closing": "a final courtesy note, no pitch", "reply": "answer the lead, then one small ask",
              "courtesy": "a short thank-you, no ask",
              "win_back": "the lead said no: thank them, ask one easy question about what made it a no, add one "
                          "relevant point, and say you will not email again unless they reply", "slot_offer": "offer the call times (a first offer, or other times after the lead asked for different ones; "
                            "a general acknowledgement is enough) and ask for the number that works (asking which time "
                            "zone they are in, when unknown, is part of that same ask)",
              "slot_nudge": "remind the lead of the open times and ask for the number that works (a time-zone "
                            "question, when unknown, is part of that same ask)", "booked_change": "answer the lead's change about the booked call (accept, counter, cancel or resend the link); "
                               "a pure confirmation needs no ask",
              "confirmation": "confirm the booked call: state the booked time and link. This IS the answer when the "
                              "lead asked for a time or a change of time; no ask is needed"}
SLOT_WAIT = ("slots_offered", "slot_nudge_due", "reschedule_offered")
_BOUNCE_FROM = re.compile(r"^(?:mailer-daemon|postmaster)@", re.I)
_BOUNCE_SUBJ = re.compile(r"undeliverable|delivery status notification|mail delivery (?:failed|subsystem)|"
                          r"returned mail|delivery has failed|failure notice", re.I)

_PENDING = """
CREATE TABLE IF NOT EXISTS flow_pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    effect_json TEXT NOT NULL,         -- the deferred step: an effect, or {"do": "inbound"|"slot_reply"|"booked_change", "msg_id"}
    state TEXT,                        -- flow state when deferred: a write for an older state is dropped
    service TEXT, reason TEXT,
    retry_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_flow_pending_retry ON flow_pending(retry_at);
"""
_inited: set[str] = set()


class RegenerateRefused(ValueError):
    """The draft was regenerated too often (or cannot be regenerated)."""


def init() -> None:
    """The engine's own table (deferred steps). Added with CREATE IF NOT EXISTS; nothing else is touched."""
    from .. import config as core_config
    key = str(core_config.DB_PATH)
    if key in _inited:
        return
    with db.connect() as c:
        c.executescript(_PENDING)
    _inited.add(key)


# =====================================================================================================
# one pass
# =====================================================================================================
def _is_dummy() -> bool:
    from .. import dataset
    return dataset.is_dummy()


class _Pass:
    def __init__(self, sender=None, provider=None, source=None):
        self.sender, self.provider, self.source = sender, provider, source
        # dummy leads, or SEND_NOW=yes (D119, demo day): no 24 h gap, no send window
        config.DEMO_PACE = _is_dummy() or osettings.SEND_NOW
        self.down: dict[str, str] = {}          # service -> retry_at: not called again this pass
        self.alts: dict[str, dict] = {}         # flow_id -> booked_change decision with alternatives
        self.bc: dict[str, dict] = {}           # flow_id -> latest booked_change decision
        self.summary = {"at": clock.now_iso(), "paused": False, "ingested": 0, "processed": 0, "deferred": 0,
                        "timers": 0, "drafts": 0, "queued": 0, "review": 0, "held": 0, "sent": 0, "blocked": 0,
                        "send_deferred": 0, "pending_run": 0, "services_down": {}, "errors": []}

    def cal(self):
        if self.provider is None:
            from .calendar import get_provider
            self.provider = get_provider()
        return self.provider

    def snd(self):
        if self.sender is None:
            from ..outreach.senders import get_sender
            self.sender = get_sender()
        return self.sender

    def ok(self, service: str) -> bool:
        if service in self.down:
            return False
        avail, _why = resilience.available(service)
        if not avail:
            self.mark_down(service)
            return False
        return True

    def mark_down(self, service: str, retry_at: str | None = None) -> None:
        if service not in self.down:
            self.down[service] = retry_at or _retry_at(service)
            self.summary["services_down"][service] = self.down[service]

    def llm_ok(self, flow_id: str | None = None) -> bool:
        self.llm_why = ""
        if not self.ok("llm"):
            self.llm_why = "model unavailable"
            return False
        ok, why = resilience.budget_left(None)
        if not ok:
            self.llm_why = why
            self.mark_down("llm", clock.iso(clock.now() + timedelta(hours=1)))
            return False
        if flow_id:
            ok, why = resilience.budget_left(flow_id)
            self.llm_why = why
            return ok
        return True

    def cal_ok(self) -> bool:
        return _is_fake_cal(self.cal()) or self.ok("calendar")

    def error(self, where: str, e: Exception) -> None:
        msg = f"{where}: {type(e).__name__}: {resilience.redact(e)}"
        self.summary["errors"].append(msg)
        log.warning("flow engine %s", msg)


def _is_fake_cal(cal) -> bool:
    return getattr(cal, "name", "") == "fake" or getattr(cal, "real", True) is False


def _retry_at(service: str) -> str:
    """When a paused service is worth asking again: the later of its own and the network's open_until."""
    now = clock.now()
    best = None
    with db.connect() as c:
        for name in (service, resilience.NETWORK):
            r = c.execute("SELECT status, open_until FROM service_health WHERE service=?", (name,)).fetchone()
            if not r:
                continue
            if r["status"] == "needs_reauth":
                cand = clock.iso(now + timedelta(hours=1))      # free re-check; no call until re-auth anyway
            else:
                cand = r["open_until"]
            if cand and cand > clock.iso(now) and (best is None or cand > best):
                best = cand
    return best or clock.iso(now + timedelta(seconds=config.BREAKER_BASE_COOLDOWN_S))


def tick(now=None, *, source=None, sender=None, provider=None) -> dict:
    """One pass over every open flow. Never raises; returns a summary dict."""
    prev_fake = clock._fake
    if now is not None:
        clock.set_fake(now)
    try:
        init()
        p = _Pass(sender, provider, source)
        if watchdog.global_pause():
            p.summary["paused"] = True
            return p.summary
        for name, fn in (("ingest", _ingest_phase), ("pending", _pending_phase), ("timers", _timer_phase),
                         ("holds", _holds_phase), ("send", _send_phase), ("crm", _crm_phase),
                         ("watchdog", _watchdog_phase), ("alerts", _alerts_phase)):
            try:
                fn(p)
            except Exception as e:  # noqa: BLE001 - one broken phase must not stop the others
                p.error(name, e)
        return p.summary
    finally:
        if now is not None:
            clock._fake = prev_fake


def poll_interval_minutes() -> float:
    """POLL_MINUTES_LIVE inside a live window (2 h before to 30 min after a booked call), else POLL_MINUTES."""
    try:
        now = clock.now()
        a = clock.iso(now - timedelta(minutes=config.LIVE_WINDOW_AFTER_MIN))
        b = clock.iso(now + timedelta(minutes=config.LIVE_WINDOW_BEFORE_MIN))
        with db.connect() as c:
            r = c.execute("SELECT 1 FROM bookings WHERE status IN ('booked','moved') AND start_utc>=? AND start_utc<=? "
                          "LIMIT 1", (a, b)).fetchone()
        return float(config.POLL_MINUTES_LIVE if r else config.POLL_MINUTES)
    except Exception:  # noqa: BLE001
        return float(config.POLL_MINUTES)


# --- phase: inbound ---------------------------------------------------------------------------------------
def _default_source(p: _Pass):
    snd = p.snd()
    if getattr(snd, "name", "") == "gmail" and getattr(snd, "real", False):
        return inbound.GmailInbound(snd)
    return None


def _ingest_phase(p: _Pass) -> None:
    src = p.source if p.source is not None else _default_source(p)
    if src is None:
        return
    if not isinstance(src, inbound.FakeInbox) and not p.ok("gmail_read"):
        return
    since = ostore.get_setting("flow_inbox_since")
    started = clock.now()
    try:
        got = inbound.ingest(src, since)
    except resilience.ServiceUnavailable as e:
        p.mark_down("gmail_read", e.retry_at)
        return
    ostore.set_setting("flow_inbox_since", clock.iso(started - timedelta(minutes=INBOX_OVERLAP_MIN)))
    p.summary["ingested"] += len(got)
    for mid, fid in got:
        try:
            if fid:
                _process_inbound(p, mid, fid)
            else:
                _maybe_bounce(p, mid)
        except Exception as e:  # noqa: BLE001
            p.error(f"inbound {mid}", e)


def _msg(mid: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    return dict(r) if r else None


def is_bounce(m: dict) -> bool:
    return bool(_BOUNCE_FROM.match(m.get("from_addr") or "") or _BOUNCE_SUBJ.search(m.get("subject") or ""))


def _maybe_bounce(p: _Pass, mid: int) -> None:
    """A delivery failure is held by ingest (it is not from the contact) but its Message-ID / thread named
    the flow: that flow is suppressed (handled like unsubscribe) and the unmatched item resolved."""
    m = _msg(mid)
    if not m or not m.get("flow_id") or not is_bounce(m):
        return
    fid = m["flow_id"]
    with db.connect() as c:
        c.execute("UPDATE messages SET classified_intent='bounce' WHERE id=?", (mid,))
        c.execute("UPDATE queue_items SET resolved_at=?, resolution='bounce' WHERE resolved_at IS NULL AND "
                  "json_extract(payload_json,'$.message_id')=?", (clock.now_iso(), mid))
    _post(p, fid, {"type": "bounce", "at": clock.now_iso(), "actor": "system", "data": {"msg_id": mid}})


def _lead_context(st: dict) -> dict:
    who = st.get("who") or {}
    return {"company": who.get("org"), "role": who.get("role"), "score": who.get("score"), "tier": who.get("tier"),
            "stage": (st.get("st") or {}).get("stage")}


def _thread_rows(fid: str, exclude: int | None = None) -> list[dict]:
    out = []
    for r in flowstore.messages_for(fid, 30):
        if r["id"] == exclude:
            continue
        if r["direction"] == "in" and (not r.get("classified_intent") or r["classified_intent"] in ("bounce", "held")):
            continue
        out.append(r)
    return out


def _live(st: dict) -> bool:
    start = clock.parse((st.get("book") or {}).get("start"))
    if not start or (st.get("book") or {}).get("cancelled"):
        return False
    now = clock.now()
    return start - timedelta(minutes=config.LIVE_WINDOW_BEFORE_MIN) <= now <= \
        start + timedelta(minutes=config.LIVE_WINDOW_AFTER_MIN)


def _process_inbound(p: _Pass, mid: int, fid: str) -> None:
    """2A rule 7: resolve (done by ingest) -> lease -> classify -> reducer -> effects -> release."""
    m = _msg(mid)
    if not m or m.get("classified_intent"):
        return
    if not flowstore.lease(fid, OWNER, LEASE_S):
        _defer(p, fid, {"do": "inbound", "msg_id": mid}, None, "flow is leased", clock.now_iso())
        return
    try:
        st = flowstore.load(fid)
        if st is None:
            return
        if is_bounce(m):
            with db.connect() as c:
                c.execute("UPDATE messages SET classified_intent='bounce' WHERE id=?", (mid,))
            _post(p, fid, {"type": "bounce", "at": clock.now_iso(), "actor": "system", "data": {"msg_id": mid}})
            return
        headers = json.loads(m.get("raw_headers_json") or "{}")
        text = m.get("body_clean") or ""
        thread = [{"direction": r["direction"], "at": r["at"], "body_clean": r.get("body_clean") or r.get("body")}
                  for r in _thread_rows(fid, exclude=mid)]
        cls = classifier.classify(S.context_for(st, "classifier"), thread, text, _lead_context(st),
                                  auto=bool(headers.get("_auto")), flow_id=fid)
        if cls.get("reason") == "model_unavailable" and not p.llm_ok(fid):
            _defer(p, fid, {"do": "inbound", "msg_id": mid}, "llm", "model unavailable")
            return
        cur = st["st"]["state"]
        flags = cls.get("risk_flags") or []
        extracted = dict(cls.get("extracted") or {})
        if isinstance(extracted.get("referred_contact"), dict):       # 5.2 name -> the reducer's name
            extracted.setdefault("referral", extracted["referred_contact"])
        ev = {"type": "inbound", "at": clock.now_iso(), "actor": "system",
              "data": {"msg_id": mid, "intent": cls.get("intent"), "confidence": cls.get("confidence"),
                       "sentiment": cls.get("sentiment"), "extracted": extracted,
                       "risk_flags": flags, "summary": cls.get("summary"), "auto": bool(cls.get("auto")),
                       "stop_rule": bool(cls.get("stop_rule")),
                       "hostile": cls.get("stop_rule") in ("hostile", "legal") or cls.get("sentiment") == "hostile",
                       "urgent": _live(st)}}
        pre = None
        if cur in SLOT_WAIT and cls.get("intent") in ("unclear", "question") and not cls.get("stop_rule") \
                and not [f for f in flags if f not in classifier.SAFE_FLAGS]:
            # D103: a short "Okay." / "4pm works" to a times email is a slot answer, not an unclear email.
            off = booking.open_offer(fid)
            if off:
                pre = _slot_parse(fid, mid, text, off)
                if pre.get("intent") == "confirm_slot" or pre.get("proposed_start"):
                    ev["data"].update(intent="confirm_slot", confidence=pre.get("confidence"),
                                      summary=cls.get("summary") or "Agrees to a meeting time.")
                    cls = {**cls, "intent": "confirm_slot", "confidence": pre.get("confidence")}
                else:
                    pre = None
        if cls.get("intent") == "unclear" and cur not in SLOT_WAIT and not cls.get("stop_rule") \
                and not (st.get("book") or {}).get("start") and _HAS_TIME.search(text) \
                and not [f for f in flags if f not in classifier.SAFE_FLAGS]:
            # D123: "Could we schedule our meeting for Friday at 1:00 PM instead?" scored `unclear` (nothing to be
            # "instead" of) and went to a person. A reply that names a time to meet is interest: let the
            # dedicated time reader decide; the slot step then books it or offers the closest free times.
            if classifier.asked_time(text, _thread(fid)[-5:], lead_tz=(st.get("who") or {}).get("tz"), flow_id=fid):
                ev["data"].update(intent="interested", summary=cls.get("summary") or "Proposes a time to meet.")
                cls = {**cls, "intent": "interested"}
        kind = S.event_kind(st, ev)
        new, effects = flowstore.step(fid, ev)
        with db.connect() as c:
            c.execute("UPDATE messages SET classified_intent=?, confidence=?, model=? WHERE id=?",
                      (cls.get("intent"), cls.get("confidence"), cls.get("source"), mid))
        p.summary["processed"] += 1
        _run_effects(p, fid, effects)
        now_state = (flowstore.load(fid) or new)["st"]["state"]
        if cur in SLOT_WAIT and now_state in SLOT_WAIT and kind in (
                "inbound:confirm_slot", "inbound:reschedule", "inbound:interested"):
            _parse_slot(p, fid, mid, text, pre, cls.get("intent"))
        elif kind in ("inbound:change_booked_call", "inbound:missed_call") and now_state == "change_pending":
            _booked_change(p, fid, mid, cls, m.get("from_addr") or "")
    finally:
        flowstore.release(fid, OWNER)


def _slot_parse(fid: str, mid: int, text: str, off: dict) -> dict:
    st = flowstore.load(fid)
    tz = (st.get("who") or {}).get("tz")
    return classifier.parse_slot_reply(off["slots"], text, bool(tz), flow_id=fid, lead_tz=tz,
                                       recent_thread=_thread(fid)[-5:])


def _parse_slot(p: _Pass, fid: str, mid: int, text: str, res: dict | None = None, cls_intent: str | None = None) -> None:
    off = booking.open_offer(fid)
    if not off:
        return                                   # the hold timer asks a person if nothing follows
    res = res or _slot_parse(fid, mid, text, off)
    if res.get("reason") == "model_unavailable" and not p.llm_ok(fid):
        _defer(p, fid, {"do": "slot_reply", "msg_id": mid}, "llm", "model unavailable")
        return
    if res.get("intent") == "unclear" and res.get("reason") in ("low confidence", "model unsure") and \
            cls_intent == "reschedule":
        # D104: the classifier was sure they want other times; the slot reader only couldn't pin a range
        res = {**res, "intent": "reschedule", "reason": "classifier: reschedule"}
    data = {"intent": res.get("intent"), "chosen_n": res.get("chosen_n"), "msg_id": mid,
            "alternative_windows": res.get("alternative_windows") or [], "later": res.get("wants_later_than"),
            "confidence": res.get("confidence"), "reason": res.get("reason")}
    prop = res.get("proposed_start")
    if prop and res.get("intent") == "reschedule":
        # D103: the lead named one exact time ("4pm instead of 3pm", or "okay" to the time we proposed).
        # Free on the calendar and inside the rules -> book it now; otherwise offer the closest free times.
        st = flowstore.load(fid)
        r = booking.add_exact(fid, prop, provider=p.cal(), lead_tz=(st.get("who") or {}).get("tz"), proposed=True)
        if r["status"] == "ok":
            data.update(intent="confirm_slot", chosen_n=r["n"], reason="lead proposed this exact time",
                        added_slot={"n": r["n"], "start": r["start"], "end": r["end"]})
        else:
            data.update(near=prop, reason=f"proposed time not bookable: {r.get('problems') or r.get('reason')}")
    _post(p, fid, {"type": "slot_reply", "at": clock.now_iso(), "actor": "system", "data": data})


def adapt_change(classified: dict) -> dict:
    """The classifier's `change` keys (5.2) -> the keys booked_change.handle reads (7A)."""
    ex = classified.get("extracted") or {}
    ch = dict(ex.get("change") or classified.get("change") or {})
    kind = ch.get("kind") or ("missed_call" if classified.get("intent") == "missed_call" else None)
    out = {"kind": kind,
           "late_minutes": ch.get("minutes_late", ch.get("late_minutes")),
           "push_minutes": ch.get("push_minutes"),
           "is_request": bool(ch.get("is_request")),
           "time_text": ch.get("requested_time_text") or ch.get("time_text"),
           "text": ch.get("requested_time_text") or ch.get("text"),
           "tz": ch.get("their_timezone") or ch.get("tz")}
    return {"intent": classified.get("intent"), "change": {k: v for k, v in out.items() if v is not None},
            "summary": classified.get("summary")}


def _booked_change(p: _Pass, fid: str, mid: int, cls: dict, sender: str) -> None:
    from . import booked_change
    if not p.cal_ok():
        _defer(p, fid, {"do": "booked_change", "msg_id": mid, "cls": cls, "sender": sender}, "calendar",
               "calendar unavailable")
        return
    st = flowstore.load(fid)
    dec = booked_change.handle(fid, adapt_change(cls), sender, st, provider=p.cal())
    decision = dec.get("decision")
    if decision not in S.BOOKING_DECISIONS:
        decision = "escalated"                   # clarify / unknown: a person asks the one question
    p.bc[fid] = dec
    if decision in ("countered", "missed") and dec.get("alternatives"):
        p.alts[fid] = dec
    _post(p, fid, {"type": "booking_change", "at": clock.now_iso(), "actor": "system",
                   "data": {"decision": decision, "new_start": dec.get("new_start"), "new_end": dec.get("new_end"),
                            "reason": dec.get("reason")}})


# --- deferral ---------------------------------------------------------------------------------------------
def _defer(p: _Pass, fid: str, eff: dict, service: str | None, reason: str, retry_at: str | None = None) -> None:
    st = flowstore.load(fid) or {"st": {"state": None}}
    why = getattr(p, "llm_why", "") if service == "llm" else ""
    if why.startswith("per-flow"):
        # D103: one lead used up its model calls for today. Say so (it used to look like "model unavailable"
        # and the thread silently stopped), and don't mark the model down for every other lead.
        reason = why
        retry_at = retry_at or clock.iso(clock.now() + timedelta(hours=1))
        with db.connect() as c:
            seen = c.execute("SELECT 1 FROM queue_items WHERE flow_id=? AND kind='alert' AND reason LIKE "
                             "'AI limit%' AND resolved_at IS NULL", (fid,)).fetchone()
        if not seen:
            flowstore.add_queue_item("alert", f"AI limit for this lead reached today ({why}); the next step waits. "
                                     "Raise LLM_MAX_CALLS_PER_FLOW_PER_DAY in outreach.env or reply by hand.",
                                     flow_id=fid)
    elif why:
        reason = why
    if service and retry_at is None:
        p.mark_down(service)
        retry_at = p.down.get(service)
    retry_at = retry_at or _retry_at(service or "llm")
    with db.connect() as c:
        c.execute("INSERT INTO flow_pending(flow_id, effect_json, state, service, reason, retry_at, created_at) "
                  "VALUES (?,?,?,?,?,?,?)", (fid, json.dumps(eff, default=str), st["st"]["state"], service, reason,
                                             retry_at, clock.now_iso()))
    p.summary["deferred"] += 1


def _pending_phase(p: _Pass) -> None:
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM flow_pending WHERE retry_at<=? ORDER BY id LIMIT 100",
                                           (clock.now_iso(),))]
    for r in rows:
        eff = json.loads(r["effect_json"])
        need = r.get("service")
        if need == "llm" and not p.llm_ok(r["flow_id"]):
            continue
        if need == "calendar" and not p.cal_ok():
            continue
        if need and need not in ("llm", "calendar") and not p.ok(need):
            continue
        with db.connect() as c:
            if c.execute("DELETE FROM flow_pending WHERE id=?", (r["id"],)).rowcount != 1:
                continue
        fid = r["flow_id"]
        p.summary["pending_run"] += 1
        try:
            do = eff.get("do")
            if do == "inbound":
                _process_inbound(p, eff["msg_id"], fid)
                continue
            st = flowstore.load(fid)
            if st is None or st["st"]["state"] != r["state"]:
                continue                         # the flow moved on: the deferred step is stale
            if do == "slot_reply":
                m = _msg(eff["msg_id"]) or {}
                _parse_slot(p, fid, eff["msg_id"], m.get("body_clean") or "")
            elif do == "booked_change":
                _booked_change(p, fid, eff["msg_id"], eff.get("cls") or {}, eff.get("sender") or "")
            else:
                _run_effects(p, fid, [eff])
        except Exception as e:  # noqa: BLE001
            p.error(f"pending {fid}", e)


# --- phase: timers ------------------------------------------------------------------------------------------
def _needs(effects: list[dict], p: _Pass) -> list[str]:
    need = []
    for e in effects:
        if e["do"] in ("write", "slots") and "llm" not in need:
            need.append("llm")
        if e["do"] == "slots" and not _is_fake_cal(p.cal()) and "calendar" not in need:
            need.append("calendar")
    return need


def _set_next(fid: str, at: str | None) -> None:
    """Index copy only (threads.next_action_at): the flow state itself is unchanged by a deferral."""
    with db.connect() as c:
        c.execute("UPDATE threads SET next_action_at=? WHERE flow_id=?", (at, fid))


def _timer_phase(p: _Pass) -> None:
    now_iso = clock.now_iso()
    for fid in flowstore.due_flows(now_iso)[:MAX_DUE_PER_TICK]:
        if not flowstore.lease(fid, OWNER, LEASE_S):
            continue
        try:
            st = flowstore.load(fid)
            if st is None:
                continue
            act, at = st["st"].get("next_act"), st["st"].get("next_at")
            if act not in S.TIMER_KINDS or not at:
                _set_next(fid, None)
                continue
            if at > now_iso:
                _set_next(fid, at)
                continue
            ev = {"type": "timer", "at": now_iso, "actor": "system", "data": {"kind": act}}
            _dry, effects = S.apply(st, ev)           # pure: look before committing
            blocked = [s for s in _needs(effects, p) if not (p.llm_ok(fid) if s == "llm" else p.cal_ok())]
            if blocked:
                _set_next(fid, p.down.get(blocked[0]) or _retry_at(blocked[0]))
                p.summary["deferred"] += 1
                continue
            _new, effects = flowstore.step(fid, ev)
            p.summary["timers"] += 1
            _run_effects(p, fid, effects)
        except Exception as e:  # noqa: BLE001
            p.error(f"timer {fid}", e)
        finally:
            flowstore.release(fid, OWNER)


def _holds_phase(p: _Pass) -> None:
    if p.cal_ok():
        booking.expire_holds(clock.now(), provider=p.cal())


def _crm_phase(p: _Pass) -> None:
    from .crm import sync
    sync.retry_due()


def _alerts_phase(p: _Pass) -> None:
    """Urgent items also go to your inbox when URGENT_NOTIFY includes email (flow/alerts.py)."""
    from . import alerts
    if alerts.enabled():
        p.summary["alerts"] = alerts.send_due(p.snd())


def _watchdog_phase(p: _Pass) -> None:
    now = clock.now()
    last = clock.parse(ostore.get_setting("flow_watchdog_at"))
    if last and now - last < timedelta(minutes=WATCHDOG_EVERY_MIN) and now >= last:
        return
    ostore.set_setting("flow_watchdog_at", clock.iso(now))
    p.summary["watchdog"] = len(watchdog.run_watchdog(now))
    day = clock.iso(now)[:10]
    if ostore.get_setting("flow_drift_day") != day:      # 2A rule 3: the rebuilt version wins, a person is told
        ostore.set_setting("flow_drift_day", day)
        for st in flowstore.open_flows():
            try:
                if flowstore.drift(st["id"]):
                    flowstore.rebuild(st["id"], save=True)
                    flowstore.add_queue_item("watchdog", "snapshot drift: rebuilt from the event log", flow_id=st["id"])
            except Exception as e:  # noqa: BLE001
                p.error(f"drift {st['id']}", e)


# =====================================================================================================
# effects
# =====================================================================================================
def _post(p: _Pass, fid: str, event: dict, depth: int = 0) -> dict:
    new, effects = flowstore.step(fid, event)
    _run_effects(p, fid, effects, depth + 1)
    return new


def _run_effects(p: _Pass, fid: str, effects: list[dict], depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        flowstore.add_queue_item("step_failed", "effect chain too deep", flow_id=fid)
        return
    for eff in effects:
        do = eff.get("do")
        try:
            if do == "cancel_outbox":
                _cancel(fid)
            elif do == "write":
                _do_write(p, fid, eff, depth=depth)
            elif do == "slots":
                _do_slots(p, fid, eff, depth)
            elif do == "queue":
                _do_queue(p, fid, eff)
            elif do == "notify":
                flowstore.add_queue_item("urgent", eff.get("reason") or "urgent", flow_id=fid, urgent=True)
            elif do == "suppress":
                _do_suppress(fid, eff)
            elif do == "crm":
                _do_crm(fid)
            elif do == "calendar":
                _do_calendar(p, fid, eff, depth)
            elif do == "contact":
                who = ", ".join(x for x in (eff.get("name"), eff.get("title"), eff.get("email")) if x) or "unnamed"
                flowstore.add_queue_item("handoff", f"wrong person: referred to {who}. Add the contact (Hunter is "
                                         "not called automatically: credits are protected)", flow_id=fid,
                                         payload={k: eff.get(k) for k in ("name", "title", "email")})
        except Exception as e:  # noqa: BLE001 - a failing effect goes to a person, the rest still run
            p.error(f"effect {do} {fid}", e)
            flowstore.add_queue_item("step_failed", f"{do} failed: {type(e).__name__}", flow_id=fid,
                                     payload={"error": resilience.redact(e)})


def _cancel(fid: str) -> None:
    outbox.cancel(fid)
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET status='discarded', hold_reason='superseded', updated_at=? WHERE flow_id=? "
                  "AND status IN ('review','held','approved','queued')", (clock.now_iso(), fid))
        c.execute("DELETE FROM flow_pending WHERE flow_id=? AND json_extract(effect_json,'$.do') IN ('write','slots')",
                  (fid,))


def _people(st: dict) -> tuple[dict, dict]:
    who = st.get("who") or {}
    co_id, ct_id = who.get("co"), who.get("ct")
    if co_id is None:
        with db.connect() as c:
            r = c.execute("SELECT company_id, contact_id FROM flow_state WHERE flow_id=?", (st["id"],)).fetchone()
        co_id, ct_id = (r["company_id"], r["contact_id"]) if r else (None, None)
    co = (db.get_company(co_id) if co_id is not None else None) or {"id": co_id, "name": "", "contacts": []}
    ct = next((x for x in co.get("contacts") or [] if x["id"] == ct_id), None) or co.get("poc") or {}
    return co, ct


def _do_suppress(fid: str, eff: dict) -> None:
    st = flowstore.load(fid) or {"id": fid}
    _co, ct = _people(st)
    email = (ct.get("email") or "").strip().lower()
    if email:
        reason = eff.get("reason") or "flow"
        if eff.get("until"):
            reason += f" (until {eff['until'][:10]})"
        ostore.suppress(email, reason)


def _do_crm(fid: str) -> None:
    try:
        from .crm import sync
        sync.sync_flow(fid)
    except Exception as e:  # noqa: BLE001 - the CRM never blocks the email flow
        log.warning("crm sync %s: %s", fid, type(e).__name__)


def _do_queue(p: _Pass, fid: str, eff: dict) -> None:
    flowstore.add_queue_item(eff.get("kind") or "handoff", eff.get("reason") or "", flow_id=fid,
                             urgent=bool(eff.get("urgent")))
    st = flowstore.load(fid)
    if st and st["st"]["state"] == "handed_to_human" and eff.get("kind") in ("handoff", "urgent", "step_failed",
                                                                              "watchdog"):
        _handoff_summary(p, fid, st, eff.get("reason") or "")


def _handoff_reason(reason: str) -> str:
    r = reason.lower()
    if "limit" in r:
        return "limit_reached"
    if "risk" in r:
        return "risk_flag"
    if "hot lead" in r:
        return "hot_lead_declined"
    if "silent after slots" in r or "no confirmation" in r:
        return "no_confirmation"
    if "unclear" in r:
        return "unclear"
    return "other"


def _handoff_summary(p: _Pass, fid: str, st: dict, reason: str) -> None:
    with db.connect() as c:
        if c.execute("SELECT 1 FROM handoffs WHERE flow_id=? AND resolved_at IS NULL", (fid,)).fetchone():
            return
    co, ct = _people(st)
    msgs = _thread(fid)
    ctx = writers.base_ctx(co, ct, style_examples=[], flow_id=fid, flow_state=S.context_for(st, "handoff"),
                           thread=msgs, handoff_reason=_handoff_reason(reason),
                           what_the_agent_tried=f"{st['n']['fu'][0]} follow-ups, {st['n']['rep'][0]} replies, "
                                                f"{st['n']['nudge'][0]} slot nudges",
                           score_and_reasons=[f"score {co.get('score')}, tier {co.get('tier')}"])
    summary = None
    if p.llm_ok(fid):
        d = writers.write("handoff_summary", ctx)
        summary = (d or {}).get("summary")
    if not summary:                            # model down: the template summary, no call
        summary = writers._fallback_handoff(ctx)
    with db.connect() as c:
        c.execute("INSERT INTO handoffs(flow_id, reason, summary_json, created_at) VALUES (?,?,?,?)",
                  (fid, reason, json.dumps(summary, ensure_ascii=False, default=str), clock.now_iso()))


# --- slots and calendar ---------------------------------------------------------------------------------------
def _do_slots(p: _Pass, fid: str, eff: dict, depth: int) -> None:
    if not p.llm_ok(fid):
        _defer(p, fid, eff, "llm", "model unavailable")
        return
    if not p.cal_ok():
        _defer(p, fid, eff, "calendar", "calendar unavailable")
        return
    st = flowstore.load(fid)
    purpose = eff.get("purpose") or "offer"
    if purpose == "offer" and not eff.get("near") and not booking.get_booking(fid):
        asked = _asked_time(fid, st)
        if asked:
            # D104: "Interested, can we do it at 7pm tomorrow?" -> book that time if it is free, else offer
            # the free times closest to it (before, the agent ignored it and offered three other times).
            r = booking.add_exact(fid, asked, provider=p.cal(), lead_tz=(st.get("who") or {}).get("tz"), proposed=True)
            if r["status"] == "ok":
                b = booking.confirm(fid, r["n"], provider=p.cal())
                if b.get("status") in ("booked", "already_booked"):
                    _post(p, fid, {"type": "booked", "at": clock.now_iso(), "actor": "system",
                                   "data": {k: b.get(k) for k in ("ev", "start", "end", "link", "att", "invite_uid")}},
                          depth)
                    return
            probs = set(r.get("problems") or []) if r.get("status") == "busy" else set()
            if probs & {"buffer", "double_booking"}:
                note = f"I already have something on at {_fmt_my_time(asked)}, so here are the closest times I have."
            else:
                note = f"I can't do {_fmt_my_time(asked)}, so here are the closest times I have."
            _save_pending(fid, note=note)
            eff = {**eff, "near": asked}
    dec = p.alts.pop(fid, None)
    why = ""
    if dec and dec.get("alternatives"):
        found = [{"n": a["n"], "start": a["start"], "end": a["end"], "hold": None} for a in dec["alternatives"]]
        booking.release(fid, provider=p.cal(), reason="counter")
        with db.connect() as c:
            c.execute("INSERT INTO slot_offers(flow_id, slots_json, lead_tz, lead_tz_src, expires_at, status, created_at)"
                      " VALUES (?,?,?,?,?,'open',?)",
                      (fid, json.dumps([{"n": x["n"], "start": x["start"], "end": x["end"], "hold_id": None}
                                        for x in found]), st["who"].get("tz"), st["who"].get("tz_src"),
                       clock.iso(clock.now() + timedelta(hours=config.HOLD_HOURS)), clock.now_iso()))
    else:
        found = booking.offer(fid, st["who"].get("tz"), st["who"].get("tz_src"), provider=p.cal(),
                              near=eff.get("near"), windows=eff.get("windows"), later=eff.get("later"))
        if found is None:
            why = booking.last_reason(fid)
            if why.startswith("unavailable"):
                p.mark_down("calendar")
                _defer(p, fid, eff, "calendar", why)
                return
            found = []                                    # fail closed: the reducer hands it to a person
    _post(p, fid, {"type": "slots_offered", "at": clock.now_iso(), "actor": "system",
                   "data": {"slots": found, "round": st["n"]["resch"][0], "purpose": purpose,
                            "reason": why or None}}, depth)


_HAS_TIME = re.compile(r"\b\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)|\bnoon\b|\b\d{1,2}:\d{2}\b", re.I)


def _asked_time(fid: str, st: dict) -> str | None:
    """The exact time the lead's latest reply asks for (UTC ISO), or None. Model only when a time is written."""
    rows = [r for r in _thread_rows(fid) if r["direction"] == "in"]
    if not rows:
        return None
    text = rows[-1].get("body_clean") or ""
    if not _HAS_TIME.search(text):
        return None
    tz = (st.get("who") or {}).get("tz")
    # D116: a time the lead names ("Would Thursday at 3:00 PM work?") gets its own small check; the slot-reply
    # prompt (made for picking offered slots) scored it 0.3-0.6 "unclear" and three unrelated slots went out.
    return classifier.asked_time(text, _thread(fid)[-5:], lead_tz=tz, flow_id=fid)


def _do_calendar(p: _Pass, fid: str, eff: dict, depth: int) -> None:
    op = eff.get("op")
    cal = p.cal()
    if op == "release_holds":
        booking.release(fid, provider=cal)
        return
    if not p.cal_ok():
        if op in ("create_event", "patch_event", "delete_event"):
            _defer(p, fid, eff, "calendar", "calendar unavailable")
        return
    now = clock.now_iso()
    if op == "create_event" or (op == "patch_event" and eff.get("n") is not None and not booking.get_booking(fid)):
        r = booking.confirm(fid, int(eff.get("n") or 0), provider=cal)
        status = r.get("status")
        if status in ("booked", "already_booked"):
            _post(p, fid, {"type": "booked", "at": now, "actor": "system",
                           "data": {k: r.get(k) for k in ("ev", "start", "end", "link", "att", "invite_uid")}}, depth)
        elif status == "taken":                          # re-check failed: fresh slots, one reschedule round
            _post(p, fid, {"type": "slot_reply", "at": now, "actor": "system",
                           "data": {"intent": "reschedule", "alternative_windows": [], "reason": "slot taken"}}, depth)
        elif (r.get("reason") or "").startswith("unavailable"):
            _defer(p, fid, eff, "calendar", r.get("reason") or "calendar unavailable")
        else:
            _post(p, fid, {"type": "handoff", "at": now, "actor": "system",
                           "data": {"reason": f"booking failed: {status} {r.get('reason') or ''}".strip()}}, depth)
        return
    b = booking.get_booking(fid)
    if op == "patch_event" and b:
        start, end = eff.get("start"), eff.get("end")
        if start and b["start_utc"] != start:
            cal.patch_event(b["calendar_event_id"], start, end)
            with db.connect() as c:
                c.execute("UPDATE bookings SET start_utc=?, end_utc=?, status='moved', updated_at=? WHERE id=?",
                          (start, end, now, b["id"]))
            booking.release(fid, provider=cal)
            if eff.get("n") is not None:                  # a fresh slot chosen after a counter
                _post(p, fid, {"type": "booked", "at": now, "actor": "system",
                               "data": {"ev": b["calendar_event_id"], "start": start, "end": end,
                                        "link": b.get("meeting_link"), "att": b.get("attendee_email")}}, depth)
    elif op == "delete_event" and b:
        cal.delete_event(b["calendar_event_id"])
        with db.connect() as c:
            c.execute("UPDATE bookings SET status='cancelled', updated_at=? WHERE id=?", (now, b["id"]))


# --- writing ---------------------------------------------------------------------------------------------------
def _thread(fid: str) -> list[dict]:
    return [{"dir": r["direction"], "at": r["at"],
             "intent": r.get("classified_intent") if r["direction"] == "in" else r.get("kind"),
             "body": ((r.get("body_clean") if r["direction"] == "in" else r.get("body")) or "")[:1500]}
            for r in _thread_rows(fid)]


def _thread_subject(fid: str) -> str:
    with db.connect() as c:
        r = c.execute("SELECT subject FROM messages WHERE flow_id=? AND direction='out' AND subject IS NOT NULL "
                      "ORDER BY at, id LIMIT 1", (fid,)).fetchone()
    s = (r["subject"] if r else "") or ""
    prefix = (osettings.DEMO_SUBJECT_PREFIX or "").strip()
    if prefix and s.startswith(prefix):
        s = s[len(prefix):].strip()
    return s


def _other_names(fid: str) -> list[str]:
    with db.connect() as c:
        rows = c.execute("SELECT c.name AS co, ct.name AS ct FROM flow_state f JOIN companies c ON c.id=f.company_id "
                         "LEFT JOIN contacts ct ON ct.id=f.contact_id WHERE f.active=1 AND f.flow_id!=? LIMIT 200",
                         (fid,)).fetchall()
    return sorted({x for r in rows for x in (r["co"], r["ct"]) if x})


def _offered(st: dict) -> list[dict]:
    return [{"n": r[0], "start": r[1], "end": r[2]} for r in st["slots"]["rows"] if r[3] in ("offered", "held")]


def _last_change(fid: str) -> dict:
    with db.connect() as c:
        r = c.execute("SELECT * FROM booking_changes WHERE flow_id=? ORDER BY id DESC LIMIT 1", (fid,)).fetchone()
    return dict(r) if r else {}


def _step_n(step_key: str) -> int:
    tail = (step_key or "").rsplit(":", 1)[-1]
    return int(tail) if tail.isdigit() else 1


def _booked_ctx(p: _Pass, fid: str, st: dict, kind: str, step_key: str) -> dict:
    from . import slots as SL
    tz = st["who"].get("tz")
    b = booking.get_booking(fid) or {}
    book = st.get("book") or {}
    link = b.get("meeting_link") or book.get("link")
    dec = p.bc.get(fid) or {}
    last = dec.get("decision") or _last_change(fid).get("decision")
    tail = step_key.rsplit(":", 1)[-1]
    extra = {"meeting_link": link, "calendar_titles": dec.get("privacy_terms") or []}
    if kind == "confirmation":
        start = book.get("start") or b.get("start_utc")
        extra.update(outcome="accepted", change_block=f"Booked: {SL.render_one(start, tz)}." +
                     (f"\nLink: {link}" if link else ""))
    elif tail == "cancel":
        extra["outcome"] = "cancel_ack"
    elif tail.startswith("join"):
        extra["outcome"] = "join_help"
    elif tail.startswith("ack"):
        extra["outcome"] = "ack_only"
    elif tail.startswith("r"):
        extra.update(outcome="missed_call" if last == "missed" else "countered", offered_slots=_offered(st))
    else:
        moves = book.get("moves") or []
        block = dec.get("rendered")
        if not block and moves:
            old, new = moves[-1]
            block = f"Was: {SL.render_one(old, tz)}.\nNow: {SL.render_one(new, tz)}." + (
                f"\nSame link: {link}" if link else "")
        extra.update(outcome="accepted", change_block=block)
    return extra


def _writer_ctx(p: _Pass, fid: str, st: dict, kind: str, purpose: str, step_key: str) -> dict:
    co, ct = _people(st)
    msgs = _thread(fid)
    tz = st["who"].get("tz")
    ins = [m for m in msgs if m["dir"] == "in"]
    outs = [m for m in msgs if m["dir"] == "out"]
    extra = {"flow_id": fid, "flow_state": S.context_for(st, purpose), "thread": msgs,
             "thread_subject": _thread_subject(fid), "style_examples": [],
             "latest_reply": ins[-1]["body"] if ins else "", "lead_tz": tz, "my_tz": config.MY_TZ,
             "stage": st["st"].get("stage"), "other_flow_names": _other_names(fid), "n": _step_n(step_key),
             "state_goal": STATE_GOAL.get(kind, kind), "used_claims": st["facts"].get("claims") or []}
    if kind in ("follow_up", "closing"):
        last = clock.parse(st["st"].get("last_out"))
        extra.update(first_email=outs[0]["body"] if outs else "", max=config.MAX_FOLLOWUPS,
                     previous_followups=[m for m in outs if m["intent"] == "follow_up"],
                     days_since_last_send=(clock.now() - last).days if last else "unknown")
    elif kind == "win_back":
        extra.update(first_email=outs[0]["body"] if outs else "")
    elif kind in ("reply", "courtesy", "clarify"):
        with db.connect() as c:
            r = c.execute("SELECT classified_intent, confidence FROM messages WHERE flow_id=? AND direction='in' AND "
                          "classified_intent IS NOT NULL ORDER BY id DESC LIMIT 1", (fid,)).fetchone()
        extra.update(classification={"intent": r["classified_intent"], "confidence": r["confidence"]} if r else {},
                     turn_number=st["n"]["rep"][0] + 1, max_turns=st["n"]["rep"][1])
    elif kind in ("slot_offer", "slot_nudge"):
        offered = _offered(st)
        extra.update(offered_slots=offered, slot_count=len(offered), lead_timezone_known=bool(tz),
                     max=config.MAX_SLOT_NUDGES)
        if kind == "slot_nudge":
            extra["n"] = _step_n(step_key)
    elif kind in ("booked_change", "confirmation"):
        extra.update(_booked_ctx(p, fid, st, kind, step_key))
    return writers.base_ctx(co, ct, **extra)


def _confirmation_draft(ctx: dict) -> dict:
    return {"kind": "booked_change", "outcome": "accepted",
            "subject": validators.reply_subject(ctx.get("thread_subject") or "Our call"),
            "body": "Thank you, the call is booked.\n\n{{CHANGE_BLOCK}}\n\nSee you then.",
            "claims_used": [], "cta": "none", "next_action": None, "needs_human": not ctx.get("change_block"),
            "risk_flags": [], "model_json": {}, "prompt_name": "template:confirmation", "prompt_version": "1.0",
            "fallback": True, "to": ctx.get("to"), "blocks": {"CHANGE_BLOCK": str(ctx.get("change_block") or "")},
            "notes": ""}


def _step_drafted(fid: str, step_key: str) -> bool:
    with db.connect() as c:
        if c.execute("SELECT 1 FROM outbox WHERE flow_id=? AND step_key=?", (fid, step_key)).fetchone():
            return True
        return bool(c.execute("SELECT 1 FROM flow_drafts WHERE flow_id=? AND step_key=? AND status IN "
                              "('review','held','approved','queued','sent')", (fid, step_key)).fetchone())


def _last_inbound_id(fid: str) -> int:
    with db.connect() as c:
        r = c.execute("SELECT MAX(id) FROM messages WHERE flow_id=? AND direction='in' AND classified_intent IS NOT NULL "
                      "AND classified_intent NOT IN ('bounce')", (fid,)).fetchone()
    return int(r[0] or 0)


def _msg_domain() -> str:
    e = osettings.SENDER_EMAIL or ""
    return e.split("@", 1)[1] if "@" in e else "leadengine.local"


_GREETING = re.compile(r"^(hi|hello|hey|dear)\b", re.I)


def _pending_key(fid: str) -> str:
    return f"pending_answer:{fid}"


def _save_pending(fid: str, **kw) -> None:
    """D116: text the next slot offer / confirmation must carry, tied to the lead's latest reply (a newer reply
    makes it stale). answer = the reply writer's answer to their non-scheduling question; note = why the time
    they asked for was not booked."""
    kw = {k: str(v).strip() for k, v in kw.items() if v and str(v).strip()}
    if not kw:
        return
    inb = _last_inbound_id(fid)
    cur = ostore.get_setting(_pending_key(fid)) or {}
    if cur.get("inbound") != inb:
        cur = {"inbound": inb}
    cur.update(kw)
    ostore.set_setting(_pending_key(fid), cur)


def _pending(fid: str) -> dict:
    cur = ostore.get_setting(_pending_key(fid)) or {}
    return cur if cur.get("inbound") == _last_inbound_id(fid) else {}


def _answer_ok(ans: str, ctx: dict) -> bool:
    """The carried answer was written by the reply writer, so it gets that writer's code checks here: no
    forbidden content, every name/number in the inputs, and no times or dates (code owns those)."""
    d = {"body": ans, "subject": "", "claims_used": []}
    if validators.times_in(ans):
        return False
    res = [r for r in validators.check_forbidden(d, ctx)] + \
          [r for r in validators.check_grounding(d, ctx) if r.get("check") != "claims"]
    return all(r.get("passed") for r in res)


def _with_pending(draft: dict, pend: dict, ctx: dict) -> dict:
    """Insert the pending answer after the opening line and the note just above {{SLOTS}}, as code blocks
    ({{ANSWER}}, {{ASKED_NOTE}}): they reach the lead and the second-model verifier, but the model-text limits
    (word count, asks, times) apply to what the slot writer wrote. The answer passes its own checks first."""
    if not pend:
        return draft
    body = draft.get("body") or ""
    blocks = dict(draft.get("blocks") or {})
    note = pend.get("note")
    if note and validators.SLOTS_TOKEN in body:
        body = body.replace(validators.SLOTS_TOKEN, "{{ASKED_NOTE}}\n\n" + validators.SLOTS_TOKEN, 1)
        blocks["ASKED_NOTE"] = note
    ans = pend.get("answer")
    if ans and _answer_ok(ans, ctx):
        paras = body.split("\n\n")
        i = 1 if paras and _GREETING.match(paras[0].strip()) else 0
        paras.insert(min(i + 1, len(paras)), "{{ANSWER}}")
        body = "\n\n".join(paras)
        blocks["ANSWER"] = ans
    elif ans:
        log.info("pending answer dropped by its checks: %s", ans[:120])
    return {**draft, "body": body, "blocks": blocks}


def _regen_count(fid: str, step_key: str) -> int:
    with db.connect() as c:
        return int(c.execute("SELECT COUNT(*) FROM flow_drafts WHERE flow_id=? AND step_key=? AND status!='shadow'",
                             (fid, step_key)).fetchone()[0])


def _fmt_my_time(iso_s: str) -> str:
    from zoneinfo import ZoneInfo
    d = clock.parse(iso_s).astimezone(ZoneInfo(config.MY_TZ))
    h = d.hour % 12 or 12
    return f"{d.strftime('%A')} {d.day} {d.strftime('%B')}, {h}:{d.minute:02d} {'am' if d.hour < 12 else 'pm'} " \
           f"{'IST' if config.MY_TZ == 'Asia/Kolkata' else config.MY_TZ}"


def _do_write(p: _Pass, fid: str, eff: dict, *, depth: int = 0, regen_of: dict | None = None) -> int | None:
    kind, step_key = eff["msg"], eff["step_key"]
    purpose = eff.get("purpose") or PURPOSE_OF.get(kind, "conversation")
    wkind = WRITER_KIND.get(kind)
    if wkind is None:
        flowstore.add_queue_item("step_failed", f"no writer for {kind}", flow_id=fid)
        return None
    if regen_of is None and _step_drafted(fid, step_key):
        return None                                        # idempotent: this step already has a draft
    if not p.llm_ok(fid):
        _defer(p, fid, eff, "llm", "model unavailable")
        return None
    st = flowstore.load(fid)
    ctx = _writer_ctx(p, fid, st, kind, purpose, step_key)
    if regen_of is not None:                               # D116: rewrite, don't replay the cached draft
        ctx["reviewer_feedback"] = (regen_of.get("hold_reason") or "the reviewer asked for a different version")[:600]
        ctx["attempt"] = _regen_count(fid, step_key)
    pend = _pending(fid) if (kind in ("slot_offer", "confirmation") or wkind == "confirmation") else {}
    if pend.get("answer"):
        ctx["answer_given"] = True                         # code adds the answer: the writer skips that line
    draft = _confirmation_draft(ctx) if wkind == "confirmation" else writers.write(wkind, ctx)
    if draft is not None and pend:
        draft = _with_pending(draft, pend, ctx)
    if draft is None:
        flowstore.add_queue_item("step_failed", f"writer returned nothing for {step_key}", flow_id=fid)
        return None
    template = wkind in writers.TEMPLATE_ONLY or wkind == "confirmation"
    if draft.get("fallback") and not template and not p.llm_ok(fid):
        _defer(p, fid, eff, "llm", "model unavailable while writing")
        return None
    forced_hold = None
    if kind == "reply" and regen_of is None:               # the agent's next_action goes through the reducer
        na = draft.get("next_action") or ("hand_to_human" if draft.get("needs_human") else "wait_for_reply")
        if na == "offer_slots":
            # D116: saved BEFORE the event: posting it books / offers times and writes that email right away,
            # and that email must carry the answer to their other question ("what will the demo cover?").
            _save_pending(fid, answer=(draft.get("model_json") or {}).get("answer"))
        new = _post(p, fid, {"type": "agent_reply", "at": clock.now_iso(), "actor": "agent",
                             "data": {"next_action": na, "park_until": draft.get("park_until"),
                                      "needs_human": bool(draft.get("needs_human")),
                                      "state_patch": (draft.get("model_json") or {}).get("state_patch") or {}}}, depth)
        new_state = new["st"]["state"]
        if new_state == "interested" or (na == "offer_slots" and new_state in SLOT_WAIT):
            return None                                     # ready to book: the slot email replaces this reply
        if new_state == "handed_to_human":
            forced_hold = "the agent asked for a person: suggested reply only"
        st = flowstore.load(fid)
    if kind == "reply" and draft.get("next_action") == "park_with_date":
        # D125: "mostly timing, we're busy until Q2" -> the agent parks the lead and says when it will check back.
        # That email needs no ask; the default goal ("then one small ask") made the verifier hold it.
        ctx = dict(ctx, state_goal="acknowledge their reason and say when you will check back (or that they can "
                                   "reply any time); no ask is needed")
    results = validators.validate(draft, ctx)
    vres = validators.verify(draft, ctx, results)
    if any(str(r.get("detail", "")).startswith("verifier unavailable") for r in vres) and not p.llm_ok(fid):
        _defer(p, fid, eff, "llm", "verifier unavailable")
        return None
    render_err = None
    try:
        subject, body = writers.render(draft, first_name=ctx.get("first_name"), slots=ctx.get("offered_slots") or None,
                                       lead_tz=st["who"].get("tz"), my_tz=config.MY_TZ)
    except ValueError as e:
        subject, body, render_err = draft.get("subject") or "", draft.get("body") or "", f"render: {e}"
    checks = results + vres
    if (regen_of is None and not template and not forced_hold and (not validators.passed(checks) or render_err)
            and p.llm_ok(fid)):
        # D124: the model broke a rule (a greeting, two asks, too long ...): rewrite ONCE with that reason, the
        # same as clicking Regenerate, before holding the draft for a person.
        why = (validators.hold_reason(checks) or render_err or "a check failed")[:600]
        ctx2 = dict(ctx, reviewer_feedback=why, attempt=2)
        d2 = writers.write(wkind, ctx2)
        if d2 is not None and pend:
            d2 = _with_pending(d2, pend, ctx2)
        if d2 is not None and not d2.get("fallback"):
            r2 = validators.validate(d2, ctx2)
            v2 = validators.verify(d2, ctx2, r2)
            try:
                sub2, body2 = writers.render(d2, first_name=ctx2.get("first_name"),
                                             slots=ctx2.get("offered_slots") or None,
                                             lead_tz=st["who"].get("tz"), my_tz=config.MY_TZ)
                if validators.passed(r2 + v2):
                    log.info("flow %s: %s rewritten once after: %s", fid, step_key, why[:120])
                    draft, ctx, results, vres, checks = d2, ctx2, r2, v2, r2 + v2
                    subject, body, render_err = sub2, body2, None
            except ValueError:
                pass
    flags = [f for f in draft.get("risk_flags") or [] if f not in S.BENIGN_RISK]
    scope = watchdog.SCOPE_OF_KIND.get(kind, "conversation_replies")
    if forced_hold:
        status, reason = "held", forced_hold
    elif not validators.passed(checks) or render_err:
        status, reason = "held", (validators.hold_reason(checks) or render_err)[:1000]
    elif draft.get("needs_human") or flags:
        status, reason = "review", "needs a person: " + (", ".join(flags) or "the writer asked for review")
    elif watchdog.scope_enabled(scope):
        status, reason = "queued", "autopilot"
    else:
        status, reason = "review", None
    now = clock.now_iso()
    with db.connect() as c:
        did = c.execute(
            "INSERT INTO flow_drafts(flow_id, kind, step_key, based_on_rev, last_inbound_id, subject, body, ai_subject, "
            "ai_body, model_json, claims_json, slots_json, status, hold_reason, prompt_name, prompt_version, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fid, kind, step_key, st["rev"], _last_inbound_id(fid), subject, body, subject, body,
             json.dumps(draft.get("model_json") or {}, ensure_ascii=False, default=str),
             json.dumps(draft.get("claims_used") or []), json.dumps(ctx.get("offered_slots") or []),
             status, reason, draft.get("prompt_name"), draft.get("prompt_version"), now, now)).lastrowid
        c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, output_json, validators_passed, "
                  "final_action, created_at) VALUES (?,?,?,?,?,?,?)",
                  (fid, draft.get("prompt_name"), draft.get("prompt_version"),
                   json.dumps({"draft_id": did, "step_key": step_key, "reason": reason}),
                   int(validators.passed(checks)), "draft_" + status, now))
    validators.store_results(did, checks)
    if status == "queued":
        oid = outbox.enqueue(fid, step_key, kind, did, eff.get("not_before"),
                             rfc_message_id=outbox.message_id_for(fid, step_key, _msg_domain()))
        if oid is None:
            with db.connect() as c:
                c.execute("UPDATE flow_drafts SET status='review', hold_reason=NULL WHERE id=?", (did,))
            status = "review"
    p.summary["drafts"] += 1
    p.summary[status if status in ("queued", "review", "held") else "review"] += 1
    if regen_of is None:
        _shadow(p, fid, kind, wkind, ctx, step_key, st)
    return did


def _shadow(p: _Pass, fid: str, kind: str, wkind: str, ctx: dict, step_key: str, st: dict) -> None:
    """10.8 shadow mode, minimal: PROMPT_SHADOW=name:version drafts again with prompts/<name>@<version>.md
    and stores it with status 'shadow'. It is never queued or sent."""
    if not PROMPT_SHADOW or ":" not in PROMPT_SHADOW or wkind not in writers.PROMPT_FOR:
        return
    name, version = (x.strip() for x in PROMPT_SHADOW.split(":", 1))
    if writers.PROMPT_FOR.get(wkind) != name or not p.llm_ok(fid):
        return
    from . import prompts
    path = prompts.DIR / f"{name}@{version}.md"
    if not path.exists():
        return
    real_load = prompts.load

    def load(n):
        if n == name:
            raw = path.read_text(encoding="utf-8").lstrip("\ufeff")
            first, _, rest = raw.partition("\n")
            return first.partition(":")[2].strip() or version, rest.strip("\n")
        return real_load(n)
    prompts.load = load
    try:
        d = writers.write(wkind, ctx)
    finally:
        prompts.load = real_load
    if not d:
        return
    now = clock.now_iso()
    with db.connect() as c:
        c.execute("INSERT INTO flow_drafts(flow_id, kind, step_key, based_on_rev, subject, body, ai_subject, ai_body, "
                  "model_json, status, hold_reason, prompt_name, prompt_version, created_at, updated_at) "
                  "VALUES (?,?,?,?,?,?,?,?,?,'shadow',?,?,?,?,?)",
                  (fid, kind, step_key + ":shadow", st["rev"], d.get("subject"), d.get("body"), d.get("subject"),
                   d.get("body"), json.dumps(d.get("model_json") or {}, default=str), "shadow mode: never sent",
                   d.get("prompt_name"), d.get("prompt_version"), now, now))


# =====================================================================================================
# sending (10.4)
# =====================================================================================================
def _draft_row(did) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM flow_drafts WHERE id=?", (did,)).fetchone()
    return dict(r) if r else None


def _sends_today() -> int:
    start = clock.iso(clock.now().replace(hour=0, minute=0, second=0))
    with db.connect() as c:
        flow = c.execute("SELECT COUNT(*) FROM outbox WHERE status='sent' AND updated_at>=?", (start,)).fetchone()[0]
    return ostore.sends_today() + flow


def _human_approved(draft_id) -> bool:
    with db.connect() as c:
        return c.execute("SELECT 1 FROM decisions WHERE final_action LIKE 'human%approved%' AND "
                         "json_extract(output_json,'$.draft_id')=? LIMIT 1", (draft_id,)).fetchone() is not None


def _detect_agreed(fid: str, kind: str, body: str) -> str | None:
    """D103: an email of ours that fixes one exact time ("4PM works, I'll send the invite") must be backed by a
    real booking. Returns the UTC start to book, or None."""
    if kind in ("first_touch", "confirmation", "booked_change") or booking.get_booking(fid):
        return None
    try:
        st0 = flowstore.load(fid) or {}
        return classifier.agreed_time(body, _thread(fid)[-5:], lead_tz=(st0.get("who") or {}).get("tz"), flow_id=fid)
    except Exception:  # noqa: BLE001 - a nicety; the person can still book from the panel
        log.exception("agreed_time failed")
        return None


def _agreed_start(draft_id) -> str | None:
    with db.connect() as c:
        r = c.execute("SELECT json_extract(output_json,'$.agreed_start') FROM decisions WHERE final_action LIKE "
                      "'human%approved%' AND json_extract(output_json,'$.draft_id')=? ORDER BY id DESC LIMIT 1",
                      (draft_id,)).fetchone()
    return r[0] if r and r[0] else None


def book_time(flow_id: str, start: str, *, sender=None, provider=None) -> dict:
    """A person books one exact time from the dashboard (e.g. after agreeing it by hand). Checks the calendar
    is free, creates the event (redirected in demo), then the agent writes the confirmation email for review."""
    init()
    return _book_exact(_Pass(sender, provider), flow_id, start, actor="human")


def _book_exact(p: _Pass, flow_id: str, start: str, *, actor: str = "human") -> dict:
    st = flowstore.load(flow_id)
    if st is None:
        return {"ok": False, "reason": "flow not found"}
    if (st["st"]["state"], "booked") not in S.TRANSITIONS:
        return {"ok": False, "reason": f"can't book from state {st['st']['state']}"}
    if booking.get_booking(flow_id):
        return {"ok": False, "reason": "a call is already booked; use the change flow instead"}
    r = booking.add_exact(flow_id, start, provider=p.cal(), lead_tz=(st.get("who") or {}).get("tz"), ignore_rules=True)
    if r["status"] != "ok":
        return {"ok": False, "reason": r.get("reason") or ("calendar not free: " + ", ".join(r.get("problems") or []))}
    b = booking.confirm(flow_id, r["n"], provider=p.cal(), relaxed=True)
    if b.get("status") not in ("booked", "already_booked"):
        return {"ok": False, "reason": f"booking failed: {b.get('status')} {b.get('reason') or ''}".strip()}
    _post(p, flow_id, {"type": "booked", "at": clock.now_iso(), "actor": actor,
                       "data": {k: b.get(k) for k in ("ev", "start", "end", "link", "att", "invite_uid")}})
    return {"ok": True, "start": b.get("start"), "link": b.get("link")}


def send_checks(row: dict, sender=None) -> tuple:
    """10.4: (ok, reason[, retry_at]). Reasons start with a code the engine acts on:
    stale/inbound -> draft discarded; expired -> expired; scope -> back to review; guardrail/suppressed -> held;
    pause/pending/cap/window/gap -> deferred with a retry time (no attempt counted)."""
    now = clock.now()
    d = _draft_row(row.get("draft_id"))
    if not d or d["status"] not in ("queued", "approved"):
        return False, "draft: no queued draft for this step"
    if watchdog.global_pause():
        return False, "pause: global pause is on", clock.iso(now + timedelta(minutes=15))
    st = flowstore.load(row["flow_id"])
    if st is None:
        return False, "draft: flow not found"
    if int(st["rev"]) != int(d["based_on_rev"] or -1) and not (
            _human_approved(d["id"]) and st["st"]["state"] not in S.TERMINAL):
        # a person read and approved this exact text: only a NEW reply (checked below) makes it stale (D103)
        return False, "stale: the flow changed since the draft was written"
    with db.connect() as c:
        pending = c.execute("SELECT 1 FROM flow_pending WHERE flow_id=? AND json_extract(effect_json,'$.do') IN "
                            "('inbound','slot_reply','booked_change') LIMIT 1", (row["flow_id"],)).fetchone()
        newer = c.execute("SELECT 1 FROM messages WHERE flow_id=? AND direction='in' AND id>? AND classified_intent "
                          "IS NOT NULL AND classified_intent NOT IN ('bounce') LIMIT 1",
                          (row["flow_id"], int(d["last_inbound_id"] or 0))).fetchone()
    if newer:
        return False, "inbound: a new reply arrived after the draft was made"
    if pending:
        return False, "pending: a new reply is waiting to be read", clock.iso(now + timedelta(minutes=15))
    created = clock.parse(d["created_at"])
    if created and now - created > timedelta(hours=config.DRAFT_MAX_AGE_HOURS):
        return False, "expired: the draft is older than 24 hours"
    scope = watchdog.SCOPE_OF_KIND.get(row["kind"], "conversation_replies")
    if d.get("hold_reason") == "autopilot" and not watchdog.scope_enabled(scope):
        return False, f"scope: autopilot '{scope}' is off"
    _co, ct = _people(st)
    to = (ct.get("email") or "").strip()
    if not to:
        return False, "guardrail: no address for the contact"
    sup = ostore.is_suppressed(to)
    if sup and not (row["kind"] == "courtesy" and str(sup.get("reason") or "").startswith("not_interested")):
        # the one courteous thank-you after a polite "no" may still go out; nothing else does
        return False, f"suppressed: {sup['value']} ({sup['reason']})"
    sender = sender or _sender_for_checks()
    ok, why = sender.ready()
    if not ok:
        return False, f"guardrail: email provider '{sender.name}' is not ready: {why}"
    redirect = osettings.DEMO_REDIRECT_TO
    if redirect and ("@" not in redirect or " " in redirect):
        return False, "guardrail: DEMO_REDIRECT_TO is not an email address"
    if getattr(sender, "real", True) and not redirect:
        if not osettings.ALLOW_REAL_RECIPIENTS:
            return False, "guardrail: real recipients are off (set DEMO_REDIRECT_TO or ALLOW_REAL_RECIPIENTS=yes)"
        if not osettings.POSTAL_ADDRESS:
            return False, "guardrail: POSTAL_ADDRESS is not set"
    if row["kind"] not in S.EXEMPT_GAP:
        if not osettings.SEND_NOW and _sends_today() >= osettings.DAILY_SEND_CAP:
            tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0)
            return False, f"cap: daily send cap reached ({osettings.DAILY_SEND_CAP})", clock.iso(tomorrow)
        tz = (st.get("who") or {}).get("tz")
        # D118: the window is for unprompted emails; an answer to a lead who just wrote goes out at once
        if not config.DEMO_PACE and not S.answering(st["st"]) and not clock.in_send_window(now, tz, config.SEND_WINDOW):
            nxt = clock.next_send_time(now, tz, config.SEND_WINDOW, config.SEND_JITTER_MIN, seed=row["id"])
            return False, "window: outside the send window", clock.iso(nxt)
        last = clock.parse(st["st"].get("last_out"))
        if last and not S.answering(st["st"]) and now < last + timedelta(hours=config.gap_hours()):
            return False, "gap: one message per thread per 24 hours", \
                clock.iso(last + timedelta(hours=config.gap_hours()))
    return True, "ok"


_check_sender = None


def _sender_for_checks():
    from ..outreach.senders import get_sender
    return _check_sender or get_sender()


class _FlowSender:
    """outbox.send_due calls send_row(row). Real providers go through resilience.call('gmail_send')."""

    def __init__(self, p: _Pass):
        self.p = p

    def send_row(self, row: dict) -> dict:
        return _deliver(self.p, row)


def _thread_headers(fid: str) -> tuple[dict, str | None]:
    with db.connect() as c:
        rows = c.execute("SELECT rfc_message_id, provider_thread_id FROM messages WHERE flow_id=? AND "
                         "(direction='out' OR classified_intent IS NOT NULL) ORDER BY at, id", (fid,)).fetchall()
    ids = [r["rfc_message_id"] for r in rows if r["rfc_message_id"]]
    thread = next((r["provider_thread_id"] for r in reversed(rows) if r["provider_thread_id"]), None)
    h = {}
    if ids:
        h["In-Reply-To"] = ids[-1]
        h["References"] = " ".join(ids[-10:])
    return h, thread


def _gmail_send(sender, to, subject, body, reply_to, headers, thread_id, message_id):
    """GmailSender.send plus the two things a reply needs: our Message-ID and the provider threadId."""
    import base64
    from email.message import EmailMessage
    from email.utils import formataddr

    from ..outreach.senders import gmail
    own = sender._own_email()
    msg = EmailMessage()
    msg["From"] = formataddr((osettings.SENDER_NAME, own)) if own else osettings.SENDER_NAME
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg["Message-ID"] = message_id
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content(body, charset="utf-8")
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")
    payload = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
    with gmail._client() as c:
        access = sender._access_token(c)
        resp = c.post(f"{gmail.API}/messages/send", json=payload, headers={"Authorization": f"Bearer {access}"})
    resilience.raise_for_status(resp)
    data = resp.json()
    from ..outreach.senders import SendResult
    return SendResult(message_id=data["id"], thread_id=data.get("threadId"), real=True)


def _deliver(p: _Pass, row: dict) -> dict:
    from ..outreach import sending
    sender = p.snd()
    d = _draft_row(row["draft_id"])
    st = flowstore.load(row["flow_id"])
    co, ct = _people(st)
    to = (ct.get("email") or "").strip()
    redirect = osettings.DEMO_REDIRECT_TO
    delivered = redirect or to
    subject, body = d["subject"], d["body"]
    if redirect:                                   # the phase-2 demo redirect applies to every flow send
        body = sending.redirect_note(ct, co.get("name") or "", to) + body
        prefix = (osettings.DEMO_SUBJECT_PREFIX or "").strip()
        subject = f"{prefix} {subject}" if prefix else subject
    headers, thread = _thread_headers(row["flow_id"])
    reply = osettings.REPLY_TO or osettings.SENDER_EMAIL
    if reply:
        headers["List-Unsubscribe"] = f"<mailto:{reply}?subject=unsubscribe>"
    rfc = row.get("rfc_message_id") or outbox.message_id_for(row["flow_id"], row["step_key"], _msg_domain())

    def go():
        if getattr(sender, "name", "") == "gmail" and getattr(sender, "real", False):
            return _gmail_send(sender, delivered, subject, body, reply or None, headers, thread, rfc)
        return sender.send(delivered, subject, body, reply_to=reply or None, headers={**headers, "Message-ID": rfc})
    res = resilience.call("gmail_send", go) if getattr(sender, "real", True) else go()
    return {"message_id": res.message_id, "rfc_message_id": rfc, "thread_id": res.thread_id or thread,
            "delivered_to": delivered, "subject": subject, "body": body}


def _send_phase(p: _Pass) -> None:
    sender = p.snd()
    if getattr(sender, "real", True) and not p.ok("gmail_send"):
        return
    with db.connect() as c:
        if not c.execute("SELECT 1 FROM outbox WHERE status='queued' LIMIT 1").fetchone():
            return
    delivered: dict[int, dict] = {}
    fs = _FlowSender(p)

    class _Capture:
        def send_row(self, row):
            out = fs.send_row(row)
            delivered[row["id"]] = out
            return out
    results = outbox.send_due(_Capture(), checks=lambda row: send_checks(row, sender))
    for r in results:
        try:
            _after_send(p, r, delivered.get(r["id"]) or {})
        except Exception as e:  # noqa: BLE001
            p.error(f"after send {r.get('flow_id')}", e)


def _set_draft(did, status, reason=None) -> None:
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET status=?, hold_reason=?, updated_at=? WHERE id=?",
                  (status, reason, clock.now_iso(), did))


def _after_send(p: _Pass, r: dict, out: dict) -> None:
    status, did, fid = r["status"], r.get("draft_id"), r["flow_id"]
    if status == "deferred":
        p.summary["send_deferred"] += 1
        return
    if status == "blocked":
        p.summary["blocked"] += 1
        code = (r.get("reason") or "").split(":", 1)[0]
        if code in ("stale", "inbound"):
            _set_draft(did, "discarded", r.get("reason"))
        elif code == "expired":
            _set_draft(did, "expired", r.get("reason"))
        elif code == "scope":
            _set_draft(did, "review", None)
        elif code in ("guardrail", "suppressed"):
            _set_draft(did, "held", r.get("reason"))
        return
    if status == "send_unknown":
        _set_draft(did, "queued", "send result unknown: check the sent folder before resending")
        return
    if status != "sent":
        return
    d = _draft_row(did) or {}
    pmid = r.get("provider_message_id") or out.get("message_id")
    with db.connect() as c:
        if pmid and c.execute("SELECT 1 FROM messages WHERE provider_message_id=?", (pmid,)).fetchone():
            pmid = f"{pmid}:{r['id']}"             # dry-run ids are content hashes: keep each send distinct
    rfc = r.get("rfc_message_id") or out.get("rfc_message_id")
    thread = r.get("provider_thread_id") or out.get("thread_id")
    mid = flowstore.add_message(fid, "out", kind=r["kind"], provider_message_id=pmid, rfc_message_id=rfc,
                                provider_thread_id=thread, from_addr=osettings.SENDER_EMAIL or None,
                                to_addr=out.get("delivered_to"), subject=d.get("subject"), body=d.get("body"),
                                at=clock.now_iso(), draft_id=did)
    _set_draft(did, "sent", None)
    p.summary["sent"] += 1
    ev = {"type": "sent", "at": clock.now_iso(), "actor": "agent",
          "data": {"kind": r["kind"], "msg_id": mid, "rfc_message_id": rfc, "provider_thread_id": thread,
                   "summary": f"{r['kind'].replace('_', ' ')} sent"}}
    _new, effects = flowstore.step(fid, ev, keys=[("message_id", rfc), ("provider_thread", thread)])
    _run_effects(p, fid, effects)
    agreed = _agreed_start(did)
    if not agreed and r["kind"] in ("reply", "clarify"):
        agreed = _detect_agreed(fid, r["kind"], d.get("body") or "")   # the agent's own reply agreed a time
    if agreed and not booking.get_booking(fid):
        res = _book_exact(p, fid, agreed, actor="human")
        if not res.get("ok"):
            _post(p, fid, {"type": "handoff", "at": clock.now_iso(), "actor": "system",
                           "data": {"reason": f"you agreed a time by email but it could not be booked: {res.get('reason')}"}})


# =====================================================================================================
# entry points for the dashboard (flow.api) and the CLI
# =====================================================================================================
def apply_human(flow_id: str, event: dict, *, sender=None, provider=None):
    """A person's action (pause, resume, take over, close, park, convince, ...) through the reducer, with its
    effects run like any other step. Returns (state, effects)."""
    init()
    p = _Pass(sender, provider)
    event = {"type": "human", "at": event.get("at") or clock.now_iso(), "actor": event.get("actor") or "human",
             "data": dict(event.get("data") or {})}
    cur = flowstore.load(flow_id)
    if cur is not None and (cur["st"]["state"], "human:" + str(event["data"].get("action"))) not in S.TRANSITIONS:
        # D103: a double-click, or a stale button (Resume when the agent already owns the thread), is a no-op.
        # Before, it queued a "transition not allowed" handoff AND replayed the last reply again, which bumped
        # the revision and silently discarded the draft the person was editing.
        return cur, []
    new, effects = flowstore.step(flow_id, event)
    _run_effects(p, flow_id, effects)
    action = event["data"].get("action")
    if action in ("resume", "close", "convince", "park"):
        with db.connect() as c:
            c.execute("UPDATE handoffs SET resolved_at=?, resolution=? WHERE flow_id=? AND resolved_at IS NULL",
                      (clock.now_iso(), {"resume": "convince"}.get(action, action), flow_id))
            c.execute("UPDATE queue_items SET resolved_at=?, resolution=? WHERE flow_id=? AND kind='handoff' "
                      "AND resolved_at IS NULL", (clock.now_iso(), action, flow_id))
    if action == "resume":
        _replay_unanswered(p, flow_id)          # after resolving, so a fresh handoff from the replay stays open
    return flowstore.load(flow_id) or new, effects


def _replay_unanswered(p: _Pass, flow_id: str) -> None:
    """After Resume: if the lead's last message came in while a person owned the thread and nothing has
    answered it, hand it to the agent now (same classification, no new LLM call for it)."""
    st = flowstore.load(flow_id)
    if not st or st["st"].get("owner") == "human" or st["st"]["state"] in S.TERMINAL:
        return
    rows = [r for r in st["msgs"]["rows"] if r[2]]
    if not rows or rows[-1][1] != "in" or not S.answering(st["st"]):
        return
    mid = rows[-1][0]
    with db.connect() as c:
        evs = c.execute("SELECT payload_json FROM thread_events WHERE flow_id=? AND event_type='inbound' "
                        "ORDER BY seq DESC", (flow_id,)).fetchall()
    for (raw,) in evs:
        try:
            ev = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if (ev.get("data") or {}).get("msg_id") == mid:
            ev["data"]["replay"] = True
            ev["at"], ev["actor"] = clock.now_iso(), "system"
            pre = None
            d = ev["data"]
            if st["st"]["state"] in SLOT_WAIT and d.get("intent") in ("unclear", "confirm_slot", "reschedule", "interested") \
                    and not d.get("stop_rule") and not [f for f in d.get("risk_flags") or [] if f not in classifier.SAFE_FLAGS]:
                # D104: a replayed slot answer ("Okay.", "4pm instead") goes through the slot reader again
                m = _msg(mid) or {}
                off = booking.open_offer(flow_id)
                if off:
                    pre = _slot_parse(flow_id, mid, m.get("body_clean") or "", off)
                    if pre.get("intent") == "confirm_slot" or pre.get("proposed_start"):
                        d["intent"] = "confirm_slot"
                    elif d.get("intent") == "unclear":
                        pre = None
            _new, effects = flowstore.step(flow_id, ev)
            _run_effects(p, flow_id, effects)
            now_state = (flowstore.load(flow_id) or _new)["st"]["state"]
            if pre is not None and now_state in SLOT_WAIT:
                _parse_slot(p, flow_id, mid, (_msg(mid) or {}).get("body_clean") or "", pre)
            return


def regenerate_draft(draft_id: int, *, sender=None, provider=None) -> int | None:
    """Write the same step again (review queue "Regenerate"). Counts against the LLM budget like any write;
    refused after MAX_REGENERATIONS regenerations of the same step. Returns the new draft id (None if deferred)."""
    init()
    d = _draft_row(draft_id)
    if not d:
        raise RegenerateRefused("draft not found")
    if d["status"] in ("sent", "queued", "shadow"):
        raise RegenerateRefused(f"this draft is already {d['status']}")
    with db.connect() as c:
        n = c.execute("SELECT COUNT(*) FROM flow_drafts WHERE flow_id=? AND step_key=? AND status!='shadow'",
                      (d["flow_id"], d["step_key"])).fetchone()[0]
    if n - 1 >= MAX_REGENERATIONS:
        raise RegenerateRefused(f"regenerated {n - 1} times already (limit {MAX_REGENERATIONS}); edit it instead")
    _set_draft(draft_id, "discarded", "regenerated")
    p = _Pass(sender, provider)
    eff = {"do": "write", "msg": d["kind"], "step_key": d["step_key"], "purpose": PURPOSE_OF.get(d["kind"])}
    return _do_write(p, d["flow_id"], eff, regen_of=d)


def approve_draft(draft_id: int, edited_subject: str | None = None, edited_body: str | None = None,
                  *, actor: str = "human") -> dict:
    """A person approves a draft (optionally edited). The edit is captured like phase 3: the model's text and
    the final text are kept on the draft, and the disagreement (rule judge, no tokens) goes to `decisions`."""
    init()
    d = _draft_row(draft_id)
    if not d:
        raise ValueError("draft not found")
    if d["status"] not in ("review", "held", "approved"):
        raise ValueError(f"this draft is already {d['status']}")
    subject = edited_subject if edited_subject is not None else d["subject"]
    body = edited_body if edited_body is not None else d["body"]
    edit = None
    ai_subject, ai_body = d.get("ai_subject") or d["subject"], d.get("ai_body") or d["body"]
    if (subject, body) != (ai_subject, ai_body):   # edited now, or earlier via the dashboard's Edit (PUT)
        from ..outreach import disagreement, learner
        before = learner.as_text(ai_subject, ai_body)
        after = learner.as_text(subject, body)
        edit = disagreement.score(before, after, use_llm=False)
    agreed = _detect_agreed(d["flow_id"], d["kind"], body) if edit else None
    oid = outbox.enqueue(d["flow_id"], d["step_key"], d["kind"], draft_id,
                         rfc_message_id=outbox.message_id_for(d["flow_id"], d["step_key"], _msg_domain()))
    now = clock.now_iso()
    with db.connect() as c:
        c.execute("UPDATE flow_drafts SET subject=?, body=?, status=?, hold_reason=NULL, updated_at=? WHERE id=?",
                  (subject, body, "queued" if oid else "approved", now, draft_id))
        c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, output_json, final_action, created_at) "
                  "VALUES (?,?,?,?,?,?)",
                  (d["flow_id"], d.get("prompt_name"), d.get("prompt_version"),
                   json.dumps({"draft_id": draft_id, "edit": edit, "agreed_start": agreed}, default=str),
                   f"{actor}_approved" + ("_edited" if edit else ""), now))
    return {"ok": True, "outbox_id": oid, "status": "queued" if oid else "approved", "edit": edit,
            "agreed_start": agreed}


def show(flow_id: str) -> dict | None:
    st = flowstore.load(flow_id)
    if st is None:
        return None
    return {"state": st, "events": flowstore.events(flow_id)[-20:], "outbox": outbox.rows_for(flow_id),
            "queue": flowstore.open_queue_items(flow_id=flow_id)}


def health() -> dict:
    budget = resilience.budget_left(None)
    with db.connect() as c:
        h = c.execute("SELECT COUNT(*) FROM llm_calls WHERE at>=? AND outcome IN ('ok','failed')",
                      (clock.iso(clock.now() - timedelta(hours=1)),)).fetchone()[0]
        dd = c.execute("SELECT COUNT(*) FROM llm_calls WHERE at>=? AND outcome IN ('ok','failed')",
                       (clock.iso(clock.now() - timedelta(days=1)),)).fetchone()[0]
    return {"services": resilience.health(), "global_pause": watchdog.global_pause(), "scopes": watchdog.scopes(),
            "llm_budget": {"ok": budget[0], "reason": budget[1],
                           "left_hour": max(0, config.LLM_MAX_CALLS_PER_HOUR - h),
                           "left_day": max(0, config.LLM_MAX_CALLS_PER_DAY - dd)}}

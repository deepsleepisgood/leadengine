"""Booking (section 7): offer slots with holds, confirm with re-checks, release, expire, prep brief.

offer()    reads busy time (fail closed), picks slots in code, places "HOLD: call with <company>" holds
           (UNIQUE(calendar_id, start_utc) stops two leads getting the same time), records slot_offers.
           Returns the slots, or None = hand to a person (reason in last_reason(flow_id)).
confirm()  re-reads the calendar; still valid -> one DB transaction claims the slot, the event is created
           with a video link (idempotent event key), holds are converted/released, a prep brief is stored.
           No longer valid -> {"status": "taken"} so a fresh offer is made (one reschedule round).
Nothing here sends email or changes flow state: the engine turns the results into events."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from .. import config as main_config
from .. import db
from . import config as fconfig
from . import slots as S
from .calendar import get_provider
from .calendar.base import iso, utc

_last_reason: dict[str, str] = {}


def last_reason(flow_id: str) -> str:
    """Why the last offer()/confirm() for this flow gave nothing ('' if it worked)."""
    return _last_reason.get(flow_id, "")


def _cal_id() -> str:
    return (fconfig.CALENDARS_TO_CHECK or ["primary"])[0]


def _unavailable(e: Exception) -> bool:
    try:
        from .resilience import ServiceUnavailable
    except ImportError:
        return False
    return isinstance(e, ServiceUnavailable)


def _fail_reason(e: Exception) -> str:
    kind = "unavailable" if _unavailable(e) else "calendar_error"
    return f"{kind}: {str(e)[:200]}"


# --- flow lookups ----------------------------------------------------------------------------------
def flow_info(flow_id: str) -> dict:
    """company name, contact email, lead tz, and the state dict (when the flow exists)."""
    info = {"flow_id": flow_id, "company": "", "company_id": None, "email": "", "name": "", "title": "",
            "tz": None, "state": {}}
    with db.connect() as c:
        r = c.execute("SELECT company_id, contact_id, state_json FROM flow_state WHERE flow_id=?", (flow_id,)).fetchone()
        if not r:
            return info
        info["company_id"] = r["company_id"]
        try:
            info["state"] = json.loads(r["state_json"] or "{}")
        except ValueError:
            info["state"] = {}
        co = c.execute("SELECT name FROM companies WHERE id=?", (r["company_id"],)).fetchone()
        if co:
            info["company"] = co["name"] or ""
        if r["contact_id"]:
            ct = c.execute("SELECT name, title, email FROM contacts WHERE id=?", (r["contact_id"],)).fetchone()
            if ct:
                info.update(email=ct["email"] or "", name=ct["name"] or "", title=ct["title"] or "")
    who = info["state"].get("who") or {}
    info["tz"] = who.get("tz")
    info["company"] = info["company"] or who.get("co_name") or ""
    return info


def add_key(flow_id: str, key_type: str, value: str | None) -> None:
    if not value:
        return
    try:
        from . import flowstore
        flowstore.add_key(flow_id, key_type, value)
        return
    except (ImportError, AttributeError):
        pass
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO flow_keys(key_type, key_value, flow_id, created_at) VALUES (?,?,?,?)",
                  (key_type, value, flow_id, iso(S.now())))


def other_busy(flow_id: str, now: datetime) -> list[dict]:
    """Other leads' live holds and bookings from our own tables (counted as busy even if the calendar
    listing missed them), so two leads never get the same time and the buffer holds between them."""
    out = []
    with db.connect() as c:
        for r in c.execute("SELECT start_utc, end_utc FROM calendar_holds WHERE flow_id != ? AND status='held' "
                           "AND (expires_at IS NULL OR expires_at > ?)", (flow_id, iso(now))):
            out.append({"id": None, "start": utc(r["start_utc"]), "end": utc(r["end_utc"]), "title": "",
                        "attendees": [], "kind": "hold"})
        for r in c.execute("SELECT start_utc, end_utc FROM bookings WHERE flow_id != ? AND status IN "
                           "('booked','moved','pending')", (flow_id,)):
            if r["start_utc"] and r["end_utc"]:
                out.append({"id": None, "start": utc(r["start_utc"]), "end": utc(r["end_utc"]), "title": "",
                            "attendees": [], "kind": "event"})
    return out


def own_hold_ids(flow_id: str) -> list[str]:
    with db.connect() as c:
        return [r[0] for r in c.execute("SELECT event_id FROM calendar_holds WHERE flow_id=? AND status='held' "
                                        "AND event_id IS NOT NULL", (flow_id,))]


def get_booking(flow_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM bookings WHERE flow_id=? AND status IN ('booked','moved') "
                      "ORDER BY id DESC LIMIT 1", (flow_id,)).fetchone()
    return dict(r) if r else None


def open_offer(flow_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM slot_offers WHERE flow_id=? AND status='open' ORDER BY id DESC LIMIT 1",
                      (flow_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["slots"] = json.loads(d["slots_json"] or "[]")
    return d


# --- holds ---------------------------------------------------------------------------------------------
def _claim_hold(c, flow_id: str, start: str, end: str, expires: str, now_s: str) -> bool:
    """Claim (calendar, start) for this flow. A live hold or a booking of anyone else blocks it."""
    cur = c.execute(
        "INSERT INTO calendar_holds(flow_id, calendar_id, start_utc, end_utc, expires_at, status, created_at) "
        "VALUES (?,?,?,?,?,'held',?) ON CONFLICT(calendar_id, start_utc) DO UPDATE SET "
        "flow_id=excluded.flow_id, end_utc=excluded.end_utc, expires_at=excluded.expires_at, status='held', "
        "event_id=NULL, created_at=excluded.created_at "
        "WHERE calendar_holds.status='released' OR (calendar_holds.status='held' AND "
        "(calendar_holds.expires_at <= excluded.created_at OR calendar_holds.flow_id = excluded.flow_id))",
        (flow_id, _cal_id(), start, end, expires, now_s))
    return cur.rowcount == 1


def offer(flow_id: str, lead_tz: str | None = None, lead_tz_src: str | None = None, *,
          provider=None, company: str | None = None, lead_holidays=(), near: str | None = None,
          windows=None, later: str | None = None) -> list[dict] | None:
    """Pick and hold slots. Returns [{"n","start","end","hold"}] (ISO strings) or None (-> a person)."""
    provider = provider or get_provider()
    now = S.now()
    info = flow_info(flow_id)
    company = company or info["company"] or "lead"
    if lead_tz is None:
        lead_tz = info["tz"]
    _last_reason.pop(flow_id, None)
    release(flow_id, provider=provider, reason="reoffer")          # a fresh round replaces old holds
    horizon = now + timedelta(days=(fconfig.MAX_AHEAD_BUSINESS_DAYS + 5) * 7 // 5 + 4)
    try:
        busy = provider.busy(now - timedelta(hours=2), horizon, fconfig.CALENDARS_TO_CHECK)
    except Exception as e:  # noqa: BLE001 - fail closed on ANY calendar problem
        _last_reason[flow_id] = _fail_reason(e)
        return None
    busy = list(busy) + other_busy(flow_id, now)
    chosen = _nearest(busy, now, lead_tz, lead_holidays, near) if near else None
    if not chosen and (windows or later):
        chosen = _within(busy, now, lead_tz, lead_holidays, windows, later)
    chosen = chosen or S.pick(busy, now=now, lead_tz=lead_tz, lead_holidays=lead_holidays)
    if not chosen:
        _last_reason[flow_id] = "fewer than 2 valid slots after one wider search"
        return None

    expires = iso(now + timedelta(hours=fconfig.HOLD_HOURS))
    now_s = iso(now)
    placed: list[dict] = []
    for sl in chosen:
        s, e = iso(sl["start"]), iso(sl["end"])
        with db.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not _claim_hold(c, flow_id, s, e, expires, now_s):
                continue                                   # someone else holds it: never double-hold
        try:
            hid = provider.create_hold(sl["start"], sl["end"], f"HOLD: call with {company}")
        except Exception as ex:  # noqa: BLE001
            with db.connect() as c:
                c.execute("UPDATE calendar_holds SET status='released' WHERE calendar_id=? AND start_utc=? "
                          "AND flow_id=?", (_cal_id(), s, flow_id))
            for p in placed:
                _drop_hold(provider, p["hold"])
            with db.connect() as c:
                c.execute("UPDATE calendar_holds SET status='released' WHERE flow_id=? AND status='held'", (flow_id,))
            _last_reason[flow_id] = _fail_reason(ex)
            return None
        with db.connect() as c:
            c.execute("UPDATE calendar_holds SET event_id=? WHERE calendar_id=? AND start_utc=? AND flow_id=?",
                      (hid, _cal_id(), s, flow_id))
        placed.append({"start": s, "end": e, "hold": hid})
    if len(placed) < min(2, len(chosen)):
        release(flow_id, provider=provider, reason="too_few_holds")
        _last_reason[flow_id] = "slots were taken while placing holds"
        return None
    out = [{"n": i, **p} for i, p in enumerate(placed, 1)]
    with db.connect() as c:
        c.execute("INSERT INTO slot_offers(flow_id, slots_json, lead_tz, lead_tz_src, expires_at, status, created_at) "
                  "VALUES (?,?,?,?,?,'open',?)",
                  (flow_id, json.dumps([{"n": x["n"], "start": x["start"], "end": x["end"], "hold_id": x["hold"]}
                                        for x in out]), lead_tz, lead_tz_src, expires, now_s))
    return out


def _nearest(busy, now, lead_tz, lead_holidays, near: str) -> list[dict] | None:
    """The lead asked for a time we can't do: offer the valid slots closest to it (D103)."""
    try:
        want = utc(near)
    except Exception:  # noqa: BLE001
        return None
    valid = S.valid_slots(busy, now=now, lead_tz=lead_tz, extra_days=5, lead_holidays=lead_holidays)
    if len(valid) < 2:
        return None
    my = S.ZoneInfo(fconfig.MY_TZ) if hasattr(S, "ZoneInfo") else None
    best, per_day = [], {}
    for x in sorted(valid, key=lambda x: abs((x["start"] - want).total_seconds())):
        day = x["start"].astimezone(my).date() if my else x["start"].date()
        same = [b for b in best if (b["start"].astimezone(my).date() if my else b["start"].date()) == day]
        if per_day.get(day, 0) >= 2 or any(abs((x["start"] - b["start"]).total_seconds()) < 2 * 3600 for b in same):
            continue                                    # spread them: at most 2 a day, 2 h apart (D104)
        best.append(x)
        per_day[day] = per_day.get(day, 0) + 1
        if len(best) >= (fconfig.SLOTS_OFFERED or 3):
            break
    return sorted(best, key=lambda x: x["start"])


def _within(busy, now, lead_tz, lead_holidays, windows, later) -> list[dict] | None:
    """The lead asked for a range ("next week", "Tuesday afternoon"): offer valid slots inside it (D104)."""
    ranges = []
    for w in windows or []:
        try:
            ranges.append((utc(w["from"]), utc(w["to"])))
        except Exception:  # noqa: BLE001
            continue
    try:
        after = utc(later) if later else None
    except Exception:  # noqa: BLE001
        after = None
    if not ranges and not after:
        return None
    valid = S.valid_slots(busy, now=now, lead_tz=lead_tz, extra_days=10, lead_holidays=lead_holidays)
    fit = [x for x in valid if (not after or x["start"] >= after)
           and (not ranges or any(a <= x["start"] and x["end"] <= b for a, b in ranges))]
    if not fit:
        return None
    got = S.choose(fit, fconfig.SLOTS_OFFERED, lead_tz=lead_tz, now=now)
    if len(got) < min(2, len(fit)):
        got = fit[:fconfig.SLOTS_OFFERED or 3]
    return got


def add_exact(flow_id: str, start, *, provider=None, lead_tz: str | None = None, ignore_rules: bool = False,
              proposed: bool = False) -> dict:
    """Make one specific time bookable: the lead named it ("4pm instead of 3pm"), or a person typed it in the
    dashboard. Re-reads the calendar first. Adds it to the open offer (or opens a one-slot offer) and returns
    {"status": "ok", "n", "start", "end"} | {"status": "busy", "problems"} | {"status": "error", "reason"}.
    ignore_rules (a person booking by hand) keeps only the hard checks: the calendar is free and it is not past."""
    provider = provider or get_provider()
    try:
        s = utc(start)
    except Exception:  # noqa: BLE001
        return {"status": "error", "reason": "not a valid time"}
    e = s + timedelta(minutes=fconfig.CALL_MINUTES)
    try:
        problems = recheck(flow_id, s, provider=provider, lead_tz=lead_tz, proposed=proposed)
    except Exception as ex:  # noqa: BLE001 - fail closed
        return {"status": "error", "reason": _fail_reason(ex)}
    if ignore_rules:
        problems = [x for x in problems if x in ("buffer", "past")]
        with db.connect() as c:
            if c.execute("SELECT 1 FROM bookings WHERE status IN ('booked','moved','pending') AND start_utc < ? "
                         "AND end_utc > ? AND flow_id != ?", (iso(e), iso(s), flow_id)).fetchone():
                problems.append("double_booking")
    if problems:
        return {"status": "busy", "problems": problems}
    s_iso, e_iso = iso(s), iso(e)
    off = open_offer(flow_id)
    with db.connect() as c:
        if off:
            same = next((x for x in off["slots"] if x["start"] == s_iso), None)
            n = int(same["n"]) if same else max([int(x["n"]) for x in off["slots"]] + [0]) + 1
            if not same:
                slots = off["slots"] + [{"n": n, "start": s_iso, "end": e_iso, "hold_id": None,
                                         **({"proposed": True} if proposed else {})}]
                c.execute("UPDATE slot_offers SET slots_json=? WHERE id=?", (json.dumps(slots), off["id"]))
        else:
            n = 1
            c.execute("INSERT INTO slot_offers(flow_id, slots_json, lead_tz, lead_tz_src, expires_at, status, created_at) "
                      "VALUES (?,?,?,?,?,'open',?)",
                      (flow_id, json.dumps([{"n": 1, "start": s_iso, "end": e_iso, "hold_id": None,
                                   **({"proposed": True} if proposed else {})}]), lead_tz, None,
                       iso(S.now() + timedelta(hours=fconfig.HOLD_HOURS)), iso(S.now())))
    return {"status": "ok", "n": n, "start": s_iso, "end": e_iso}


def _drop_hold(provider, hold_id: str | None) -> None:
    if not hold_id:
        return
    try:
        provider.delete_hold(hold_id)
    except Exception:  # noqa: BLE001 - a hold left behind only over-protects my time; it expires
        pass


def release(flow_id: str, *, provider=None, reason: str = "released") -> int:
    """Release every live hold of this flow and close its open offers. Returns holds released."""
    with db.connect() as c:
        rows = c.execute("SELECT id, event_id FROM calendar_holds WHERE flow_id=? AND status='held'",
                         (flow_id,)).fetchall()
        c.execute("UPDATE slot_offers SET status='released' WHERE flow_id=? AND status='open'", (flow_id,))
    if rows:
        provider = provider or get_provider()
    for r in rows:
        _drop_hold(provider, r["event_id"])
    with db.connect() as c:
        c.executemany("UPDATE calendar_holds SET status='released' WHERE id=?", [(r["id"],) for r in rows])
    return len(rows)


def expire_holds(now: datetime | None = None, *, provider=None) -> int:
    """Release holds past HOLD_HOURS and mark their offers expired. Returns holds released."""
    now_s = iso(now or S.now())
    with db.connect() as c:
        rows = c.execute("SELECT id, event_id FROM calendar_holds WHERE status='held' AND expires_at <= ?",
                         (now_s,)).fetchall()
        c.execute("UPDATE slot_offers SET status='expired' WHERE status='open' AND expires_at <= ?", (now_s,))
    if rows:
        provider = provider or get_provider()
    for r in rows:
        _drop_hold(provider, r["event_id"])
    with db.connect() as c:
        c.executemany("UPDATE calendar_holds SET status='released' WHERE id=?", [(r["id"],) for r in rows])
    return len(rows)


# --- confirm ---------------------------------------------------------------------------------------
def _drop_own_freebusy(flow_id: str, busy: list[dict]) -> list[dict]:
    """Google's free/busy repeats our own holds as anonymous blocks (no id), so excluding them by id is not
    enough: drop id-less blocks that exactly match one of this flow's live holds (D103)."""
    with db.connect() as c:
        mine = {(r[0], r[1]) for r in c.execute("SELECT start_utc, end_utc FROM calendar_holds WHERE flow_id=? AND "
                                                 "status IN ('held','converted')", (flow_id,))}
    if not mine:
        return busy
    return [b for b in busy if b.get("id") or (iso(utc(b["start"])), iso(utc(b["end"]))) not in mine]


def recheck(flow_id: str, start, *, provider=None, lead_tz: str | None = None, exclude_ids=(),
            proposed: bool = False) -> list[str]:
    """Re-read the calendar around `start`: [] if it is still bookable, else the problems.
    Raises when the calendar can't be read (callers fail closed)."""
    provider = provider or get_provider()
    s = utc(start)
    now = S.now()
    busy = provider.busy(s - timedelta(days=1), s + timedelta(days=1), fconfig.CALENDARS_TO_CHECK)
    busy = _drop_own_freebusy(flow_id, list(busy)) + other_busy(flow_id, now)
    if proposed:   # D118: the lead named this time -> calendar-free + sane hours is enough
        return S.proposed_problems(s, busy, now=now, exclude_ids=set(own_hold_ids(flow_id)) | set(exclude_ids))
    return S.slot_problems(s, busy, now=now, lead_tz=lead_tz, check_notice=False,
                           min_lead_minutes=fconfig.BUFFER_BEFORE_MIN,
                           exclude_ids=set(own_hold_ids(flow_id)) | set(exclude_ids))


def confirm(flow_id: str, n: int, *, provider=None, attendee: str | None = None, relaxed: bool = False) -> dict:
    """Book offered slot n. Returns {"status": "booked", "ev","start","end","link","att","invite_uid",
    "booking_id"} | {"status": "taken"} (make a fresh offer) | {"status": "error"|"no_offer"|"invalid_choice"}."""
    provider = provider or get_provider()
    _last_reason.pop(flow_id, None)
    existing = get_booking(flow_id)
    if existing:
        return {"status": "already_booked", **_booked_dict(existing)}
    off = open_offer(flow_id)
    if not off:
        return {"status": "no_offer"}
    slot = next((x for x in off["slots"] if int(x["n"]) == int(n)), None)
    if not slot:
        return {"status": "invalid_choice"}
    info = flow_info(flow_id)
    attendee = attendee or info["email"]
    lead_tz = off.get("lead_tz")
    s, e = utc(slot["start"]), utc(slot["end"])
    s_iso, e_iso = iso(s), iso(e)
    try:
        problems = recheck(flow_id, s, provider=provider, lead_tz=lead_tz,     # (b) and (c): right before create
                           proposed=bool(slot.get("proposed")))
        if relaxed:                                                            # a person chose this exact time
            problems = [x for x in problems if x in ("buffer", "past")]
    except Exception as ex:  # noqa: BLE001 - fail closed
        _last_reason[flow_id] = _fail_reason(ex)
        return {"status": "error", "reason": _last_reason[flow_id]}
    if problems:
        release(flow_id, provider=provider, reason="taken")
        _last_reason[flow_id] = "slot no longer valid: " + ",".join(problems)
        return {"status": "taken", "problems": problems}

    now_s = iso(S.now())
    with db.connect() as c:                                                    # one transaction: claim it
        c.execute("BEGIN IMMEDIATE")
        clash = c.execute("SELECT 1 FROM bookings WHERE status IN ('booked','moved','pending') AND start_utc < ? "
                          "AND end_utc > ?", (e_iso, s_iso)).fetchone()
        ok = not clash and (
            c.execute("UPDATE calendar_holds SET status='converted' WHERE flow_id=? AND calendar_id=? AND "
                      "start_utc=? AND status='held'", (flow_id, _cal_id(), s_iso)).rowcount == 1
            or (_claim_hold(c, flow_id, s_iso, e_iso, None, now_s) and c.execute(
                "UPDATE calendar_holds SET status='converted' WHERE flow_id=? AND calendar_id=? AND start_utc=?",
                (flow_id, _cal_id(), s_iso)).rowcount == 1))
        if not ok:
            c.rollback()
        else:
            bid = c.execute("INSERT INTO bookings(flow_id, start_utc, end_utc, attendee_email, status, created_at, "
                            "updated_at) VALUES (?,?,?,?,'pending',?,?)",
                            (flow_id, s_iso, e_iso, attendee, now_s, now_s)).lastrowid
    if not ok:
        release(flow_id, provider=provider, reason="taken")
        _last_reason[flow_id] = "slot taken by another booking"
        return {"status": "taken", "problems": ["double_booking"]}

    title = f"Sprinto call: {info['company'] or 'intro'}"
    desc = f"{fconfig.CALL_MINUTES}-minute call about compliance automation with Sprinto.\n\nRef: {flow_id}"
    try:
        ev = provider.create_event(s, e, title, attendee, desc, event_key=f"{flow_id}:{s_iso}")
    except Exception as ex:  # noqa: BLE001 - undo the claim, fail closed
        with db.connect() as c:
            c.execute("DELETE FROM bookings WHERE id=?", (bid,))
            c.execute("UPDATE calendar_holds SET status='held' WHERE flow_id=? AND calendar_id=? AND start_utc=? "
                      "AND status='converted'", (flow_id, _cal_id(), s_iso))
        _last_reason[flow_id] = _fail_reason(ex)
        return {"status": "error", "reason": _last_reason[flow_id]}

    with db.connect() as c:
        c.execute("UPDATE bookings SET calendar_event_id=?, invite_uid=?, meeting_link=?, status='booked', "
                  "updated_at=? WHERE id=?", (ev["id"], ev.get("invite_uid"), ev.get("link"), now_s, bid))
        conv = c.execute("SELECT event_id FROM calendar_holds WHERE flow_id=? AND start_utc=? AND status='converted'",
                         (flow_id, s_iso)).fetchone()
        c.execute("UPDATE calendar_holds SET event_id=? WHERE flow_id=? AND start_utc=? AND status='converted'",
                  (ev["id"], flow_id, s_iso))
        c.execute("UPDATE slot_offers SET status='chosen', chosen_n=? WHERE id=?", (int(n), off["id"]))
    if conv and conv["event_id"] and conv["event_id"] != ev["id"]:
        _drop_hold(provider, conv["event_id"])            # the tentative hold becomes the real event
    release(flow_id, provider=provider, reason="booked")  # the other holds
    add_key(flow_id, "calendar_event", ev["id"])
    add_key(flow_id, "invite_uid", ev.get("invite_uid"))
    try:
        prep_brief(flow_id)
    except Exception:  # noqa: BLE001 - the brief is a nicety; the booking stands
        pass
    return {"status": "booked", **_booked_dict(get_booking(flow_id))}


def _booked_dict(b: dict) -> dict:
    return {"ev": b["calendar_event_id"], "start": b["start_utc"], "end": b["end_utc"], "link": b["meeting_link"],
            "att": b["attendee_email"], "invite_uid": b["invite_uid"], "booking_id": b["id"]}


# --- prep brief --------------------------------------------------------------------------------------
def _playbook_section(title: str) -> dict:
    path = main_config.ROOT / "knowledge" / "role_playbook.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    best, best_hits = None, 0
    for sec in re.split(r"\n(?=## )", text):
        if not sec.startswith("## "):
            continue
        kw = re.search(r"Keywords:\s*(.+)", sec)
        words = [w.strip().lower() for w in (kw.group(1).split(",") if kw else []) if w.strip()]
        hits = sum(1 for w in words if w and w in (title or "").lower())
        if hits > best_hits:
            best, best_hits = sec, hits
    if not best:
        return {}
    angles = re.search(r"Cares about:\s*(.+)", best)
    questions = re.findall(r"^\s+-\s+(.+\?)\s*$", best, flags=re.M)
    clean = lambda s: re.sub(r"\s*\(check with Arnav\)", "", s).strip()   # noqa: E731
    return {"role": best.splitlines()[0][3:].strip(),
            "angles": [clean(a) for a in (angles.group(1).split(";") if angles else []) if clean(a).strip(". ")],
            "questions": [clean(q) for q in questions]}


def prep_brief(flow_id: str) -> dict:
    """Thread summary, evidence, playbook angles and questions for the booked call; stored on the booking."""
    info = flow_info(flow_id)
    st = info["state"]
    rows = ((st.get("msgs") or {}).get("rows") or [])
    summary = [f"{r[1]} {r[2]}: {r[5]}" for r in rows if len(r) >= 6 and r[5]]
    if not summary:
        with db.connect() as c:
            summary = [f"{r['direction']} {r['at']}: {(r['body_clean'] or r['subject'] or '')[:140]}" for r in c.execute(
                "SELECT direction, at, subject, body_clean FROM messages WHERE flow_id=? ORDER BY at DESC LIMIT 6",
                (flow_id,))]
            summary.reverse()
    evidence = []
    if info["company_id"]:
        with db.connect() as c:
            r = c.execute("SELECT evidence_json, headline FROM companies WHERE id=?", (info["company_id"],)).fetchone()
        if r:
            try:
                ev = json.loads(r["evidence_json"] or "{}")
            except ValueError:
                ev = {}
            for k, v in (ev.items() if isinstance(ev, dict) else []):
                for item in (v.get("evidence") or [] if isinstance(v, dict) else [])[:2]:
                    if item.get("text"):
                        evidence.append({"signal": k, "text": item["text"], "url": item.get("url", "")})
            if r["headline"]:
                evidence.insert(0, {"signal": "headline", "text": r["headline"], "url": ""})
    pb = _playbook_section(info["title"])
    b = get_booking(flow_id)
    brief = {"flow_id": flow_id, "company": info["company"], "contact": info["name"], "title": info["title"],
             "call_start": b["start_utc"] if b else None, "lead_tz": info["tz"],
             "thread_summary": summary[-8:], "evidence": evidence[:8],
             "playbook_role": pb.get("role"), "angles": pb.get("angles", []),
             "questions": pb.get("questions") or ["What made this worth a call now?",
                                                  "Which framework or audit is next for you?"],
             "asked": (st.get("facts") or {}).get("asked", []), "pains": (st.get("facts") or {}).get("pains", []),
             "built_at": iso(S.now())}
    if b:
        with db.connect() as c:
            c.execute("UPDATE bookings SET prep_brief_json=?, updated_at=? WHERE id=?",
                      (json.dumps(brief), iso(S.now()), b["id"]))
    return brief

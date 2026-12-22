"""Changes after a call is booked (section 7A, steps 1-6), deterministic. The model only classified the
message; this module decides, and the writer later puts two short sentences around a block code renders.

handle(flow_id, classified, sender, state) -> {
  "decision": accepted|countered|escalated|ack_only|cancel|missed|join_help|clarify,
  "new_start", "new_end", "alternatives": [{"n","start","end"}], "checks": {...}, "urgent": bool,
  "original_start", "original_end", "reason" (internal, never sent), "rendered" (block for the email),
  "link", "crm_note", "privacy_terms" (titles/attendees the email must not mention), "round" (counts as
  a reschedule round), "minutes_to_call", "book_update" (when Arnav moved the event by hand)}

Rules: the sender must be the lead or a known sender; the calendar is the truth for the current time;
the lead's number is used as written (never added to another); a counter never says why; the SAME
event is patched on accept, after one last re-check."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from email.utils import parseaddr
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .. import db
from . import booking
from . import config as fconfig
from . import slots as S
from .calendar import get_provider
from .calendar.base import iso, utc

LATE_IS_MOVE_MIN = 15          # "more than 15 minutes late" = a request to move
NOT_PAST_MIN = 3

ZONES = {"ist": "Asia/Kolkata", "est": "America/New_York", "edt": "America/New_York", "et": "America/New_York",
         "cst": "America/Chicago", "cdt": "America/Chicago", "ct": "America/Chicago",
         "mst": "America/Denver", "mdt": "America/Denver", "pst": "America/Los_Angeles",
         "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles", "gmt": "UTC", "utc": "UTC",
         "bst": "Europe/London", "cet": "Europe/Paris", "cest": "Europe/Paris", "sgt": "Asia/Singapore",
         "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "gst": "Asia/Dubai", "jst": "Asia/Tokyo"}

_KIND = {"running_late": "late", "late": "late",
         "push_start": "push", "push": "push",
         "move_later_today": "move", "move_other_day": "move", "earlier": "move", "stated_time": "move",
         "move": "move", "reschedule": "move",
         "cancel": "cancel", "cancel_call": "cancel",
         "join_problem": "join", "link_problem": "join", "join_help": "join",
         "missed_call": "missed", "missed": "missed"}


# --- reading the request ------------------------------------------------------------------------------
def _change(classified: dict) -> dict:
    ch = classified.get("change") or (classified.get("extracted") or {}).get("change") or {}
    return dict(ch) if isinstance(ch, dict) else {}


def _int(v) -> int | None:
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _zone_from(text: str, explicit: str | None, lead_tz: str | None, my_tz: str) -> tuple[str | None, str]:
    """(zone, source). Stated zone first, then 'my time' (theirs), 'your time' (mine), else who.tz."""
    if explicit:
        z = ZONES.get(explicit.strip().lower(), explicit.strip())
        try:
            ZoneInfo(z)
            return z, "stated"
        except (ZoneInfoNotFoundError, ValueError):
            return None, "unknown_zone"
    t = (text or "").lower()
    if re.search(r"\byour (time|timezone|time zone)\b", t):
        return my_tz, "your_time"
    for abbr, z in ZONES.items():
        if re.search(rf"\b{abbr}\b", t):
            return z, "stated"
    if lead_tz:
        return lead_tz, "lead_tz"
    return None, "unknown_zone"


_REL = re.compile(r"\b(\d{1,3}|an?|half an?|one|two|three)\s*(hours?|hrs?|h|minutes?|mins?|m)\s+(earlier|later|before|after)\b")
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "half an": 0.5, "half a": 0.5}


def relative_shift(text: str) -> int | None:
    """'an hour earlier' -> -60, '30 mins later' -> +30 (minutes), else None (D104)."""
    m = _REL.search((text or "").lower())
    if not m:
        return None
    n = _WORDS.get(m.group(1), None)
    n = float(m.group(1)) if n is None else n
    mins = n * 60 if m.group(2).startswith("h") else n
    return int(round(mins)) * (-1 if m.group(3) in ("earlier", "before") else 1)


def parse_stated_time(text: str, *, lead_tz: str | None, my_tz: str | None = None, now: datetime,
                      default_day: date | None = None, explicit_tz: str | None = None,
                      orig: datetime | None = None) -> tuple[datetime | None, str]:
    """'7pm my time tomorrow' -> (UTC datetime, '') or (None, why it is ambiguous). Never guesses.
    With `orig` (the booked start, D104): 'same time' keeps its clock time, 'an hour earlier' shifts it,
    and a time with no day means the call's own day."""
    my_tz = my_tz or fconfig.MY_TZ
    t = (text or "").lower()
    m = re.search(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*([ap])\.?m\.?\b", t)
    if orig is not None and not m and relative_shift(t) is not None:
        return orig + timedelta(minutes=relative_shift(t)), ""    # zone-free: "an hour earlier"
    zone, src = _zone_from(text, explicit_tz, lead_tz, my_tz)
    if not zone and orig is not None:
        zone = my_tz          # D104: our emails show every time in MY_TZ, so an unzoned "4:15" means that zone
    if not zone:
        return None, "zone_unknown"
    z = ZoneInfo(zone)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= h <= 12 or mi > 59:
            return None, "time_invalid"
        hh = h % 12 + (12 if m.group(3) == "p" else 0)
    elif re.search(r"\bnoon\b", t):
        hh, mi = 12, 0
    elif orig is not None and re.search(r"\b(same time|same slot|that time|usual time)\b", t):
        lt = orig.astimezone(z)
        hh, mi = lt.hour, lt.minute
    else:
        m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", t)
        if not m:
            return None, "no_time"
        hh, mi = int(m.group(1)), int(m.group(2))
        if 1 <= hh <= 12:
            return None, "am_pm_ambiguous"
    today = now.astimezone(z).date()
    day = None
    mons = [x[:3].lower() for x in S.MONTHS]
    dm = re.search(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({'|'.join(mons)})[a-z]*\b", t)
    md = None if dm else re.search(rf"\b({'|'.join(mons)})[a-z]*\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", t)
    if re.search(r"\b(today|tonight|this (afternoon|evening|morning))\b", t):
        day = today
    elif re.search(r"\btomorrow\b", t):
        day = today + timedelta(days=1)
    elif dm or md:                                     # an explicit date wins over a weekday name (D104)
        dd, mname = (int(dm.group(1)), dm.group(2)) if dm else (int(md.group(2)), md.group(1))
        mon = mons.index(mname) + 1
        year = today.year + (1 if (mon, dd) < (today.month, today.day) else 0)
        try:
            day = date(year, mon, dd)
        except ValueError:
            return None, "date_invalid"
    else:
        for i, name in enumerate(S.DAYS):
            if re.search(rf"\b(?:{name.lower()}|{name[:3].lower()})\b", t):
                delta = (i - today.weekday()) % 7
                if re.search(rf"\bnext\s+(?:week\s+)?(?:{name.lower()}|{name[:3].lower()})\b", t) and delta == 0:
                    delta = 7
                elif delta == 0 and not re.search(r"\b(this|today)\b", t):
                    return None, "weekday_ambiguous"
                day = today + timedelta(days=delta)
                break
    if day is None:
        if default_day is None and orig is None:
            return None, "no_day"
        day = default_day or orig.astimezone(z).date()
    return datetime.combine(day, time(hh, mi), z).astimezone(ZoneInfo("UTC")), ""



# --- helpers ------------------------------------------------------------------------------------------------
def _addr(s: str | None) -> str:
    return (parseaddr(s or "")[1] or (s or "")).strip().lower()


def _known_senders(state: dict, info: dict, book: dict | None) -> set[str]:
    who = (state or {}).get("who") or {}
    out = {_addr(x) for x in who.get("known_senders") or []}
    for v in (who.get("addr"), who.get("email_addr"), info.get("email"), (book or {}).get("attendee_email")):
        if v and "@" in str(v):
            out.add(_addr(v))
    if "@" in str(who.get("email") or ""):
        out.add(_addr(who["email"]))
    out.discard("")
    return out


def _changes_used(flow_id: str, state: dict) -> int:
    chg = ((state or {}).get("n") or {}).get("chg")
    if isinstance(chg, (list, tuple)) and chg:
        return int(chg[0])
    with db.connect() as c:
        return c.execute("SELECT COUNT(*) FROM booking_changes WHERE flow_id=? AND decision='accepted'",
                         (flow_id,)).fetchone()[0]


def _record(flow_id: str, kind: str, change: dict, orig: str | None, new: str | None, decision: str,
            checks: dict) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO booking_changes(flow_id, kind, requested_json, original_start, new_start, decision, "
                  "checks_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (flow_id, kind, json.dumps(change, default=str), orig, new, decision,
                   json.dumps(checks, default=str), iso(S.now())))


def _busy_around(provider, flow_id: str, a: datetime, b: datetime, exclude: set) -> list[dict]:
    busy = provider.busy(a, b, fconfig.CALENDARS_TO_CHECK)
    busy = [x for x in busy if not (x.get("id") and x["id"] in exclude)]
    return busy + booking.other_busy(flow_id, S.now())


def _privacy_terms(busy: list[dict]) -> list[str]:
    terms = []
    for x in busy:
        if x.get("title") and not str(x["title"]).startswith("HOLD:"):
            terms.append(x["title"])
        terms.extend(a for a in x.get("attendees") or [] if a)
    return sorted(set(terms))


def _short_push_checks(busy, new_s: datetime, new_e: datetime, now: datetime, lead_tz: str | None) -> dict:
    my = ZoneInfo(fconfig.MY_TZ)
    gap = timedelta(minutes=fconfig.SHORT_PUSH_MIN_AFTER_GAP_MIN)
    ls, le = new_s.astimezone(my), new_e.astimezone(my)
    checks = {
        "not_past": new_s >= now + timedelta(minutes=NOT_PAST_MIN),
        "no_collision": not any(utc(x["start"]) < new_e and utc(x["end"]) > new_s for x in busy),
        "after_gap": not any(utc(x["start"]) < new_e + gap and utc(x["end"]) > new_e for x in busy),
        # D123: the lead asked for this change: the calendar and sane hours decide, not my offer windows' gaps
        "my_window": S.proposed_hours_ok(new_s, new_e),
    }
    if lead_tz:
        lz = ZoneInfo(lead_tz)
        checks["lead_hours"] = S._in_ranges(new_s.astimezone(lz), new_e.astimezone(lz),
                                            [S.parse_range(fconfig.LEAD_REASONABLE_HOURS)])
    return checks


def _alternatives(busy, now: datetime, lead_tz: str | None, *, nearest: bool) -> list[dict]:
    if nearest:      # counter: nearest valid slots later the same day first, then the next business days
        valid = S.valid_slots(busy, now=now, lead_tz=lead_tz, check_notice=False,
                              min_lead_minutes=fconfig.BUFFER_BEFORE_MIN)
        got = S.choose(valid, fconfig.SLOTS_OFFERED, lead_tz=lead_tz, now=now, nearest=True)
    else:            # missed call: a normal fresh offer
        got = S.pick(busy, now=now, lead_tz=lead_tz) or []
    return [{"n": i, "start": iso(x["start"]), "end": iso(x["end"])} for i, x in enumerate(got, 1)]


def _render_move(old: datetime, new: datetime, lead_tz: str | None, link: str | None) -> str:
    return (f"Was: {S.render_one(old, lead_tz)}.\nNow: {S.render_one(new, lead_tz)}."
            + (f"\nSame link: {link}" if link else ""))


# --- the procedure ---------------------------------------------------------------------------------------------
def handle(flow_id: str, classified: dict, sender: str, state: dict | None = None, *, provider=None) -> dict:
    provider = provider or get_provider()
    now = S.now()
    info = booking.flow_info(flow_id)
    state = state if state is not None else info["state"]
    who = (state or {}).get("who") or {}
    lead_tz = who.get("tz") or info.get("tz")
    change = _change(classified)
    raw_kind = (change.get("kind") or change.get("type") or classified.get("intent") or "").strip().lower()
    kind = _KIND.get(raw_kind, "unclear")
    text = " ".join(str(change.get(k) or "") for k in ("time_text", "day_text", "text")).strip() \
        or str(classified.get("text") or classified.get("summary") or "")
    book = booking.get_booking(flow_id)
    checks: dict = {}
    res = {"decision": "escalated", "new_start": None, "new_end": None, "alternatives": [], "checks": checks,
           "urgent": False, "original_start": None, "original_end": None, "reason": "", "rendered": "",
           "link": (book or {}).get("meeting_link"), "crm_note": None, "privacy_terms": [], "round": False,
           "minutes_to_call": None, "book_update": None, "kind": kind}

    def done(decision: str, reason: str = "", **kw) -> dict:
        res.update(decision=decision, reason=reason, **kw)
        if decision == "escalated":
            res["urgent"] = True
        _record(flow_id, raw_kind or kind, change, res["original_start"], res["new_start"], decision, checks)
        return res

    # step 1: who sent it
    checks["sender"] = _addr(sender) in _known_senders(state, info, book)
    if not book:
        checks["booking"] = False
        return done("escalated", "no booking on record")
    if not checks["sender"]:
        return done("escalated", "sender is not the lead or a known sender")

    # step 2: the calendar is the truth
    try:
        ev = provider.get_event(book["calendar_event_id"])
    except Exception as e:  # noqa: BLE001 - fail closed
        checks["calendar_read"] = False
        return done("escalated", f"calendar unreadable: {str(e)[:120]}")
    if not ev:
        checks["event_exists"] = False
        return done("escalated", "the booked event no longer exists")
    checks["event_exists"] = True
    orig_s, orig_e = utc(ev["start"]), utc(ev["end"])
    duration = orig_e - orig_s
    if iso(orig_s) != book["start_utc"] or iso(orig_e) != book["end_utc"]:
        checks["moved_by_hand"] = True
        with db.connect() as c:
            c.execute("UPDATE bookings SET start_utc=?, end_utc=?, updated_at=? WHERE id=?",
                      (iso(orig_s), iso(orig_e), iso(now), book["id"]))
        res["book_update"] = {"start": iso(orig_s), "end": iso(orig_e)}
    res["original_start"], res["original_end"] = iso(orig_s), iso(orig_e)
    res["link"] = ev.get("link") or book.get("meeting_link")
    res["minutes_to_call"] = int((orig_s - now).total_seconds() // 60)
    live_a = orig_s - timedelta(minutes=fconfig.LIVE_WINDOW_BEFORE_MIN)
    live_b = orig_s + timedelta(minutes=fconfig.LIVE_WINDOW_AFTER_MIN)
    res["urgent"] = live_a <= now <= live_b
    exclude = {book["calendar_event_id"]} | set(booking.own_hold_ids(flow_id))

    # step 6 kinds that need no time maths
    if kind == "cancel":
        try:
            provider.delete_event(book["calendar_event_id"])
        except Exception as e:  # noqa: BLE001
            checks["calendar_write"] = False
            return done("escalated", f"could not cancel the event: {str(e)[:120]}")
        with db.connect() as c:
            c.execute("UPDATE bookings SET status='cancelled', updated_at=? WHERE id=?", (iso(now), book["id"]))
            c.execute("UPDATE calendar_holds SET status='released' WHERE flow_id=? AND status='converted'", (flow_id,))
        booking.release(flow_id, provider=provider, reason="cancelled")
        return done("cancel", "cancelled by lead", crm_note="cancelled by lead")
    if kind == "join":
        res["urgent"] = True
        return done("join_help", "link problem")

    called_and_gone = now >= orig_e
    if kind == "missed" or (called_and_gone and kind in ("late", "push", "move")):
        try:
            busy = _busy_around(provider, flow_id, now - timedelta(hours=2), now + timedelta(days=30), exclude)
        except Exception as e:  # noqa: BLE001
            checks["calendar_read"] = False
            return done("escalated", f"calendar unreadable: {str(e)[:120]}")
        alts = _alternatives(busy, now, lead_tz, nearest=False)
        if not alts:
            return done("escalated", "missed call and no valid slots")
        res["privacy_terms"] = _privacy_terms(busy)
        return done("missed", "missed call", alternatives=alts, round=True,
                    rendered=S.render(alts, lead_tz))

    # step 3: what do they want
    late = _int(change.get("late_minutes") if change.get("late_minutes") is not None else change.get("minutes"))
    push = _int(change.get("push_minutes"))
    is_request = bool(change.get("is_request")) or push is not None
    if kind == "late" and not is_request:
        if late is not None and late > LATE_IS_MOVE_MIN:
            kind, push = "push", late                     # "20 mins late" = a request to move by 20
        else:
            return done("ack_only", "running late, no change asked")
    if kind == "late" and push is not None:
        kind = "push"
    new_s = None
    stated = False
    if kind == "push":
        if push is None or push <= 0:
            return done("clarify", "push without a number")
        new_s = orig_s + timedelta(minutes=push)          # the number they wrote, never added to another
    elif kind == "move":
        if raw_kind == "earlier" and push:
            new_s = orig_s - timedelta(minutes=abs(push))
        elif relative_shift(text) is not None and not re.search(r"\b\d{1,2}(?:[:.]\d{2})?\s*[ap]\.?m", text.lower()):
            new_s = orig_s + timedelta(minutes=relative_shift(text))        # "an hour earlier" (D104)
            stated = True
        else:
            explicit = change.get("tz") or change.get("stated_tz")
            default_day = orig_s.astimezone(ZoneInfo(lead_tz or fconfig.MY_TZ)).date() \
                if raw_kind == "move_later_today" else None
            new_s, why = parse_stated_time(text, lead_tz=lead_tz, now=now, default_day=default_day,
                                           explicit_tz=explicit, orig=orig_s)
            if new_s is None:
                checks["understood"] = False
                return done("clarify", why)
            stated = True
    else:
        checks["understood"] = False
        return done("escalated", "request not understood")
    new_e = new_s + duration
    res["new_start"], res["new_end"] = iso(new_s), iso(new_e)

    # step 4: validate
    used = _changes_used(flow_id, state)
    checks["change_limit"] = used < fconfig.MAX_BOOKED_CHANGES
    if not checks["change_limit"]:
        return done("escalated", "change limit reached")
    my = ZoneInfo(fconfig.MY_TZ)
    short = (kind == "push" and 0 < (new_s - orig_s).total_seconds() / 60 <= fconfig.SHORT_PUSH_MAX_MIN
             and new_s.astimezone(my).date() == orig_s.astimezone(my).date())
    checks["short_push"] = short

    def evaluate() -> tuple[str, list[dict]]:
        """-> (accepted|countered|escalated:<why>, busy)"""
        busy = _busy_around(provider, flow_id, min(new_s, orig_s) - timedelta(days=1),
                            max(new_e, orig_e) + timedelta(days=1), exclude)
        if short:
            checks.update(_short_push_checks(busy, new_s, new_e, now, lead_tz))
            if not checks["not_past"]:
                return "escalated:in the past", busy
            if not checks["my_window"] or not checks.get("lead_hours", True):
                return "escalated:outside call hours", busy
            if not (checks["no_collision"] and checks["after_gap"]):
                return "countered", busy
            return "accepted", busy
        # D123: a time the lead asked for: my calendar free + my working hours (PROPOSED_HOURS); the offer
        # windows' gaps and the 1-hour buffer only shape times WE offer
        probs = S.proposed_problems(new_s, busy, now=now, exclude_ids=exclude, min_notice_min=NOT_PAST_MIN,
                                    call_minutes=int(duration.total_seconds() // 60))
        ahead = S.add_business_days(now.astimezone(my).date(), fconfig.MAX_AHEAD_BUSINESS_DAYS)
        if new_s.astimezone(my).date() > ahead:
            probs.append("max_ahead")
        checks["full_rules"] = probs or "ok"
        checks["no_collision"] = "buffer" not in probs
        if "past" in probs:
            return "escalated:in the past", busy
        return ("countered" if probs else "accepted"), busy

    try:
        verdict, busy = evaluate()
    except Exception as e:  # noqa: BLE001
        checks["calendar_read"] = False
        return done("escalated", f"calendar unreadable: {str(e)[:120]}")
    res["privacy_terms"] = _privacy_terms(busy)

    if verdict == "accepted":
        try:                                              # re-check once more right before patching
            verdict, busy = evaluate()
        except Exception as e:  # noqa: BLE001
            checks["calendar_read"] = False
            return done("escalated", f"calendar unreadable: {str(e)[:120]}")
    if verdict.startswith("escalated"):
        return done("escalated", verdict.split(":", 1)[1])
    if verdict == "countered":
        alts = _alternatives(busy, now, lead_tz, nearest=True)
        if not alts:
            return done("escalated", "no alternatives")
        return done("countered", "my calendar blocks it", alternatives=alts, round=True,
                    rendered=S.render(alts, lead_tz), new_start=None, new_end=None)

    # step 5: accepted -> move the SAME event
    try:
        provider.patch_event(book["calendar_event_id"], new_s, new_e)
    except Exception as e:  # noqa: BLE001 - the original stays; a person decides
        checks["calendar_write"] = False
        return done("escalated", f"could not move the event: {str(e)[:120]}")
    with db.connect() as c:
        c.execute("UPDATE bookings SET start_utc=?, end_utc=?, status='moved', updated_at=? WHERE id=?",
                  (iso(new_s), iso(new_e), iso(now), book["id"]))
        c.execute("DELETE FROM calendar_holds WHERE calendar_id=? AND start_utc=? AND status='released'",
                  ((fconfig.CALENDARS_TO_CHECK or ["primary"])[0], iso(new_s)))
        c.execute("UPDATE calendar_holds SET start_utc=?, end_utc=? WHERE flow_id=? AND status='converted' "
                  "AND event_id=?", (iso(new_s), iso(new_e), flow_id, book["calendar_event_id"]))
    try:
        booking.prep_brief(flow_id)
    except Exception:  # noqa: BLE001
        pass
    note = f"moved by lead, {iso(orig_s)} to {iso(new_s)}"
    return done("accepted", "all checks passed", crm_note=note,
                rendered=_render_move(orig_s, new_s, lead_tz, res["link"]))

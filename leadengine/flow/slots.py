"""Choosing meeting times (section 7). Code picks every time from the real calendar; the model never does.

valid_slots()  every rule a single slot must pass (one free hour each side, my windows, holidays, the
               lead's reasonable hours, notice, how far ahead, :00/:30 starts)
choose()       3 that look sensible (2+ days, max 2 a day, 3 h apart, Tue-Thu first, mixed times, earliest wins)
pick()         valid -> choose, widen by 5 business days once, None (= a person) if fewer than 2
render()       "1. Thursday 7 January, 6:30 pm IST (8:00 am EST)"
check_times_in_text()  every date and time in an email must match the offered set exactly, in order.

All times are tz-aware datetimes (UTC inside). The one-hour buffer is never relaxed."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config as fconfig
from .calendar.base import utc

try:
    from . import clock as _clock
except ImportError:          # Agent A's clock not installed yet
    _clock = None


def now() -> datetime:
    """The engine clock (fake in the demo and tests). Patch this, or use flow.clock.set_fake."""
    if _clock is not None:
        return utc(_clock.now())
    return datetime.now(timezone.utc)


DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
_DAY_IDX = {d[:3].lower(): i for i, d in enumerate(DAYS)}


# --- settings parsing ------------------------------------------------------------------------------
def parse_range(text: str) -> tuple[time, time]:
    a, b = text.strip().split("-")
    return time.fromisoformat(a.strip().zfill(5)), time.fromisoformat(b.strip().zfill(5))


def parse_windows(spec: str | None = None) -> dict[int, list[tuple[time, time]]]:
    """'Mon-Fri 10:00-13:00,15:00-19:00; Sat 10:00-12:00' -> {weekday: [(start, end), ...]}."""
    spec = spec if spec is not None else fconfig.MY_CALL_WINDOWS
    out: dict[int, list[tuple[time, time]]] = {}
    for part in re.split(r"[;|]", spec):
        part = part.strip()
        if not part:
            continue
        days_txt, _, ranges = part.partition(" ")
        days: list[int] = []
        for d in re.split(r"[/+]", days_txt):
            if "-" in d:
                a, b = (_DAY_IDX[x.strip()[:3].lower()] for x in d.split("-"))
                days.extend(range(a, b + 1))
            elif d.strip():
                days.append(_DAY_IDX[d.strip()[:3].lower()])
        rs = [parse_range(r) for r in ranges.split(",") if r.strip()]
        for d in days:
            out.setdefault(d, []).extend(rs)
    return out


def _holidays(values) -> set[date]:
    out = set()
    for v in values or ():
        out.add(v if isinstance(v, date) else date.fromisoformat(str(v).strip()))
    return out


def _zone(tz: str | None) -> ZoneInfo | None:
    return ZoneInfo(tz) if tz else None


def is_business_day(d: date, holidays=()) -> bool:
    return d.weekday() < 5 and d not in holidays


def add_business_days(d: date, n: int, holidays=()) -> date:
    while n > 0:
        d += timedelta(days=1)
        if is_business_day(d, holidays):
            n -= 1
    return d


def next_business_day(d: date, holidays=()) -> date:
    return add_business_days(d, 1, holidays)


def _overlaps(busy: list[dict], a: datetime, b: datetime, exclude_ids=()) -> list[dict]:
    """Busy entries overlapping [a, b). Half-open: an event ending exactly at `a` does not count."""
    return [x for x in busy if not (x.get("id") and x["id"] in exclude_ids)
            and utc(x["start"]) < b and utc(x["end"]) > a]


def _in_ranges(ls: datetime, le: datetime, ranges) -> bool:
    if ls.date() != le.date() and not (le.time() == time(0) and le.date() == ls.date() + timedelta(days=1)):
        return False
    lt, et = ls.time(), le.time()
    return any(r0 <= lt and (et <= r1) and et > lt for r0, r1 in ranges)


# --- one slot ------------------------------------------------------------------------------------
def slot_problems(start, busy: list[dict], *, now: datetime, lead_tz: str | None = None,
                  my_tz: str | None = None, call_minutes: int | None = None, windows=None,
                  my_holidays=None, lead_holidays=(), check_notice: bool = True,
                  check_lead_hours: bool = True, max_ahead_days: int | None = None,
                  min_lead_minutes: int = 0, exclude_ids=(), check_half_hour: bool = True) -> list[str]:
    """Every section 7 rule a slot breaks ([] = valid). `exclude_ids` drops our own event/holds."""
    my = ZoneInfo(my_tz or fconfig.MY_TZ)
    lz = _zone(lead_tz)
    mins = call_minutes or fconfig.CALL_MINUTES
    s = utc(start)
    e = s + timedelta(minutes=mins)
    win = windows if windows is not None else parse_windows()
    my_hol = _holidays(fconfig.MY_HOLIDAYS if my_holidays is None else my_holidays)
    lead_hol = _holidays(lead_holidays)
    probs: list[str] = []
    ls, le = s.astimezone(my), e.astimezone(my)
    if check_half_hour and (ls.minute not in (0, 30) or ls.second):
        probs.append("not_on_half_hour")
    # 1. one free hour on both sides: never relaxed
    a = s - timedelta(minutes=fconfig.BUFFER_BEFORE_MIN)
    b = e + timedelta(minutes=fconfig.BUFFER_AFTER_MIN)
    if _overlaps(busy, a, b, exclude_ids):
        probs.append("buffer")
    # 2. my windows, working day, my holidays
    if not _in_ranges(ls, le, win.get(ls.weekday(), [])):
        probs.append("my_window")
    if ls.date() in my_hol:
        probs.append("my_holiday")
    # 3. the lead's hours, weekdays and holidays (when their zone is known)
    if lz is not None:
        ds, de = s.astimezone(lz), e.astimezone(lz)
        if check_lead_hours and not _in_ranges(ds, de, [parse_range(fconfig.LEAD_REASONABLE_HOURS)]):
            probs.append("lead_hours")
        if ds.weekday() >= 5:
            probs.append("lead_weekend")
        if ds.date() in lead_hol:
            probs.append("lead_holiday")
    # 4. notice and how far ahead
    if s < now + timedelta(minutes=min_lead_minutes):
        probs.append("past")
    if check_notice:
        today = now.astimezone(my).date()
        if s < now + timedelta(hours=fconfig.MIN_NOTICE_HOURS):
            probs.append("notice")
        if ls.date() < next_business_day(today, my_hol):
            probs.append("next_business_day")
        ahead = fconfig.MAX_AHEAD_BUSINESS_DAYS if max_ahead_days is None else max_ahead_days
        if ls.date() > add_business_days(today, ahead, my_hol):
            probs.append("max_ahead")
    return probs


def proposed_hours_ok(start, end, my_tz: str | None = None) -> bool:
    """D123: a lead-requested time is fine on one of my working days inside PROPOSED_HOURS (my time)."""
    my = ZoneInfo(my_tz or fconfig.MY_TZ)
    ls, le = utc(start).astimezone(my), utc(end).astimezone(my)
    return ls.weekday() in parse_windows() and _in_ranges(ls, le, [parse_range(fconfig.PROPOSED_HOURS)])


def proposed_problems(start, busy: list[dict], *, now: datetime, my_tz: str | None = None,
                      call_minutes: int | None = None, exclude_ids=(), min_notice_min: int | None = None) -> list[str]:
    """D118: rules for a time the lead proposed. Only: my calendar is free (PROPOSED_BUFFER_MIN either side),
    not in the past / too soon, a working day of mine (not a holiday), inside PROPOSED_HOURS my time.
    The lunch gaps in MY_CALL_WINDOWS, the lead's hours, notice days and :00/:30 starts do not apply."""
    my = ZoneInfo(my_tz or fconfig.MY_TZ)
    s = utc(start)
    e = s + timedelta(minutes=call_minutes or fconfig.CALL_MINUTES)
    pad = timedelta(minutes=max(0, fconfig.PROPOSED_BUFFER_MIN))
    probs: list[str] = []
    if _overlaps(busy, s - pad, e + pad, exclude_ids):
        probs.append("buffer")
    notice = fconfig.PROPOSED_MIN_NOTICE_MIN if min_notice_min is None else min_notice_min
    if s < now + timedelta(minutes=notice):
        probs.append("past")
    ls = s.astimezone(my)
    if not proposed_hours_ok(s, e, my_tz):
        probs.append("my_window")
    if ls.date() in _holidays(fconfig.MY_HOLIDAYS):
        probs.append("my_holiday")
    return probs


def is_valid(start, busy, **kw) -> bool:
    return not slot_problems(start, busy, **kw)


CALENDAR_PROBLEMS = {"buffer"}


def valid_slots(busy: list[dict], *, now: datetime, lead_tz: str | None = None, my_tz: str | None = None,
                extra_days: int = 0, lead_holidays=(), my_holidays=None, windows=None,
                check_notice: bool = True, min_lead_minutes: int = 0, exclude_ids=(),
                from_date: date | None = None) -> list[dict]:
    """Every start on :00/:30 inside my windows that passes all section 7 rules, earliest first."""
    my = ZoneInfo(my_tz or fconfig.MY_TZ)
    win = windows if windows is not None else parse_windows()
    my_hol = _holidays(fconfig.MY_HOLIDAYS if my_holidays is None else my_holidays)
    today = now.astimezone(my).date()
    ahead = fconfig.MAX_AHEAD_BUSINESS_DAYS + extra_days
    last = add_business_days(today, ahead, my_hol)
    d = from_date or (next_business_day(today, my_hol) if check_notice else today)
    mins = fconfig.CALL_MINUTES
    out: list[dict] = []
    while d <= last:
        for r0, r1 in win.get(d.weekday(), []):
            t = datetime.combine(d, r0, my)
            if t.minute not in (0, 30):
                t = t.replace(minute=30 if t.minute < 30 else 0) + (timedelta(hours=1) if t.minute > 30 else timedelta())
            end_lim = datetime.combine(d, r1, my)
            while t + timedelta(minutes=mins) <= end_lim:
                s = t.astimezone(timezone.utc)
                if not slot_problems(s, busy, now=now, lead_tz=lead_tz, my_tz=my_tz, windows=win,
                                     my_holidays=my_hol, lead_holidays=lead_holidays, check_notice=check_notice,
                                     max_ahead_days=ahead, min_lead_minutes=min_lead_minutes,
                                     exclude_ids=exclude_ids):
                    out.append({"start": s, "end": s + timedelta(minutes=mins)})
                t += timedelta(minutes=30)
        d += timedelta(days=1)
    out.sort(key=lambda x: x["start"])
    seen, uniq = set(), []
    for x in out:
        if x["start"] not in seen:
            seen.add(x["start"])
            uniq.append(x)
    return uniq


# --- choosing 3 ------------------------------------------------------------------------------------
def _avoided(local: datetime) -> bool:
    return (local.weekday() == 0 and local.time() < time(11)) or (local.weekday() == 4 and local.time() >= time(15))


def choose(valid: list[dict], n: int | None = None, *, lead_tz: str | None = None, my_tz: str | None = None,
           now: datetime | None = None, nearest: bool = False) -> list[dict]:
    """Pick up to n slots: 2+ days, at most MAX_SLOTS_PER_DAY a day, MIN_GAP_SAME_DAY_HOURS apart,
    Tue-Thu first, avoid Monday before 11 and Friday from 15 (lead's time), within the next 5 business
    days when possible, one earlier and one later, ties to the earliest. Deterministic.
    nearest=True (counter-offers): earliest first, same rules for days and gaps."""
    n = n or fconfig.SLOTS_OFFERED
    my = ZoneInfo(my_tz or fconfig.MY_TZ)
    pref = ZoneInfo(lead_tz) if lead_tz else my
    my_hol = _holidays(fconfig.MY_HOLIDAYS)
    first5 = None
    if now is not None:
        first5 = add_business_days(now.astimezone(my).date(), 5, my_hol)
    pool = sorted(({"start": utc(v["start"]), "end": utc(v["end"]), **{k: x for k, x in v.items()
                    if k not in ("start", "end")}} for v in valid), key=lambda v: v["start"])

    def day(v):
        return v["start"].astimezone(my).date()

    def early(v):
        return v["start"].astimezone(pref).time() < time(13)

    def allowed(v, chosen):
        same = [c for c in chosen if day(c) == day(v)]
        if len(same) >= fconfig.MAX_SLOTS_PER_DAY:
            return False
        gap = timedelta(hours=fconfig.MIN_GAP_SAME_DAY_HOURS)
        return all(abs(c["start"] - v["start"]) >= gap for c in same) and all(c["start"] != v["start"] for c in chosen)

    chosen: list[dict] = []
    while len(chosen) < n:
        cands = [v for v in pool if allowed(v, chosen)]
        if not cands:
            break
        days = {day(c) for c in chosen}
        if len(days) == 1:
            other = [v for v in cands if day(v) not in days]
            if other and (n - len(chosen) == 1 or not nearest):
                cands = other if n - len(chosen) == 1 else cands
        buckets = {early(c) for c in chosen}

        def key(v):
            loc = v["start"].astimezone(pref)
            if nearest:
                return (v["start"],)
            return (_avoided(loc),
                    loc.weekday() not in (1, 2, 3),
                    bool(first5 and day(v) > first5),
                    day(v) in days,
                    len(buckets) == 1 and early(v) in buckets,
                    v["start"])
        chosen.append(min(cands, key=key))
    chosen.sort(key=lambda v: v["start"])
    return chosen


def pick(busy: list[dict], *, now: datetime, lead_tz: str | None = None, my_tz: str | None = None,
         lead_holidays=(), n: int | None = None, exclude_ids=()) -> list[dict] | None:
    """valid -> choose; fewer than 2 -> widen by 5 business days once; still fewer than 2 -> None."""
    n = n or fconfig.SLOTS_OFFERED
    for extra in (0, 5):
        valid = valid_slots(busy, now=now, lead_tz=lead_tz, my_tz=my_tz, extra_days=extra,
                            lead_holidays=lead_holidays, exclude_ids=exclude_ids)
        got = choose(valid, n, lead_tz=lead_tz, my_tz=my_tz, now=now)
        if len(got) >= min(2, n):
            return got
    return None


# --- writing the times ----------------------------------------------------------------------------
def _abbr(dt: datetime) -> str:
    name = dt.tzname() or "UTC"
    if name[0] in "+-":
        name = "UTC" + (name if len(name) > 3 else name)
    return name


def fmt_time(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'am' if dt.hour < 12 else 'pm'}"


def fmt_day(dt: datetime) -> str:
    return f"{DAYS[dt.weekday()]} {dt.day} {MONTHS[dt.month - 1]}"


def render_one(start, lead_tz: str | None, my_tz: str | None = None) -> str:
    my_tz = my_tz or fconfig.MY_TZ
    s = utc(start)
    m = s.astimezone(ZoneInfo(my_tz))
    text = f"{fmt_day(m)}, {fmt_time(m)} {_abbr(m)}"
    if lead_tz and lead_tz != my_tz:
        ld = s.astimezone(ZoneInfo(lead_tz))
        inner = f"{fmt_time(ld)} {_abbr(ld)}"
        if ld.date() != m.date():
            inner = f"{fmt_day(ld)}, {inner}"
        if (ld.utcoffset() != m.utcoffset()) or ld.date() != m.date():
            text += f" ({inner})"
    return text


def render(slots: list[dict], lead_tz: str | None, my_tz: str | None = None) -> str:
    """Numbered list, my zone first and the lead's in brackets: '1. Thursday 7 January, 6:30 pm IST (8:00 am EST)'."""
    lines = []
    for i, sl in enumerate(slots, 1):
        lines.append(f"{sl.get('n', i)}. {render_one(sl['start'], lead_tz, my_tz)}")
    return "\n".join(lines)


_MONTH_RX = "|".join(sorted({m for m in MONTHS} | {m[:3] for m in MONTHS} | {"Sept"}, key=len, reverse=True))
_DAY_RX = "|".join(sorted(set(DAYS) | {d[:3] for d in DAYS} | {"Tues", "Thur", "Thurs"}, key=len, reverse=True))
_TOKEN = re.compile(
    rf"(?P<ampm>\b(?P<h>\d{{1,2}})(?:[:.](?P<m>\d{{2}}))?\s*(?P<ap>[aApP])\.?[mM]\.?(?![A-Za-z]))"
    rf"|(?P<h24>\b(?P<hh>[01]?\d|2[0-3]):(?P<mm>[0-5]\d)\b)"
    rf"|(?P<iso>\b\d{{4}}-\d{{2}}-\d{{2}}\b)"
    rf"|(?P<dmy>\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<mon1>{_MONTH_RX})\b)"
    rf"|(?P<mdy>\b(?P<mon2>{_MONTH_RX})\.?\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\b)"
    rf"|(?P<num>\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?\b)"
    rf"|(?P<wd>\b(?:{_DAY_RX})\b)"
    rf"|(?P<rel>\b(?:[Tt]oday|[Tt]omorrow|[Tt]onight|[Yy]esterday|[Nn]ext week|[Tt]his week)\b)")


def _mon(name: str) -> int:
    return [m[:3].lower() for m in MONTHS].index(name[:3].lower()) + 1


def extract_times(text: str) -> tuple[list[str], list[str]]:
    """(times as HH:MM, dates as 'weekday' / 'MM-DD' / raw) in the order they appear."""
    times, dates = [], []
    for m in _TOKEN.finditer(text or ""):
        if m.group("ampm"):
            h = int(m.group("h")) % 12 + (12 if m.group("ap").lower() == "p" else 0)
            times.append(f"{h:02d}:{int(m.group('m') or 0):02d}")
        elif m.group("h24"):
            times.append(f"{int(m.group('hh')):02d}:{m.group('mm')}")
        elif m.group("iso"):
            dates.append(m.group("iso")[5:])
        elif m.group("dmy"):
            dates.append(f"{_mon(m.group('mon1')):02d}-{int(m.group('d1')):02d}")
        elif m.group("mdy"):
            dates.append(f"{_mon(m.group('mon2')):02d}-{int(m.group('d2')):02d}")
        elif m.group("num"):
            dates.append("numeric:" + m.group("num"))
        elif m.group("wd"):
            dates.append(DAYS[_DAY_IDX[m.group("wd")[:3].lower()]].lower())
        elif m.group("rel"):
            dates.append("relative:" + m.group("rel").lower())
    return times, dates


def _compare(kind: str, expected: list[str], found: list[str]) -> list[str]:
    if expected == found:
        return []
    probs = []
    exp_left, extra = list(expected), []
    for f in found:
        if f in exp_left:
            exp_left.remove(f)
        else:
            extra.append(f)
    if extra:
        probs.append(f"{kind} not in the offered set: {', '.join(extra)}")
    if exp_left:
        probs.append(f"offered {kind} missing: {', '.join(exp_left)}")
    if not extra and not exp_left:
        probs.append(f"{kind} out of order or repeated")
    return probs


_MEET_WORD = re.compile(r"\b(?:talk|speak|chat|call|meet|meeting|catch up|connect|free|available|works?|slot|book)\b", re.I)
_REL_WORD = re.compile(r"\b(?:[Tt]oday|[Tt]onight|[Tt]omorrow|[Yy]esterday|[Nn]ext week|[Tt]his week)\b")


def _drop_loose_relative(text: str) -> str:
    """D123: "how you collect evidence today" is not a date. A relative day word counts only in a sentence that
    also states a time (where it could really mis-state a slot: "today at 4 pm"); elsewhere it is ignored."""
    out = []
    for sent in re.split(r"(?<=[.!?\n])", text or ""):
        if any(m.group("ampm") or m.group("h24") for m in _TOKEN.finditer(sent)):
            out.append(sent)
            continue

        def keep(m):   # "Talk tomorrow!" proposes a meeting day: keep it so it is checked
            near = sent[max(0, m.start() - 40):m.end() + 40]
            return m.group(0) if _MEET_WORD.search(near) else " "
        out.append(_REL_WORD.sub(keep, sent))
    return "".join(out)


def check_times_in_text(text: str, offered: list[dict], lead_tz: str | None = None,
                        my_tz: str | None = None) -> list[str]:
    """Every date and time in `text` must be exactly the rendered offered set, same order, none missing.
    Returns the problems ([] = pass); any problem holds the email for a person."""
    exp_t, exp_d = extract_times(render(offered, lead_tz, my_tz))
    got_t, got_d = extract_times(_drop_loose_relative(text))
    return _compare("time", exp_t, got_t) + _compare("date", exp_d, got_d)

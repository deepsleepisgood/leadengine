"""Settings for phases 4-5 (replies, follow-ups, booking, CRM) and the resilience layer.

Read once from the environment (.env, then outreach.env). Every value has a safe default, and every
automation switch defaults to OFF. Documented in README ("Phase 4-5 settings") and .env.example."""
from __future__ import annotations

import os

from ..outreach import settings as _outreach_settings  # noqa: F401  (loads outreach.env first)


def _s(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _i(name: str, default: int) -> int:
    try:
        return int(_s(name, str(default)))
    except ValueError:
        return default


def _f(name: str, default: float) -> float:
    try:
        return float(_s(name, str(default)))
    except ValueError:
        return default


def _ints(name: str, default: str) -> list[int]:
    return [int(x) for x in _s(name, default).split(",") if x.strip()]


def _yes(name: str, default: str = "no") -> bool:
    return _s(name, default).lower() in ("1", "yes", "true", "on")


# --- state machine limits (section 2) -------------------------------------------------------------
FOLLOWUP_WAIT_DAYS = _ints("FOLLOWUP_WAIT_DAYS", "3,5,7")       # business days after the previous send
MAX_FOLLOWUPS = _i("MAX_FOLLOWUPS", 3)
MAX_AGENT_REPLIES = _i("MAX_AGENT_REPLIES", 6)
SLOT_NUDGE_DAYS = _ints("SLOT_NUDGE_DAYS", "2,2")
MAX_SLOT_NUDGES = _i("MAX_SLOT_NUDGES", 2)
MAX_RESCHEDULE_ROUNDS = _i("MAX_RESCHEDULE_ROUNDS", 2)
MIN_HOURS_BETWEEN_SENDS = _i("MIN_HOURS_BETWEEN_SENDS", 24)      # same thread; slot confirmation exempt
# Set by the engine at the start of every pass: True only on the dummy dataset. Dummy leads are fictional
# and every email goes to DEMO_REDIRECT_TO, so the 24 h thread gap and the send window are skipped there
# (otherwise a demo reply waits until tomorrow). Real data always keeps both rules.
DEMO_PACE = False


def gap_hours() -> int:
    return 0 if DEMO_PACE else MIN_HOURS_BETWEEN_SENDS


AUTO_REPLY_DEFAULT_PAUSE_DAYS = _i("AUTO_REPLY_DEFAULT_PAUSE_DAYS", 5)
NOT_INTERESTED_COOLDOWN_DAYS = _i("NOT_INTERESTED_COOLDOWN_DAYS", 182)
# D124: a "no" (not an unsubscribe, not hostile) gets ONE win-back email asking what made it a no. The draft
# goes to Review like every other email. Silence or a second "no" closes the lead as before.
WIN_BACK = _yes("WIN_BACK", "yes")
WIN_BACK_WAIT_DAYS = _i("WIN_BACK_WAIT_DAYS", 3)                # business days of silence, then close
HOT_SCORE = _i("HOT_SCORE", 70)
MIN_CONFIDENCE = _f("MIN_CONFIDENCE", 0.7)
SEND_WINDOW = _s("SEND_WINDOW", "09:30-16:30")                  # lead's local time, business days
SEND_JITTER_MIN = _i("SEND_JITTER_MIN", 25)
DRAFT_MAX_AGE_HOURS = _i("DRAFT_MAX_AGE_HOURS", 24)
FLOW_STATE_MAX_BYTES = _i("FLOW_STATE_MAX_BYTES", 4096)
FLOW_MSGS_KEPT = _i("FLOW_MSGS_KEPT", 8)

# --- watchdog dwell limits (10.5), days ---------------------------------------------------------------
MAX_DWELL_DAYS = {"conversing": 10, "slots_offered": 7, "interested": 2, "change_pending": 1,
                  "reschedule_offered": 7, "awaiting_reply": 20}
AGENT_OWES_REPLY_ALERT_HOURS = _i("AGENT_OWES_REPLY_ALERT_HOURS", 2)

# --- calendar and slots (section 7) ---------------------------------------------------------------
CALENDAR_PROVIDER = _s("CALENDAR_PROVIDER", "google")            # google | fake
# Dummy dataset only: book demo calls on the real Google Calendar, inviting only DEMO_REDIRECT_TO (D99)
DEMO_REAL_CALENDAR = _yes("DEMO_REAL_CALENDAR", "no")
MY_TZ = _s("MY_TZ", "Asia/Kolkata")
CALL_MINUTES = _i("CALL_MINUTES", 20)
BUFFER_BEFORE_MIN = _i("BUFFER_BEFORE_MIN", 60)
BUFFER_AFTER_MIN = _i("BUFFER_AFTER_MIN", 60)
MY_CALL_WINDOWS = _s("MY_CALL_WINDOWS", "Mon-Fri 10:00-13:00,15:00-19:00")
LEAD_REASONABLE_HOURS = _s("LEAD_REASONABLE_HOURS", "09:00-18:30")
MIN_NOTICE_HOURS = _i("MIN_NOTICE_HOURS", 24)
# D118: a time the LEAD proposes is booked when the calendar is free and it falls inside these hours (my time,
# on my working days). MY_CALL_WINDOWS gaps (e.g. lunch) and the 1-hour buffer only shape the times WE offer.
PROPOSED_HOURS = _s("PROPOSED_HOURS", "09:00-22:00")
PROPOSED_BUFFER_MIN = _i("PROPOSED_BUFFER_MIN", 0)      # free minutes needed either side of a lead-proposed time
PROPOSED_MIN_NOTICE_MIN = _i("PROPOSED_MIN_NOTICE_MIN", 60)
MAX_AHEAD_BUSINESS_DAYS = _i("MAX_AHEAD_BUSINESS_DAYS", 10)
SLOTS_OFFERED = _i("SLOTS_OFFERED", 3)
MAX_SLOTS_PER_DAY = _i("MAX_SLOTS_PER_DAY", 2)
MIN_GAP_SAME_DAY_HOURS = _i("MIN_GAP_SAME_DAY_HOURS", 3)
HOLD_HOURS = _i("HOLD_HOURS", 48)
CALENDARS_TO_CHECK = [c.strip() for c in _s("CALENDARS_TO_CHECK", "primary").split(",") if c.strip()]
MY_HOLIDAYS = [d.strip() for d in _s("MY_HOLIDAYS", "").split(",") if d.strip()]   # YYYY-MM-DD

# --- changes after booking (section 7A) -----------------------------------------------------------
SHORT_PUSH_MAX_MIN = _i("SHORT_PUSH_MAX_MIN", 30)
SHORT_PUSH_MIN_AFTER_GAP_MIN = _i("SHORT_PUSH_MIN_AFTER_GAP_MIN", 30)
MAX_BOOKED_CHANGES = _i("MAX_BOOKED_CHANGES", 3)
LIVE_WINDOW_BEFORE_MIN = _i("LIVE_WINDOW_BEFORE_MIN", 120)
LIVE_WINDOW_AFTER_MIN = _i("LIVE_WINDOW_AFTER_MIN", 30)
NO_SHOW_MARK_AFTER_MIN = _i("NO_SHOW_MARK_AFTER_MIN", 20)
URGENT_NOTIFY = _s("URGENT_NOTIFY", "dashboard")                   # dashboard | dashboard,email

# --- polling ---------------------------------------------------------------------------------------
POLL_MINUTES = _i("POLL_MINUTES", 5)
POLL_MINUTES_LIVE = _i("POLL_MINUTES_LIVE", 1)
# D117: when set (> 0), the engine + Gmail reply check run every POLL_SECONDS instead (floor 5 s). For live demos.
POLL_SECONDS = _f("POLL_SECONDS", 0)

# --- CRM (section 8) --------------------------------------------------------------------------------
CRM_PROVIDER = _s("CRM_PROVIDER", "local")                         # local | hubspot | pipedrive (stubs)

# --- autopilot scopes (section 6): all OFF; stored in the settings table, these are only the defaults
AUTOPILOT_SCOPES = ["first_touch", "follow_ups", "slot_nudges", "conversation_replies", "booked_call_changes"]
CONVERSATION_UNLOCK_REVIEWED = _i("CONVERSATION_UNLOCK_REVIEWED", 20)

# --- prompts ---------------------------------------------------------------------------------------
VERIFIER_MODEL = _s("VERIFIER_MODEL", "")                          # empty = same model as the writer

# --- resilience: failures must not burn tokens or retry forever (user request 2026-12-21) ----------
LLM_MAX_CALLS_PER_HOUR = _i("LLM_MAX_CALLS_PER_HOUR", 60)
LLM_MAX_CALLS_PER_DAY = _i("LLM_MAX_CALLS_PER_DAY", 300)
LLM_MAX_CALLS_PER_FLOW_PER_DAY = _i("LLM_MAX_CALLS_PER_FLOW_PER_DAY", 12)
LLM_CACHE_DAYS = _i("LLM_CACHE_DAYS", 7)
BREAKER_FAILS_TO_OPEN = _i("BREAKER_FAILS_TO_OPEN", 2)             # consecutive failures before a service pauses
BREAKER_BASE_COOLDOWN_S = _i("BREAKER_BASE_COOLDOWN_S", 60)        # doubles on every failed probe ...
BREAKER_MAX_COOLDOWN_S = _i("BREAKER_MAX_COOLDOWN_S", 1800)        # ... up to 30 minutes
STEP_MAX_ATTEMPTS = _i("STEP_MAX_ATTEMPTS", 3)                     # then the step goes to a person

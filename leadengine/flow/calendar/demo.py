"""Redirecting real calendar (D99, D101): bookings go on Arnav's real Google Calendar, invite only DEMO_REDIRECT_TO.

Used while DEMO_REDIRECT_TO is set: for data/dummy.db when DEMO_REAL_CALENDAR=yes, and always for the real
data/leads.db (so a test booking never invites a real prospect).
Like the email redirect, the prospect is never invited: the invite goes to DEMO_REDIRECT_TO, and every event
and hold is titled "[Demo] ...". The offline demo and the tests never use this (they get the fake calendar).
"""
from __future__ import annotations

from ...outreach import settings as osettings
from .google import GoogleCalendar

PREFIX = "[Demo] "


def _prefix() -> str:
    """D121: the event/hold title tag follows DEMO_SUBJECT_PREFIX (empty = no tag, for a live demo)."""
    p = (osettings.DEMO_SUBJECT_PREFIX or "").strip()
    return p + " " if p else ""


def _label(title: str) -> str:
    title = title or "Call"
    p = _prefix()
    return title if not p or title.startswith(p) else p + title


class DemoGoogleCalendar(GoogleCalendar):
    name = "google-demo"

    def create_event(self, start, end, title, attendee, description, *, event_key=None) -> dict:
        to = (osettings.DEMO_REDIRECT_TO or "").strip()
        note = (f"[DEMO] Booked for {attendee}. Demo redirect is on, so the invite goes to {to} instead.\n\n"
                if attendee else "[DEMO] Demo redirect is on.\n\n")
        if not osettings.DEMO_REDIRECT_NOTE:   # D121: hidden with the email redirect line
            note = ""
        return super().create_event(start, end, _label(title), to or None, note + (description or ""),
                                    event_key=event_key)

    def create_hold(self, start, end, title) -> str:
        return super().create_hold(start, end, _label(title))

"""D99: the demo real calendar is used only for data/dummy.db, and never invites the fictional prospect."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from leadengine import config as core_config
from leadengine import db
from leadengine.flow import config as fcfg
from leadengine.flow import calendar as cal
from leadengine.flow.calendar.demo import DemoGoogleCalendar
from leadengine.outreach import settings as osettings


class DemoCalendarTests(unittest.TestCase):
    def test_temp_db_never_gets_the_real_calendar(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(core_config, "DB_PATH", Path(d) / "t.db"), \
                mock.patch.object(fcfg, "DEMO_REAL_CALENDAR", True), \
                mock.patch.object(osettings, "DEMO_REDIRECT_TO", "me@example.com"):
            db.init()
            self.assertFalse(cal.demo_real_calendar())

    def test_switch_off_means_no_real_calendar(self):
        with mock.patch.object(fcfg, "DEMO_REAL_CALENDAR", False):
            self.assertFalse(cal.demo_real_calendar())

    def test_invite_goes_to_the_redirect_and_title_is_labelled(self):
        sent = {}

        def fake_request(self, method, path, what, **kw):
            sent.update(kw.get("json") or {})
            return {"id": "e1", "hangoutLink": "https://meet.google.com/x", "iCalUID": "u1"}

        with mock.patch.object(osettings, "DEMO_REDIRECT_TO", "me@example.com"), \
                mock.patch.object(osettings, "DEMO_SUBJECT_PREFIX", "[Demo] "), \
                mock.patch.object(osettings, "DEMO_REDIRECT_NOTE", True), \
                mock.patch("leadengine.flow.calendar.google.GoogleCalendar._request", fake_request):
            r = DemoGoogleCalendar.__new__(DemoGoogleCalendar)
            r.primary = "primary"
            out = r.create_event("2026-12-23T04:30:00Z", "2026-12-23T04:50:00Z", "Sprinto x Acme",
                                 "quinn@acme.example", "agenda", event_key="k")
        self.assertEqual(out["id"], "e1")
        self.assertEqual(sent["attendees"], [{"email": "me@example.com"}])
        self.assertTrue(sent["summary"].startswith("[Demo] "))
        self.assertIn("quinn@acme.example", sent["description"])


if __name__ == "__main__":
    unittest.main()


class TestDemoCalendarUnlabelled(unittest.TestCase):
    def test_live_demo_settings_drop_the_tag_and_note(self):
        sent = {}

        def fake_request(self, method, path, what, **kw):
            sent.update(kw.get("json") or {})
            return {"id": "e1", "hangoutLink": "https://meet.google.com/x", "iCalUID": "u1"}

        with mock.patch.object(osettings, "DEMO_REDIRECT_TO", "me@example.com"), \
                mock.patch.object(osettings, "DEMO_SUBJECT_PREFIX", ""), \
                mock.patch.object(osettings, "DEMO_REDIRECT_NOTE", False), \
                mock.patch("leadengine.flow.calendar.google.GoogleCalendar._request", fake_request):
            r = DemoGoogleCalendar.__new__(DemoGoogleCalendar)
            r.primary = "primary"
            r.create_event("2026-12-23T04:30:00Z", "2026-12-23T04:50:00Z", "Sprinto call: Acme",
                           "quinn@acme.example", "agenda", event_key="k")
        self.assertEqual(sent["summary"], "Sprinto call: Acme")
        self.assertEqual(sent["attendees"], [{"email": "me@example.com"}])   # still redirected
        self.assertNotIn("[DEMO]", sent.get("description", ""))

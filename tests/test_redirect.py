"""Demo redirect: every email lands in your own inbox, never the prospect's."""
from __future__ import annotations

from leadengine.outreach import guardrails, sending, settings, store
from leadengine.outreach import senders as senders_mod
from leadengine.outreach.senders import FakeSender

from tests.test_outreach import Base


class RealFake(FakeSender):
    """Behaves like a real provider (real=True) but records instead of sending."""
    name = "gmail"
    real = True


class TestRedirect(Base):
    def setUp(self):
        super().setUp()
        self.saved_r = {k: getattr(settings, k) for k in ("DEMO_REDIRECT_TO", "ALLOW_REAL_RECIPIENTS", "SENDER_NAME",
                                                          "OUTREACH_FOOTER", "POSTAL_ADDRESS", "DEMO_REDIRECT_NOTE",
                                                          "DEMO_SUBJECT_PREFIX")}
        settings.DEMO_REDIRECT_NOTE = True   # outreach.env may hide the note for a live demo
        settings.DEMO_SUBJECT_PREFIX = "[Demo] "   # ...and the subject prefix
        settings.SENDER_NAME, settings.OUTREACH_FOOTER = "Test Sender", "Sprinto · https://sprinto.com"
        self.sender = RealFake()
        self.orig = guardrails.get_sender, sending.get_sender
        guardrails.get_sender = sending.get_sender = lambda: self.sender

    def tearDown(self):
        guardrails.get_sender, sending.get_sender = self.orig
        for k, v in self.saved_r.items():
            setattr(settings, k, v)
        super().tearDown()

    def test_real_provider_without_redirect_is_blocked(self):
        settings.DEMO_REDIRECT_TO, settings.ALLOW_REAL_RECIPIENTS = "", False
        res = sending.send_draft(self.draft(self.cids[0])["id"], learn="off", log=lambda *_: None)
        self.assertFalse(res["ok"])
        self.assertTrue(any("Real recipients are off" in b for b in res["blocks"]))
        self.assertEqual(self.sender.sent, [])

    def test_real_recipients_need_a_postal_address(self):
        settings.DEMO_REDIRECT_TO, settings.ALLOW_REAL_RECIPIENTS, settings.POSTAL_ADDRESS = "", True, ""
        res = sending.send_draft(self.draft(self.cids[0])["id"], learn="off", log=lambda *_: None)
        self.assertTrue(any("POSTAL_ADDRESS" in b for b in res["blocks"]))
        self.assertEqual(self.sender.sent, [])

    def test_redirect_delivers_to_own_inbox(self):
        settings.DEMO_REDIRECT_TO = "me@example.org"
        res = sending.send_draft(self.draft(self.cids[0])["id"], learn="off", log=lambda *_: None)
        self.assertTrue(res["ok"], res)
        mail = self.sender.sent[0]
        self.assertEqual(mail["to"], "me@example.org")
        self.assertTrue(mail["subject"].startswith("[Demo] "))
        self.assertIn("dana@acme.example", mail["body"])          # says who it was written for
        s = store.get_send(res["send_id"])
        self.assertEqual((s["to_email"], s["delivered_to"]), ("dana@acme.example", "me@example.org"))

    def test_redirect_bounce_does_not_suppress_prospect(self):
        settings.DEMO_REDIRECT_TO = "me@example.org"
        res = sending.send_draft(self.draft(self.cids[0])["id"], learn="off", log=lambda *_: None)
        sending.record_outcome(res["send_id"], "bounced")
        self.assertIsNone(store.is_suppressed("dana@acme.example"))

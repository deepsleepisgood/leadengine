"""Guardrail and learning tests. Run: python -m unittest discover -s tests -v

Each test uses a fresh temporary database, demo mode (fake sender: nothing can be sent for real)
and no LLM (the template drafter), so results are deterministic and offline."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from leadengine import config, db, demo
from leadengine.outreach import autopilot, drafter, grounding, guardrails, sending, settings, shadow, store

EVIDENCE = {
    "compliance_hiring": {"value": True, "roles": ["Compliance Manager"],
                          "evidence": [{"text": "Open roles: Compliance Manager (SOC 2)", "url": "https://acme.example/careers"}]},
    "compliance": {"value": "in_progress", "frameworks": ["SOC 2"],
                   "evidence": [{"text": "Our SOC 2 Type II audit is underway", "url": "https://acme.example/security"}]},
    "security_hiring": {"value": False, "evidence": [{"text": "4 open roles checked, none matching", "url": ""}]},
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        demo.enable()
        config.DB_PATH = Path(self.tmp.name) / "t.db"
        config.LLM_API_KEY = ""            # template drafter: deterministic
        self._saved = {k: getattr(settings, k) for k in ("DAILY_SEND_CAP", "AUTO_REVIEW_EVERY", "READY_MIN_SENT",
                                                         "DEMO_REDIRECT_TO", "SEND_NOW")}
        settings.SEND_NOW = False          # outreach.env may turn it on for a demo; tests check the normal rules
        settings.DEMO_REDIRECT_TO = ""     # tests choose the redirect themselves (outreach.env may set one)
        settings.AUTO_REVIEW_EVERY = 0     # no review sampling unless a test wants it
        db.init()
        rid = db.start_run("test")
        self.rid = rid
        self.cids = [self.company(n, rid, rank) for rank, n in enumerate(["Acme", "Bolt", "Cyan"], 1)]

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(settings, k, v)
        config.DEMO = False
        self.tmp.cleanup()

    def company(self, name, rid, rank, status="valid", source="Hunter domain search"):
        dom = f"{name.lower()}.example"
        cid = db.save_company({"name": name, "website": f"https://{dom}/", "domain": dom, "run_id": rid,
                               "source": "TechCrunch", "source_url": "https://techcrunch.com/x",
                               "headline": f"{name} raises $20M Series A", "funding_stage": "Series A",
                               "funding_amount": "$20M", "status": "qualified", "score": 80, "tier": "Hot",
                               "icp_fit": 1, "rank": rank, "one_liner": "Payments software for finance teams",
                               "evidence": EVIDENCE})
        db.save_contacts(cid, rid, [{"name": "Dana Lee", "title": "Head of Compliance", "tier": 1, "role": "Compliance leader",
                                     "email": f"dana@{dom}", "email_source": source, "email_status": status,
                                     "is_primary": True}])
        return cid

    def draft(self, cid):
        return store.get_draft(drafter.create_draft(cid, log=lambda *_: None))


class TestGuardrails(Base):
    def test_pattern_guess_blocked(self):
        cid = self.company("Delta", self.rid, 4, status="unverified guess", source="Pattern {first}")
        d = self.draft(cid)
        res = sending.send_draft(d["id"], "manual", learn="off", log=lambda *_: None)
        self.assertFalse(res["ok"])
        self.assertTrue(any("pattern guess" in b for b in res["blocks"]))
        # Autopilot can never send to a guess.
        c = db.get_company(cid)
        self.assertFalse(guardrails.gate(d, c, c["poc"])["passed"])
        # A human can, with the explicit override.
        self.assertTrue(sending.send_draft(d["id"], "manual", override_pattern=True, learn="off", log=lambda *_: None)["ok"])

    def test_suppression_honored(self):
        d = self.draft(self.cids[0])
        store.suppress("dana@acme.example", "unsubscribed")
        self.assertFalse(sending.send_draft(d["id"], "manual", learn="off", log=lambda *_: None)["ok"])
        store.unsuppress("dana@acme.example")
        store.suppress("acme.example", "do not contact")   # whole domain
        res = sending.send_draft(d["id"], "manual", learn="off", log=lambda *_: None)
        self.assertFalse(res["ok"])
        self.assertTrue(any("suppression" in b for b in res["blocks"]))

    def test_daily_cap(self):
        settings.DAILY_SEND_CAP = 2
        ok = [sending.send_draft(self.draft(c)["id"], "manual", learn="off", log=lambda *_: None)["ok"] for c in self.cids]
        self.assertEqual(ok, [True, True, False])

    def test_one_email_per_company_per_30_days(self):
        d = self.draft(self.cids[0])
        self.assertTrue(sending.send_draft(d["id"], "manual", learn="off", log=lambda *_: None)["ok"])
        d2 = self.draft(self.cids[0])
        res = sending.send_draft(d2["id"], "manual", learn="off", log=lambda *_: None)
        self.assertFalse(res["ok"])
        self.assertTrue(any("already emailed" in b for b in res["blocks"]))

    def test_claim_without_evidence_held(self):
        c = db.get_company(self.cids[0])
        idx = grounding.build_index(c, c["poc"])
        bad = grounding.check("Hi", "Acme was fined last year.", [{"text": "Acme was fined last year", "evidence_id": "news#7"}], idx)
        self.assertFalse(bad["ok"])
        invented = grounding.check("Hi", "Congrats on 40 new customers.",
                                   [{"text": "hiring a Compliance Manager", "evidence_id": "compliance_hiring#roles"}], idx)
        self.assertFalse(invented["ok"])                       # the number 40 is in no evidence
        self.assertTrue(any("40" in p for p in invented["problems"]))
        negative = grounding.check("Hi", "x", [{"text": "4 open roles checked", "evidence_id": "security_hiring#0"}], idx)
        self.assertFalse(negative["ok"])                       # negative evidence is never citable
        # A held draft cannot be sent: not by autopilot, not by a human without the tick.
        d = self.draft(self.cids[0])
        did = drafter.save_human_edit(d["id"], d["subject"], d["body"] + "\n\nWe noticed 40 new hires.")
        held = store.get_draft(did)
        self.assertTrue(held["held_reason"])
        self.assertFalse(sending.send_draft(did, "manual", learn="off", log=lambda *_: None)["ok"])
        self.assertFalse(guardrails.gate(held, c, c["poc"])["passed"])
        self.assertTrue(sending.send_draft(did, "manual", override_facts=True, learn="off", log=lambda *_: None)["ok"])

    def test_template_draft_is_grounded(self):
        d = self.draft(self.cids[0])
        self.assertIsNone(d["held_reason"], d["held_reason"])
        self.assertTrue(all(c["ok"] for c in d["claims"]))


class TestAutopilot(Base):
    def test_kill_switch(self):
        autopilot.set_on(True, override=True)
        d = self.draft(self.cids[0])
        store.set_draft_status(d["id"], "approved", None)          # queued for auto-send
        off = autopilot.set_on(False)
        self.assertEqual(off["returned_to_review"], 1)
        self.assertEqual(store.get_draft(d["id"])["status"], "draft")
        self.assertEqual(autopilot.run(self.rid, log=lambda *_: None)["sent"], 0)   # OFF sends nothing
        # Turned off mid-run: the remaining queue is not sent.
        autopilot.set_on(True, override=True)
        res = autopilot.run(self.rid, log=lambda *_: None, on_sent=lambda *_: autopilot.set_on(False))
        self.assertEqual(res["sent"], 1)
        self.assertTrue(res["stopped"])
        self.assertEqual(len(store.list_sends(ok_only=True)), 1)

    def test_turn_on_needs_override_below_bar(self):
        res = autopilot.set_on(True)
        self.assertFalse(res["ok"])
        self.assertTrue(res["needs_override"])
        self.assertFalse(autopilot.is_on())

    def test_review_sample(self):
        settings.AUTO_REVIEW_EVERY = 2
        autopilot.set_on(True, override=True)
        res = autopilot.run(self.rid, log=lambda *_: None)
        self.assertEqual((res["sampled"], res["sent"]), (2, 1))   # 1st and 3rd held, 2nd sent

    def test_bounce_spike_pauses_autopilot(self):
        autopilot.set_on(True, override=True)
        res = autopilot.run(self.rid, log=lambda *_: None)
        self.assertEqual(res["sent"], 3)
        for s in store.list_sends(ok_only=True)[:2]:
            sending.record_outcome(s["id"], "bounced", "test")
        self.assertFalse(autopilot.is_on())
        self.assertTrue(store.get_setting("notice"))
        self.assertTrue(store.is_suppressed(store.list_sends()[0]["to_email"]))


class TestReadiness(Base):
    def _send(self, cid, ratio, outcome="delivered"):
        d = self.draft(cid)
        sid = store.add_send(draft_id=d["id"], company_id=cid, provider="gmail", to_email="x@y.example",
                             to_email_status="verified", ai_text="a", final_text="b", edit_ratio=ratio,
                             send_mode="manual", outcome=outcome)
        store.add_shadow(send_id=sid, company_id=cid, similarity=1 - ratio, edit_ratio=ratio, passed_gate=1)

    def test_not_ready_then_ready(self):
        r = shadow.readiness()
        self.assertFalse(r["ready"])
        self.assertIn("0 of 20 emails sent so far", r["reasons"])
        settings.READY_MIN_SENT = 4
        for ratio, out in [(0.30, "replied"), (0.10, "delivered"), (0.05, "delivered"), (0.12, "replied")]:
            self._send(self.cids[0], ratio, out)
        r = shadow.readiness()
        self.assertAlmostEqual(r["median_edit"], 0.11)
        self.assertEqual(r["reply_rate"], 0.5)
        self.assertEqual(r["shadow_gate_rate"], 1.0)
        self.assertTrue(r["ready"], r["reasons"])
        self.assertEqual(r["score"], 100)
        self._send(self.cids[1], 0.5, "bounced")
        r = shadow.readiness()
        self.assertFalse(r["ready"])
        self.assertTrue(any("bounce" in x for x in r["reasons"]))


if __name__ == "__main__":
    unittest.main()

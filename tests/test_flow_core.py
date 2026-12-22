"""Phase 4-5 core: state machine, flow store, outbox, clock, ids, watchdog.
Run: python -m unittest tests.test_flow_core -v"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from leadengine import config as core_config, db
from leadengine.flow import clock, config, flowstore, ids, outbox, state as S, watchdog

T0 = "2026-12-14T10:00:00Z"          # a Monday


def ev(type_, at, actor="system", **data):
    return {"type": type_, "at": at, "actor": actor, "data": data}


def inbound(at, intent, msg_id, conf=0.95, **kw):
    d = {"msg_id": msg_id, "intent": intent, "confidence": conf, "summary": f"{intent} reply", "risk_flags": []}
    d.update(kw)
    return {"type": "inbound", "at": at, "actor": "system", "data": d}


def fresh(tier="warm", score=50, tz="UTC", fid="fl_TEST"):
    return S.new_state(fid, {"id": 1, "name": "Acme", "tier": tier, "score": score},
                       {"id": 2, "name": "Dana Lee", "email": "dana@acme.example", "email_status": "valid"},
                       tz=tz, tz_src="test", at=T0)


def run(st, *events):
    effects = []
    for e in events:
        st, eff = S.apply(st, e)
        effects.append(eff)
    return st, effects


def kinds(effects, do):
    return [e for e in effects if e["do"] == do]


def sent_first(st, at=T0):
    return run(st, ev("sent", at, kind="first_touch", msg_id="m0"))[0]


def plus(at, **kw):
    return clock.iso(clock.parse(at) + timedelta(**kw))


def to_slots(tc, st, at):
    st, (eff,) = run(st, inbound(at, "interested", "i1"))
    tc.assertEqual(st["st"]["state"], "interested")
    tc.assertEqual(kinds(eff, "slots")[0]["purpose"], "offer")
    slots = [{"n": k, "start": plus(at, days=2, hours=k), "end": plus(at, days=2, hours=k, minutes=20),
              "hold": f"h{k}"} for k in (1, 2, 3)]
    st, (eff,) = run(st, ev("slots_offered", plus(at, minutes=1), slots=slots, round=1))
    tc.assertEqual(st["st"]["state"], "slots_offered")
    tc.assertEqual(kinds(eff, "write")[0]["msg"], "slot_offer")
    st, _ = run(st, ev("sent", plus(at, minutes=2), kind="slot_offer", msg_id="so1"))
    return st


# ======================================================================================================
class TestIdsAndClock(unittest.TestCase):
    def tearDown(self):
        clock.set_fake(None)

    def test_flow_ids_unique_and_ordered(self):
        got = [ids.new_flow_id() for _ in range(20000)]
        self.assertEqual(len(set(got)), len(got))
        self.assertEqual(got, sorted(got))                        # monotonic within a millisecond too
        self.assertTrue(all(ids.is_flow_id(x) and len(x) == 29 for x in got[:50]))

    def test_fake_clock(self):
        clock.set_fake("2026-12-21T06:00:00Z")
        self.assertEqual(clock.now_iso(), "2026-12-21T06:00:00Z")
        clock.advance(hours=3)
        self.assertEqual(clock.now_iso(), "2026-12-21T09:00:00Z")
        self.assertEqual(clock.parse("2026-12-21T06:10Z"), datetime(2026, 12, 21, 6, 10, tzinfo=timezone.utc))

    def test_business_days_across_weekend_and_holiday(self):
        fri = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(clock.add_business_days(fri, 1, "UTC").date(), date(2026, 12, 21))   # Monday
        self.assertEqual(clock.add_business_days(fri, 3, "UTC").date(), date(2026, 12, 23))
        self.assertEqual(clock.add_business_days(fri, 1, "UTC", holidays=["2026-12-21"]).date(), date(2026, 12, 22))
        sat = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(clock.add_business_days(sat, 0, "UTC").date(), date(2026, 12, 21))
        self.assertEqual(clock.add_business_days(sat, 1, "UTC").date(), date(2026, 12, 21))
        self.assertFalse(clock.is_business_day(date(2026, 12, 20)))
        self.assertFalse(clock.is_business_day(date(2026, 12, 25), holidays=["2026-12-25"]))
        late_fri = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)      # already Saturday in Kolkata
        out = clock.add_business_days(late_fri, 1, "Asia/Kolkata").astimezone(clock.zone("Asia/Kolkata"))
        self.assertEqual(out.date(), date(2026, 12, 21))

    def test_next_send_time_window_and_jitter(self):
        sat = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
        t = clock.next_send_time(sat, "UTC", "09:30-16:30")
        self.assertEqual(t, datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc))
        late = datetime(2026, 12, 21, 17, 0, tzinfo=timezone.utc)
        self.assertEqual(clock.next_send_time(late, "UTC").date(), date(2026, 12, 22))
        a = clock.next_send_time(sat, "UTC", jitter_min=25, seed="x")
        self.assertEqual(a, clock.next_send_time(sat, "UTC", jitter_min=25, seed="x"))
        self.assertTrue(timedelta(0) <= a - t <= timedelta(minutes=25))
        e = clock.next_send_time(datetime(2026, 12, 21, 16, 20, tzinfo=timezone.utc), "UTC", jitter_min=25, seed=3)
        self.assertTrue(clock.in_send_window(e, "UTC"))
        k = clock.next_send_time(datetime(2026, 12, 21, 1, 0, tzinfo=timezone.utc), "Asia/Kolkata")
        self.assertEqual(k.astimezone(clock.zone("Asia/Kolkata")).strftime("%H:%M"), "09:30")


# ======================================================================================================
class TestReducerCaps(unittest.TestCase):
    def test_followups_3_5_7_then_closing(self):
        st = sent_first(fresh())
        self.assertEqual(st["st"]["state"], "awaiting_reply")
        expected = ["2026-12-17", "2026-12-24", "2027-01-04"]        # +3, +5, +7 business days
        for i, day in enumerate(expected, 1):
            self.assertEqual(st["st"]["next_act"], "follow_up")
            self.assertEqual(st["st"]["next_at"][:10], day)
            at = st["st"]["next_at"]
            st, (eff,) = run(st, ev("timer", at, kind="follow_up"))
            self.assertEqual(st["st"]["state"], "follow_up_due")
            self.assertEqual([x["step_key"] for x in kinds(eff, "write")], [f"fl_TEST:follow_up:{i}"])
            st, _ = run(st, ev("sent", plus(at, minutes=5), kind="follow_up", msg_id=f"f{i}"))
            self.assertEqual(st["n"]["fu"], [i, 3])
        self.assertEqual(st["st"]["next_at"][:10], "2027-01-13")       # +7 more, then the closing note
        st, (eff,) = run(st, ev("timer", st["st"]["next_at"], kind="follow_up"))
        self.assertEqual(st["st"]["state"], "closed_no_response")
        self.assertEqual(st["st"]["stage"], "Closed, no response")
        self.assertEqual([x["msg"] for x in kinds(eff, "write")], ["closing"])
        self.assertIsNone(st["st"]["next_at"])

    def test_max_six_agent_replies_then_human(self):
        st = sent_first(fresh())
        at = plus(T0, days=1)
        for i in range(1, 7):
            st, (eff,) = run(st, inbound(at, "question", f"q{i}"))
            self.assertEqual(st["st"]["state"], "conversing")
            self.assertEqual(kinds(eff, "write")[0]["step_key"], f"fl_TEST:reply:{i}")
            at = plus(at, hours=1)
            st, _ = run(st, ev("sent", at, kind="reply", msg_id=f"r{i}"))
            at = plus(at, days=1)
        self.assertEqual(st["n"]["rep"], [6, 6])
        st, (eff,) = run(st, inbound(at, "question", "q7"))
        self.assertEqual((st["st"]["state"], st["st"]["owner"]), ("handed_to_human", "human"))
        self.assertFalse(kinds(eff, "write"))
        self.assertTrue(kinds(eff, "queue"))

    def test_slot_nudges_2_and_2_then_human_qualified(self):
        st = to_slots(self, sent_first(fresh()), plus(T0, days=1))
        for i in (1, 2):
            self.assertEqual(st["st"]["next_act"], "slot_nudge")
            at = st["st"]["next_at"]
            st, (eff,) = run(st, ev("timer", at, kind="slot_nudge"))
            self.assertEqual(st["st"]["state"], "slot_nudge_due")
            self.assertEqual(kinds(eff, "slots")[0]["purpose"], "nudge")
            st, (eff,) = run(st, ev("slots_offered", plus(at, minutes=1), purpose="nudge",
                                    slots=[{"n": 1, "start": plus(at, days=3), "end": plus(at, days=3, minutes=20)}]))
            self.assertEqual(kinds(eff, "write")[0]["step_key"], f"fl_TEST:slot_nudge:{i}")
            st, _ = run(st, ev("sent", plus(at, minutes=2), kind="slot_nudge", msg_id=f"n{i}"))
            self.assertEqual(st["n"]["nudge"], [i, 2])
        st, _ = run(st, ev("timer", st["st"]["next_at"], kind="slot_nudge"))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        self.assertEqual(st["st"]["stage"], "Qualified, needs a person")

    def test_two_reschedule_rounds_then_human(self):
        at = plus(T0, days=1)
        st = to_slots(self, sent_first(fresh()), at)
        for i in (1, 2):
            st, (eff,) = run(st, ev("slot_reply", plus(at, hours=i), intent="reschedule"))
            self.assertEqual(st["n"]["resch"], [i, 2])
            self.assertEqual(kinds(eff, "slots")[0]["purpose"], "reoffer")
            st, _ = run(st, ev("slots_offered", plus(at, hours=i, minutes=1),
                               slots=[{"n": 1, "start": plus(at, days=4), "end": plus(at, days=4, minutes=20)}]))
        st, _ = run(st, ev("slot_reply", plus(at, hours=5), intent="reschedule"))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        self.assertEqual(st["n"]["resch"], [2, 2])

    def test_no_follow_up_while_agent_owes_a_reply(self):
        st = sent_first(fresh())
        st, _ = run(st, inbound(plus(T0, days=1), "question", "q1"))
        self.assertTrue(st["st"]["owes"])
        st, (eff,) = run(st, ev("timer", plus(T0, days=5), kind="follow_up"))
        self.assertFalse(kinds(eff, "write"))
        self.assertEqual(st["n"]["fu"][0], 0)
        self.assertEqual(st["st"]["state"], "conversing")

    def test_24h_gap_and_confirmation_exempt(self):
        st = sent_first(fresh())
        st, (eff,) = run(st, inbound(plus(T0, hours=2), "question", "q1"))
        self.assertNotIn("not_before", kinds(eff, "write")[0])     # answering the lead: no 24 h gap (D95)
        st2, (eff2,) = run(sent_first(fresh()), ev("timer", plus(T0, hours=3), kind="follow_up"))
        self.assertFalse(kinds(eff2, "write"))
        self.assertEqual(st2["st"]["next_at"], plus(T0, hours=24))
        st3 = to_slots(self, sent_first(fresh()), plus(T0, days=1))
        start = st3["slots"]["rows"][0][1]
        st3, _ = run(st3, ev("slot_reply", plus(T0, days=1, minutes=30), intent="confirm_slot", chosen_n=1))
        st3, (eff3,) = run(st3, ev("booked", plus(T0, days=1, minutes=31), start=start, end=plus(start, minutes=20)))
        conf = kinds(eff3, "write")[0]
        self.assertEqual(conf["msg"], "confirmation")
        self.assertNotIn("not_before", conf)
        st3, _ = run(st3, ev("sent", plus(T0, days=1, minutes=32), kind="confirmation", msg_id="c1"))
        self.assertEqual(S.invariant_errors(st3), [])


class TestReducerRules(unittest.TestCase):
    def test_one_owner_per_thread(self):
        st = sent_first(fresh())
        st, _ = run(st, ev("human", plus(T0, hours=1), "human", action="take_over"))
        self.assertEqual((st["st"]["state"], st["st"]["owner"]), ("handed_to_human", "human"))
        st2, (eff,) = run(st, ev("timer", plus(T0, days=3), kind="follow_up"))
        self.assertEqual(st2["st"]["state"], "handed_to_human")
        self.assertFalse(kinds(eff, "write"))
        self.assertIn("transition not allowed", kinds(eff, "queue")[0]["reason"])
        st3, (eff,) = run(st, inbound(plus(T0, days=1), "interested", "i9"))
        self.assertEqual(st3["st"]["state"], "handed_to_human")
        self.assertFalse(kinds(eff, "write") + kinds(eff, "slots"))
        self.assertTrue(kinds(eff, "queue"))
        st4, (eff,) = run(st, inbound(plus(T0, days=1), "unsubscribe", "u1", stop_rule=True))
        self.assertEqual(st4["st"]["state"], "suppressed")
        self.assertTrue(kinds(eff, "suppress"))
        st5, _ = run(st, ev("human", plus(T0, days=1), "human", action="resume"))
        self.assertEqual((st5["st"]["state"], st5["st"]["owner"]), ("awaiting_reply", "agent"))
        self.assertTrue(st5["st"]["next_at"])
        p, _ = run(sent_first(fresh()), ev("human", plus(T0, hours=1), "human", action="pause"))
        p2, (eff,) = run(p, ev("timer", plus(T0, days=3), kind="follow_up"))
        self.assertEqual(p2["st"]["state"], "paused")
        self.assertTrue(kinds(eff, "queue"))

    def test_transition_not_allowed_leaves_state(self):
        st = sent_first(fresh())
        new, eff = S.apply(st, ev("booking_change", plus(T0, hours=1), decision="accepted"))
        self.assertEqual(new["st"], st["st"])
        self.assertEqual(new["n"], st["n"])
        self.assertEqual(eff, [{"do": "queue", "kind": "handoff", "urgent": False,
                                "reason": "transition not allowed: awaiting_reply + booking_change"}])
        new, eff = S.apply(fresh(), inbound(T0, "change_booked_call", "c1"))
        self.assertIn("transition not allowed", eff[0]["reason"])

    def test_every_transition_emits_crm(self):
        st = sent_first(fresh())
        for e in (inbound(plus(T0, days=1), "question", "q1"), ev("sent", plus(T0, days=2), kind="reply", msg_id="r"),
                  inbound(plus(T0, days=3), "interested", "q2")):
            st, eff = S.apply(st, e)
            self.assertEqual(kinds(eff, "crm")[-1]["stage"], st["st"]["stage"])
        self.assertEqual(st["st"]["stage"], "Interested")

    def _after_win_back(self, **who):
        """D124: the first "no" writes the one win-back email; returns the state after it is sent."""
        st, (eff,) = run(sent_first(fresh(**who)), inbound(plus(T0, days=1), "not_interested", "n1"))
        self.assertEqual(st["st"]["state"], "conversing")
        self.assertEqual([w["msg"] for w in kinds(eff, "write")], ["win_back"])
        self.assertFalse(kinds(eff, "suppress"))
        st, _ = run(st, ev("sent", plus(T0, days=1, hours=1), kind="win_back", msg_id="wb1"))
        self.assertEqual(st["st"]["next_act"], "follow_up")
        return st

    def test_first_no_gets_one_win_back_hot_or_not(self):
        for who in ({"score": 40}, {"tier": "Hot", "score": 82}):
            self._after_win_back(**who)
        st, (eff,) = run(to_slots(self, sent_first(fresh()), plus(T0, days=1)),
                         inbound(plus(T0, days=2), "not_interested", "n1"))
        self.assertEqual(st["st"]["state"], "conversing")            # times were on offer: holds released
        self.assertTrue([e for e in eff if e["do"] == "calendar" and e.get("op") == "release_holds"])
        self.assertEqual([w["msg"] for w in kinds(eff, "write")], ["win_back"])

    def test_no_win_back_for_hostile_stop_rule_or_when_off(self):
        for kw in ({"hostile": True}, {"stop_rule": True}):
            st, (eff,) = run(sent_first(fresh(score=40)), inbound(plus(T0, days=1), "not_interested", "n1", **kw))
            self.assertIn(st["st"]["state"], ("closed_not_interested", "suppressed"))
            self.assertFalse([w for w in kinds(eff, "write") if w["msg"] == "win_back"])
        with mock.patch.object(config, "WIN_BACK", False):
            st, _ = run(sent_first(fresh(score=40)), inbound(plus(T0, days=1), "not_interested", "n1"))
        self.assertEqual(st["st"]["state"], "closed_not_interested")

    def test_second_no_after_win_back_closes_as_before(self):
        cold, (eff,) = run(self._after_win_back(score=40),
                           inbound(plus(T0, days=2), "not_interested", "n2", sentiment="polite"))
        self.assertEqual((cold["st"]["state"], cold["st"]["stage"]), ("closed_not_interested", "Closed, not interested"))
        self.assertEqual([w["msg"] for w in kinds(eff, "write")], ["courtesy"])
        self.assertTrue(kinds(eff, "suppress")[0]["until"])
        _, (eff,) = run(self._after_win_back(score=40), inbound(plus(T0, days=2), "not_interested", "n2",
                                                                sentiment="negative"))
        self.assertFalse(kinds(eff, "write"))
        hot, _ = run(self._after_win_back(tier="Hot", score=82), inbound(plus(T0, days=2), "not_interested", "n2"))
        self.assertEqual(hot["st"]["state"], "handed_to_human")
        by_score, _ = run(self._after_win_back(tier=None, score=config.HOT_SCORE),
                          inbound(plus(T0, days=2), "not_interested", "n2"))
        self.assertEqual(by_score["st"]["state"], "handed_to_human")

    def test_silence_after_win_back_closes_without_email(self):
        st = self._after_win_back(score=40)
        st, (eff,) = run(st, ev("timer", st["st"]["next_at"], kind="follow_up"))
        self.assertEqual(st["st"]["state"], "closed_not_interested")
        self.assertFalse(kinds(eff, "write"))
        self.assertTrue(kinds(eff, "suppress"))

    def test_reason_after_win_back_is_answered(self):
        st, (eff,) = run(self._after_win_back(score=40),
                         inbound(plus(T0, days=2), "objection", "o1", extracted={"objection_type": "timing"}))
        self.assertEqual(st["st"]["state"], "conversing")
        self.assertEqual(kinds(eff, "write")[0]["msg"], "reply")

    def test_objection_once_then_human(self):
        st = sent_first(fresh())
        st, (eff,) = run(st, inbound(plus(T0, days=1), "objection", "o1", extracted={"objection_type": "has_tool"}))
        self.assertEqual(st["st"]["state"], "conversing")
        self.assertEqual(kinds(eff, "write")[0]["msg"], "reply")
        st, _ = run(st, ev("sent", plus(T0, days=2), kind="reply", msg_id="r1"))
        self.assertTrue(st["obj"][0]["done"])
        st, _ = run(st, inbound(plus(T0, days=3), "objection", "o2", extracted={"objection_type": "has_tool"}))
        self.assertEqual(st["st"]["state"], "handed_to_human")

    def test_wrong_person(self):
        st, (eff,) = run(sent_first(fresh()), inbound(plus(T0, days=1), "wrong_person", "w1",
                                                      extracted={"referral": {"name": "Sam", "title": "CISO",
                                                                              "email": "sam@acme.example"}}))
        self.assertEqual(st["st"]["state"], "closed_wrong_person")
        self.assertEqual(kinds(eff, "contact")[0]["email"], "sam@acme.example")

    def test_auto_reply_pause_and_resume(self):
        st, (eff,) = run(sent_first(fresh()), inbound(plus(T0, days=1), "auto_reply", "a1", auto=True,
                                                      extracted={"return_date": "2026-12-28"}))
        self.assertEqual((st["st"]["state"], st["st"]["next_act"]), ("paused", "resume"))
        self.assertEqual(st["st"]["next_at"], "2026-12-28T00:00:00Z")
        self.assertTrue(kinds(eff, "cancel_outbox"))
        st, _ = run(st, ev("timer", st["st"]["next_at"], kind="resume"))
        self.assertEqual((st["st"]["state"], st["st"]["owner"], st["st"]["next_act"]),
                         ("awaiting_reply", "agent", "follow_up"))
        d, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "auto_reply", "a1", auto=True))
        self.assertEqual(d["st"]["next_at"][:10], "2026-12-22")          # Tue + 5 business days

    def test_unsubscribe_bounce_complaint(self):
        for e in (inbound(plus(T0, days=1), "unsubscribe", "u1"), ev("bounce", plus(T0, hours=1)),
                  ev("complaint", plus(T0, hours=1))):
            st, (eff,) = run(sent_first(fresh()), e)
            self.assertEqual(st["st"]["state"], "suppressed")
            self.assertTrue(kinds(eff, "suppress"))
            self.assertEqual(st["msgs"]["rows"], [])                        # minimised
            self.assertNotIn("name", st["who"])

    def test_unclear_low_confidence_and_risk(self):
        st, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "interested", "x", conf=0.5))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        st, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "unclear", "x"))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        st, (eff,) = run(sent_first(fresh()), inbound(plus(T0, days=1), "question", "x", risk_flags=["hostile"]))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        self.assertTrue(kinds(eff, "notify"))
        st, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "question", "x", risk_flags=["competitor"]))
        self.assertEqual(st["st"]["state"], "conversing")
        st, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "question", "x", risk_flags=["prompt_injection"]))
        self.assertEqual(st["st"]["state"], "handed_to_human")
        self.assertTrue(st["risk"]["inj"])

    def test_agent_reply_next_action_must_be_allowed(self):
        st, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "interested", "i1"))
        st2, _ = run(st, ev("agent_reply", plus(T0, days=1, minutes=1), "agent", next_action="park_with_date",
                            park_until=plus(T0, days=9)))
        self.assertEqual(st2["st"]["state"], "handed_to_human")            # interested: offer slots only
        c, _ = run(sent_first(fresh()), inbound(plus(T0, days=1), "question", "q"))
        c2, _ = run(c, ev("agent_reply", plus(T0, days=1, minutes=1), "agent", next_action="offer_slots",
                          state_patch={"facts": {"pains": ["audit soon"]}, "st": {"state": "booked"}}))
        self.assertEqual(c2["st"]["state"], "interested")
        self.assertEqual(c2["facts"]["pains"], ["audit soon"])

    def test_validate_patch(self):
        p = S.validate_patch({"facts": {"pains": ["a" * 500, 3], "x": [1]}, "st": {"state": "booked"},
                              "obj": [{"t": "price", "n": 99}], "msgs": [{"i": 4, "sum": "ok", "dir": "out"}],
                              "n": {"fu": [0, 99]}})
        self.assertEqual(set(p), {"facts", "obj", "msgs"})
        self.assertEqual(len(p["facts"]["pains"][0]), S.SUM_MAX)
        self.assertEqual(p["obj"][0]["n"], 1)
        self.assertEqual(p["msgs"], [{"i": 4, "sum": "ok"}])
        self.assertEqual(S.validate_patch("nope"), {})

    def test_booked_states(self):
        at = plus(T0, days=1)
        st = to_slots(self, sent_first(fresh()), at)
        start = st["slots"]["rows"][0][1]
        st, (eff,) = run(st, ev("slot_reply", plus(at, hours=1), intent="confirm_slot", chosen_n=1))
        self.assertEqual(kinds(eff, "calendar")[0]["op"], "create_event")
        st, _ = run(st, ev("booked", plus(at, hours=1, minutes=1), ev="cal1", start=start,
                           end=plus(start, minutes=20), att="dana@acme.example"))
        self.assertEqual((st["st"]["state"], st["st"]["stage"], st["st"]["next_act"]),
                         ("booked", "Call booked", "no_show_check"))
        st, _ = run(st, inbound(plus(start, minutes=-10), "change_booked_call", "c1", urgent=True))
        self.assertEqual(st["st"]["state"], "change_pending")
        new_start = plus(start, minutes=15)
        b, (eff,) = run(st, ev("booking_change", plus(start, minutes=-9), decision="accepted",
                               new_start=new_start, new_end=plus(new_start, minutes=20)))
        self.assertEqual((b["st"]["state"], b["book"]["start"], b["book"]["orig"]), ("booked", new_start, start))
        self.assertEqual(b["n"]["chg"], [1, 3])
        self.assertEqual(kinds(eff, "calendar")[0]["op"], "patch_event")
        c, _ = run(st, ev("booking_change", plus(start, minutes=-9), decision="countered"))
        self.assertEqual((c["st"]["state"], c["n"]["resch"][0]), ("reschedule_offered", 1))
        x, (eff,) = run(st, ev("booking_change", plus(start, minutes=-9), decision="cancel"))
        self.assertEqual((x["st"]["state"], x["st"]["stage"]), ("handed_to_human", "Qualified, needs a person"))
        self.assertIn("delete_event", [e["op"] for e in kinds(eff, "calendar")])
        _, (eff,) = run(st, ev("booking_change", plus(start, minutes=-9), decision="escalated"))
        self.assertTrue(kinds(eff, "notify"))
        capped = json.loads(json.dumps(st))
        capped["n"]["chg"] = [3, 3]
        z, _ = run(capped, ev("booking_change", plus(start, minutes=-9), decision="accepted", new_start=new_start))
        self.assertEqual(z["st"]["state"], "handed_to_human")
        q, (eff,) = run(b, inbound(plus(start, minutes=-5), "question", "q5"))
        self.assertEqual(q["st"]["state"], "booked")                           # not a listed move
        self.assertTrue(kinds(eff, "queue"))

    def test_duplicate_webhook_is_noop(self):
        st = sent_first(fresh())
        st, _ = run(st, inbound(plus(T0, days=1), "question", "q1"))
        again, eff = S.apply(st, inbound(plus(T0, days=1), "question", "q1"))
        self.assertEqual(eff, [])
        self.assertEqual(again["st"], st["st"])
        s1, _ = run(st, ev("sent", plus(T0, days=2), kind="reply", msg_id="r1"))
        s2, _ = run(s1, ev("sent", plus(T0, days=2), kind="reply", msg_id="r1"))
        self.assertEqual(s2["n"]["rep"], [1, 6])

    def test_reducer_is_deterministic(self):
        events = [ev("sent", T0, kind="first_touch", msg_id="m0"), inbound(plus(T0, days=1), "question", "q1"),
                  ev("sent", plus(T0, days=2), kind="reply", msg_id="r1")]
        a, ea = run(fresh(), *events)
        b, eb = run(fresh(), *events)
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertEqual(ea, eb)

    def test_state_under_4kb_after_30_messages(self):
        st = sent_first(fresh())
        at = T0
        for i in range(15):
            at = plus(at, days=1)
            st, _ = run(st, inbound(at, "question", f"in{i}", summary="x" * 200))
            st["n"]["rep"][1] = 99
            st, _ = run(st, ev("sent", plus(at, hours=1), kind="reply", msg_id=f"out{i}", summary="y" * 200))
        self.assertLess(S.size_bytes(st), config.FLOW_STATE_MAX_BYTES)
        self.assertLessEqual(len(st["msgs"]["rows"]), config.FLOW_MSGS_KEPT)
        self.assertTrue(st["facts"]["hist"])

    def test_projections_hold_only_their_flow(self):
        a = run(fresh(fid="fl_A"), inbound(T0, "unclear", "x"))[0]
        b = S.new_state("fl_B", {"id": 9, "name": "Zeta Corp"}, {"id": 8, "name": "Omar Q", "email": "omar@zeta.example"},
                        at=T0)
        run(b, ev("sent", T0, kind="first_touch", msg_id="zz"))
        for purpose in S.PURPOSES:
            ctx = S.context_for(a, purpose)
            blob = json.dumps(ctx)
            for other in ("Zeta", "omar", "fl_B"):
                self.assertNotIn(other, blob)
            self.assertEqual(ctx["id"], "fl_A")
        self.assertEqual(set(S.context_for(a, "slots")["who"]), {"tz", "tz_src"})
        self.assertNotIn("msgs", S.context_for(a, "follow_up"))
        self.assertLessEqual(len(S.context_for(a, "classifier")["msgs"]["rows"]), 4)
        with self.assertRaises(ValueError):
            S.context_for(a, "everything")
        ctx = S.context_for(a, "classifier")
        ctx["who"]["name"] = "changed"
        self.assertEqual(a["who"]["name"], "Dana Lee")                        # a copy, not a view

    def test_table_targets_are_states(self):
        for (s, k), rule in S.TRANSITIONS.items():
            self.assertIn(s, S.STATES)
            for t in rule["to"]:
                self.assertIn(t, S.STATES, (s, k))
        acts = S.allowed_actions("interested")
        self.assertIn("offer_slots", acts)
        self.assertEqual(acts & set(S.AGENT_NEXT), {"offer_slots", "wait_for_reply", "hand_to_human"})
        self.assertEqual(S.allowed_actions("conversing") & set(S.AGENT_NEXT), set(S.AGENT_NEXT))
        self.assertNotIn("park_with_date", S.allowed_actions("interested"))


# ======================================================================================================
class DBBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._db = core_config.DB_PATH
        core_config.DB_PATH = Path(self.tmp.name) / "t.db"
        db.init()
        clock.set_fake(T0)
        rid = db.start_run("test")
        self.cid = db.save_company({"name": "Acme", "website": "https://acme.example/", "domain": "acme.example",
                                    "run_id": rid, "status": "qualified", "score": 80, "tier": "Hot"})
        db.save_contacts(self.cid, rid, [{"name": "Dana Lee", "title": "Head of Compliance", "tier": 1,
                                          "email": "dana@acme.example", "email_status": "valid", "is_primary": True}])
        with db.connect() as c:
            self.ctid = c.execute("SELECT id FROM contacts WHERE company_id=?", (self.cid,)).fetchone()[0]

    def tearDown(self):
        clock.set_fake(None)
        core_config.DB_PATH = self._db
        self.tmp.cleanup()

    def flow(self):
        return flowstore.create_flow(self.cid, self.ctid, at=T0, tz="UTC")


class TestFlowStore(DBBase):
    def test_create_is_idempotent_and_keys(self):
        f = self.flow()
        self.assertTrue(ids.is_flow_id(f["id"]))
        self.assertEqual(f["who"]["name"], "Dana Lee")
        self.assertEqual(self.flow()["id"], f["id"])
        flowstore.add_key(f["id"], "message_id", "<a@b>")
        self.assertEqual(flowstore.resolve_key("message_id", "<a@b>"), f["id"])
        self.assertIsNone(flowstore.resolve_key("message_id", "<zz>"))

    def test_rebuild_equals_snapshot(self):
        fid = self.flow()["id"]
        events = [ev("sent", T0, kind="first_touch", msg_id="m0"), inbound(plus(T0, days=1), "question", "q1"),
                  ev("sent", plus(T0, days=2), kind="reply", msg_id="r1"), inbound(plus(T0, days=3), "interested", "i1"),
                  ev("slots_offered", plus(T0, days=3, minutes=1),
                     slots=[{"n": 1, "start": plus(T0, days=6), "end": plus(T0, days=6, minutes=20)}])]
        for e in events:
            flowstore.step(fid, e)
        snap = flowstore.load(fid)
        self.assertEqual(snap["rev"], len(events))
        self.assertEqual(S.state_hash(flowstore.rebuild(fid)), S.state_hash(snap))
        self.assertFalse(flowstore.drift(fid))
        with db.connect() as c:
            seqs = [r[0] for r in c.execute("SELECT seq FROM thread_events WHERE flow_id=? ORDER BY seq", (fid,))]
            th = c.execute("SELECT state, agent_replies FROM threads WHERE flow_id=?", (fid,)).fetchone()
        self.assertEqual(seqs, list(range(len(events) + 1)))
        self.assertEqual((th[0], th[1]), ("slots_offered", 1))

    def test_stale_rev_rejected_and_retried(self):
        f = self.flow()
        fid = f["id"]
        e0 = ev("sent", T0, kind="first_touch", msg_id="m0")
        new, _ = S.apply(f, e0)
        flowstore.commit(fid, 0, e0, new)
        with self.assertRaises(flowstore.StaleRevision):
            flowstore.commit(fid, 0, ev("handoff", T0, reason="x"), new)
        real_load = flowstore.load
        calls = {"n": 0}

        def stale_once(flow_id):
            calls["n"] += 1
            return f if calls["n"] == 1 else real_load(flow_id)
        with mock.patch.object(flowstore, "load", side_effect=stale_once):
            st, _ = flowstore.step(fid, inbound(plus(T0, days=1), "question", "q1"))
        self.assertEqual(calls["n"], 2)
        self.assertEqual(st["rev"], 2)
        self.assertEqual(flowstore.load(fid)["st"]["state"], "conversing")

    def test_failed_write_leaves_no_partial_state(self):
        f = self.flow()
        fid = f["id"]
        new, _ = S.apply(f, ev("sent", T0, kind="first_touch", msg_id="m0"))
        # fails after thread_events and flow_state were written, before outbox and keys
        with mock.patch.object(flowstore, "_write_thread", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                flowstore.commit(fid, 0, ev("sent", T0, kind="first_touch"), new,
                                 outbox_rows=[{"step_key": "a", "kind": "x"}], keys=[("message_id", "<k@x>")])
        # fails late: the second outbox row is malformed, after the first was inserted
        with self.assertRaises(KeyError):
            flowstore.commit(fid, 0, ev("sent", T0, kind="first_touch"), new,
                             outbox_rows=[{"step_key": "a", "kind": "x"}, {"kind": "y"}],
                             keys=[("message_id", "<k@x>")])
        self.assertEqual(flowstore.load(fid)["rev"], 0)
        self.assertEqual(flowstore.load(fid)["st"]["state"], "drafted")
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM thread_events WHERE flow_id=?", (fid,)).fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM flow_keys").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT state FROM threads WHERE flow_id=?", (fid,)).fetchone()[0], "drafted")

    def test_commit_writes_outbox_and_keys_together(self):
        f = self.flow()
        new, _ = S.apply(f, ev("sent", T0, kind="first_touch", msg_id="m0"))
        flowstore.commit(f["id"], 0, ev("sent", T0), new, outbox_rows=[{"step_key": "s1", "kind": "follow_up"}] * 2,
                         keys=[("provider_thread", "t1")])
        self.assertEqual(len(outbox.rows_for(f["id"])), 1)
        self.assertEqual(flowstore.resolve_key("provider_thread", "t1"), f["id"])

    def test_leases(self):
        fid = self.flow()["id"]
        self.assertTrue(flowstore.lease(fid, "w1", 60))
        self.assertFalse(flowstore.lease(fid, "w2", 60))
        self.assertTrue(flowstore.lease(fid, "w1", 60))
        clock.advance(seconds=61)
        self.assertTrue(flowstore.lease(fid, "w2", 60))                # an expired lease can be taken
        flowstore.release(fid, "w2")
        self.assertTrue(flowstore.lease(fid, "w3", 60))

    def test_due_flows_messages_queue(self):
        fid = self.flow()["id"]
        flowstore.step(fid, ev("sent", T0, kind="first_touch", msg_id="m0"))
        self.assertEqual(flowstore.due_flows(T0), [])
        self.assertEqual(flowstore.due_flows(plus(T0, days=4)), [fid])
        m1 = flowstore.add_message(fid, "in", provider_message_id="p1", body="hi", raw_headers_json={"a": 1})
        self.assertEqual(flowstore.add_message(fid, "in", provider_message_id="p1"), m1)
        self.assertEqual(len(flowstore.messages_for(fid, 10)), 1)
        q1 = flowstore.add_queue_item("handoff", "why", flow_id=fid)
        self.assertEqual(flowstore.add_queue_item("handoff", "why", flow_id=fid, urgent=True), q1)
        self.assertEqual(flowstore.open_queue_items(fid)[0]["urgent"], 1)
        flowstore.resolve_queue_item(q1, "close")
        self.assertEqual(flowstore.open_queue_items(fid), [])

    def test_terminal_flow_frees_the_pair(self):
        fid = self.flow()["id"]
        flowstore.step(fid, ev("bounce", T0))
        self.assertIsNone(flowstore.get_active(self.cid, self.ctid))
        self.assertNotEqual(self.flow()["id"], fid)


# ======================================================================================================
class FakeUnavailable(Exception):
    def __init__(self, service="gmail_send", status="open", retry_at=None):
        super().__init__(service)
        self.service, self.status, self.retry_at = service, status, retry_at


class ReadTimeout(Exception):
    pass


class TestOutbox(DBBase):
    def setUp(self):
        super().setUp()
        self.fid = self.flow()["id"]
        self.sent = []
        p = mock.patch.object(outbox, "_service_unavailable", return_value=FakeUnavailable)
        p.start()
        self.addCleanup(p.stop)

    def ok_sender(self, row):
        self.sent.append(row["step_key"])
        return {"message_id": f"pm-{row['id']}", "rfc_message_id": f"<{row['id']}@x>", "thread_id": "t"}

    def ok(self, row):
        return True, ""

    def test_duplicate_enqueue_never_double_sends(self):
        a = outbox.enqueue(self.fid, "k:follow_up:1", "follow_up", 1)
        self.assertIsNotNone(a)
        self.assertIsNone(outbox.enqueue(self.fid, "k:follow_up:1", "follow_up", 2))
        r1 = outbox.send_due(self.ok_sender, checks=self.ok)
        r2 = outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(self.sent, ["k:follow_up:1"])
        self.assertEqual([r["status"] for r in r1], ["sent"])
        self.assertEqual(r2, [])
        self.assertIsNone(outbox.enqueue(self.fid, "k:follow_up:1", "follow_up", 3))   # even after sending
        self.assertEqual(outbox.get(a)["provider_message_id"], "pm-%d" % a)

    def test_crash_mid_send_becomes_unknown_and_is_not_resent(self):
        a = outbox.enqueue(self.fid, "k:reply:1", "reply", 1)
        claimed = outbox._claim(10)                     # claimed ... then the process dies
        self.assertEqual(claimed[0]["id"], a)
        self.assertEqual(outbox.send_due(self.ok_sender, checks=self.ok), [])   # lease still valid: untouched
        clock.advance(seconds=outbox.LEASE_SECONDS + 1)
        outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(outbox.get(a)["status"], "send_unknown")
        for _ in range(3):
            outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(self.sent, [])

    def test_timeout_is_send_unknown_then_reconciled(self):
        a = outbox.enqueue(self.fid, "k:reply:1", "reply", 1,
                           rfc_message_id=outbox.message_id_for(self.fid, "k:reply:1"))
        outbox.enqueue(self.fid, "k:reply:2", "reply", 2)

        def slow(row):
            if row["id"] == a:
                raise ReadTimeout("read timed out")
            return self.ok_sender(row)
        res = outbox.send_due(slow, checks=self.ok)
        self.assertEqual([r["status"] for r in res], ["send_unknown", "sent"])
        outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(self.sent, ["k:reply:2"])                         # a is never resent

        class Finder:
            def __init__(s, answer):
                s.answer = answer

            def find_sent(s, row):
                return s.answer
        self.assertEqual(outbox.reconcile_unknown(Finder(None)), 0)
        self.assertEqual(outbox.get(a)["status"], "send_unknown")
        self.assertEqual(outbox.reconcile_unknown(Finder({"message_id": "found"})), 1)
        self.assertEqual((outbox.get(a)["status"], outbox.get(a)["provider_message_id"]), ("sent", "found"))
        self.assertTrue(outbox.get(a)["rfc_message_id"].startswith("<"))

    def test_unavailable_after_timeout_is_unknown(self):
        a = outbox.enqueue(self.fid, "k:reply:1", "reply", 1)

        def timed_out(row):
            try:
                raise ReadTimeout("read timed out")
            except ReadTimeout:
                raise FakeUnavailable(status="offline") from None      # like resilience.call does
        outbox.send_due(timed_out, checks=self.ok)
        self.assertEqual(outbox.get(a)["status"], "send_unknown")

    def test_service_unavailable_defers_without_counting_and_stops_batch(self):
        ids_ = [outbox.enqueue(self.fid, f"k:s:{i}", "follow_up", i) for i in range(3)]
        calls = []

        def down(row):
            calls.append(row["id"])
            raise FakeUnavailable(retry_at=plus(T0, minutes=10))
        res = outbox.send_due(down, checks=self.ok)
        self.assertEqual(len(calls), 1)                                     # no further provider calls
        self.assertEqual(res[0]["status"], "deferred")
        for i in ids_:
            row = outbox.get(i)
            self.assertEqual((row["status"], row["attempts"]), ("queued", 0))
        self.assertEqual(outbox.get(ids_[0])["not_before"], plus(T0, minutes=10))
        clock.advance(minutes=11)
        outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(sorted(self.sent), ["k:s:0", "k:s:1", "k:s:2"])

    def test_real_resilience_class_is_caught(self):
        try:
            from leadengine.flow.resilience import ServiceUnavailable
        except ImportError:
            self.skipTest("resilience not available")
        with mock.patch.object(outbox, "_service_unavailable", wraps=lambda: ServiceUnavailable):
            a = outbox.enqueue(self.fid, "k:r:1", "reply", 1)

            def down(row):
                raise ServiceUnavailable("gmail_send", "open", plus(T0, minutes=5))
            outbox.send_due(down, checks=self.ok)
            self.assertEqual((outbox.get(a)["status"], outbox.get(a)["attempts"]), ("queued", 0))

    def test_other_failures_count_then_step_failed(self):
        a = outbox.enqueue(self.fid, "k:x:1", "reply", 1)

        def broken(row):
            raise ValueError("400 bad request")
        for _ in range(config.STEP_MAX_ATTEMPTS):
            outbox.send_due(broken, checks=self.ok)
            clock.advance(hours=1)
        row = outbox.get(a)
        self.assertEqual((row["status"], row["attempts"]), ("failed", config.STEP_MAX_ATTEMPTS))
        self.assertTrue(flowstore.open_queue_items(self.fid, "step_failed"))
        outbox.send_due(self.ok_sender, checks=self.ok)
        self.assertEqual(self.sent, [])

    def test_checks_block_or_defer(self):
        a = outbox.enqueue(self.fid, "k:a:1", "reply", 1)
        b = outbox.enqueue(self.fid, "k:b:1", "reply", 2)

        def checks(row):
            if row["id"] == a:
                return False, "new inbound since draft"
            return False, "outside send window", plus(T0, hours=5)
        res = outbox.send_due(self.ok_sender, checks=checks)
        self.assertEqual({r["status"] for r in res}, {"blocked", "deferred"})
        self.assertIsNone(outbox.get(a))
        self.assertEqual(outbox.get(b)["status"], "queued")
        self.assertEqual(self.sent, [])
        self.assertIsNotNone(outbox.enqueue(self.fid, "k:a:1", "reply", 9))  # a blocked step can be redrafted
        self.assertEqual(outbox.cancel(self.fid), 2)


# ======================================================================================================
class TestWatchdog(DBBase):
    def test_settings_default_off(self):
        self.assertFalse(watchdog.global_pause())
        self.assertEqual(set(watchdog.scopes().values()), {False})
        self.assertTrue(watchdog.set_scope("follow_ups", True))
        self.assertFalse(watchdog.set_scope("conversation_replies", True))   # locked until reviewed
        watchdog.set_global_pause(True, reason="test")
        self.assertTrue(watchdog.global_pause())
        self.assertEqual(watchdog.global_pause_info()["reason"], "test")
        self.assertFalse(watchdog.scope_enabled("follow_ups"))
        watchdog.set_global_pause(False)
        self.assertTrue(watchdog.scope_enabled("follow_ups"))
        from leadengine.outreach import store
        store.set_setting("global_pause", True)                              # the plain bool form works too
        self.assertTrue(watchdog.global_pause())
        store.set_setting("global_pause", False)
        self.assertEqual(store.get_setting("autopilot_scopes"), {"follow_ups": True, "conversation_replies": False})
        with self.assertRaises(ValueError):
            watchdog.set_scope("everything", True)

    def test_conversation_unlock_after_reviews(self):
        with db.connect() as c:
            for i in range(config.CONVERSATION_UNLOCK_REVIEWED):
                c.execute("INSERT INTO flow_drafts(flow_id,kind,step_key,based_on_rev,body,ai_body,status,created_at)"
                          " VALUES ('f','reply',?,1,'same','same','sent',?)", (f"s{i}", T0))
        self.assertTrue(watchdog.conversation_unlocked())
        self.assertTrue(watchdog.set_scope("conversation_replies", True))

    def test_invariants_and_dwell(self):
        st = sent_first(fresh())
        self.assertEqual(watchdog.check_invariants(st), [])
        bad = json.loads(json.dumps(st))
        bad["st"]["next_at"] = None
        bad["n"]["fu"] = [4, 3]
        probs = watchdog.check_invariants(bad)
        self.assertTrue(any("no next action" in p for p in probs))
        self.assertTrue(any("over cap" in p for p in probs))
        self.assertTrue(any("dwell" in p for p in watchdog.check_invariants(st, plus(T0, days=25))))
        c, _ = run(st, inbound(plus(T0, days=1), "question", "q1"))
        self.assertTrue(any("owes" in p for p in watchdog.check_invariants(c, plus(T0, days=1, hours=3))))

    def test_run_watchdog_moves_to_person_and_never_sends(self):
        fid = self.flow()["id"]
        flowstore.step(fid, ev("sent", T0, kind="first_touch", msg_id="m0"))
        outbox.enqueue(fid, "x:follow_up:1", "follow_up", 1)
        clock.set_fake(plus(T0, days=25))
        rep = watchdog.run_watchdog()
        self.assertEqual(rep[0]["action"], "handed_to_human")
        st = flowstore.load(fid)
        self.assertEqual((st["st"]["state"], st["st"]["owner"]), ("handed_to_human", "human"))
        self.assertTrue(flowstore.open_queue_items(fid, "watchdog"))
        self.assertEqual(outbox.rows_for(fid), [])                           # queued send cancelled
        again = watchdog.run_watchdog()
        self.assertFalse([r for r in again if r.get("flow_id") == fid and r["action"] == "handed_to_human"])

    def test_circuit_breakers(self):
        fid = self.flow()["id"]
        watchdog.set_scope("follow_ups", True)
        watchdog.set_scope("booked_call_changes", True)
        a = outbox.enqueue(fid, "x:follow_up:1", "follow_up", 1)
        with db.connect() as c:
            c.execute("UPDATE outbox SET status='send_unknown', updated_at=? WHERE id=?", (T0, a))
        trips = watchdog.circuit_breakers()
        self.assertTrue(any("unknown" in t["reason"] for t in trips))
        self.assertFalse(watchdog.scope_enabled("follow_ups"))
        self.assertTrue(watchdog.scope_enabled("booked_call_changes"))
        self.assertTrue(flowstore.open_queue_items(kind="service"))
        with db.connect() as c:
            for i in range(3):
                c.execute("INSERT INTO flow_drafts(flow_id,kind,step_key,based_on_rev,status,created_at,updated_at)"
                          " VALUES (?,?,?,1,'held',?,?)", (fid, "booked_change", f"h{i}", T0, T0))
        watchdog.circuit_breakers()
        self.assertFalse(watchdog.scope_enabled("booked_call_changes"))


if __name__ == "__main__":
    unittest.main()

"""Phase 4-5 lifecycle demo (Definition of done item 1): `python -m leadengine flow demo`.

Every scenario runs in its OWN temporary database (never data/leads.db or data/dummy.db) with:
  * a fake clock that the script fast-forwards (flow.clock.set_fake),
  * a scripted inbox (inbound.FakeInbox) for the lead's replies,
  * the fake calendar (flow.calendar.fake) and the fake email sender (phase 2 senders.FakeSender),
  * the local CRM (crm_records table),
  * a scripted model: resilience.llm_json is patched with deterministic answers per prompt name, so the
    demo makes no network call and spends no tokens.

How sends get through review: in each demo DB the autopilot switches first_touch, follow_ups, slot_nudges
and booked_call_changes are turned ON. conversation_replies stays locked (it needs 20 reviewed replies), so
the demo plays the reviewer: every draft waiting in 'review' is approved through engine.approve_draft, exactly
as the dashboard's Approve button would. A draft HELD by the validators is never approved: the scenario
reports it as a failure."""
from __future__ import annotations

import json
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import config as core_config
from .. import db
from ..outreach import settings as osettings
from . import bridge, clock, engine, flowstore, inbound, resilience, watchdog
from . import calendar as fcal

START = datetime(2027, 1, 4, 4, 30, tzinfo=timezone.utc)          # Monday 10:00 IST


# =====================================================================================================
# scripted model
# =====================================================================================================
def _cls(intent, conf=0.93, sentiment="neutral", summary="", **extracted):
    ex = {"return_date": None, "change": None, "referred_contact": {"name": None, "title": None, "email": None},
          "objection_type": None, "asked_for": []}
    ex.update(extracted)
    return {"intent": intent, "secondary_intent": None, "confidence": conf, "sentiment": sentiment,
            "extracted": ex, "summary": summary or intent.replace("_", " "), "risk_flags": []}


# reply text -> classifier answer (the reply text is the key the stub looks for inside <reply>)
CLASSIFY = {
    "Sounds useful, happy to talk.": _cls("interested", sentiment="positive", summary="happy to talk"),
    "What exactly does this cover?": _cls("question", summary="asks what this covers"),
    "And does it need a lot of time from our engineers?": _cls("question", summary="asks about engineering time"),
    "That makes sense, let us set up a call.": _cls("interested", sentiment="positive", summary="agrees to a call"),
    "We already use another tool for this.": _cls("objection", summary="already has a tool",
                                                   objection_type="has_tool"),
    "As I said, we already have a tool.": _cls("objection", summary="repeats: already has a tool",
                                               objection_type="has_tool"),
    "Fair point, happy to compare notes on a call.": _cls("interested", sentiment="positive", summary="agrees"),
    "Thanks, but this is not something we need.": _cls("not_interested", sentiment="positive",
                                                        summary="polite no"),
    "Still a no from our side, thanks.": _cls("not_interested", sentiment="positive", summary="second polite no"),
    "Not me, please talk to Priya Rao, our CISO.": _cls(
        "wrong_person", summary="refers to the CISO",
        referred_contact={"name": "Priya Rao", "title": "CISO", "email": "priya@{domain}"}),
    "None of these times work, can we look at other days?": _cls("reschedule", summary="wants other times"),
    "2 works for me.": _cls("confirm_slot", conf=0.95, sentiment="positive", summary="picked slot 2"),
    "Running 10 mins late, can we push by 15 mins?": _cls(
        "change_booked_call", conf=0.95, summary="running late, push 15",
        change={"kind": "push_start", "minutes_late": 10, "push_minutes": 15, "requested_time_text": None,
                "their_timezone": None, "is_request": True}),
}

SLOT_REPLY = {"None of these times work, can we look at other days?":
              {"intent": "reschedule", "chosen_slot_iso": None, "alternative_windows": [], "wants_later_than": None,
               "confidence": 0.9}}

CONVERSATION = {
    "What exactly does this cover?": (
        "Good question. It connects to the tools your team already uses and collects audit evidence "
        "automatically, so there is far less manual work before an audit.\n\nWould a short call to see if it "
        "fits be useful?", "wait_for_reply"),
    "And does it need a lot of time from our engineers?": (
        "Very little. Setup is mostly connecting existing systems, and after that evidence is collected in the "
        "background rather than by engineers.\n\nWould a short call to walk through it help?", "wait_for_reply"),
    "We already use another tool for this.": (
        "That makes sense, and I would not suggest replacing something that works. Teams often look again "
        "when audit prep still takes a lot of manual effort.\n\nWould a short call to compare notes be useful?",
        "wait_for_reply"),
    "That makes sense, let us set up a call.": ("Happy to set that up.", "offer_slots"),
}

FOLLOW_UP = {
    1: ("One more thought: audit prep tends to pile up when evidence lives in many places, and that is the "
        "part we take off the team.\n\nWould a short call to compare notes be useful?", "call"),
    2: ("If a call is too much right now, a one line answer works too.\n\nIs audit prep on your list for this "
        "year?", "question"),
    3: ("This is my last note on this. If the timing is wrong, a quick not now is completely fine and I will "
        "leave it there.", "none"),
}


def _block(prompt: str, tag: str) -> str:
    found = re.findall(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.S)     # the data block is the last one
    return (found[-1] if found else "").strip()


def _lookup(table: dict, text: str):
    for k, v in table.items():
        if k.lower() in (text or "").lower() or _norm(k) in _norm(text):
            return v
    return None


def _norm(s: str) -> str:
    return re.sub(r"\W+", " ", (s or "").replace("‹", "<").replace("›", ">")).strip().lower()


def scripted_llm(prompt_name, version, prompt, *, flow_id=None, schema_check=None, temperature=0.0, model=None):
    """Deterministic stand-in for resilience.llm_json. Returns what a well-behaved model would, per prompt."""
    if prompt_name == "classifier":
        res = _lookup(CLASSIFY, _block(prompt, "reply"))
        if res is None:
            return _cls("unclear", conf=0.3)
        res = json.loads(json.dumps(res))
        ref = res["extracted"].get("referred_contact") or {}
        if ref.get("email") and "{domain}" in ref["email"]:
            ref["email"] = None
        return res
    if prompt_name == "slot_reply":
        return _lookup(SLOT_REPLY, _block(prompt, "reply")) or {"intent": "unclear", "confidence": 0.3,
                                                                  "alternative_windows": []}
    if prompt_name == "conversation":
        body, na = _lookup(CONVERSATION, _block(prompt, "latest_reply")) or (
            "Thank you for the note. I will check and come back to you.", "hand_to_human")
        return {"subject": "Re", "body": body, "claims_used": [], "cta": "call" if "?" in body else "none",
                "next_action": na, "park_until": None, "needs_human": na == "hand_to_human", "risk_flags": [],
                "reason": "scripted"}
    if prompt_name == "follow_up":
        m = re.search(r"follow-up number (\d)", prompt, re.I)
        n = int(m.group(1)) if m else 1
        body, cta = FOLLOW_UP.get(n, FOLLOW_UP[3])
        return {"subject": "Re", "body": body, "claims_used": [], "cta": cta, "angle": f"angle {n}",
                "needs_human": False, "risk_flags": [], "notes": ""}
    if prompt_name == "slot_offer":
        return {"subject": "Re", "body": "Thank you for making time.\n\n{{SLOTS}}\n\nReply with the number that "
                "works for you.", "needs_human": False, "risk_flags": []}
    if prompt_name == "slot_nudge":
        return {"subject": "Re", "body": "The options below are still open, and I can adjust if none suit.\n\n"
                "{{SLOTS}}\n\nReply with the number that works for you.", "needs_human": False, "risk_flags": []}
    if prompt_name == "booked_change":
        outcome = _block(prompt, "outcome")
        lines = {"accepted": ("No problem, that works for me.", "See you then."),
                 "countered": ("Sorry, that time does not work for me, I have something right after.",
                               "Reply with the number that suits you."),
                 "missed_call": ("No worries.", "Reply with the number that suits you."),
                 "cancel_ack": ("Thanks for letting me know.", "Happy to find another time whenever suits."),
                 "ack_only": ("No problem, I will wait for you.", ""),
                 "join_help": ("I am sending the link again.", "")}
        o, c = lines.get(outcome, ("Got your note, I will confirm shortly.", ""))
        return {"opening": o, "closing": c, "needs_human": False, "risk_flags": []}
    if prompt_name == "handoff":
        return {"headline": "Lead handed over", "who": "the lead", "why_qualified": ["scripted demo"],
                "where_it_stands": "see the thread", "last_message": "see the thread", "what_they_care_about": [],
                "objections": [], "suggested_next_move": "Read the thread and decide.", "do_not": [],
                "handoff_reason": "other"}
    if prompt_name == "verifier":
        return {"answers_what_was_asked": True, "no_unsupported_claims": True, "single_clear_ask": True,
                "no_forbidden_content": True, "matches_state_goal": True, "tone_ok": True,
                "no_other_lead_data": True, "reasons": []}
    return None


@contextmanager
def scripted_model(fn=scripted_llm):
    real = resilience.llm_json
    resilience.llm_json = fn
    try:
        yield
    finally:
        resilience.llm_json = real


# =====================================================================================================
# a sandbox per scenario
# =====================================================================================================
@contextmanager
def sandbox(path: Path):
    """Temp DB, demo mode (fake sender/calendar), fake clock, demo-safe settings; everything restored after."""
    saved = {"db": core_config.DB_PATH, "demo": core_config.DEMO, "fake": clock._fake,
             "redirect": osettings.DEMO_REDIRECT_TO, "cap": osettings.DAILY_SEND_CAP}
    core_config.DB_PATH = path
    core_config.DEMO = True
    osettings.DEMO_REDIRECT_TO = ""
    osettings.DAILY_SEND_CAP = 1000
    clock.set_fake(START)
    fcal.reset_fake()
    try:
        db.init()
        engine.init()
        yield
    finally:
        core_config.DB_PATH = saved["db"]
        core_config.DEMO = saved["demo"]
        clock._fake = saved["fake"]
        osettings.DEMO_REDIRECT_TO = saved["redirect"]
        osettings.DAILY_SEND_CAP = saved["cap"]
        fcal.reset_fake()


@dataclass
class World:
    """One lead in one sandbox, plus the helpers a scenario script uses."""
    name: str
    score: int = 80
    tier: str = "Hot"
    title: str = "Head of Compliance"
    autopilot: bool = True
    problems: list = field(default_factory=list)

    def __post_init__(self):
        from ..outreach.senders import FakeSender
        self.sender = FakeSender()
        self.inbox = inbound.FakeInbox()
        self.cal = fcal.fake()
        self.domain = f"{self.name.lower()}.example"
        self.email = f"sam@{self.domain}"
        rid = db.start_run("flow-demo")
        self.company_id = db.save_company({
            "name": self.name, "website": f"https://{self.domain}/", "domain": self.domain, "run_id": rid,
            "source": "TechCrunch", "headline": f"{self.name} raises a Series A", "status": "qualified",
            "score": self.score, "tier": self.tier, "one_liner": "Software for finance teams",
            "evidence": {"compliance": {"value": "in_progress", "evidence": [
                {"text": "Our SOC 2 audit is underway", "url": f"https://{self.domain}/security"}]}}})
        db.save_contacts(self.company_id, rid, [{"name": "Sam Patel", "title": self.title, "email": self.email,
                                                  "email_status": "valid", "is_primary": True}])
        with db.connect() as c:
            self.contact_id = c.execute("SELECT id FROM contacts WHERE company_id=?", (self.company_id,)).fetchone()[0]
        if self.autopilot:
            for sc in ("first_touch", "follow_ups", "slot_nudges", "booked_call_changes"):
                watchdog.set_scope(sc, True)
        self.fid = None
        self.thread = None
        self._n = 0

    # --- driving -----------------------------------------------------------------------------------
    def first_touch(self):
        res = self.sender.send(self.email, "Compliance at " + self.name, "First email body.")
        self.thread = res.thread_id
        self.fid = bridge.register_first_touch(
            self.company_id, self.contact_id, provider_message_id=res.message_id, provider_thread_id=res.thread_id,
            subject="Compliance at " + self.name, body="First email body.", to_addr=self.email,
            delivered_to=self.email)
        return self.fid

    def tick(self):
        s = engine.tick(source=self.inbox, sender=self.sender, provider=self.cal)
        if s["errors"]:
            self.problems.extend(s["errors"])
        self.review()
        return s

    def review(self):
        """The demo reviewer: approves drafts waiting for review; held drafts are problems."""
        with db.connect() as c:
            rows = [dict(r) for r in c.execute("SELECT id, kind, status, hold_reason FROM flow_drafts WHERE flow_id=? "
                                               "AND status IN ('review','held')", (self.fid,))]
        for r in rows:
            if r["status"] == "held":
                msg = f"draft {r['kind']} held: {r['hold_reason']}"
                if msg not in self.problems:
                    self.problems.append(msg)
                continue
            if (r["hold_reason"] or "").startswith("needs a person"):
                continue                     # the writer asked for a person: the demo reviewer leaves it
            engine.approve_draft(r["id"], actor="demo_reviewer")

    def _queued_at(self):
        with db.connect() as c:
            r = c.execute("SELECT MIN(COALESCE(not_before, created_at)) FROM outbox WHERE status='queued'").fetchone()
        return r[0]

    def _next_timer(self):
        with db.connect() as c:
            r = c.execute("SELECT MIN(next_action_at) FROM threads WHERE next_action_at IS NOT NULL").fetchone()
            p = c.execute("SELECT MIN(retry_at) FROM flow_pending").fetchone()
        return min([x for x in (r[0], p[0]) if x] or [None]) if (r[0] or p[0]) else None

    def settle(self, rounds: int = 12):
        """Tick until nothing is waiting to be sent (jumping the clock to queued rows' send time only)."""
        for _ in range(rounds):
            self.tick()
            q = self._queued_at()
            if not q:
                return
            if q > clock.now_iso():
                clock.set_fake(clock.parse(q) + timedelta(seconds=1))

    def wait(self, days: float = 0, hours: float = 0):
        """Fast-forward, stopping at every timer and every queued send on the way."""
        end = clock.now() + timedelta(days=days, hours=hours)
        for _ in range(200):
            cands = [x for x in (self._next_timer(), self._queued_at()) if x]
            nxt = min(cands) if cands else None
            if not nxt or clock.parse(nxt) > end:
                break
            clock.set_fake(max(clock.now(), clock.parse(nxt)) + timedelta(seconds=1))
            self.tick()
        clock.set_fake(max(clock.now(), end))
        self.tick()

    def reply(self, text: str, *, sender: str | None = None, subject: str | None = None, headers=None):
        self._n += 1
        self.inbox.push(inbound.InboundMessage(
            provider_message_id=f"in-{self.name}-{self._n}", provider_thread_id=self.thread,
            from_addr=sender or self.email, to_addr="me@sprinto.example", subject=subject or f"Re: Compliance at {self.name}",
            body_text=text, at=clock.now_iso(), headers=headers or {}))
        self.settle()

    # --- reading -----------------------------------------------------------------------------------
    def state(self) -> dict:
        return flowstore.load(self.fid)

    def crm_stage(self) -> str | None:
        with db.connect() as c:
            r = c.execute("SELECT stage FROM crm_records WHERE company_id=?", (self.company_id,)).fetchone()
        return r[0] if r else None

    def sent_kinds(self) -> list[str]:
        with db.connect() as c:
            return [r[0] for r in c.execute("SELECT kind FROM messages WHERE flow_id=? AND direction='out' ORDER BY id",
                                            (self.fid,))]


# =====================================================================================================
# scenarios: each returns (world, expected state, expected CRM stage, extra failures)
# =====================================================================================================
def _offered_then(w: World):
    """Common tail: the slot email went out."""
    return [] if "slot_offer" in w.sent_kinds() else ["no slot email was sent"]


def sc_interested(w):
    w.first_touch(); w.wait(days=1); w.reply("Sounds useful, happy to talk.")
    return "slots_offered", "Interested", _offered_then(w)


def sc_question_then_interest(w):
    w.first_touch(); w.wait(days=1); w.reply("What exactly does this cover?")
    w.wait(days=1); w.reply("Sounds useful, happy to talk.")
    extra = [] if "reply" in w.sent_kinds() else ["no answer was sent"]
    return "slots_offered", "Interested", extra + _offered_then(w)


def sc_question_question_agrees(w):
    w.first_touch(); w.wait(days=1); w.reply("What exactly does this cover?")
    w.wait(days=1); w.reply("And does it need a lot of time from our engineers?")
    w.wait(days=1); w.reply("That makes sense, let us set up a call.")
    extra = [] if w.sent_kinds().count("reply") >= 2 else ["expected two answers"]
    return "slots_offered", "Interested", extra + _offered_then(w)


def sc_objection_rebuttal_yes(w):
    w.first_touch(); w.wait(days=1); w.reply("We already use another tool for this.")
    w.wait(days=1); w.reply("Fair point, happy to compare notes on a call.")
    extra = [] if "reply" in w.sent_kinds() else ["no rebuttal was sent"]
    return "slots_offered", "Interested", extra + _offered_then(w)


def sc_objection_repeated(w):
    w.first_touch(); w.wait(days=1); w.reply("We already use another tool for this.")
    w.wait(days=1); w.reply("As I said, we already have a tool.")
    return "handed_to_human", "Conversing", [] if w.sent_kinds().count("reply") == 1 else ["expected one rebuttal"]


def _win_back_sent(w):
    """D124: the first "no" gets exactly one win-back email."""
    n = w.sent_kinds().count("win_back")
    return [] if n == 1 else [f"expected one win-back email, got {n}"]


def sc_not_interested_cold(w):
    w.first_touch(); w.wait(days=1); w.reply("Thanks, but this is not something we need.")
    extra = _win_back_sent(w)
    w.wait(days=1); w.reply("Still a no from our side, thanks.")
    from ..outreach import store
    extra += [] if store.is_suppressed(w.email) else ["not kept out of outreach"]
    return "closed_not_interested", "Closed, not interested", extra


def sc_not_interested_silent(w):
    w.first_touch(); w.wait(days=1); w.reply("Thanks, but this is not something we need.")
    extra = _win_back_sent(w)
    w.wait(days=7)                                    # no answer to the win-back: closed, no more emails
    from ..outreach import store
    extra += [] if store.is_suppressed(w.email) else ["not kept out of outreach"]
    extra += [] if w.sent_kinds().count("win_back") == 1 and "follow_up" not in w.sent_kinds() else \
        ["emailed again after the win-back"]
    return "closed_not_interested", "Closed, not interested", extra


def sc_not_interested_hot(w):
    w.first_touch(); w.wait(days=1); w.reply("Thanks, but this is not something we need.")
    extra = _win_back_sent(w)
    w.wait(days=1); w.reply("Still a no from our side, thanks.")
    return "handed_to_human", "Replied", extra


def sc_wrong_person(w):
    w.first_touch(); w.wait(days=1); w.reply("Not me, please talk to Priya Rao, our CISO.")
    q = flowstore.open_queue_items(flow_id=w.fid)
    extra = [] if any("Priya Rao" in (x["reason"] or "") for x in q) else ["referral not queued"]
    return "closed_wrong_person", "Replied", extra


def sc_out_of_office(w):
    w.first_touch(); w.wait(days=1)
    w.reply("I am out of the office until 18 January 2027 with limited access to email.",
            subject="Automatic reply: Compliance", headers={"Auto-Submitted": "auto-replied"})
    extra = [] if w.state()["st"]["state"] == "paused" else ["not paused on the out-of-office"]
    w.wait(days=14)                                   # past the return date: the flow resumes by itself
    return "awaiting_reply", "Emailed", extra


def sc_unsubscribe(w):
    w.first_touch(); w.wait(days=1); w.reply("Please remove me from your list.")
    from ..outreach import store
    return "suppressed", "Suppressed", [] if store.is_suppressed(w.email) else ["address not suppressed"]


def sc_silence(w):
    w.first_touch(); w.wait(days=40)
    k = w.sent_kinds()
    extra = [] if k.count("follow_up") == 3 and "closing" in k else [f"sent {k}"]
    return "closed_no_response", "Closed, no response", extra


def sc_booked(w):
    w.first_touch(); w.wait(days=1); w.reply("Sounds useful, happy to talk.")
    w.wait(hours=3); w.reply("2 works for me.")
    extra = [] if "confirmation" in w.sent_kinds() else ["no confirmation sent"]
    extra += [] if any(e["kind"] == "event" for e in w.cal.events.values()) else ["no calendar event"]
    return "booked", "Call booked", extra


def sc_reschedule_twice(w):
    w.first_touch(); w.wait(days=1); w.reply("Sounds useful, happy to talk.")
    for _ in range(3):                                # two rounds allowed, the third request goes to a person
        w.wait(days=1, hours=2); w.reply("None of these times work, can we look at other days?")
    return "handed_to_human", "Qualified, needs a person", []


def sc_silent_after_slots(w):
    w.first_touch(); w.wait(days=1); w.reply("Sounds useful, happy to talk.")
    w.wait(days=10)
    k = w.sent_kinds()
    return "handed_to_human", "Qualified, needs a person", [] if k.count("slot_nudge") == 2 else [f"sent {k}"]


def sc_bounce(w):
    w.first_touch(); w.wait(hours=2)
    w.reply("Delivery to the following recipient failed permanently.", sender="mailer-daemon@googlemail.com",
            subject="Delivery Status Notification (Failure)")
    return "suppressed", "Suppressed", []


def sc_booked_push(w):
    sc_booked(w)
    b = w.state()["book"]
    ev_before, start_before = b["ev"], b["start"]
    clock.set_fake(clock.parse(start_before) - timedelta(minutes=30))
    w.reply("Running 10 mins late, can we push by 15 mins?")
    st = w.state()
    extra = []
    if st["book"].get("ev") != ev_before:
        extra.append("a different event was used")
    if st["book"].get("start") != clock.iso(clock.parse(start_before) + timedelta(minutes=15)):
        extra.append(f"start not moved by 15 min: {st['book'].get('start')}")
    if w.cal.events.get(ev_before, {}).get("start") != clock.parse(start_before) + timedelta(minutes=15):
        extra.append("calendar event not moved")
    if w.sent_kinds()[-1] != "booked_change":
        extra.append("no change confirmation sent")
    return "booked", "Call booked", extra


SCENARIOS = [
    ("interested", "interested on first reply", sc_interested, {}),
    ("question_then_interest", "question, then interest", sc_question_then_interest, {}),
    ("question_question_agrees", "question, question, then agrees", sc_question_question_agrees, {}),
    ("objection_rebuttal_yes", "objection, rebuttal, yes", sc_objection_rebuttal_yes, {}),
    ("objection_repeated", "objection repeated, then a person", sc_objection_repeated, {}),
    ("not_interested_cold", "not interested (not Hot)", sc_not_interested_cold, {"score": 45, "tier": "Warm"}),
    ("not_interested_hot", "not interested (Hot)", sc_not_interested_hot, {}),
    ("not_interested_silent", "not interested, silent after the win-back", sc_not_interested_silent,
     {"score": 45, "tier": "Warm"}),
    ("wrong_person", "wrong person with a referral", sc_wrong_person, {}),
    ("out_of_office", "out of office with a return date", sc_out_of_office, {}),
    ("unsubscribe", "unsubscribe", sc_unsubscribe, {}),
    ("silence", "silence through 3 follow-ups to close", sc_silence, {}),
    ("booked", "interested, then confirms a slot", sc_booked, {}),
    ("reschedule_twice", "reschedules twice, then a person", sc_reschedule_twice, {}),
    ("silent_after_slots", "silent through 2 nudges, then a person", sc_silent_after_slots, {}),
    ("bounce", "bounce", sc_bounce, {}),
    ("booked_push", "booked, then 'running 10 mins late, push by 15'", sc_booked_push, {}),
]
NAMES = [s[0] for s in SCENARIOS]


def run_scenario(name: str, base_dir: Path | None = None) -> dict:
    key, label, fn, kw = next(s for s in SCENARIOS if s[0] == name)
    tmp = None
    if base_dir is None:
        tmp = tempfile.TemporaryDirectory()
        base_dir = Path(tmp.name)
    try:
        with sandbox(base_dir / f"{key}.db"), scripted_model():
            w = World(name=key.split("_")[0].capitalize() + "co", **kw)
            try:
                exp_state, exp_stage, extra = fn(w)
                st = w.state()
                got_state, got_stage = st["st"]["state"], w.crm_stage()
            except Exception as e:  # noqa: BLE001 - report, don't crash the table
                exp_state = exp_stage = got_state = got_stage = None
                extra = [f"crashed: {type(e).__name__}: {e}"]
            fails = list(extra) + list(w.problems)
            if got_state != exp_state:
                fails.insert(0, f"state {got_state} (expected {exp_state})")
            if got_stage != exp_stage:
                fails.insert(0, f"CRM stage {got_stage} (expected {exp_stage})")
            return {"scenario": key, "label": label, "ok": not fails, "state": got_state, "crm_stage": got_stage,
                    "expected_state": exp_state, "expected_stage": exp_stage, "sent": w.sent_kinds() if w.fid else [],
                    "problems": fails, "flow_id": w.fid}
    finally:
        if tmp:
            tmp.cleanup()


def run(scenario: str | None = None, log=print) -> list[dict]:
    names = [scenario] if scenario else NAMES
    unknown = [n for n in names if n not in NAMES]
    if unknown:
        raise ValueError(f"unknown scenario {unknown[0]!r}; choose from: {', '.join(NAMES)}")
    out = []
    with tempfile.TemporaryDirectory() as d:
        for n in names:
            r = run_scenario(n, Path(d))
            out.append(r)
            log(f"{'PASS' if r['ok'] else 'FAIL'}  {r['label']:<52} {r['state'] or '-':<22} {r['crm_stage'] or '-'}"
                + ("" if r["ok"] else f"\n      {'; '.join(r['problems'])[:400]}"))
    ok = sum(r["ok"] for r in out)
    log(f"\n{ok}/{len(out)} scenarios passed (temp databases, fake clock, inbox, calendar, sender; scripted model, "
        "no network, no tokens)")
    return out

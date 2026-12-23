"""Run: python scripts/demo_trio_rehearsal.py  (real model; nothing real is sent or booked)
Demo-day dress rehearsal: several leads at once, ALL replies from one shared inbox, real model, the real
outreach.env settings, fake inbox/calendar/sender/clock (nothing real is sent or booked).
Checks per reply: lands on the right lead, a next email is drafted, it passes checks, approving sends it,
no other lead's name leaks in, times are sane."""
import sys, re, tempfile, json, traceback
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from leadengine import db, ai
from leadengine.flow import demo_flow, clock, bridge, inbound, flowstore, engine
from leadengine.flow import config as fcfg
from leadengine.outreach import settings as osettings

IST = ZoneInfo("Asia/Kolkata")
INBOX = "demo.replier@inbox.example"          # the one inbox every reply comes from (like tomorrow)
ai._get_client()                               # real model (made before the sandbox swaps transports)
print("settings: SEND_NOW", osettings.SEND_NOW, "| windows", fcfg.MY_CALL_WINDOWS, "| proposed hours",
      fcfg.PROPOSED_HOURS, "| poll s", fcfg.POLL_SECONDS, "| note", osettings.DEMO_REDIRECT_NOTE,
      "| prefix", repr(osettings.DEMO_SUBJECT_PREFIX), "| call min", fcfg.CALL_MINUTES)

FAILS = []


def fail(msg):
    FAILS.append(msg)
    print("   !! FAIL:", msg)


LEADS = [("Dotfile", "Priya Shah"), ("Edgecom", "Marco Ruiz"), ("Viktor", "Lena Okafor")]
NAMES = [n for n, _ in LEADS]

with tempfile.TemporaryDirectory() as d, demo_flow.sandbox(Path(d) / "x.db"):
    osettings.DEMO_REDIRECT_TO = INBOX
    # demo morning: Wednesday 23 Dec 2026, 11:00 IST
    clock.set_fake(datetime(2026, 12, 23, 5, 30, tzinfo=timezone.utc))
    W = {}
    shared = None
    for name, person in LEADS:
        w = demo_flow.World(name=name, autopilot=False, **({"tier": "Warm", "score": 60}))
        if shared:
            w.inbox, w.sender, w.cal = shared.inbox, shared.sender, shared.cal
        shared = shared or w
        first, last = person.split()
        with db.connect() as c:
            c.execute("UPDATE contacts SET name=? WHERE id=?", (person, w.contact_id))
        res = w.sender.send(INBOX, f"{name} + compliance automation", "First email body.")
        w.thread = res.thread_id
        w.fid = bridge.register_first_touch(w.company_id, w.contact_id, provider_message_id=res.message_id,
                                            provider_thread_id=res.thread_id, subject=f"{name} + compliance automation",
                                            body="First email body.", to_addr=w.email, delivered_to=INBOX,
                                            rfc_message_id=f"<ft-{name}@sprinto.example>")
        W[name] = w

    def outs(w):
        with db.connect() as c:
            return [dict(r) for r in c.execute("SELECT id, kind, subject, body, to_addr FROM messages WHERE flow_id=? "
                                               "AND direction='out' ORDER BY id", (w.fid,))]

    def settle_all():
        for _ in range(8):
            for w in W.values():
                w.tick()            # tick + approve this lead's drafts (what you do by clicking Approve)

    def step(name, text, expect_kind=None, expect_state=None, check=None, new_thread=False, fresh_subject=None, expect_match=True):
        w = W[name]
        before = len(outs(w))
        t0 = clock.now()
        print(f"\n=== {name} ({clock.now().astimezone(IST):%a %d %b %H:%M} IST) replies: {text!r}")
        w._n += 1
        mid = f"in-{name}-{w._n}"
        w.inbox.push(inbound.InboundMessage(
            provider_message_id=mid, provider_thread_id=None if new_thread else w.thread, from_addr=INBOX,
            to_addr="me@sprinto.example", subject=(fresh_subject if new_thread else f"Re: {name} + compliance automation"), body_text=text,
            in_reply_to=None if new_thread else f"<ft-{name}@sprinto.example>",
            references=[] if new_thread else [f"<ft-{name}@sprinto.example>"], at=clock.now_iso()))
        settle_all()
        with db.connect() as c:
            row = c.execute("SELECT flow_id, classified_intent, confidence FROM messages WHERE provider_message_id=?",
                            (mid,)).fetchone()
            held = [dict(r) for r in c.execute("SELECT kind, status, hold_reason FROM flow_drafts WHERE flow_id=? AND "
                                               "status IN ('held','review')", (w.fid,))]
            q = [dict(r) for r in c.execute("SELECT kind, reason FROM queue_items WHERE resolved_at IS NULL AND "
                                            "(flow_id=? OR flow_id IS NULL)", (w.fid,))]
        st = w.state()
        new = outs(w)[before:]
        print(f"   matched to: {'right lead' if row and row[0] == w.fid else row and row[0]} | intent {row and row[1]} "
              f"({row and row[2]}) | state {st['st']['state']}")
        if new_thread and expect_match:
            if not row or row[0] != w.fid:
                fail(f"{name}: fresh email not matched to its lead: {row and row[0]}")
        elif new_thread:
            if row and row[0]:
                fail(f"{name}: a reply outside any thread was attached to a lead ({row[0]})")
        elif not row or row[0] != w.fid:
            fail(f"{name}: reply attached to the wrong lead: {row and row[0]}")
        for o in new:
            print(f"   -> SENT {o['kind']} to {o['to_addr']} | subject {o['subject']!r}")
            print("      " + (o["body"] or "").split("\n\nNot the right person")[0].replace("\n", "\n      "))
            others = [n for n in NAMES if n != name and n.lower() in (o["body"] or "").lower()]
            if others:
                fail(f"{name}: email mentions another lead: {others}")
            if "[DEMO" in (o["body"] or "") or "[Demo]" in (o["subject"] or ""):
                fail(f"{name}: demo label visible in the email")
            if o["to_addr"] != INBOX:
                fail(f"{name}: email went to {o['to_addr']}, not the redirect inbox")
        for h in held:
            fail(f"{name}: draft {h['kind']} stuck in {h['status']}: {h['hold_reason']}")
        if q:
            print("   queue for a person:", q)
        if expect_kind and expect_kind not in [o["kind"] for o in new]:
            fail(f"{name}: expected a '{expect_kind}' email, got {[o['kind'] for o in new]}")
        if expect_state and st["st"]["state"] not in (expect_state if isinstance(expect_state, tuple) else (expect_state,)):
            fail(f"{name}: expected state {expect_state}, got {st['st']['state']}")
        b = st.get("book") or {}
        if b.get("start"):
            print("   booking:", clock.parse(b["start"]).astimezone(IST).strftime("%a %d %b %I:%M %p IST"))
        if check:
            try:
                check(w, st, new)
            except AssertionError as e:
                fail(f"{name}: {e}")
        clock.set_fake(clock.now() + timedelta(minutes=3))   # the next reply comes a few minutes later

    def booked_at(day, hh, mm):
        def chk(w, st, new):
            b = st.get("book") or {}
            assert b.get("start"), "no booking made"
            s = clock.parse(b["start"]).astimezone(IST)
            assert (s.strftime("%a"), s.hour, s.minute) == (day, hh, mm), f"booked {s:%a %H:%M}, expected {day} {hh}:{mm:02d}"
        return chk

    def answers(*words):
        def chk(w, st, new):
            body = " ".join((o["body"] or "").lower() for o in new)
            assert any(x in body for x in words), f"the question was not answered (none of {words})"
        return chk

    def both(*fs):
        def chk(w, st, new):
            for f in fs:
                f(w, st, new)
        return chk

    def win_back_ok(w, st, new):
        wb = [o for o in new if o["kind"] == "win_back"]
        assert len(wb) == 1, f"expected one win-back email, got {[o['kind'] for o in new]}"
        body = (wb[0]["body"] or "").split("\n\nNot the right person")[0].lower()
        assert "?" in body, "the win-back email does not ask why"
        assert "again" in body, "the win-back email does not promise to stop emailing"
        assert not re.search(r"\b(call|meeting|demo)\b[^.?]*\?", body), "the win-back email asks for a call again"

    try:
        # round 1: the three replies, nearly at once, all from the same inbox
        step("Dotfile", "Thanks Arnav, this looks relevant. What would the demo actually cover? Could we do Thursday at 3 PM IST?",
             "confirmation", "booked", both(booked_at("Thu", 15, 0), answers("framework", "evidence", "integration")))
        step("Edgecom", "Interesting. We're planning ISO 27001 next year. Happy to take a quick call, what times do you have?",
             "slot_offer", "slots_offered")
        # their agent writes a NEW email instead of replying in the thread
        step("Viktor", "Hi Arnav, regarding your note to Viktor: thanks, but we're not looking at compliance tooling at this time.",
             "win_back", "conversing", win_back_ok, new_thread=True, fresh_subject="Viktor - compliance automation")
        # round 2: answers to our second emails
        step("Edgecom", "Option 1 works.", "confirmation", "booked")
        step("Viktor", "Mostly timing. We have a lot on until Q2.", "reply")
        step("Dotfile", "Perfect, see you Thursday.")
    except Exception:
        traceback.print_exc()
        FAILS.append("crashed: " + traceback.format_exc().splitlines()[-1])

    print("\n=== engine problems:", sorted({p for w in W.values() for p in w.problems}) or "none")
    for p in sorted({p for w in W.values() for p in w.problems}):
        if "held" not in p:
            FAILS.append("engine: " + p)

print("\nRESULT:", "ALL CHECKS PASSED" if not FAILS else f"{len(FAILS)} FAILED")
for f in FAILS:
    print(" -", f)

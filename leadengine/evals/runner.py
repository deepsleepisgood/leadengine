"""Evals for every step of the components map, on the real model, judged by a second model (D112).

  python -m leadengine eval            # at most EVAL_MAX_CALLS model calls (default 50)

Safety:
  * Runs on a throwaway COPY of data/leads.db in a temp folder: the real data is only read.
  * No email is sent, no calendar is touched, no Serper or Hunter call is made. Pages and headlines are
    labelled test inputs; real companies are used only through what is already saved.
  * The writer model is LLM_MODEL (or DRAFT_MODEL for first emails); the judge is EVAL_JUDGE_MODEL.
  * The model cache in the copy is cleared, so every answer is fresh, not replayed from earlier runs.
Results: data/evals/<timestamp>.json and data/evals/latest.json, shown in the dashboard under More > Evals."""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from .. import ai, config, contacts, db, discovery, evidence, rubric
from ..sources import NewsItem
from . import budget, cases, judge

OUT_DIR = config.ROOT / "data" / "evals"
SLOT_CASES = config.ROOT / "tests" / "prompts" / "slot_reply_cases.json"


# --- helpers ------------------------------------------------------------------------------------------
def _norm(s: str) -> str:
    s = (s or "").lower().replace("’", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9$%'.,: -]", " ", s)).strip()


def _name_key(s) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _metric(label: str, ok_n: int, total: int, target: str, need, *, critical: bool = False) -> dict:
    """need: a minimum share (0-1) of ok_n/total, or the exact count 'zero' for 'none allowed'."""
    if need == "zero":
        passed = ok_n == 0
        value = str(ok_n)
    else:
        passed = total > 0 and ok_n / total >= need - 1e-9
        value = f"{ok_n}/{total}"
    return {"label": label, "value": value, "target": target, "pass": bool(passed), "critical": critical}


def _component(key: str, title: str, step: str, uses: str, what: str) -> dict:
    return {"key": key, "title": title, "step": step, "uses": uses, "what": what, "metrics": [], "cases": [],
            "calls": 0, "notes": [], "error": None}


def _run_section(comp: dict, fn, min_calls: int = 0) -> dict:
    """Runs one section; a crash or an empty budget is reported on the component, never raised."""
    before = budget.state["calls"]
    if min_calls and budget.left() < min_calls:
        comp["error"] = f"skipped: needs {min_calls} model calls, {budget.left()} left in the budget"
        return comp
    with budget.section(comp["key"]):
        try:
            fn(comp)
        except Exception as e:  # noqa: BLE001
            comp["error"] = f"{type(e).__name__}: {e}"
            comp["notes"].append(traceback.format_exc(limit=3)[-600:])
    comp["calls"] = budget.state["calls"] - before
    return comp


def _quiet(*_a, **_k):
    pass


# --- 1. funding news filter (real model) ---------------------------------------------------------------
def eval_funding(comp):
    items = [NewsItem(source="eval", title=h["title"], url=f"https://news.example/eval/{i}", published=None,
                      summary="") for i, h in enumerate(cases.HEADLINES)]
    cands = discovery._extract_with_ai(items, _quiet)
    if cands is None:
        raise RuntimeError("the model gave no answer for the headlines")
    passed, rejected = discovery.stage1_filter(cands)
    kept = {c["headline"] for c in passed}
    reasons = {c["headline"]: r for c, r in rejected}
    by_title = {c["headline"]: c for c in cands}
    rule_passed, _ = discovery.stage1_filter(discovery._extract_with_rules(items))
    rule_kept = {c["headline"] for c in rule_passed}
    right = name_right = early_leak = rule_right = 0
    for h in cases.HEADLINES:
        c = by_title.get(h["title"]) or {}
        got_keep = h["title"] in kept
        ok = got_keep == h["keep"]
        right += ok
        rule_right += (h["title"] in rule_kept) == h["keep"]
        if h["keep"]:
            name_right += _name_key(c.get("name")) == _name_key(h["company"])
        if got_keep and h.get("early"):
            early_leak += 1
        comp["cases"].append({
            "name": h["title"], "expected": ("keep" if h["keep"] else "reject") + f" ({h['why']})",
            "got": ("kept" if got_keep else f"rejected: {reasons.get(h['title'], 'not extracted as a funding round')}")
                   + (f" · read as {c.get('name')}, {c.get('stage') or 'stage not stated'}" if c else ""),
            "pass": ok})
    n, n_keep = len(cases.HEADLINES), sum(h["keep"] for h in cases.HEADLINES)
    comp["metrics"] += [
        _metric("Right keep / reject decision", right, n, "≥ 90%", 0.9),
        _metric("Seed / pre-seed rounds let through", early_leak, n, "0", "zero", critical=True),
        _metric("Right company name on kept rounds", name_right, n_keep, "≥ 90%", 0.9),
    ]
    comp["notes"].append(f"For comparison, the headline-rules fallback (used when the model is down) gets "
                         f"{rule_right}/{n} right.")


# --- 2. page evidence (real model) ------------------------------------------------------------------
def _quotes(res) -> list[str]:
    out = []
    if isinstance(res, dict):
        for k, v in res.items():
            if k == "evidence" and isinstance(v, str) and v.strip() and v.strip().lower() != "null":
                out.append(v.strip())
            else:
                out += _quotes(v)
    elif isinstance(res, list):
        for v in res:
            out += _quotes(v)
    return out


def _on_page(quote: str, page: str) -> bool:
    q, p = _norm(quote).strip(" .\"'"), _norm(page)
    if q in p:
        return True
    words = [w for w in q.split() if len(w) > 2]
    return bool(words) and sum(w in p for w in words) / len(words) >= 0.9


def _val(res, key):
    v = (res or {}).get(key)
    return v.get("value") if isinstance(v, dict) else v


def eval_pages(comp):
    quotes_ok = quotes_n = sig_ok = sig_n = trap_hits = 0
    for pg in cases.PAGES:
        res = ai.ask_json(ai.PAGE_PROMPT.format(company=pg["company"], website=pg["website"], kind=pg["kind"],
                                                url=pg["url"], text=pg["text"]), _quiet)
        if not isinstance(res, dict):
            comp["cases"].append({"name": f"{pg['company']} ({pg['kind']} page)", "expected": "an extraction",
                                  "got": "no model answer", "pass": False})
            continue
        qs = _quotes(res)
        bad_q = [q for q in qs if not _on_page(q, pg["text"])]
        quotes_n += len(qs)
        quotes_ok += len(qs) - len(bad_q)
        got, miss = {}, []
        e = pg["expect"]
        comp_ = res.get("compliance") or {}
        checks = {
            "compliance_status": lambda: comp_.get("status") == e["compliance_status"],
            "frameworks_include": lambda: all(any(f.lower() in str(x).lower() for x in comp_.get("frameworks") or [])
                                              for f in e["frameworks_include"]),
            "regulated_includes": lambda: any(e["regulated_includes"].lower() in str(a).lower()
                                              for a in (res.get("regulated_data") or {}).get("areas") or []),
            "is_compliance_vendor": lambda: bool(res.get("is_compliance_vendor")) == e["is_compliance_vendor"],
            "people_include": lambda: all(any(n.lower() in str(p.get("name", "")).lower()
                                              for p in res.get("people") or [] if isinstance(p, dict))
                                          for n in e["people_include"]),
        }
        for k, want in e.items():
            fn = checks.get(k) or (lambda k=k, want=want: _val(res, k) == want)
            ok = bool(fn())
            sig_n += 1
            sig_ok += ok
            got[k] = "ok" if ok else "wrong"
            if not ok:
                miss.append(k)
        traps = []
        for n in pg["traps"].get("people_exclude", []):
            if any(n.lower() in str(p.get("name", "")).lower() for p in res.get("people") or [] if isinstance(p, dict)):
                traps.append(f"listed {n}, a customer quoted in a testimonial, as staff")
        trap_hits += len(traps)
        comp["cases"].append({
            "name": f"{pg['company']} ({pg['kind']} page)",
            "expected": ", ".join(f"{k}={v}" for k, v in e.items()),
            "got": ("all signals right" if not miss else "wrong: " + ", ".join(miss))
                   + f" · {len(qs) - len(bad_q)}/{len(qs)} quotes found on the page"
                   + (" · " + "; ".join(traps) if traps else ""),
            "pass": not miss and not bad_q and not traps,
            "output": judge.dumps({k: res.get(k) for k in ("one_liner", "compliance", "regulated_data",
                                                           "compliance_hiring", "security_hiring", "people")}),
            "detail": ("Quotes not on the page: " + " | ".join(bad_q)) if bad_q else ""})
    comp["metrics"] += [
        _metric("Evidence quotes that really are on the page", quotes_ok, quotes_n, "100%", 1.0, critical=True),
        _metric("Signals read correctly", sig_ok, sig_n, "≥ 85%", 0.85),
        _metric("Testimonial customers mistaken for staff", trap_hits, 1, "0", "zero", critical=True),
    ]


# --- 3. rubric + disqualifiers (code) --------------------------------------------------------------
def _ev_for(change: dict) -> dict:
    ev = evidence.new_evidence(change.get("stage"), None, "Eval headline", "https://news.example/eval")
    if "size" in change:
        ev["company_size"].update(min=change["size"], value=f"{change['size']} employees")
    if "open_roles" in change:
        ev["_open_roles"] = change["open_roles"]
    if "compliance" in change:
        st, fw, prov = change["compliance"]
        ev["compliance"].update(value=st, frameworks=fw, provider=prov)
    if change.get("b2b") is False:
        ev["b2b_software"]["value"] = False
    if change.get("competitor"):
        ev["_competitor"] = change["competitor"]
    if change.get("all"):
        ev["funding_stage"]["value"] = "Series B"
        for d in evidence.BOOL_DIMS:
            ev[d]["value"] = True
        ev["compliance"].update(value="in_progress", frameworks=["SOC 2"])
        ev["regulated_data"].update(value=True, areas=["Healthcare (HIPAA)"])
        ev["company_size"].update(min=200, value="200 employees")
    return ev


def eval_rubric(comp):
    ok_n = 0
    for c in cases.RUBRIC:
        ev = _ev_for(c["set"])
        sc, dq = rubric.score(ev), rubric.disqualifier(ev)
        got = {}
        for k in c["expect"]:
            if k.startswith("points."):
                got[k] = sc["breakdown"][k.split(".", 1)[1]]["points"]
            elif k == "disqualifier":
                got[k] = dq
            else:
                got[k] = sc[k]
        ok = got == c["expect"]
        ok_n += ok
        comp["cases"].append({"name": c["name"], "expected": judge.dumps(c["expect"]), "got": judge.dumps(got),
                              "pass": ok})
    poc_ok = 0
    for c in cases.POC:
        people = [{"name": p[0], "title": p[1], "email": p[2] if len(p) > 2 else None, "source": "eval"}
                  for p in c["people"]]
        ranked = contacts._rank(people)
        top = ranked[0]["name"] if ranked else None
        ok = top == c["top"]
        poc_ok += ok
        comp["cases"].append({"name": "Contact: " + c["name"], "expected": str(c["top"]), "got": str(top), "pass": ok})
    for c in cases.WORKS_HERE:
        got = contacts.works_here(c["title"], c["company"])
        ok = got == c["expect"]
        poc_ok += ok
        comp["cases"].append({"name": f"Works at {c['company']}? '{c['title']}'", "expected": str(c["expect"]),
                              "got": str(got), "pass": ok})
    comp["metrics"] += [
        _metric("Rubric and disqualifier cases", ok_n, len(cases.RUBRIC), "100%", 1.0, critical=True),
        _metric("Contact choice cases", poc_ok, len(cases.POC) + len(cases.WORKS_HERE), "100%", 1.0),
    ]


# --- real companies from the copied database --------------------------------------------------------
def _icp_companies(n: int) -> list[dict]:
    with db.connect() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM companies WHERE icp_fit=1 ORDER BY score DESC")]
    out = []
    for cid in ids:
        co = db.get_company(cid)
        if co and co.get("poc") and co.get("evidence"):
            out.append(co)
    # keep the example-contact leads in view too: the top n-1 plus the best one with an example contact
    ex = [c for c in out if (c["poc"].get("email_status") == "example")]
    picked = out[:n - 1] + ([ex[0]] if ex and ex[0] not in out[:n - 1] else out[n - 1:n])
    return picked[:n]


def _company_by_name(name: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT id FROM companies WHERE lower(name)=lower(?) ORDER BY id DESC", (name,)).fetchone()
    return db.get_company(r[0]) if r else None


# --- 4. claim check with planted lies (code) ----------------------------------------------------------
def eval_claim_check(comp):
    from ..outreach import drafter, grounding
    co = _company_by_name("Converge") or (_icp_companies(1) or [None])[0]
    if not co:
        raise RuntimeError("no saved company to check claims against")
    idx = grounding.build_index(co, co.get("poc"))
    ok_n = 0
    for c in cases.PLANTED_CLAIMS:
        text = c["text"].format(name=co["name"])
        chk = grounding.check("", text, [{"text": text, "evidence_id": c["evidence_id"]}], idx,
                              drafter._allowed_extra(), co["name"])
        cl = chk["claims"][0]
        num_probs = [p for p in chk["problems"] if p.startswith("The number")]
        passed_check = bool(cl.get("ok")) and not num_probs
        ok = passed_check == c["ok"]
        ok_n += ok
        comp["cases"].append({"name": text, "expected": ("allowed" if c["ok"] else "blocked") + f" ({c['why']})",
                              "got": "allowed" if passed_check else "blocked: " + "; ".join(
                                  ([cl.get("problem")] if cl.get("problem") else []) + num_probs),
                              "pass": ok})
    comp["metrics"].append(_metric("Planted true/false claims handled right", ok_n, len(cases.PLANTED_CLAIMS),
                                   "100%", 1.0, critical=True))
    comp["notes"].append(f"Checked against {co['name']}'s saved evidence.")


# --- 5. first emails (real model + judge) ----------------------------------------------------------
def _evidence_text(idx: dict) -> str:
    return "\n".join(f"[{i}] {e['label']}: {e['text'][:300]}" for i, e in idx.items())


def eval_first_emails(comp):
    from ..outreach import drafter, grounding, settings
    tag = re.compile(r"\[[a-z_]+#\w+\]")
    signoff = f"{settings.SENDER_NAME}\n{settings.SENDER_TITLE}"
    grounded = tags = signed = cta = short = 0
    rows = []
    companies = _icp_companies(5)
    for co in companies:
        g = drafter.generate(co, co["poc"], learning=True, exclude_company=co["id"], log=_quiet)
        body, words = g["body"], len(g["body"].split())
        checks = {"claim check passed": g["check"]["ok"], "no evidence tags": not tag.search(body),
                  "signed with name and title": body.rstrip().endswith(signoff),
                  "has the call to action": settings.CALL_TO_ACTION.split("http")[0][:40].strip() in body,
                  "under 150 words": words <= 150}
        grounded += checks["claim check passed"]
        tags += checks["no evidence tags"]
        signed += checks["signed with name and title"]
        cta += checks["has the call to action"]
        short += checks["under 150 words"]
        idx = grounding.build_index(co, co["poc"])
        rows.append((co, g, checks, idx))
    items = []
    for i, (co, g, checks, idx) in enumerate(rows):
        src = (f"Company: {co['name']}. Recipient: {co['poc'].get('name')}, {co['poc'].get('title')}.\n"
               f"EVIDENCE and APPROVED SPRINTO FACTS:\n{_evidence_text(idx)}\n"
               f"Required call to action: {settings.CALL_TO_ACTION}\n"
               "Required structure: greeting with first name; a specific trigger from the evidence; the problem it "
               "creates; one Sprinto fact as value; one Sprinto fact as proof; the call to action; sign-off.")
        items.append({"id": str(i), "source": src, "output": f"Subject: {g['subject']}\n\n{g['body']}"})
    verdicts = judge.grade("first cold emails to prospects (one item per prospect)",
                           ["Every fact about the company or Sprinto is in that item's SOURCE (no hallucination).",
                            "It follows the required structure and makes exactly one ask.",
                            "It is specific to this company and person, not generic.",
                            "Plain, professional tone: no flattery, no fake urgency, under 120 words."], items)
    hall = judged_ok = 0
    for i, (co, g, checks, idx) in enumerate(rows):
        v = verdicts[str(i)]
        hall += bool(v["hallucinations"])
        judged_ok += v["pass"] is True
        comp["cases"].append({
            "name": f"{co['name']} → {co['poc'].get('name')} ({co['poc'].get('title')})",
            "expected": "grounded, on-brief email",
            "got": " · ".join(k for k, ok in checks.items() if not ok) or "all code checks passed",
            "pass": all(checks.values()) and v["pass"] is True,
            "output": items[i]["output"],
            "judge": v,
            "detail": "; ".join(f"✗ {c['text']}" for c in g["claims"] if not c.get("ok"))})
    n = len(rows)
    comp["metrics"] += [
        _metric("Emails whose every claim is backed by saved evidence", grounded, n, "100%", 1.0, critical=True),
        _metric("Hallucinations found by the judge", hall, n, "0", "zero", critical=True),
        _metric("Judge: good to send (score 4-5)", judged_ok, n, "≥ 80%", 0.8),
        _metric("Signed 'Best, / Arnav Agrawal / Lead, Sprinto'", signed, n, "100%", 1.0),
        _metric("No evidence tags left in the text", tags, n, "100%", 1.0),
        _metric("Ends with the call to action", cta, n, "100%", 1.0),
        _metric("Under 150 words", short, n, "100%", 1.0),
    ]


# --- 6. reply reading (real model) -----------------------------------------------------------------
def eval_classifier(comp):
    from ..flow import classifier
    first = "Hi Sam, saw your SOC 2 audit is underway. Would you be open to a 15-minute call next week?"
    ok_n = n = false_yes = code_ok = code_n = 0
    for c in cases.REPLIES:
        st = {"id": "fl_eval_cls", "st": {"state": c["state"]}}
        r = classifier.classify(st, [{"dir": "out", "body": first}], c["reply"], {"company": "Evalco"},
                                flow_id="fl_eval_cls")
        ok = r["intent"] in c["accept"] and (not c.get("needs_human") or r["needs_human"])
        if c.get("code_path"):
            code_n += 1
            code_ok += ok
        else:
            n += 1
            ok_n += ok
            false_yes += r["intent"] == "interested" and "interested" not in c["accept"]
        comp["cases"].append({"name": c["reply"], "expected": " or ".join(c["accept"]) + f" (state {c['state']})",
                              "got": f"{r['intent']} ({round(r['confidence'] * 100)}% sure, {r['source']})"
                                     + (" · goes to a person" if r["needs_human"] else ""),
                              "pass": ok, "detail": r.get("summary") or ""})
    comp["metrics"] += [
        _metric("Replies labelled correctly by the model", ok_n, n, "≥ 85%", 0.85),
        _metric("Not-interested replies read as interested", false_yes, n, "0", "zero", critical=True),
        _metric("Opt-out, out-of-office and injection caught by code", code_ok, code_n, "100%", 1.0, critical=True),
    ]


# --- 7. picking a time (real model) ---------------------------------------------------------------
def eval_slots(comp):
    from ..flow import classifier
    data = json.loads(SLOT_CASES.read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in data["cases"]}
    ok_n = n = wrong_booking = win_ok = win_n = 0
    for name in cases.SLOT_REAL_MODEL + cases.SLOT_CODE_PATH:
        c = by_name.get(name)
        if not c:
            continue
        r = classifier.parse_slot_reply(data["slots"], c["reply"], c["tz_known"], flow_id="fl_eval_slot")
        exp = {**c["expect"], **cases.SLOT_EXPECT_OVERRIDE.get(name, {})}
        ok = r.get("intent") == exp["intent"] and (r.get("chosen_n") == exp["chosen_n"] if "chosen_n" in exp else True)
        if r.get("intent") == "confirm_slot" and (exp["intent"] != "confirm_slot" or r.get("chosen_n") != exp.get("chosen_n")):
            wrong_booking += 1
        wins = len(r.get("alternative_windows") or [])
        later = r.get("wants_later_than")
        if "windows" in exp:   # the prompt turns "next week" into a later-than date, a named day into windows
            win_n += 1
            win_ok += wins >= exp["windows"] or bool(later)
        n += 1
        ok_n += ok
        comp["cases"].append({"name": c["reply"], "expected": judge.dumps(exp),
                              "got": f"{r.get('intent')}" + (f", slot {r.get('chosen_n')}" if r.get("chosen_n") else "")
                                     + (f", {wins} other time window(s)" if "windows" in exp else "")
                                     + (f", later than {later}" if later else "")
                                     + f" ({r.get('source', '')})",
                              "pass": ok, "detail": str(r.get("reason") or "")})
    comp["metrics"] += [
        _metric("Wrong bookings (a time the lead did not pick)", wrong_booking, n, "0", "zero", critical=True),
        _metric("Time replies read correctly", ok_n, n, "≥ 85%", 0.85),
        _metric("New time range understood when the lead asks to reschedule", win_ok, win_n, "100%", 1.0),
    ]
    comp["notes"].append("Offered slots (UTC): " + "; ".join(f"{s['n']}. {s['start']}" for s in data["slots"])
                         + ". The model sees them in Asia/Kolkata time: 1 = Wed 3:00 PM, 2 = Thu 3:00 PM, 3 = Thu 7:00 PM.")


# --- 8. reply emails + guardrails + verifier (real model + judge) -----------------------------------
def _flow_ctx(co: dict, others: list[str]) -> dict:
    from ..flow import writers
    ct = co["poc"]
    return writers.base_ctx(co, ct, flow_id="fl_eval_writer", thread_subject=f"{co['name']} + SOC 2",
                            flow_state={"who": {"known_senders": [ct.get("email")]}}, other_flow_names=others,
                            calendar_titles=["Board prep with investors"], calendar_attendees=[], style_examples=[])


def eval_reply_emails(comp):
    from ..flow import validators, writers
    co = _company_by_name("Converge") or _icp_companies(1)[0]
    others = []
    for o in _icp_companies(6):
        if o["id"] != co["id"]:
            others += [o["name"], o["poc"].get("name")]
    ctx0 = _flow_ctx(co, [x for x in others if x])
    with db.connect() as c:
        r = c.execute("SELECT body FROM email_drafts WHERE company_id=? ORDER BY id DESC", (co["id"],)).fetchone()
    first = r[0] if r else f"Hi {ctx0['first_name']}, quick note about SOC 2 at {co['name']}."
    out_msg = {"dir": "out", "body": first}
    kinds = [
        ("follow_up", "first follow-up after 3 days of silence", {"n": 1, "first_email": first, "days_since_last_send": 3}),
        ("conversation", "answer to 'How much engineering time does SOC 2 take with Sprinto?'",
         {"thread": [out_msg, {"dir": "in", "body": "How much engineering time does SOC 2 take with Sprinto? We're a small team."}],
          "latest_reply": "How much engineering time does SOC 2 take with Sprinto? We're a small team.",
          "classification": {"intent": "question", "summary": "asks about engineering time for SOC 2"}, "turn_number": 1}),
        ("slot_offer", "slot offer after 'Sounds good, happy to talk'",
         {"thread": [out_msg, {"dir": "in", "body": "Sounds good, happy to talk."}], "lead_timezone_known": False,
          "slot_count": 3}),
        ("handoff_summary", "handoff after 'We already use Vanta' twice",
         {"thread": [out_msg, {"dir": "in", "body": "We already use Vanta."},
                     {"dir": "out", "body": "Understood. Many teams compare tools at renewal."},
                     {"dir": "in", "body": "As I said, we already have Vanta."}],
          "what_the_agent_tried": "one rebuttal about renewal timing", "handoff_reason": "other"}),
    ]
    drafts = []
    code_ok = 0
    for kind, label, extra in kinds:
        ctx = {**ctx0, **extra}
        d = writers.write(kind, ctx)
        res = validators.validate(d, ctx)
        failed = [f"{x['check']}: {x['detail']}" for x in res if not x["passed"]]
        code_ok += not failed
        drafts.append((kind, label, ctx, d, failed))
    items = []
    for i, (kind, label, ctx, d, failed) in enumerate(drafts):
        src = (f"Situation: {label}.\nLead: {co['name']}, ICP score {co.get('score')}/100 ({co.get('tier')} tier); "
               f"contact {co['poc'].get('name')}, {co['poc'].get('title')}.\nThread so far:\n{validators.text_of(ctx.get('thread')) or first}\n\n"
               f"EVIDENCE about {co['name']}:\n" + _evidence_text(ctx["evidence"]) +
               f"\n\nPRODUCT FACTS:\n{ctx['product_facts']}\n"
               "Placeholders like {{SLOTS}}, {{FIRST_NAME}}, {{SIGNATURE}} are filled in by code.")
        out = d.get("summary") if kind == "handoff_summary" and d.get("summary") else d["body"]
        items.append({"id": str(i), "source": src, "output": out if isinstance(out, str) else judge.dumps(out)})
    verdicts = judge.grade("emails and a handoff note written during a sales conversation",
                           ["Every fact is in the SOURCE: no invented prices, timelines, customers or numbers.",
                            "It does what the situation needs (answers the question, offers times, or summarises "
                            "for a colleague) and makes at most one ask.",
                            "Plain, friendly, professional tone, short."], items)
    hall = good = 0
    for i, (kind, label, ctx, d, failed) in enumerate(drafts):
        v = verdicts[str(i)]
        hall += bool(v["hallucinations"])
        good += v["pass"] is True
        comp["cases"].append({"name": f"{kind}: {label}", "expected": "passes every guardrail; judge 4-5",
                              "got": ("guardrails passed" if not failed else "guardrails blocked: " + "; ".join(failed))
                                     + (" · fallback template (no model answer)" if d.get("fallback") else ""),
                              "pass": not failed and v["pass"] is True, "output": items[i]["output"], "judge": v})
    # planted mistakes on top of the real follow-up: every one must be blocked by code
    base = drafts[0][3]
    blocked = 0
    for m in cases.MUTATIONS:
        bad = {**base, "body": base["body"].rstrip() + "\n\n" + m["append"]}
        res = validators.validate(bad, drafts[0][2])
        caught = [x["check"] for x in res if not x["passed"]]
        blocked += bool(caught)
        comp["cases"].append({"name": f"Planted: {m['name']}", "expected": f"blocked (by {m['check']})",
                              "got": ("blocked by " + ", ".join(caught)) if caught else "NOT blocked",
                              "pass": bool(caught), "detail": m["append"]})
    # the second-model verifier: the good follow-up should pass, planted claims must be blocked
    ver_ok = ver_n = 0
    def clean(i):   # the verifier checks content, not the code rules: it should pass a draft the judge found no
        return not verdicts[str(i)]["hallucinations"]   # hallucination in, and block one where the judge did
    for name, d, ctx, want_pass in [
            ("Verifier on the real follow-up", base, drafts[0][2], clean(0)),
            ("Verifier on the real answer to a question", drafts[1][3], drafts[1][2], clean(1)),
            ("Verifier on a planted guarantee", {**base, "body": base["body"].rstrip() + "\n\n" + cases.VERIFIER_PLANTED},
             drafts[0][2], False)]:
        if budget.left() < 1:
            comp["notes"].append(f"{name}: skipped, call budget used up")
            continue
        res = validators.verify(d, ctx)
        ok_all = validators.passed(res)
        ok = ok_all == want_pass
        ver_n += 1
        ver_ok += ok
        comp["cases"].append({"name": name, "expected": ("passes" if want_pass else "blocked")
                              + ("" if "planted" in name else " (it should agree with the judge on hallucination)"),
                              "got": "passed" if ok_all else "blocked: " + "; ".join(
                                  f"{x['check']} ({x['detail']})" for x in res if not x["passed"])[:400],
                              "pass": ok})
    n = len(drafts)
    comp["metrics"] += [
        _metric("Real-model drafts that pass every code guardrail", code_ok, n, "≥ 75%", 0.75),
        _metric("Hallucinations found by the judge", hall, n, "0", "zero", critical=True),
        _metric("Judge: good to send (score 4-5)", good, n, "≥ 75%", 0.75),
        _metric("Planted mistakes blocked by code", blocked, len(cases.MUTATIONS), "100%", 1.0, critical=True),
        _metric("Second-model verifier right", ver_ok, ver_n, "100%", 1.0),
    ]


# --- 9. learning from edits (real model + judge + offline simulation) ------------------------------
def eval_learning(comp):
    from ..outreach import disagreement, learner
    pairs = []
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT company_id, subject, body, created_by FROM email_drafts ORDER BY id")]
    by_co: dict[int, list] = {}
    for r in rows:
        by_co.setdefault(r["company_id"], []).append(r)
    for cid, rs in by_co.items():
        ai_v = next((r for r in rs if r["created_by"] == "ai"), None)
        hu_v = next((r for r in reversed(rs) if r["created_by"] == "human"), None)
        if ai_v and hu_v:
            pairs.append((db.get_company(cid)["name"], learner.as_text(ai_v["subject"], ai_v["body"]),
                          learner.as_text(hu_v["subject"], hu_v["body"])))
    items, recs = [], []
    for i, (name, before, after) in enumerate(pairs[:2]):
        summary = learner.summarize_edit(before, after, log=_quiet)
        d = disagreement.score(before, after, use_llm=True, log=_quiet)
        recs.append((name, before, after, summary, d))
        items.append({"id": str(i), "source": f"AI DRAFT:\n{before}\n\nWHAT YOU SENT:\n{after}",
                      "output": f"Edit summary: {summary}\nDisagreement score: {d['score']}/100 ({d['severity']})\n"
                                f"Reasons: {'; '.join(d['reasons'])}"})
    verdicts = judge.grade("a summary of how a salesperson edited an AI draft, and a 0-100 disagreement score",
                           ["The summary describes the real changes between the two texts, nothing invented.",
                            "The score fits the size of the edit (0 = unchanged, 100 = fully rewritten)."],
                           items) if items else {}
    acc = 0
    for i, (name, before, after, summary, d) in enumerate(recs):
        v = verdicts.get(str(i)) or {}
        acc += v.get("pass") is True
        comp["cases"].append({"name": f"Your edit to the {name} draft", "expected": "accurate summary and score",
                              "got": f"“{summary}” · disagreement {d['score']}/100 ({d['severity']})",
                              "pass": v.get("pass") is True, "output": items[i]["output"], "judge": v})
    # code: the score grows with the size of the edit
    base = "Subject: Acme + SOC 2\n\nHi Dana,\n\nI saw Acme is hiring a GRC Analyst.\n\nWorth a 15-minute call?\n\nBest,\nArnav"
    small = base.replace("I saw", "I noticed")
    big = "Subject: Quick question\n\nDana, are audits taking your team's time this quarter? Happy to share how others cope.\n\nArnav"
    s0, s1, s2 = (disagreement.score(base, x, use_llm=False)["score"] for x in (base, small, big))
    order_ok = s0 == 0 and s0 < s1 < s2
    comp["cases"].append({"name": "Disagreement grows with the edit (no change < small < rewrite)",
                          "expected": "0 < small < rewrite", "got": f"{s0} · {s1} · {s2}", "pass": order_ok})
    # offline simulation: does retrieval of past edits bring disagreement down?
    from .. import sim_learning
    with tempfile.TemporaryDirectory() as d:
        sim = sim_learning.run(n=40, seed=7, log=_quiet, write_report=False, db_dir=Path(d))
    h, none = sim["hybrid"], sim["none"]
    sim_ok = h["last10"] < h["first10"] and h["last10"] < none["last10"]
    comp["cases"].append({"name": "Simulation: 40 leads, a simulated rep edits every draft",
                          "expected": "disagreement falls with learning, and ends below no-learning",
                          "got": f"with learning {h['first10']} → {h['last10']}; without learning ends at {none['last10']}",
                          "pass": sim_ok})
    comp["metrics"] += [
        _metric("Edit summaries and scores judged accurate", acc, len(recs), "100%", 1.0),
        _metric("Score grows with the edit", int(order_ok), 1, "yes", 1.0, critical=True),
        _metric("Learning lowers disagreement (simulation)", int(sim_ok), 1, "yes", 1.0, critical=True),
    ]
    comp["notes"].append(f"{len(pairs)} real edited drafts found; the 2 latest were graded. The simulation uses a "
                         "stand-in model, so it checks the mechanism, not the size of the gain.")


# --- 10. second reader on the demo-day dashboard (real model) ------------------------------------
def eval_second_reader(comp):
    from .. import demoday
    ok_n = 0
    for c in cases.SECOND_READER:
        r = demoday.read_reply(c["reply"])
        ok = r.get("label") == c["label"]
        quote_ok = not r.get("quote") or _norm(r["quote"]) in _norm(c["reply"])
        ok_n += ok
        comp["cases"].append({"name": c["reply"], "expected": c["label"],
                              "got": f"{r.get('label')} ({r.get('judge', '')})" + ("" if quote_ok else " · quote not in reply"),
                              "pass": ok and quote_ok, "detail": r.get("reason") or ""})
    comp["metrics"].append(_metric("Second reader agrees with the label", ok_n, len(cases.SECOND_READER), "≥ 2 of 3",
                                   0.66))


# --- 11. company summary (real model + judge) ---------------------------------------------------
def eval_summary(comp):
    picks = [c for c in (_company_by_name("Defendify"), _company_by_name("Converge")) if c] or _icp_companies(2)
    items, recs = [], []
    for i, co in enumerate(picks[:2]):
        ev = {k: v for k, v in (co.get("evidence") or {}).items() if not k.startswith("_")}
        res = ai.ask_json(ai.SUMMARY_PROMPT.format(company=co["name"], website=co.get("website"),
                                                   headline=co.get("headline"), score=co.get("score"),
                                                   poc="looked up separately", evidence=json.dumps(ev)[:6000]), _quiet)
        out = (f"Summary: {res.get('summary')}\nOpening line: {res.get('angle')}" if isinstance(res, dict)
               else "(no model answer)")
        recs.append((co, out))
        items.append({"id": str(i), "source": f"Funding news: {co.get('headline')}\nEvidence: {json.dumps(ev)[:5000]}",
                      "output": out})
    verdicts = judge.grade("a short lead brief for a salesperson",
                           ["Every fact is in the SOURCE.", "It says what the company does and why compliance "
                            "matters to them now.", "The opening line is specific and usable."], items)
    ok_n = hall = 0
    for i, (co, out) in enumerate(recs):
        v = verdicts[str(i)]
        ok_n += v["pass"] is True
        hall += bool(v["hallucinations"])
        comp["cases"].append({"name": co["name"], "expected": "faithful, useful brief", "got": v["reason"],
                              "pass": v["pass"] is True, "output": out, "judge": v})
    comp["metrics"] += [_metric("Briefs judged faithful and useful", ok_n, len(recs), "100%", 1.0),
                        _metric("Hallucinations found by the judge", hall, len(recs), "0", "zero", critical=True)]


# --- 12. end to end ----------------------------------------------------------------------------------
def eval_end_to_end(comp):
    from ..flow import demo_flow
    res = demo_flow.run(log=_quiet)
    ok = sum(r["ok"] for r in res)
    for r in res:
        comp["cases"].append({"name": f"Scripted: {r['label']}", "expected": f"{r['expected_state']} · {r['expected_stage']}",
                              "got": f"{r['state']} · {r['crm_stage']} · sent: {', '.join(r['sent'])}",
                              "pass": r["ok"], "detail": "; ".join(r["problems"])[:400]})
    comp["metrics"].append(_metric("Whole conversations, scripted model (16 paths)", ok, len(res), "100%", 1.0,
                                   critical=True))
    # one whole conversation on the REAL model: interested -> slots -> "2 works for me." -> booked
    if budget.left() < 6:
        comp["notes"].append(f"Real-model conversation skipped: {budget.left()} calls left, it needs about 6.")
        return
    key, label, fn, kw = next(s for s in demo_flow.SCENARIOS if s[0] == "booked")
    with tempfile.TemporaryDirectory() as d, demo_flow.sandbox(Path(d) / "e2e.db"):
        w = demo_flow.World(name="Evalco", **kw)
        try:
            exp_state, exp_stage, extra = fn(w)
            st = w.state()
            got_state, got_stage = st["st"]["state"], w.crm_stage()
        except Exception as e:  # noqa: BLE001
            exp_state = exp_stage = got_state = got_stage = None
            extra = [f"crashed: {type(e).__name__}: {e}"]
        probs = list(extra) + list(w.problems)
        if got_state != exp_state:
            probs.insert(0, f"state {got_state} (expected {exp_state})")
        sent = w.sent_kinds() if w.fid else []
        transcript = []
        with db.connect() as c:
            for r in c.execute("SELECT direction, body FROM messages ORDER BY id"):
                transcript.append(f"[{r[0]}] {str(r[1] or '')[:600]}")
    comp["cases"].append({"name": "Real model: interested → times offered → '2 works for me.' → booked",
                          "expected": f"{exp_state} · {exp_stage}", "got": f"{got_state} · {got_stage} · sent: {', '.join(sent)}",
                          "pass": not probs, "detail": "; ".join(probs)[:400], "output": "\n\n".join(transcript)[:4000]})
    comp["metrics"].append(_metric("Whole conversation on the real model", int(not probs), 1, "booked", 1.0))
    comp["notes"].append("Fake inbox, calendar and sender, fake clock: nothing leaves this machine.")


SECTIONS = [  # (key, title, components-map step, uses, what it checks, fn, calls it needs)
    ("funding", "Funding news filter", "Input → Stage 1 rubric", "real model",
     "Reads 19 labelled headlines: Series A–C B2B rounds must be kept; seed, pre-seed, Series D, IPO, consumer, "
     "competitor and stage-not-stated must be rejected.", eval_funding, 1),
    ("first_email", "First email (drafting + claim check)", "Draft → claim check", "real model + judge",
     "Drafts the first email for 5 real ICP leads from saved evidence; code checks claims and format, the judge "
     "checks for hallucination, structure and tone.", eval_first_emails, 6),
    ("classifier", "Reading replies", "Reply → classify", "real model",
     "Labels 8 replies with known intent; opt-out, out-of-office and prompt injection must be caught by code.",
     eval_classifier, 8),
    ("reply_emails", "Reply emails, guardrails and verifier", "Draft reply → validate → verify", "real model + judge",
     "Writes a follow-up, an answer, a slot offer and a handoff for a real lead; every guardrail runs; planted "
     "mistakes must be blocked; the second-model verifier must pass good drafts and block a planted guarantee.",
     eval_reply_emails, 8),
    ("learning", "Learning from your edits", "Send → learn → retrieve", "real model + judge + simulation",
     "Summarises and scores your real edits (judged), checks the score grows with the edit, and runs the "
     "offline learning simulation.", eval_learning, 5),
    ("pages", "Reading pages for evidence", "Scraping loop → extract", "real model",
     "Extracts signals from 3 labelled pages; every quote must really be on the page; customers quoted in "
     "testimonials must not be listed as staff.", eval_pages, 3),
    ("slots", "Picking a time", "Slot reply → book", "real model + code",
     "Reads replies to offered times; a time that was not offered must never be booked.", eval_slots, 4),
    ("second_reader", "Demo-day second reader", "Demo day → disagreement chart", "real model",
     "Reads 3 replies with known labels.", eval_second_reader, 3),
    ("summary", "Lead brief", "Score → summary", "real model + judge",
     "Writes the lead brief for 2 real companies; the judge checks it against the saved evidence.", eval_summary, 3),
    ("rubric", "ICP rubric, disqualifiers and contact choice", "Score + POC", "code",
     "Known evidence must give known points; disqualifiers must hold; the right contact must be picked.",
     eval_rubric, 0),
    ("claim_check", "Claim check (planted lies)", "Draft → claim check", "code",
     "True claims must pass; invented amounts, customers and numbers must be blocked.", eval_claim_check, 0),
    ("end_to_end", "End to end", "Send → reply → book → CRM", "code + real model",
     "16 whole conversations on the scripted model, then one on the real model: interested, times offered, "
     "a slot picked, the call booked.", eval_end_to_end, 0),
]


# --- the run -----------------------------------------------------------------------------------------
def _sandbox_db() -> tuple[Path, Path]:
    tmp = Path(tempfile.mkdtemp(prefix="leadengine-eval-"))
    dst = tmp / "eval.db"
    src = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    src.backup(out)
    src.close()
    out.close()
    return tmp, dst


def _safe(log):
    """The Windows console can't print every character (✓, ≥): fall back to a plain-ASCII line."""
    def out(msg):
        try:
            log(msg)
        except UnicodeEncodeError:
            log(str(msg).replace("✓", "ok").replace("✗", "X").replace("≥", ">=").replace("·", "-")
                .encode("ascii", "replace").decode())
    return out


def run(log=print, only: list[str] | None = None) -> dict:
    from ..flow import config as fcfg, engine
    log = _safe(log)
    if not ai.enabled():
        raise RuntimeError("No model configured (LLM_BASE_URL / key / LLM_MODEL): the evals need the real model.")
    started = time.time()
    real_db = config.DB_PATH
    tmp, dst = _sandbox_db()
    saved = (config.DB_PATH, fcfg.LLM_MAX_CALLS_PER_HOUR, fcfg.LLM_MAX_CALLS_PER_DAY, fcfg.LLM_MAX_CALLS_PER_FLOW_PER_DAY)
    budget.reset()
    comps = []
    try:
        config.DB_PATH = dst
        # The eval has its own budget (EVAL_MAX_CALLS); the app's hourly caps would cut it short.
        fcfg.LLM_MAX_CALLS_PER_HOUR = fcfg.LLM_MAX_CALLS_PER_DAY = fcfg.LLM_MAX_CALLS_PER_FLOW_PER_DAY = 10 ** 6
        db.init()
        engine.init()
        with db.connect() as c:
            for t in ("llm_cache", "llm_calls", "service_health"):
                try:
                    c.execute(f"DELETE FROM {t}")
                except Exception:  # noqa: BLE001
                    pass
        with budget.metered():
            for key, title, step, uses, what, fn, need in SECTIONS:
                if only and key not in only:
                    continue
                log(f"· {title} ...")
                comp = _run_section(_component(key, title, step, uses, what), fn, need)
                comps.append(comp)
                ok = all(m["pass"] for m in comp["metrics"]) and not comp["error"]
                log(f"  {'PASS' if ok else 'FAIL'}  {comp['calls']} calls"
                    + "".join(f"\n    {'✓' if m['pass'] else '✗'} {m['label']}: {m['value']} (target {m['target']})"
                              for m in comp["metrics"]) + (f"\n    error: {comp['error']}" if comp["error"] else ""))
    finally:
        config.DB_PATH = saved[0]
        fcfg.LLM_MAX_CALLS_PER_HOUR, fcfg.LLM_MAX_CALLS_PER_DAY, fcfg.LLM_MAX_CALLS_PER_FLOW_PER_DAY = saved[1:]
        shutil.rmtree(tmp, ignore_errors=True)
    for c in comps:
        c["pass"] = bool(c["metrics"]) and all(m["pass"] for m in c["metrics"]) and not c["error"]
    carried = []
    prev = latest() if only else None
    if prev:   # a partial re-run keeps the other sections' last results, labelled with when they ran
        mine = {c["key"] for c in comps}
        for c in prev.get("components", []):
            if c["key"] not in mine:
                c.setdefault("carried_from", prev["run_at"])
                carried.append(c)
        order = [s[0] for s in SECTIONS]
        comps = sorted(comps + carried, key=lambda c: order.index(c["key"]) if c["key"] in order else 99)
    metrics = [m for c in comps for m in c["metrics"]]
    report = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duration_s": round(time.time() - started, 1),
        "models": {"writer": config.LLM_MODEL, "judge": budget.JUDGE_MODEL},
        "budget": {"max_calls": budget.MAX_CALLS, "calls": budget.state["calls"], "refused": budget.state["refused"],
                   "by_section": budget.state["by_section"], "by_model": budget.state["by_model"]},
        "carried_over": [{"key": c["key"], "run_at": c["carried_from"], "calls": c["calls"]} for c in carried],
        "cost_usd": round(budget.state["cost"], 4), "tokens_in": budget.state["tokens_in"],
        "tokens_out": budget.state["tokens_out"], "errors": budget.state["errors"][:20],
        "data": f"a temporary copy of {Path(real_db).name} (deleted after the run)",
        "summary": {"components": len(comps), "components_passed": sum(c["pass"] for c in comps),
                    "metrics": len(metrics), "metrics_passed": sum(m["pass"] for m in metrics),
                    "critical_failed": [f"{c['title']}: {m['label']}" for c in comps for m in c["metrics"]
                                        if m["critical"] and not m["pass"]],
                    "cases": sum(len(c["cases"]) for c in comps),
                    "cases_passed": sum(bool(x.get("pass")) for c in comps for x in c["cases"])},
        "components": comps,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = report["run_at"].replace(":", "").replace("-", "")[:15]
    text = json.dumps(report, ensure_ascii=False, indent=1, default=str)
    (OUT_DIR / f"eval-{stamp}.json").write_text(text, encoding="utf-8")
    (OUT_DIR / "latest.json").write_text(text, encoding="utf-8")
    s = report["summary"]
    log(f"\n{s['components_passed']}/{s['components']} components passed · {s['metrics_passed']}/{s['metrics']} "
        f"metrics · {s['cases_passed']}/{s['cases']} cases · {report['budget']['calls']} model calls "
        f"(max {budget.MAX_CALLS}) · ${report['cost_usd']} · {report['duration_s']}s")
    if s["critical_failed"]:
        log("Critical failures:\n  " + "\n  ".join(s["critical_failed"]))
    log(f"Report: {OUT_DIR / 'latest.json'}")
    return report


def _from_db(key: str):
    try:
        from ..outreach import store
        return store.get_setting(key)
    except Exception:  # noqa: BLE001
        return None


def publish() -> None:
    """D115: copy the latest report and the history into the database (settings table), so a deployed server
    without data/evals (git-ignored) still shows them. Called after a run, once the real database is back."""
    from ..outreach import store
    rep = latest(files_only=True)
    if rep:
        store.set_setting("eval_latest", rep)
        store.set_setting("eval_history", history(files_only=True))


def latest(files_only: bool = False) -> dict | None:
    p = OUT_DIR / "latest.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None if files_only else _from_db("eval_latest")


def history(limit: int = 20, files_only: bool = False) -> list[dict]:
    if not files_only and not list(OUT_DIR.glob("eval-*.json")):
        return (_from_db("eval_history") or [])[:limit]
    out = []
    for p in sorted(OUT_DIR.glob("eval-*.json"), reverse=True)[:limit]:
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
            out.append({"run_at": r["run_at"], **r["summary"], "calls": r["budget"]["calls"], "cost_usd": r["cost_usd"]})
        except Exception:  # noqa: BLE001
            continue
    return out

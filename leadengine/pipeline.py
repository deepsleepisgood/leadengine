"""The daily run: news -> Stage 1 -> shortlist -> scraping loop -> score -> POC -> database -> top 10."""
from __future__ import annotations

import json
import threading
import traceback
from datetime import datetime

from . import ai, config, contacts, costs, db, discovery, rubric, search, sources
from .fetch import domain_of
from .scraper import investigate

_run_lock = threading.Lock()


def is_running() -> bool:
    return _run_lock.locked()


def run_daily(trigger: str = "manual") -> int | None:
    """Runs the whole pipeline once. Returns the run id, or None if a run is already going."""
    from . import dataset
    db.init()
    try:
        dataset.guard_live_run()   # the dummy dataset never gets live runs (scheduler, CLI or button)
    except dataset.DummyDataError as e:
        print(e, flush=True)
        return None
    if not _run_lock.acquire(blocking=False):
        return None
    try:
        db.init()
        if _fast_run_on():
            src = _replay_source()
            if src:
                return _replay(src, trigger)
        run_id = db.start_run(trigger)

        def log(msg: str) -> None:
            line = f"{datetime.now():%H:%M:%S} {msg}"
            print(line, flush=True)
            db.append_log(run_id, line)

        stats = {"news_items": 0, "candidates": 0, "stage1_passed": 0, "shortlisted": 0, "qualified": 0,
                 "flagged": 0, "dropped": 0, "error": 0, "icp_fit": 0, "with_email": 0, "search_queries": 0,
                 "drafted": 0, "auto_sent": 0}
        try:
            costs.current_run = run_id
            _run(run_id, log, stats)
            db.finish_run(run_id, "done", stats)
        except Exception as e:
            log(f"RUN FAILED: {e}\n{traceback.format_exc()}")
            db.finish_run(run_id, "failed", stats)
        finally:
            costs.current_run = None
        return run_id
    finally:
        _run_lock.release()


# --- D126: fast run for a live demo ----------------------------------------------------------------
# FAST_RUN=yes (outreach.env): "Run now" replays the latest full run (same log, same companies, contacts and
# drafts) compressed into about FAST_RUN_SECONDS, with no new web fetches, model calls or Hunter credits. The
# log says so in its first line. FAST_RUN=no (default) runs the real pipeline.
def _fast_run_on() -> bool:
    import os
    return (os.getenv("FAST_RUN") or "no").strip().lower() in ("1", "yes", "true", "on")


def _replay_source() -> dict | None:
    for r in db.list_runs(50):
        if r.get("status") == "done" and r.get("trigger") != "replay" and (r.get("stats") or {}).get("icp_fit"):
            return db.get_run(r["id"])
    return None


def _replay(src: dict, trigger: str) -> int:
    import os
    import time
    try:
        total = float(os.getenv("FAST_RUN_SECONDS") or 60)
    except ValueError:
        total = 60.0
    run_id = db.start_run("replay")
    lines = [ln for ln in (src.get("log") or "").splitlines() if ln.strip()]

    def ts(ln):
        try:
            h, m, sec = (int(x) for x in ln[:8].split(":"))
            return h * 3600 + m * 60 + sec
        except ValueError:
            return None

    stamps = [ts(ln) for ln in lines]
    known = [t for t in stamps if t is not None]
    span = max(1, (known[-1] - known[0]) if len(known) > 1 else 1)
    scale = total / span
    prev = None
    db.append_log(run_id, f"{datetime.now():%H:%M:%S} Fast demo run: replaying today's research from run #{src['id']} "
                          f"(saved results, no new lookups)")
    for ln, t in zip(lines, stamps):
        if t is not None and prev is not None and t >= prev:
            time.sleep(min(3.0, (t - prev) * scale))
        if t is not None:
            prev = t
        body = ln[9:] if t is not None else ln
        if body.startswith(f"Run #{src['id']} "):
            body = body.replace(f"Run #{src['id']}", f"Run #{run_id}", 1)
        db.append_log(run_id, f"{datetime.now():%H:%M:%S} {body}")
    for c in db.list_candidates(src["id"]):
        db.add_candidate(run_id, c, bool(c.get("selected")), c.get("skip_reason"))
    with db.connect() as c:
        c.execute("UPDATE companies SET run_id=? WHERE run_id=?", (run_id, src["id"]))
    db.finish_run(run_id, "done", src.get("stats") or {})
    return run_id


def _run(run_id: int, log, stats: dict) -> None:
    m = config.mode_summary()
    log(f"Run #{run_id} started{' · DEMO SANDBOX (offline)' if m['demo'] else ''} · "
        f"LLM: {m['llm_model'] if m['llm'] else 'off (rules only)'} · search: {'on' if m['search'] else 'off'} · "
        f"Hunter.io: {'on' if m['hunter'] else 'off'}")
    search_start = search.queries_used

    log("Step 1 · Input: collecting funding news")
    items = sources.collect(log)
    stats["news_items"] = len(items)

    log("Step 2 · Context: Stage 1 rubric (Series A-C, B2B software/SaaS, not a competitor)")
    cands = discovery.extract_candidates(items, log)
    stats["candidates"] = len(cands)
    passed, rejected = discovery.stage1_filter(cands)
    stats["stage1_passed"] = len(passed)
    log(f"  {len(cands)} companies found in the news, {len(passed)} pass Stage 1")

    log(f"Step 3 · Processing: shortlist {config.SHORTLIST_SIZE} companies, duplicates removed")
    shortlist = passed[:config.SHORTLIST_SIZE]
    for c in shortlist:
        db.add_candidate(run_id, c, True, None)
    for c in passed[config.SHORTLIST_SIZE:]:
        db.add_candidate(run_id, c, False, f"passed Stage 1, outside today's {config.SHORTLIST_SIZE}")
    for c, reason in rejected:
        db.add_candidate(run_id, c, False, reason)
    stats["shortlisted"] = len(shortlist)
    for i, c in enumerate(shortlist, 1):
        log(f"  {i:>2}. {c['name']} · {c['stage']} · {c.get('amount') or '?'} · {c['source']}")

    log("Step 4 · Scraping loop + Stage 2 rubric, then POC lookup for ICP-fit companies")
    fits: list[tuple[int, dict]] = []
    for i, cand in enumerate(shortlist, 1):
        log(f"[{i}/{len(shortlist)}] {cand['name']}")
        try:
            row = _process(run_id, cand, log, stats)
            if row and row["icp_fit"]:
                fits.append((row["id"], row))
        except Exception as e:
            log(f"    error: {e}")
            stats["error"] += 1
            db.save_company(_base_row(run_id, cand, None) | {"status": "error", "status_reason": str(e)[:300]})

    # Today's outreach list: ICP-fit companies by score, then confidence
    fits.sort(key=lambda f: (-f[1]["score"], -f[1]["confidence"]))
    top = fits[:config.TOP_N]
    db.set_ranks(run_id, [cid for cid, _ in top])

    # Diagram: "Find contacts via Hunter.io API using role hierarchy". Only for the top N,
    # so Hunter credits are spent on companies someone will actually email.
    log(f"Step 5 · Find POC contacts for the top {len(top)} (Hunter.io + LinkedIn search + website)")
    contacts.start_run()
    for rank, (cid, f) in enumerate(top, 1):
        log(f"  #{rank} {f['name']}")
        try:
            poc = contacts.find_poc(f["name"], f["domain"], f["ev"], log)
        except Exception as e:
            log(f"    POC lookup error: {e}")
            continue
        primary = poc["primary"]
        db.save_contacts(cid, run_id, poc["contacts"])
        db.save_company({"name": f["name"], "poc_role": (primary or {}).get("role") or "not found",
                         "email_pattern": poc["pattern"], "contact_notes": poc["notes"]})
        stats["with_email"] += int(bool(primary and primary.get("email")))
    stats["search_queries"] = search.queries_used - search_start

    # Phase 2: draft an email for each of today's top leads. Never sends unless autopilot is ON.
    log("Step 6 · Draft outreach emails for today's top leads (review and send on the dashboard)")
    try:
        from . import outreach
        o = outreach.pipeline_step(run_id, log)
        stats["drafted"], stats["auto_sent"] = o["drafted"], o["auto_sent"]
    except Exception as e:   # drafting problems must not fail the discovery run
        log(f"  drafting step failed: {e}")
    log(f"Done · {stats['icp_fit']} ICP-fit ({len(top)} in today's top {config.TOP_N}), {stats['with_email']} with a POC "
        f"email · qualified {stats['qualified']}, flagged {stats['flagged']}, dropped {stats['dropped']}, "
        f"errors {stats['error']} · {stats['search_queries']} search queries")


def _base_row(run_id: int, cand: dict, website: str | None) -> dict:
    return {"name": cand["name"], "website": website, "domain": domain_of(website) if website else None,
            "run_id": run_id, "source": cand["source"], "source_url": cand["url"], "headline": cand["headline"],
            "funding_stage": cand["stage"], "funding_amount": cand.get("amount"), "one_liner": cand.get("one_liner")}


def _process(run_id: int, cand: dict, log, stats: dict) -> dict | None:
    website = discovery.resolve_website(cand, log)
    if not website:
        log("    could not find the company website · flagged for human")
        stats["flagged"] += 1
        db.save_company(_base_row(run_id, cand, None) | {
            "status": "flagged", "status_reason": "website not found; add it by hand"})
        return None

    result = investigate(cand, website, log)
    ev = result["evidence"]
    sc = rubric.score(ev)
    dq = rubric.disqualifier(ev)
    icp_fit = result["status"] in ("qualified", "flagged") and not dq and sc["score"] >= config.MIN_ICP_SCORE

    summary, angle = None, None
    if result["status"] in ("qualified", "flagged") and ai.enabled():
        res = ai.ask_json(ai.SUMMARY_PROMPT.format(
            company=cand["name"], website=website, headline=cand["headline"], score=sc["score"],
            poc="looked up separately",
            evidence=json.dumps({k: v for k, v in ev.items() if not k.startswith("_")})[:6000]), log)
        if isinstance(res, dict):
            summary, angle = res.get("summary"), res.get("angle")
    summary = summary or _fallback_summary(cand, ev)

    row = _base_row(run_id, cand, website) | {
        "status": result["status"], "status_reason": result["reason"],
        "score": sc["score"], "tier": sc["tier"], "confidence": sc["confidence"],
        "breakdown": sc["breakdown"], "reasons": sc["reasons"], "evidence": ev,
        "summary": summary, "angle": angle, "one_liner": ev.get("_one_liner") or cand.get("one_liner"),
        "icp_fit": int(icp_fit), "disqualifier": dq,
        "poc_role": None, "people": ev.get("_people", []), "pages_fetched": result["pages_fetched"],
    }
    company_id = db.save_company(row)
    for p in result["pages"]:
        db.add_page(company_id, run_id, p["url"], p["kind"], p["status_code"], p["chars"], p["note"])
    stats[result["status"]] += 1
    stats["icp_fit"] += int(icp_fit)
    if icp_fit:
        verdict = "ICP-fit"
    elif result["status"] == "error":
        verdict = result["reason"]
    else:
        verdict = "not ICP-fit: " + (dq or f"score below {config.MIN_ICP_SCORE}")
    log(f"    => {result['status'].upper()} · score {sc['score']} ({sc['tier']}) · {verdict}")
    return {"id": company_id, "icp_fit": icp_fit, "score": sc["score"], "confidence": sc["confidence"],
            "name": cand["name"], "domain": domain_of(website), "ev": ev}


def _fallback_summary(cand: dict, ev: dict) -> str:
    parts = [f"{cand['name']} raised {cand.get('amount') or 'a'} {cand.get('stage') or ''} round.".replace("  ", " ")]
    c = ev["compliance"]
    if ev["compliance_hiring"]["value"]:
        parts.append("Hiring for compliance: " + "; ".join(ev["compliance_hiring"]["roles"][:2]) + ".")
    if c["value"] == "in_progress":
        parts.append(f"Working toward {', '.join(c['frameworks']) or 'a certification'}.")
    elif c["value"] == "not_mentioned":
        parts.append("No SOC 2 / ISO 27001 claim on their site.")
    elif c["value"] == "certified":
        parts.append(f"Already claims {', '.join(c['frameworks'])}"
                     + (f" (via {c['provider']})." if c.get("provider") else "."))
    if ev["enterprise_focus"]["value"]:
        parts.append("Sells to enterprise buyers, who send security questionnaires.")
    if ev["regulated_data"]["areas"]:
        parts.append("Handles regulated data: " + ", ".join(ev["regulated_data"]["areas"]) + ".")
    return " ".join(parts)

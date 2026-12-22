"""Dashboard: FastAPI JSON API + a single HTML page."""
from __future__ import annotations

import importlib
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import config, contacts, db, pipeline, rubric, scheduler

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    db.mark_stale_runs_failed()
    stops = [scheduler.start_background()] if app.state.with_scheduler else []
    if app.state.with_flow:
        stops.append(start_flow_ticker())
    yield
    for stop in stops:
        if stop:
            stop.set()


# --- phase 4-5: the flow engine tick (replies, follow-ups, booking). Runs with every `serve` (real or
# --dummy), so replies are picked up without a button; never in the offline demo or tests. Each pass also
# checks Gmail for reply/bounce outcomes (what "Check for replies" did) unless Gmail is paused.
def _flow_engine():
    """leadengine.flow.engine, or None while it isn't built yet (skip quietly)."""
    try:
        return importlib.import_module("leadengine.flow.engine")
    except ImportError:
        return None


def _poll_minutes(engine) -> float:
    from .flow import config as fcfg
    if float(getattr(fcfg, "POLL_SECONDS", 0) or 0) > 0:   # D117: seconds-level polling for live demos
        return max(5.0, float(fcfg.POLL_SECONDS)) / 60
    fn = getattr(engine, "poll_interval_minutes", None)
    if callable(fn):
        try:
            return max(0.5, float(fn()))   # engine shortens it to POLL_MINUTES_LIVE around a booked call
        except Exception:
            pass
    return max(0.5, float(fcfg.POLL_MINUTES))


_wake = threading.Event()


def wake() -> None:
    """Run the next engine pass now (after an approval) instead of waiting for the poll interval."""
    _wake.set()


def flow_tick_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        engine = _flow_engine()
        tick = getattr(engine, "tick", None) if engine else None
        if not callable(tick):
            stop.wait(300)   # engine not installed yet: look again in 5 minutes, do nothing
            continue
        try:
            tick()
        except Exception as e:   # a failing tick must never kill the dashboard; resilience handles outages
            print(f"[flow] tick failed: {type(e).__name__}: {e}", flush=True)
        _check_outcomes()
        _wake.wait(_poll_minutes(engine) * 60)   # D118: approve() wakes it so the email goes out at once
        _wake.clear()


def _check_outcomes() -> None:
    """The Progress tab's reply/bounce check, run every pass. Goes through the gmail_read breaker, so an
    outage or expired login makes one call and then waits out the cooldown (no retry storm)."""
    try:
        from .flow import resilience
        from .outreach import sending
        from .outreach.senders import get_sender
        if get_sender().name != "gmail" or not resilience.available("gmail_read")[0]:
            return
        resilience.call("gmail_read", sending.poll_outcomes, log=lambda *_: None)
    except Exception as e:  # noqa: BLE001
        print(f"[flow] reply check skipped: {type(e).__name__}", flush=True)


class _Stop(threading.Event):
    def set(self):   # stopping also wakes the loop so it exits promptly
        super().set()
        _wake.set()


def start_flow_ticker() -> threading.Event:
    stop = _Stop()
    threading.Thread(target=flow_tick_loop, args=(stop,), daemon=True, name="flow-tick").start()
    return stop


def create_app(with_scheduler: bool = True, with_flow: bool | None = None) -> FastAPI:
    app = FastAPI(title="Sprinto Lead Engine", lifespan=lifespan)
    app.state.with_scheduler = with_scheduler
    app.state.with_flow = with_scheduler if with_flow is None else with_flow
    from .outreach.api import router as outreach_router
    app.include_router(outreach_router)
    from .flow.api import router as flow_router
    app.include_router(flow_router)
    from .demoday import router as demo_router
    app.include_router(demo_router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "dashboard.html").read_text(encoding="utf-8")

    @app.get("/api/status")
    def status():
        runs = db.list_runs(1)
        from . import dataset
        return {"running": pipeline.is_running(), "last_run": runs[0] if runs else None, "dataset": dataset.name(),
                "next_run": scheduler.next_run().isoformat() if with_scheduler else None,
                **config.mode_summary(), "hunter_account": contacts.hunter_account(),
                "shortlist_size": config.SHORTLIST_SIZE, "top_n": config.TOP_N,
                "min_icp_score": config.MIN_ICP_SCORE, "max_pages": config.MAX_PAGES_PER_COMPANY}

    @app.get("/api/rubric")
    def get_rubric():
        return {"groups": rubric.RUBRIC, "tiers": rubric.TIERS, "disqualifiers": rubric.DISQUALIFIERS,
                "poc": rubric.POC_RUBRIC_TEXT, "min_icp_score": config.MIN_ICP_SCORE,
                "stage1": "Series A–C · B2B software/SaaS · not a compliance-automation vendor · not seen before"}

    @app.get("/api/evals")
    def get_evals():
        from .evals import runner
        return {"latest": runner.latest(), "history": runner.history()}

    @app.get("/api/costs")
    def get_costs():
        from . import costs
        out = costs.summary()
        try:
            out["hunter_account"] = contacts.hunter_account()   # the /account call is free (no credit)
        except Exception:  # noqa: BLE001
            out["hunter_account"] = None
        return out

    @app.get("/api/companies")
    def companies():
        return db.list_companies()

    @app.get("/api/companies/{company_id}")
    def company(company_id: int):
        c = db.get_company(company_id)
        if not c:
            raise HTTPException(404)
        return c

    @app.get("/api/companies/{company_id}/hunter")
    def company_hunter(company_id: int):
        c = db.get_company(company_id)
        if not c:
            raise HTTPException(404)
        domain = c.get("domain") or ""
        if not domain and c.get("website"):
            from urllib.parse import urlparse
            domain = urlparse(c["website"] if "//" in c["website"] else "//" + c["website"]).netloc
        domain = domain.lower().removeprefix("www.")
        return {"domain": domain, "calls": db.hunter_cache_for(domain)}

    @app.get("/api/runs")
    def runs():
        return db.list_runs()

    @app.get("/api/runs/{run_id}")
    def run(run_id: int):
        r = db.get_run(run_id)
        if not r:
            raise HTTPException(404)
        r["candidates"] = db.list_candidates(run_id)
        return r

    @app.post("/api/runs")
    def trigger_run():
        if pipeline.is_running():
            raise HTTPException(409, "A run is already in progress")
        from . import dataset
        try:
            dataset.guard_live_run()
        except dataset.DummyDataError as e:
            raise HTTPException(400, str(e))
        if config.DEMO:
            db.reset_data()   # sandbox companies would otherwise all be 'already seen'
        def job():
            pipeline.run_daily(trigger="demo" if config.DEMO else "manual")
            if config.DEMO:   # the sandbox also replays the outreach loop (fake sender)
                from . import demo_outreach
                demo_outreach.run()
        threading.Thread(target=job, daemon=True).start()
        return {"started": True}

    return app

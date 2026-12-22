"""CLI.

  python -m leadengine demo         offline end-to-end test: sandbox run + dashboard (no keys, no internet)
  python -m leadengine run          run the real pipeline once, now
  python -m leadengine serve        dashboard at http://127.0.0.1:8000 + weekday 8 AM scheduler (REAL data: data/leads.db)
  python -m leadengine serve --dummy  dashboard on the DUMMY dataset (data/dummy.db): no live runs; replies checked automatically
  python -m leadengine schedule     scheduler only, no dashboard
  python -m leadengine pg-migrate [--replace]   copy data/leads.db into Postgres (Neon): LEADENGINE_DATABASE_URL, or .env.neon
  python -m leadengine gmail-auth   connect your Gmail mailbox for sending (one-time browser sign-in)
  python -m leadengine check-replies  ask the email provider about replies and bounces now
  python -m leadengine learn-sim    offline learning simulation on dummy companies (disagreement over time)
  python -m leadengine eval [--only KEY,KEY]   evals on the real model, judged by a second model (max 50 calls)
  python -m leadengine flow demo [--scenario NAME]   replies/follow-ups/booking lifecycle demo (temp DBs, no network)
  python -m leadengine flow tick    one engine pass now (replies, timers, sends)   [--dummy for data/dummy.db]
  python -m leadengine flow show <flow_id> | flow rebuild <flow_id> | flow health | flow digest
"""
from __future__ import annotations

import argparse
import sys

from . import config, db, pipeline, scheduler


def _serve(host: str, port: int, with_scheduler: bool, with_flow: bool = False) -> None:
    import uvicorn
    from .web import create_app
    print(f"Dashboard: http://{host}:{port}", flush=True)
    uvicorn.run(create_app(with_scheduler=with_scheduler, with_flow=with_flow), host=host, port=port, log_level="warning")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="leadengine", description="Sprinto lead discovery engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="offline end-to-end test with sample companies")
    d.add_argument("--no-serve", action="store_true", help="run the sandbox pipeline and exit")
    d.add_argument("--port", type=int, default=8000)
    sub.add_parser("run", help="run the pipeline once now")
    s = sub.add_parser("serve", help="dashboard + scheduler")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--no-schedule", action="store_true", help="dashboard only, no 8 AM runs")
    s.add_argument("--dummy", action="store_true", help="open the dummy test dataset (data/dummy.db) instead of real data")
    sub.add_parser("schedule", help="scheduler only")
    pm = sub.add_parser("pg-migrate", help="copy the real data (data/leads.db) into Postgres/Neon")
    pm.add_argument("--source", default=None, help="SQLite file to read (default data/leads.db)")
    pm.add_argument("--replace", action="store_true", help="clear the Postgres tables first")
    sub.add_parser("gmail-auth", help="connect Gmail for sending (opens a browser)")
    sub.add_parser("check-replies", help="check the email provider for replies and bounces")
    ls = sub.add_parser("learn-sim", help="offline simulation: does the disagreement score fall as emails are sent?")
    ls.add_argument("--n", type=int, default=60, help="number of dummy companies")
    ls.add_argument("--seed", type=int, default=7)
    ev = sub.add_parser("eval", help="evals for every step, real model + judge model (EVAL_MAX_CALLS, default 50)")
    ev.add_argument("--only", default="", help="comma-separated section keys, e.g. funding,first_email")
    fl = sub.add_parser("flow", help="phase 4-5 flow engine: demo, tick, show, rebuild, health, digest")
    fsub = fl.add_subparsers(dest="flow_cmd", required=True)
    fd = fsub.add_parser("demo", help="lifecycle scenarios in temp databases (fake clock, inbox, calendar, sender)")
    fd.add_argument("--scenario", default=None, help="run one scenario by name")
    for name, hlp in (("tick", "run one engine pass now"), ("health", "service health and LLM budget left"),
                      ("digest", "today's digest: sent, held, escalated")):
        x = fsub.add_parser(name, help=hlp)
        x.add_argument("--dummy", action="store_true", help="use data/dummy.db")
    for name in ("show", "rebuild"):
        x = fsub.add_parser(name, help=f"{name} one flow")
        x.add_argument("flow_id")
        x.add_argument("--dummy", action="store_true", help="use data/dummy.db")
    args = ap.parse_args()

    if args.cmd == "flow" and args.flow_cmd == "demo":
        from .flow import demo_flow
        try:
            res = demo_flow.run(args.scenario)
        except ValueError as e:
            print(e)
            sys.exit(2)
        sys.exit(0 if all(r["ok"] for r in res) else 1)

    if args.cmd == "eval":
        from .evals import runner
        rep = runner.run(only=[x.strip() for x in args.only.split(",") if x.strip()] or None)
        runner.publish()
        sys.exit(0 if not rep["summary"]["critical_failed"] else 1)

    if args.cmd == "learn-sim":
        from . import sim_learning
        sim_learning.run(n=args.n, seed=args.seed)
        print("Open it with: python -m leadengine serve --dummy")
        return

    if args.cmd == "demo":
        from . import demo
        demo.enable()
        config.DB_PATH.unlink(missing_ok=True)   # fresh sandbox every time
        db.init()
        print("Demo sandbox: every request is answered offline from leadengine/demo.py\n", flush=True)
        pipeline.run_daily(trigger="demo")
        from . import demo_outreach
        demo_outreach.run()
        if not args.no_serve:
            _serve("127.0.0.1", args.port, with_scheduler=False)
        return

    from . import dataset
    if getattr(args, "dummy", False):
        if not dataset.DUMMY_DB.exists():
            print("No dummy dataset yet. Build it with: python -m leadengine learn-sim")
            sys.exit(1)
        config.DB_PATH = dataset.DUMMY_DB
    db.init()
    where = "Postgres (Neon)" if db.using_postgres() else config.DB_PATH
    print(f"Data: {dataset.name().upper()} · {where}", flush=True)
    if args.cmd == "run":
        db.mark_stale_runs_failed()
        run_id = pipeline.run_daily(trigger="cli")
        if run_id is None:
            sys.exit(1)
        print(f"Run #{run_id} finished. Open the dashboard with: python -m leadengine serve")
    elif args.cmd == "serve":
        _serve(args.host, args.port, with_scheduler=not (args.no_schedule or args.dummy), with_flow=True)
    elif args.cmd == "pg-migrate":
        from dotenv import load_dotenv
        from . import pgmigrate
        if not config.DATABASE_URL:      # explicit command: read the opt-in file kept out of git
            load_dotenv(config.ROOT / ".env.neon")
            import os
            config.DATABASE_URL = os.getenv("LEADENGINE_DATABASE_URL", "").strip()
        try:
            pgmigrate.migrate(args.source, replace=args.replace)
        except Exception as e:  # noqa: BLE001
            print(f"pg-migrate failed: {type(e).__name__}: {e}")
            sys.exit(1)
    elif args.cmd == "gmail-auth":
        from .outreach.senders import SendError, gmail
        try:
            email = gmail.authorize()
        except (FileNotFoundError, SendError) as e:
            print(f"Gmail not connected: {e}")
            sys.exit(1)
        print(f"Gmail connected: {email}. Set EMAIL_PROVIDER=gmail in .env to send from it.")
    elif args.cmd == "check-replies":
        from .outreach import sending
        print(f"{sending.poll_outcomes()} new outcome(s)")
    elif args.cmd == "schedule":
        db.mark_stale_runs_failed()
        from .web import start_flow_ticker
        start_flow_ticker()          # replies, follow-ups and booking run alongside the 8 AM pipeline
        scheduler.loop()
    elif args.cmd == "flow":
        _flow_cli(args)


def _flow_cli(args) -> None:
    import json as _json
    from .flow import engine, flowstore
    engine.init()
    if args.flow_cmd == "tick":
        print(_json.dumps(engine.tick(), indent=2, default=str))
    elif args.flow_cmd == "health":
        h = engine.health()
        for s in h["services"]:
            print(f"  {s['service']:<11} {s['status']:<13} {'ok' if s['available'] else 'PAUSED'}  {s.get('reason') or ''}")
        b = h["llm_budget"]
        print(f"  LLM budget left: {b['left_hour']} this hour, {b['left_day']} today"
              + ("" if b["ok"] else f" (blocked: {b['reason']})"))
        print(f"  global pause: {'ON' if h['global_pause'] else 'off'}; autopilot: "
              + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in h["scopes"].items()))
    elif args.flow_cmd == "digest":
        from .flow import digest
        print(digest.text())
    elif args.flow_cmd == "show":
        d = engine.show(args.flow_id)
        if d is None:
            print(f"No flow {args.flow_id}")
            sys.exit(1)
        print(_json.dumps(d, indent=2, default=str))
    elif args.flow_cmd == "rebuild":
        try:
            drift = flowstore.drift(args.flow_id)
            st = flowstore.rebuild(args.flow_id, save=True)
        except KeyError:
            print(f"No flow {args.flow_id}")
            sys.exit(1)
        print(_json.dumps(st, indent=2, default=str))
        print(f"\nRebuilt from the event log (rev {st['rev']}); "
              + ("the stored snapshot had drifted and was replaced." if drift else "it matched the stored snapshot."))


if __name__ == "__main__":
    main()

"""Send a draft (manual or auto), record outcomes, pause autopilot on a bounce/complaint spike."""
from __future__ import annotations

import threading

from .. import db
from . import guardrails, learner, settings, store
from .senders import SendError, get_sender

OUTCOME_RANK = {"sent": 0, "delivered": 1, "replied": 2, "bounced": 3, "complained": 4}


def footer() -> str:
    address = f"\n{settings.POSTAL_ADDRESS}" if settings.POSTAL_ADDRESS else ""
    # The name and title are in the draft's own sign-off (D111), so the footer no longer repeats them.
    return f"{settings.OPT_OUT_LINE}\n{settings.OUTREACH_FOOTER}{address}"


def compose(draft: dict) -> str:
    return draft["body"].rstrip() + "\n\n" + footer()


def redirect_note(contact: dict | None, company_name: str, to: str | None) -> str:
    if not settings.DEMO_REDIRECT_NOTE:
        return ""
    who = ", ".join(x for x in [(contact or {}).get("name"), (contact or {}).get("title")] if x)
    return (f"[DEMO REDIRECT] Written for {who or 'the point of contact'} <{to}> at {company_name}. "
            f"Delivered to this inbox instead, so no prospect receives it.\n\n")


def _context(draft: dict) -> tuple[dict, dict | None]:
    company = db.get_company(draft["company_id"])
    contacts = company.get("contacts") or []
    contact = next((c for c in contacts if c["id"] == draft.get("contact_id")), None) or company.get("poc")
    return company, contact


def preview(draft_id: int, mode: str = "manual", override_pattern: bool = False, override_facts: bool = False) -> dict:
    d = store.get_draft(draft_id)
    if not d:
        return {"ok": False, "blocks": ["Draft not found"], "warnings": []}
    company, contact = _context(d)
    res = guardrails.check_send(d, company, contact, mode, override_pattern, override_facts)
    cur = store.current_draft(d["company_id"])
    if cur and cur["id"] != d["id"]:
        res["blocks"].append("A newer version of this draft exists")
        res["ok"] = False
    if d["status"] in ("sent", "discarded"):
        res["blocks"].append(f"This draft is already {d['status']}")
        res["ok"] = False
    body, subject = compose(d), d["subject"]
    if res.get("redirected"):
        body = redirect_note(contact, company["name"], res["to"]) + body
        prefix = settings.DEMO_SUBJECT_PREFIX.strip()
        subject = f"{prefix} {subject}" if prefix else subject
    res.update(subject=subject, body=body, contact=contact, company=company["name"])
    return res


def send_draft(draft_id: int, mode: str = "manual", override_pattern: bool = False, override_facts: bool = False,
               actor: str = "human", learn: str = "background", log=print, audit_extra: dict | None = None) -> dict:
    """Runs every guardrail, sends through the configured provider, records the send, then learns.
    learn: 'background' (dashboard), 'now' (demo/tests) or 'off'."""
    pv = preview(draft_id, mode, override_pattern, override_facts)
    d = store.get_draft(draft_id)
    if not pv["ok"]:
        store.audit(actor, "send blocked", company_id=d and d["company_id"], draft_id=draft_id, mode=mode,
                    blocks=pv["blocks"])
        return {"ok": False, "blocks": pv["blocks"], "warnings": pv.get("warnings", [])}
    company, contact = _context(d)
    sender = get_sender()
    headers = {}
    reply = settings.REPLY_TO or settings.SENDER_EMAIL
    if reply:
        headers["List-Unsubscribe"] = f"<mailto:{reply}?subject=unsubscribe>"
    first = store.base_ai_draft(d["company_id"], d["version"]) or d
    ai_text = learner.as_text(first["subject"], first["body"])
    final_text = learner.as_text(d["subject"], d["body"])
    row = dict(draft_id=draft_id, company_id=d["company_id"], contact_id=(contact or {}).get("id"),
               provider=sender.name, to_email=pv["to"], to_email_status=pv["to_status"], subject=d["subject"],
               delivered_to=pv["delivered_to"],
               ai_text=ai_text, final_text=final_text, edit_ratio=learner.edit_ratio(ai_text, final_text),
               send_mode=mode)
    try:
        # pv carries the final recipient, subject and body: with DEMO_REDIRECT_TO set, that is your own inbox.
        res = sender.send(pv["delivered_to"], pv["subject"], pv["body"], reply_to=reply or None, headers=headers)
    except SendError as e:
        sid = store.add_send(**row, error=str(e)[:300], outcome="sent")
        store.set_draft_status(draft_id, "failed")
        store.audit(actor, "send failed", company_id=d["company_id"], draft_id=draft_id, send_id=sid, error=str(e)[:300])
        return {"ok": False, "blocks": [f"{sender.name}: {e}"], "warnings": []}
    sid = store.add_send(**row, provider_message_id=res.message_id, thread_id=res.thread_id)
    store.set_draft_status(draft_id, "sent")
    store.audit(actor, f"email sent ({mode})", company_id=d["company_id"], draft_id=draft_id, send_id=sid,
                provider=sender.name, real=res.real, to=pv["to"], delivered_to=pv["delivered_to"],
                to_status=pv["to_status"],
                passed=["suppression", "address", "name check", "claims", "daily cap", "30-day rule"]
                + (["confidence gate"] if mode == "auto" else []),
                warnings=pv["warnings"], examples=d["examples"], rules=d["rules"], **(audit_extra or {}))
    where = pv["to"] if not pv.get("redirected") else f"{pv['delivered_to']} (demo redirect; written for {pv['to']})"
    log(f"    sent to {where} via {sender.name}{'' if res.real else ' (nothing left this machine)'}")
    try:   # phases 4-5: start the lead's flow (replies, follow-ups, booking). Never breaks sending.
        from ..flow import bridge
        bridge.on_first_send(d, res, pv, log_fn=log)
    except Exception as e:  # noqa: BLE001
        store.audit("system", "flow bridge error", draft_id=draft_id, error=type(e).__name__)
    _after_send(sid, mode, learn, log)
    return {"ok": True, "send_id": sid, "provider": sender.name, "real": res.real, "warnings": pv["warnings"]}


def _after_send(send_id: int, mode: str, learn: str, log) -> None:
    from . import shadow

    def work():
        try:
            learner.capture(send_id, log=log)
            if mode == "manual":
                shadow.compare(send_id, log=log)
        except Exception as e:  # learning must never break sending
            store.audit("system", "learning error", send_id=send_id, error=str(e)[:300])
    if learn == "now":
        work()
    elif learn == "background":
        threading.Thread(target=work, daemon=True).start()


# --- outcomes -------------------------------------------------------------------------------
def record_outcome(send_id: int, outcome: str, source: str = "human", at: str | None = None) -> bool:
    s = store.get_send(send_id)
    if not s or outcome not in OUTCOME_RANK:
        return False
    if OUTCOME_RANK[outcome] < OUTCOME_RANK.get(s["outcome"], 0):
        return False   # never step back (a reply is not undone by a late 'delivered')
    store.update_send(send_id, outcome=outcome, outcome_at=at or db.now())
    store.audit(source, f"outcome: {outcome}", company_id=s["company_id"], send_id=send_id)
    redirected = s.get("delivered_to") and s["delivered_to"] != s["to_email"]
    if redirected and outcome in ("bounced", "complained"):
        # The redirect inbox bounced, not the prospect: never suppress the prospect for it.
        store.audit("system", f"redirected email {outcome}: check DEMO_REDIRECT_TO", send_id=send_id,
                    delivered_to=s["delivered_to"])
    elif outcome == "bounced":
        store.suppress(s["to_email"], "bounced")
    elif outcome == "complained":
        store.suppress(s["to_email"], "spam complaint")
    if outcome in ("bounced", "complained") and not redirected:
        try:   # the lead's flow stops too (handled like unsubscribe)
            from ..flow import bridge
            bridge.on_outcome(s, outcome)
        except Exception:  # noqa: BLE001
            pass
    check_spike()
    return True


def record_by_message_id(message_id: str, outcome: str, source: str, at: str | None = None) -> bool:
    s = store.send_by_message_id(message_id)
    return bool(s) and record_outcome(s["id"], outcome, source, at)


def poll_outcomes(log=print) -> int:
    """Ask the provider about replies / bounces (Gmail). Resend reports through its webhook."""
    sender = get_sender()
    # The provider only knows the inbox each email actually went to (the demo redirect, if one was set).
    open_sends = [{**s, "to_email": s.get("delivered_to") or s["to_email"]}
                  for s in store.list_sends(limit=300, ok_only=True)
                  if s["provider"] == sender.name and s["outcome"] in ("sent", "delivered")]
    n = 0
    for o in sender.check_outcomes(open_sends):
        n += record_by_message_id(o.message_id, o.outcome, sender.name, o.at)
    if n:
        log(f"  {n} new outcome(s) from {sender.name}")
    return n


def check_spike() -> dict | None:
    """Bounces or complaints in the last OUTCOME_WINDOW sends pause autopilot and raise a notice."""
    from . import autopilot
    recent = store.list_sends(limit=settings.OUTCOME_WINDOW, ok_only=True)
    b = sum(s["outcome"] == "bounced" for s in recent)
    c = sum(s["outcome"] == "complained" for s in recent)
    if b >= settings.BOUNCE_PAUSE_COUNT or c >= settings.COMPLAINT_PAUSE_COUNT:
        reason = f"{b} bounce(s) and {c} complaint(s) in the last {len(recent)} emails"
        if autopilot.is_on():
            autopilot.set_on(False, actor="system", reason=f"paused: {reason}")
            store.set_setting("notice", {"level": "alert", "text": f"Autopilot was paused automatically: {reason}. "
                                         "Check the addresses before turning it back on.", "at": db.now()})
        return {"bounces": b, "complaints": c}
    return None

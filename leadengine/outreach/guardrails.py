"""Guardrails, enforced in code for manual and automatic sends alike.

check_send() returns blocks (the send is refused) and warnings (shown to the human).
Manual sends may override two blocks with an explicit tick: a pattern-guessed address and
a claim without evidence. Automatic sends can override nothing."""
from __future__ import annotations

import re

from .. import contacts, db
from . import grounding, settings, store
from .senders import get_sender

SPAMMY = re.compile(r"\b(guarantee[d]?|act now|risk[- ]free|100% free|limited time|urgent|!!)", re.I)


def email_status(contact: dict | None) -> str:
    """Map Hunter's vocabulary to verified | pattern_guess | unknown | invalid."""
    s = ((contact or {}).get("email_status") or "").lower()
    if s == "valid":
        return "verified"
    if s.startswith("unverified") or "pattern" in ((contact or {}).get("email_source") or "").lower():
        return "pattern_guess"
    if s in ("invalid", "disposable"):
        return "invalid"
    return "unknown"


def name_match(company: dict, contact: dict | None) -> list[str]:
    """Problems that suggest the POC does not belong to this company (D25, the 'Hercules' case)."""
    probs = []
    if not contact:
        return ["no point of contact"]
    email = (contact.get("email") or "").lower()
    dom = (company.get("domain") or "").lower()
    if email and dom and not (email.endswith("@" + dom) or email.endswith("." + dom)):
        probs.append(f"email domain {email.split('@')[-1]} is not the company's domain {dom}")
    if contact.get("title") and not contacts.works_here(contact["title"], company["name"]):
        probs.append(f"title “{contact['title']}” names another company")
    core = db.norm_name(company["name"])
    root = re.sub(r"[^a-z0-9]", "", dom.split(".")[0]) if dom else ""
    if root and core and core[:5] not in root and root[:5] not in core:
        probs.append(f"website {dom} does not contain the company name: check it is the right company")
    return probs


def _placeholder_identity() -> list[str]:
    out = []
    if settings.SENDER_NAME in ("", "Your Name"):
        out.append("SENDER_NAME is not set")
    if not settings.OUTREACH_FOOTER or "not set" in settings.OUTREACH_FOOTER:
        out.append("OUTREACH_FOOTER is not set")
    return out


def quality(draft: dict) -> list[str]:
    """Draft-level checks used by the confidence gate."""
    probs = []
    n = len(draft["body"].split())
    if n < 30 or n > 170:
        probs.append(f"body is {n} words (gate wants 30-170)")
    if SPAMMY.search(draft["subject"] + " " + draft["body"]):
        probs.append("spam-like wording")
    grounded = [c for c in draft.get("claims") or [] if c.get("ok") and c.get("kind") == "prospect"]
    if len(grounded) < 1:
        probs.append("no grounded claim about the prospect")
    if draft["body"].count("?") > 2:
        probs.append("more than two questions")
    return probs


def check_send(draft: dict, company: dict, contact: dict | None, mode: str = "manual",
               override_pattern: bool = False, override_facts: bool = False, shadow: bool = False) -> dict:
    """shadow=True grades a draft that will never be sent (shadow mode): volume limits and
    provider readiness are skipped, everything about the draft and the recipient is checked."""
    blocks, warnings = [], []
    to = (contact or {}).get("email")
    status = email_status(contact)
    if not to:
        blocks.append("No email address for the point of contact")
    else:
        sup = store.is_suppressed(to)
        if sup:
            blocks.append(f"{sup['value']} is on the suppression list ({sup['reason']})")
        if status == "invalid":
            blocks.append("The address failed verification (invalid)")
        elif status == "pattern_guess":
            if mode == "auto":
                blocks.append("Autopilot only sends to verified addresses; this one is a pattern guess")
            elif not override_pattern:
                blocks.append("The address is a pattern guess: tick the override to send anyway")
            else:
                warnings.append("Sending to a pattern-guessed address (override ticked)")
        elif status == "unknown":
            (blocks if mode == "auto" else warnings).append("The address is not verified")
    for p in name_match(company, contact):
        (blocks if mode == "auto" else warnings).append("Name check: " + p)
    if draft.get("held_reason"):
        if mode == "auto" or not override_facts:
            blocks.append("Held: " + draft["held_reason"] + ("" if mode == "auto" else " (tick the override after checking the facts)"))
        else:
            warnings.append("Sending with unbacked claims (override ticked)")
    if mode == "auto":
        blocks += ["Gate: " + q for q in quality(draft)]
    if shadow:
        return {"ok": not blocks, "blocks": blocks, "warnings": warnings, "to": to, "to_status": status,
                "provider": None, "real": False}
    if not settings.SEND_NOW and store.sends_today() >= settings.DAILY_SEND_CAP:
        blocks.append(f"Daily send cap reached ({settings.DAILY_SEND_CAP})")
    last = None if settings.SEND_NOW else store.last_send_to_company(company["id"], settings.COMPANY_COOLDOWN_DAYS)
    if last:
        blocks.append(f"{company['name']} was already emailed on {last['sent_at'][:10]} "
                      f"(one email per company per {settings.COMPANY_COOLDOWN_DAYS} days)")
    sender = get_sender()
    ok, why = sender.ready()
    if not ok:
        blocks.append(f"Email provider '{sender.name}' is not ready: {why}")
    redirect = settings.DEMO_REDIRECT_TO
    if redirect and ("@" not in redirect or " " in redirect):
        blocks.append(f"DEMO_REDIRECT_TO is not an email address: {redirect}")
    if sender.real and not redirect and not settings.ALLOW_REAL_RECIPIENTS:
        blocks.append("Real recipients are off: set DEMO_REDIRECT_TO to your own inbox for a demo, "
                      "or ALLOW_REAL_RECIPIENTS=yes to email prospects for real")
    if redirect:
        warnings.append(f"Demo redirect: delivered to {redirect}, not to {to}")
    if sender.real and not redirect and not settings.POSTAL_ADDRESS:
        blocks.append("POSTAL_ADDRESS is not set (required before emailing real prospects)")
    if sender.real:
        blocks += [p + " (required before a real email is sent)" for p in _placeholder_identity()]
    elif _placeholder_identity():
        warnings += [p + " (fine for a dry run)" for p in _placeholder_identity()]
    return {"ok": not blocks, "blocks": blocks, "warnings": warnings, "to": to, "to_status": status,
            "delivered_to": redirect or to, "redirected": bool(redirect), "provider": sender.name, "real": sender.real}


def gate(draft: dict, company: dict, contact: dict | None, shadow: bool = False) -> dict:
    """Confidence gate for autopilot: every auto-mode guardrail passes. Score = share of checks passed."""
    res = check_send(draft, company, contact, mode="auto", shadow=shadow)
    checks = 8
    return {"passed": res["ok"], "score": round(max(0, checks - len(res["blocks"])) / checks, 2),
            "reasons": res["blocks"]}


def regrade(draft: dict, company: dict, contact: dict | None) -> dict:
    """Re-run the claim check (used before an automatic send, in case evidence changed)."""
    idx = grounding.build_index(company, contact)
    return grounding.check(draft["subject"], draft["body"], draft.get("claims") or [], idx,
                           " ".join([settings.CALL_TO_ACTION, settings.SENDER_NAME, settings.SENDER_TITLE]), company["name"])

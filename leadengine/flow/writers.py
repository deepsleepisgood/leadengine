"""Message writers for everything after the first email (section 5): follow-ups, conversation replies, slot
emails, nudges, closing notes, booked-call change replies and the handoff summary.

The model proposes, code decides:
- the prompt is shared.md + the kind's prompt + the context in tagged blocks (<evidence>, <thread>, ...);
- the call goes through flow.resilience.llm_json (cache, budget, breaker; never ai.py's default retries);
- None (no model answer: offline, budget, breaker, invalid JSON twice) -> a deterministic rule-based template
  that uses only evidence and facts and never invents anything (draft["fallback"] = True);
- the model never writes a greeting, time, link, signature or opt-out: render() fills the placeholders in code,
  and a reply's subject is always "Re: " + the thread subject (the model's subject is ignored).
closing and courtesy_close are template-only (no model call): they are fixed courtesy lines.
Every draft still goes through validators.validate() and verify() before it can be sent."""
from __future__ import annotations

import json
import re

from ..outreach import grounding, settings
from . import config, prompts, validators

PROMPT_FOR = {"follow_up": "follow_up", "conversation": "conversation", "slot_offer": "slot_offer",
              "slot_nudge": "slot_nudge", "booked_change": "booked_change", "handoff_summary": "handoff",
              "win_back": "win_back"}
TEMPLATE_ONLY = {"closing", "courtesy_close"}
KINDS = set(PROMPT_FOR) | TEMPLATE_ONLY
WRITING_PROMPTS = {"follow_up", "conversation", "slot_offer", "slot_nudge", "booked_change", "win_back"}  # get shared.md on top
WRITER_TEMPERATURE = 0.3
TEMPLATE_VERSION = "1.0"


# --- knowledge -----------------------------------------------------------------------------------
def product_facts() -> str:
    """knowledge/sprinto.md, or the outreach.env facts if the file is missing."""
    base = validators.read_knowledge("sprinto.md").strip() or "\n".join(f"- {f}" for f in settings.SPRINTO_FACTS)
    from . import config as fconfig
    # D104: the booked length is a configured fact; without it the verifier held every slot email that said
    # "the call is 20 minutes" as an unsupported claim.
    return base + (f"\n\n## Booked call length (from config)\n- Calls booked through this flow are "
                   f"{fconfig.CALL_MINUTES} minutes long, by video, about the lead's compliance work.")


def playbook_for(title: str | None) -> str:
    """The role_playbook.md section whose Keywords match the lead's title (the whole file if none match)."""
    raw = validators.read_knowledge("role_playbook.md")
    if not raw:
        return ""
    sections = re.split(r"(?m)^(?=## )", raw)
    t = (title or "").lower()
    best = None
    for sec in sections[1:]:
        m = re.search(r"(?im)^keywords:\s*(.+)$", sec)
        kws = [k.strip() for k in (m.group(1) if m else "").split(",") if k.strip()]
        if t and any(re.search(r"\b" + re.escape(k) + r"\b", t) for k in kws):
            best = sec.strip()
            break
    return best or raw.strip()


def base_ctx(company: dict, contact: dict | None = None, **extra) -> dict:
    """Context every writer and validator understands, built from the company and contact rows.
    The engine adds the flow-specific keys (thread, thread_subject, n, offered_slots, ...) on top."""
    contact = contact or {}
    idx = grounding.build_index(company, contact)
    for e in idx.values():
        if e["kind"] != "sprinto":
            e["company_id"] = company.get("id")
    ctx = {"company": {k: company.get(k) for k in ("id", "name", "domain", "website", "score", "tier")},
           "contact": {k: contact.get(k) for k in ("id", "name", "title", "email", "role")},
           "first_name": (contact.get("name") or "").split()[0] if (contact.get("name") or "").strip() else "",
           "to": contact.get("email"), "evidence": idx, "product_facts": product_facts(),
           "role_playbook": playbook_for(contact.get("title"))}
    if "style_examples" not in extra:
        try:   # the rep's own sent emails to similar companies, as style examples (phase 3 retriever)
            from ..outreach import retrieval
            ret = retrieval.retrieve(company, contact, exclude_company=company.get("id"))
            ctx["style_examples"] = [e.get("final_text") or "" for e in ret.get("examples") or []
                                     if e.get("final_text")]
        except Exception:
            ctx["style_examples"] = []
    ctx.update(extra)
    return ctx


def _prepare(ctx: dict) -> dict:
    ctx = dict(ctx or {})
    if not ctx.get("evidence") and ctx.get("company"):
        try:
            ctx["evidence"] = grounding.build_index(ctx["company"], ctx.get("contact"))
        except Exception:
            ctx["evidence"] = {}
    if not ctx.get("product_facts"):
        ctx["product_facts"] = product_facts()
    if not ctx.get("role_playbook"):
        ctx["role_playbook"] = playbook_for((ctx.get("contact") or {}).get("title"))
    return ctx


def _num(v, default: int = 1) -> int:
    """The message number (follow-up n, nudge n). Tolerates a counters dict or junk: never raises."""
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return max(1, int(v))
    if isinstance(v, str) and v.strip().isdigit():
        return max(1, int(v.strip()))
    return default


# --- prompt building -------------------------------------------------------------------------------
def _data(x) -> str:
    """Outside text goes inside tags as data: neutralise anything that could close or open our tags."""
    s = validators.text_of(x) if not isinstance(x, str) else x
    return s.replace("<", "‹").replace(">", "›")


def _evidence_block(ctx: dict, kinds=("prospect", "contact")) -> str:
    lines = []
    for i, e in validators.evidence_index(ctx).items():
        if isinstance(e, dict) and e.get("kind", "prospect") in kinds:
            lines.append(f"[{i}] {e.get('label') or e.get('dim') or ''}: {str(e.get('text') or '')[:300]}")
    return "\n".join(lines) or "(none)"


def _thread_block(thread) -> str:
    if not thread:
        return "(none)"
    if isinstance(thread, str):
        return thread
    out = []
    for m in thread:
        if isinstance(m, dict):
            head = " ".join(str(m.get(k)) for k in ("dir", "at", "intent") if m.get(k))
            body = m.get("body") or m.get("text") or m.get("sum") or m.get("summary") or ""
            out.append(f"[{head}] {body}".strip())
        else:
            out.append(str(m))
    return "\n---\n".join(out)


def _lead_context(ctx: dict) -> str:
    co, ct = ctx.get("company") or {}, ctx.get("contact") or {}
    parts = {"company": co.get("name"), "contact": ct.get("name"), "title": ct.get("title"),
             "score": co.get("score"), "tier": co.get("tier"), "stage": ctx.get("stage")}
    return "\n".join(f"{k}: {v}" for k, v in parts.items() if v not in (None, ""))


def _blocks_for(kind: str, ctx: dict) -> dict:
    style = ctx.get("style_examples") or []
    style_txt = "\n---\n".join(style[:3]) if isinstance(style, list) else str(style)
    if kind == "follow_up":
        b = {"evidence": _evidence_block(ctx), "first_email": ctx.get("first_email") or "(none)",
             "previous_followups": _thread_block(ctx.get("previous_followups")),
             "role_playbook": ctx.get("role_playbook"), "product_facts": ctx.get("product_facts"),
             "days_since_last_send": ctx.get("days_since_last_send", "unknown"), "lead_context": _lead_context(ctx)}
    elif kind == "conversation":
        b = {"thread": _thread_block(ctx.get("thread")), "latest_reply": ctx.get("latest_reply") or "(none)",
             "classification": json.dumps(ctx.get("classification") or {}, ensure_ascii=False),
             "evidence": _evidence_block(ctx), "lead_context": _lead_context(ctx),
             "role_playbook": ctx.get("role_playbook"), "product_facts": ctx.get("product_facts"),
             "turn_number": ctx.get("turn_number", 1)}
    elif kind == "win_back":
        b = {"thread": _thread_block(ctx.get("thread")), "latest_reply": ctx.get("latest_reply") or "(none)",
             "evidence": _evidence_block(ctx), "lead_context": _lead_context(ctx),
             "role_playbook": ctx.get("role_playbook"), "product_facts": ctx.get("product_facts")}
    elif kind == "slot_offer":
        b = {"thread": _thread_block(ctx.get("thread")), "slot_count": ctx.get("slot_count", config.SLOTS_OFFERED),
             "lead_timezone_known": str(bool(ctx.get("lead_timezone_known"))).lower(),
             "product_facts": ctx.get("product_facts"),
             "answer_given": "true" if ctx.get("answer_given") else "false"}
    elif kind == "slot_nudge":
        b = {"thread": _thread_block(ctx.get("thread")), "slot_count": ctx.get("slot_count", config.SLOTS_OFFERED)}
    elif kind == "booked_change":
        b = {"outcome": ctx.get("outcome"), "lead_first_name_known": str(bool(ctx.get("first_name"))).lower(),
             "thread_tone": ctx.get("thread_tone") or "relaxed",
             "flow_state": json.dumps(ctx.get("flow_state") or {}, ensure_ascii=False, default=str)[:3000]}
    else:  # handoff_summary
        b = {"thread": _thread_block(ctx.get("thread")), "evidence": _evidence_block(ctx),
             "score_and_reasons": ctx.get("score_and_reasons") or _lead_context(ctx),
             "what_the_agent_tried": ctx.get("what_the_agent_tried") or "(not recorded)",
             "handoff_reason": ctx.get("handoff_reason") or "other"}
    if kind in ("follow_up", "conversation", "win_back") and style_txt:
        b["style_examples"] = style_txt
    if ctx.get("reviewer_feedback"):                # D116: Regenerate = fix what the reviewer flagged
        b["reviewer_feedback"] = ctx["reviewer_feedback"]
        b["attempt"] = ctx.get("attempt") or 2
    return b


TRUSTED_BLOCKS = {"answer_given", "attempt", "product_facts", "role_playbook", "slot_count", "lead_timezone_known", "outcome",
                  "lead_first_name_known", "thread_tone", "turn_number", "days_since_last_send", "classification",
                  "handoff_reason"}


def build_prompt(kind: str, ctx: dict) -> tuple[str, str, str]:
    """(prompt_name, version, prompt text). Version covers shared.md too, so editing either changes the cache key."""
    name = PROMPT_FOR[kind]
    version, text = prompts.load(name)
    n = _num(ctx.get("n"))
    mx = ctx.get("max") or (config.MAX_FOLLOWUPS if kind == "follow_up" else config.MAX_SLOT_NUDGES)
    for k, v in {"{n}": n, "{max}": mx, "{max_turns}": ctx.get("max_turns") or config.MAX_AGENT_REPLIES,
                 "{duration}": ctx.get("duration") or config.CALL_MINUTES}.items():
        text = text.replace(k, str(v))
    if name in WRITING_PROMPTS:
        sv, shared = prompts.load("shared")
        text, version = shared + "\n\n" + text, f"{version}+shared{sv}"
    blocks = _blocks_for(kind, ctx)
    body = "\n\n".join(f"<{k}>\n{v if k in TRUSTED_BLOCKS else _data(v)}\n</{k}>" for k, v in blocks.items()
                       if v not in (None, ""))
    return name, version, text + "\n\n" + body


def _llm(name, version, prompt, **kw):
    """flow.resilience.llm_json (Agent B). Missing module or any error = no model answer."""
    try:
        from . import resilience
    except ImportError:
        return None
    try:
        return resilience.llm_json(name, version, prompt, **kw)
    except Exception:
        return None


# --- fallback templates (no model): only evidence and facts, never invented ------------------------------
def _clip(text: str, n: int = 180) -> str:
    text = re.sub(r"\s+", " ", text or "").strip().rstrip(".")
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(",;:")


def _unused_evidence(ctx: dict) -> list[dict]:
    used = set(ctx.get("used_claims") or ((ctx.get("flow_state") or {}).get("facts") or {}).get("claims") or [])
    order = {d: i for i, d in enumerate(getattr(grounding, "LABELS", {}))}
    try:
        from ..outreach import retrieval
        order = {d: i for i, d in enumerate(retrieval.SIGNAL_ORDER)}
    except Exception:
        pass
    items = [e for i, e in validators.evidence_index(ctx).items()
             if isinstance(e, dict) and e.get("kind", "prospect") == "prospect" and i not in used and e.get("text")]
    items.sort(key=lambda e: order.get(e.get("dim"), 99))
    return items


def _call_covers(facts: str) -> str:
    m = re.search(r"(?ims)^##\s*what the call covers\s*$(.*?)(?=^##\s|\Z)", facts or "")
    if not m or re.search(r"not supplied|to fill in", m.group(1), re.I):
        return ""
    bullet = next((ln.strip()[1:].strip() for ln in m.group(1).splitlines() if ln.strip().startswith("-")), "")
    return _clip(bullet, 90)


BOOKED_CHANGE_LINES = {
    "accepted": ("That new time works for me.", "See you then."),
    "countered": ("Sorry, that time does not work for me, I have something right after.",
                  "Reply with the number that suits you."),
    "ack_only": ("No problem, I will wait for you.", ""),
    "cancel_ack": ("Thanks for letting me know.", "Happy to find another time whenever suits."),
    "missed_call": ("No worries.", "Reply with the number that suits you."),
    "join_help": ("I am sending the link again.", ""),
    "holding": ("Got your note, I will confirm shortly.", ""),
}


def _booked_change_body(outcome: str, opening: str, closing: str) -> str:
    block = {"countered": "{{SLOTS}}", "missed_call": "{{SLOTS}}", "accepted": "{{CHANGE_BLOCK}}",
             "join_help": "{{LINK}}"}.get(outcome, "")
    return "\n\n".join(p for p in (opening.strip(), block, closing.strip()) if p)


def _fallback(kind: str, ctx: dict) -> dict:
    """Rule-based draft. Fields as from the model; needs_human where a template cannot do the job."""
    n = _num(ctx.get("n"))
    mins = ctx.get("duration") or config.CALL_MINUTES
    d = {"claims_used": [], "cta": "none", "next_action": None, "needs_human": False, "risk_flags": [], "notes": ""}
    if kind == "follow_up":
        ev = _unused_evidence(ctx)
        if n >= 3:
            d["body"] = ("This is my last note on this. If now is not the right time, a quick \"not now\" is "
                         "completely fine and I will leave it there.")
            d["angle"] = "final note"
        elif ev:
            e = ev[0] if n == 1 else (ev[1] if len(ev) > 1 else ev[0])
            d["claims_used"] = [e["id"]]
            line = f"I also came across this on your side: \"{_clip(e['text'])}\"."
            ask = (f"If it is useful, would a {mins}-minute call to compare notes work?" if n == 1 else
                   f"If a call is too much right now, a one-line reply works just as well: is audit prep on your "
                   f"plate this year, or would a {mins}-minute call be easier?")
            d.update(body=line + "\n\n" + ask, cta="call", angle=e.get("label") or e.get("dim") or "evidence")
        else:
            d.update(body="Is compliance work on your list for this year?", cta="question", angle="simple question",
                     notes="no new angle in the evidence: asked a single simple question")
    elif kind == "conversation":
        d.update(body="Thank you for your reply. I want to give you an accurate answer, so I will check and come "
                      "back to you shortly.", next_action="hand_to_human", needs_human=True,
                 reason="no model answer: holding reply, a person takes over")
    elif kind == "slot_offer":
        covers = _call_covers(ctx.get("product_facts") or "")
        parts = [f"Thank you for making time to talk. The call is {mins} minutes" + (f" and covers {covers}." if covers
                                                                                         else "."),
                 "{{SLOTS}}", "Reply with the number that works for you, or suggest another window."]
        if ctx.get("lead_timezone_known") is False:
            parts.append("Which time zone are you in?")
        d.update(body="\n\n".join(parts), cta="call")
    elif kind == "slot_nudge":
        if n <= 1:
            body = ("The times below are still open, and I am happy to adjust if none of them suit.\n\n{{SLOTS}}\n\n"
                    "Reply with the number that works for you.")
        else:
            body = ("To make this easy, reply with a number below, or name any window and I will fit it in.\n\n"
                    "{{SLOTS}}\n\nThis is the last time I will chase this, so no worries if the timing is off.")
        d.update(body=body, cta="call")
    elif kind == "win_back":
        d.update(body="Understood, and thank you for letting me know. So I can learn from it, could I ask what made "
                      "it a no: timing, a setup that already works, or just not a priority right now? Either way, I "
                      "will not email again unless you reply.", cta="question")
    elif kind == "closing":
        d["body"] = ("Last note from me on this. If compliance comes up later, a reply here any time is welcome "
                     "and I will pick it up.")
    elif kind == "courtesy_close":
        d["body"] = "Thank you for letting me know, and for taking the time to reply. I will not reach out again about this."
    elif kind == "booked_change":
        opening, closing = BOOKED_CHANGE_LINES[ctx["outcome"]]
        d.update(opening=opening, closing=closing, body=_booked_change_body(ctx["outcome"], opening, closing))
    elif kind == "handoff_summary":
        summary = _fallback_handoff(ctx)
        d.update(summary=summary, body=_handoff_text(summary))
    return d


def _fallback_handoff(ctx: dict) -> dict:
    co, ct = ctx.get("company") or {}, ctx.get("contact") or {}
    fs = ctx.get("flow_state") or {}
    st = (fs.get("st") or {}).get("state") or ctx.get("stage") or "unknown"
    thread = ctx.get("thread") or []
    last = thread[-1] if isinstance(thread, list) and thread else thread
    last_txt = _clip(validators.text_of(last.get("body") or last.get("sum") or "") if isinstance(last, dict)
                     else validators.text_of(last), 240)
    reason = ctx.get("handoff_reason") if ctx.get("handoff_reason") in validators.HANDOFF_REASONS else "other"
    why = ctx.get("score_and_reasons")
    why_list = why if isinstance(why, list) else ([str(why)] if why else [])
    objections = [o.get("t") for o in fs.get("obj") or [] if isinstance(o, dict) and o.get("t")]
    who = ", ".join(x for x in (ct.get("name"), ct.get("title"), co.get("name")) if x)
    return {"headline": f"{who or 'Lead'}: handed over ({reason.replace('_', ' ')})",
            "who": who, "why_qualified": why_list, "where_it_stands": f"Flow state: {st}",
            "last_message": last_txt, "what_they_care_about": list((fs.get("facts") or {}).get("pains") or []),
            "objections": objections, "suggested_next_move": "Read the thread and decide the next step.",
            "do_not": ["Do not promise pricing, timelines or features that are not in knowledge/sprinto.md"],
            "handoff_reason": reason}


def _handoff_text(s: dict) -> str:
    def lst(v):
        return "; ".join(str(x) for x in v) if isinstance(v, list) and v else "none"
    return (f"{s.get('headline')}\nWho: {s.get('who')}\nWhy qualified: {lst(s.get('why_qualified'))}\n"
            f"Where it stands: {s.get('where_it_stands')}\nLast message: {s.get('last_message')}\n"
            f"What they care about: {lst(s.get('what_they_care_about'))}\nObjections: {lst(s.get('objections'))}\n"
            f"Suggested next move: {s.get('suggested_next_move')}\nDo not: {lst(s.get('do_not'))}\n"
            f"Reason: {s.get('handoff_reason')}")


# --- main entry point --------------------------------------------------------------------------------------
_GREET_LINE = re.compile(r"^\s*(hi|hello|hey|dear|good (?:morning|afternoon|evening)|greetings)\b[^\n]{0,40}$", re.I)


def strip_frame(body: str) -> str:
    """The model is told not to write a greeting or a sign-off (code adds both), but sometimes does. Remove a
    greeting on the first line and a sign-off block at the end, so the email never says "Hi Quinn" twice."""
    lines = (body or "").strip().splitlines()
    if lines and _GREET_LINE.match(lines[0]):
        lines = lines[1:]
    name = (settings.SENDER_NAME or "").strip().lower()
    tail = [i for i, ln in enumerate(lines) if validators.SIGNOFF_RE.match(ln)]
    if tail and len([ln for ln in lines[tail[-1]:] if ln.strip()]) <= 4:
        lines = lines[:tail[-1]]
    while lines and (not lines[-1].strip() or (name and lines[-1].strip().lower().startswith(name))):
        lines.pop()
    return "\n".join(lines).strip()


_GREET_LEAD = re.compile(r"^\s*(?:hi|hello|hey|dear)\b[^,.!?\n]{0,40}[,.!]\s*", re.I)


def _strip_greeting(text: str) -> str:
    """D124: a booked-change opening like "Hi Marco, Wednesday works." loses the greeting (code adds it)."""
    t = _GREET_LEAD.sub("", text or "", count=1).strip()
    return t[:1].upper() + t[1:] if t else t


def _from_model(kind: str, out: dict, ctx: dict) -> dict:
    d = {"claims_used": list(out.get("claims_used") or []), "cta": out.get("cta") or "none", "next_action": None,
         "needs_human": bool(out.get("needs_human")), "risk_flags": list(out.get("risk_flags") or []),
         "notes": out.get("notes") or out.get("reason") or ""}
    if kind in ("follow_up", "conversation", "slot_offer", "slot_nudge", "win_back"):
        d["body"] = strip_frame(str(out.get("body") or ""))
        d["model_subject"] = out.get("subject")
    if kind == "follow_up":
        d["angle"] = out.get("angle")
    if kind == "conversation":
        d.update(next_action=out.get("next_action"), park_until=out.get("park_until"), reason=out.get("reason"))
    if kind in ("slot_offer", "slot_nudge"):
        d["cta"] = "call"
    if kind == "booked_change":
        opening = _strip_greeting(str(out.get("opening") or ""))
        d.update(opening=opening, closing=out.get("closing") or "",
                 body=_booked_change_body(ctx["outcome"], opening, out.get("closing") or ""))
    if kind == "handoff_summary":
        # D113: code knows why it handed off; the model's guess is not kept (it once labelled a cold,
        # twice-declined lead "hot_lead_declined").
        out = {**out, "handoff_reason": ctx.get("handoff_reason")
               if ctx.get("handoff_reason") in validators.HANDOFF_REASONS else "other"}
        d.update(summary=out, body=_handoff_text(out))
    return d


def write(kind: str, ctx: dict) -> dict | None:
    """Draft one message. Returns the Draft dict (CONTRACTS.md) or None if the request itself is invalid
    (e.g. booked_change without a known outcome). Unknown kinds raise ValueError."""
    if kind not in KINDS:
        raise ValueError(f"unknown writer kind {kind!r}")
    ctx = _prepare(ctx)
    if kind == "booked_change" and ctx.get("outcome") not in BOOKED_CHANGE_LINES:
        return None
    model_json, fallback = {}, True
    if kind in TEMPLATE_ONLY:
        name, version = f"template:{kind}", TEMPLATE_VERSION
        d = _fallback(kind, ctx)
    else:
        name, version, prompt = build_prompt(kind, ctx)
        out = _llm(name, version, prompt, flow_id=ctx.get("flow_id"),
                   schema_check=lambda o: validators.model_schema_error(name, o, ctx),
                   temperature=WRITER_TEMPERATURE)
        if isinstance(out, dict) and not validators.model_schema_error(name, out, ctx):
            d, model_json, fallback = _from_model(kind, out, ctx), out, False
        else:
            d = _fallback(kind, ctx)
    lang = ctx.get("lead_language") or validators.detect_language(validators.text_of(ctx.get("latest_reply")))
    if fallback and lang and not str(lang).lower().startswith("en"):
        d["needs_human"] = True     # templates are English only
        d["risk_flags"] = list(d.get("risk_flags") or []) + ["language"]
    if d.get("risk_flags"):
        d["needs_human"] = True     # any risk flag goes to a person (section 6)
    if kind == "booked_change" and ctx["outcome"] == "accepted" and not ctx.get("change_block"):
        d["needs_human"] = True
        d["risk_flags"] = list(d.get("risk_flags") or []) + ["missing_change_block"]
    if kind == "handoff_summary":
        co = (ctx.get("company") or {}).get("name") or "lead"
        subject = f"Handoff: {co}"
    elif ctx.get("thread_subject"):
        subject = validators.reply_subject(ctx["thread_subject"])   # code, not the model
    else:
        subject = "A quick note"
    blocks = {}
    if ctx.get("change_block"):
        blocks["CHANGE_BLOCK"] = str(ctx["change_block"])
    if ctx.get("meeting_link"):
        blocks["LINK"] = str(ctx["meeting_link"])
    draft = {"kind": kind, "n": ctx.get("n"), "outcome": ctx.get("outcome"), "subject": subject,
             "body": d.get("body") or "", "claims_used": d.get("claims_used") or [], "cta": d.get("cta") or "none",
             "next_action": d.get("next_action"), "park_until": d.get("park_until"),
             "needs_human": bool(d.get("needs_human")), "risk_flags": d.get("risk_flags") or [],
             "model_json": model_json, "prompt_name": name, "prompt_version": version, "fallback": fallback,
             "to": ctx.get("to") or (ctx.get("contact") or {}).get("email"), "blocks": blocks,
             "notes": d.get("notes") or d.get("reason") or ""}
    if kind == "handoff_summary":
        draft["summary"] = d.get("summary")
    return draft


# --- rendering --------------------------------------------------------------------------------------------
def default_signature() -> str:
    return f"Best,\n{settings.SENDER_NAME}\n{settings.SENDER_TITLE}"


def default_optout() -> str:
    address = f"\n{settings.POSTAL_ADDRESS}" if settings.POSTAL_ADDRESS else ""
    return f"{settings.OPT_OUT_LINE}\n{settings.OUTREACH_FOOTER}{address}"


def _slots_text(slots, lead_tz, my_tz) -> str:
    if isinstance(slots, str):
        return slots.strip()
    try:
        from . import slots as slot_mod
        return str(slot_mod.render(slots, lead_tz, my_tz)).strip()
    except Exception:
        lines = []
        for i, s in enumerate(slots or [], 1):
            if isinstance(s, dict):
                lines.append(f"{s.get('n', i)}. {s.get('text') or s.get('start')}" +
                             ("" if s.get("text") else f" to {s.get('end')} (UTC)"))
            else:
                lines.append(f"{i}. {s}")
        return "\n".join(lines)


def render(draft: dict, *, first_name: str | None, slots=None, lead_tz: str | None = None, my_tz: str | None = None,
           signature: str | None = None, optout: str | None = None) -> tuple[str, str]:
    """(subject, body) with {{FIRST_NAME}} {{SLOTS}} {{SIGNATURE}} {{OPTOUT}} (and {{CHANGE_BLOCK}} {{LINK}}) filled
    in code. Greeting, signature and opt-out are added when the model did not place them. Raises ValueError if a
    slot email does not contain {{SLOTS}} exactly once or a placeholder has no data."""
    body = draft.get("body") or ""
    kind = draft.get("kind")
    if kind == "handoff_summary":
        return draft.get("subject") or "", body
    needs_slots = kind in ("slot_offer", "slot_nudge") or (kind == "booked_change" and
                                                           draft.get("outcome") in validators.SLOT_OUTCOMES)
    count = body.count(validators.SLOTS_TOKEN)
    if needs_slots and count != 1:
        raise ValueError(f"{kind} must contain {validators.SLOTS_TOKEN} exactly once (found {count})")
    if count:
        if not slots:
            raise ValueError("the draft has {{SLOTS}} but no slots were given")
        body = body.replace(validators.SLOTS_TOKEN, _slots_text(slots, lead_tz, my_tz or config.MY_TZ))
    for key, val in (draft.get("blocks") or {}).items():
        body = body.replace("{{" + key + "}}", str(val))
    name = (first_name or "").strip()
    if "{{FIRST_NAME}}" in body:
        body = body.replace("{{FIRST_NAME}}", name or "there")
    else:
        body = (f"Hi {name}," if name else "Hello,") + "\n\n" + body.lstrip()
    sig = default_signature() if signature is None else signature
    opt = default_optout() if optout is None else optout
    body = body.replace("{{SIGNATURE}}", sig) if "{{SIGNATURE}}" in body else body.rstrip() + "\n\n" + sig
    body = body.replace("{{OPTOUT}}", opt) if "{{OPTOUT}}" in body else body.rstrip() + "\n\n" + opt
    left = validators.PLACEHOLDER_RE.findall(body)
    if left:
        raise ValueError("unfilled placeholders: " + ", ".join(sorted(set(left))))
    return draft.get("subject") or "", body.strip()

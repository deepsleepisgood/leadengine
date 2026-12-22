"""Checks on every drafted message (section 10.2). The model proposes, code decides.

validate(draft, ctx) runs every code check (all but the verifier) and returns one result per check:
{"check", "passed", "detail"}. Any failed check holds the draft for a person. verify(draft, ctx) is the
second model call (5.10): it can only block, never approve something a code check blocked.

Checks scan only what the MODEL wrote: placeholders ({{SLOTS}}, {{FIRST_NAME}}, ...) and code-built blocks
(draft["blocks"]) are filled later by writers.render() from structured data.

The editable lists live in knowledge/: allowed_claims.md, forbidden_phrases.txt, link_allowlist.txt."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from .. import config as core_config
from .. import db
from ..outreach import grounding, settings
from . import config

# Setting (module constant, read from the environment): where the knowledge files live.
KNOWLEDGE_DIR = Path(os.getenv("FLOW_KNOWLEDGE_DIR") or (core_config.ROOT / "knowledge"))

PLACEHOLDERS = ("ANSWER", "ASKED_NOTE", "FIRST_NAME", "SLOTS", "SIGNATURE", "OPTOUT", "CHANGE_BLOCK", "LINK")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Z_]+)\s*\}\}")
SLOTS_TOKEN = "{{SLOTS}}"

CTA = {"call", "question", "none"}
NEXT_ACTIONS = {"wait_for_reply", "offer_slots", "park_with_date", "ask_referral", "hand_to_human"}
OUTCOMES = {"ack_only", "accepted", "countered", "cancel_ack", "missed_call", "join_help", "holding"}
HANDOFF_REASONS = {"limit_reached", "risk_flag", "hot_lead_declined", "no_confirmation", "unclear", "other"}
VERIFIER_KEYS = ("answers_what_was_asked", "no_unsupported_claims", "single_clear_ask", "no_forbidden_content",
                 "matches_state_goal", "tone_ok", "no_other_lead_data")
HANDOFF_KEYS = ("headline", "who", "why_qualified", "where_it_stands", "last_message", "what_they_care_about",
                "objections", "suggested_next_move", "do_not", "handoff_reason")
DRAFT_KEYS = ("subject", "body", "claims_used", "cta", "next_action", "needs_human", "risk_flags", "model_json",
              "prompt_name", "prompt_version")

# Per kind: word limit on the model's text (outside slots/placeholders/blocks) and whether {{SLOTS}} is required.
KINDS = {
    "follow_up": {"max_words": 110, "slots": False},
    "conversation": {"max_words": 150, "slots": False},
    "slot_offer": {"max_words": 70, "slots": True},
    "slot_nudge": {"max_words": 50, "slots": True},
    "closing": {"max_words": 60, "slots": False},
    "win_back": {"max_words": 90, "slots": False},
    "courtesy_close": {"max_words": 40, "slots": False},
    "booked_change": {"max_words": 40, "slots": None},      # slots only for countered / missed_call
    "handoff_summary": {"max_words": None, "slots": False, "email": False},
}
SLOT_OUTCOMES = {"countered", "missed_call"}


# --- knowledge files ------------------------------------------------------------------------------
def read_knowledge(name: str) -> str:
    p = KNOWLEDGE_DIR / name
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def _lines(name: str) -> list[str]:
    return [ln.strip() for ln in read_knowledge(name).splitlines() if ln.strip() and not ln.strip().startswith("#")]


def allowed_claims() -> list[str]:
    """Bullet lines of knowledge/allowed_claims.md."""
    return [ln[1:].strip() for ln in read_knowledge("allowed_claims.md").splitlines()
            if ln.strip().startswith(("-", "*"))]


def forbidden_patterns() -> list[tuple[str, re.Pattern]]:
    out = []
    for ln in _lines("forbidden_phrases.txt"):
        if ln.lower().startswith("re:"):
            try:
                out.append((ln, re.compile(ln[3:].strip(), re.I)))
            except re.error:
                continue
        else:
            esc = re.escape(ln.lower())
            pre = r"\b" if ln[:1].isalnum() else ""
            post = r"\b" if ln[-1:].isalnum() else ""
            out.append((ln, re.compile(pre + esc + post, re.I)))
    return out


def link_allowlist() -> set[str]:
    return {ln.lower().lstrip(".") for ln in _lines("link_allowlist.txt")}


# --- small text helpers ---------------------------------------------------------------------------
def text_of(x) -> str:
    """Flatten strings / lists / dicts (thread rows, evidence index, ...) into plain text."""
    if x is None:
        return ""
    if isinstance(x, str):
        return x
    if isinstance(x, (int, float)):
        return str(x)
    if isinstance(x, dict):
        return "\n".join(text_of(v) for v in x.values())
    if isinstance(x, (list, tuple, set)):
        return "\n".join(text_of(v) for v in x)
    return str(x)


def strip_placeholders(text: str) -> str:
    return PLACEHOLDER_RE.sub(" ", text or "")


def model_text(draft: dict) -> str:
    """What the model wrote (body without placeholders). Code blocks are separate (draft["blocks"])."""
    return strip_placeholders(draft.get("body") or "")


def word_count(text: str) -> int:
    return len(re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", strip_placeholders(text)))


def evidence_index(ctx: dict) -> dict:
    ev = ctx.get("evidence") or {}
    if isinstance(ev, list):
        return {str(e.get("id")): e for e in ev if isinstance(e, dict) and e.get("id")}
    return ev if isinstance(ev, dict) else {}


def _company(ctx: dict) -> dict:
    return ctx.get("company") or {}


def _contact(ctx: dict) -> dict:
    return ctx.get("contact") or {}


def offered_text(ctx: dict) -> str:
    """Rendered text of the offered slots (and any code-built change block): the only place times may come from."""
    parts = [text_of(ctx.get("offered_slots")), text_of(ctx.get("slots_text")), text_of(ctx.get("change_block"))]
    return "\n".join(p for p in parts if p)


def haystack(ctx: dict) -> str:
    """Everything a draft may draw facts from: this thread's inputs plus allowed_claims.md."""
    co, ct = _company(ctx), _contact(ctx)
    parts = [
        text_of([{k: e.get(k) for k in ("text", "label", "url")} if isinstance(e, dict) else e
                 for e in evidence_index(ctx).values()]),
        text_of(ctx.get("product_facts")), text_of(ctx.get("thread")), text_of(ctx.get("latest_reply")),
        text_of(ctx.get("first_email")), text_of(ctx.get("previous_followups")), text_of(ctx.get("thread_subject")),
        text_of(ctx.get("score_and_reasons")), text_of(ctx.get("what_the_agent_tried")),
        co.get("name") or "", co.get("domain") or "", co.get("website") or "",
        ct.get("name") or "", ct.get("title") or "", ctx.get("first_name") or "",
        settings.SENDER_NAME, settings.SENDER_TITLE, f"{config.CALL_MINUTES} minutes",
        str(ctx.get("duration") or ""), "\n".join(allowed_claims()),
    ]
    return "\n".join(p for p in parts if p)


def _res(check: str, passed: bool, detail: str = "") -> dict:
    return {"check": check, "passed": bool(passed), "detail": detail or ("ok" if passed else "failed")}


# --- 1. schema ------------------------------------------------------------------------------------
def _is_str(x) -> bool:
    return isinstance(x, str)


def model_schema_error(prompt_name: str, obj, ctx: dict | None = None) -> str | None:
    """Schema check for a model's raw JSON answer (used as resilience.llm_json schema_check). None = valid."""
    ctx = ctx or {}
    if not isinstance(obj, dict):
        return "the answer must be a JSON object"
    errs = []

    def need(key, test, what):
        if key not in obj:
            errs.append(f"missing field '{key}'")
        elif not test(obj[key]):
            errs.append(f"field '{key}' must be {what}")

    flags = lambda: need("risk_flags", lambda v: isinstance(v, list), "a list")  # noqa: E731
    human = lambda: need("needs_human", lambda v: isinstance(v, bool), "true or false")  # noqa: E731
    if prompt_name in ("follow_up", "conversation", "slot_offer", "slot_nudge", "win_back"):
        need("subject", _is_str, "a string")
        need("body", lambda v: _is_str(v) and v.strip(), "a non-empty string")
        human(), flags()
    if prompt_name in ("follow_up", "conversation", "win_back"):
        need("claims_used", lambda v: isinstance(v, list) and all(_is_str(i) for i in v), "a list of evidence ids")
        need("cta", lambda v: v in CTA, "one of call|question|none")
    if prompt_name == "conversation":
        need("next_action", lambda v: v in NEXT_ACTIONS, "one of " + "|".join(sorted(NEXT_ACTIONS)))
        if obj.get("park_until") is not None and not _is_str(obj.get("park_until")):
            errs.append("field 'park_until' must be a date string or null")
    if prompt_name in ("slot_offer", "slot_nudge") and _is_str(obj.get("body")):
        c = obj["body"].count(SLOTS_TOKEN)
        if c != 1:
            errs.append(f"the body must contain {SLOTS_TOKEN} exactly once (found {c})")
    if prompt_name == "booked_change":
        need("opening", _is_str, "a string")
        need("closing", _is_str, "a string")
        human(), flags()
        if _is_str(obj.get("opening")) and _is_str(obj.get("closing")):
            n = word_count(obj["opening"] + " " + obj["closing"])
            if n >= 40:
                errs.append(f"opening and closing are {n} words; must be under 40")
    if prompt_name == "handoff":
        for k in HANDOFF_KEYS:
            if k in ("why_qualified", "what_they_care_about", "objections", "do_not"):
                need(k, lambda v: isinstance(v, list), "a list")
            elif k == "handoff_reason":
                need(k, lambda v: v in HANDOFF_REASONS, "one of " + "|".join(sorted(HANDOFF_REASONS)))
            else:
                need(k, _is_str, "a string")
    if prompt_name == "verifier":
        for k in VERIFIER_KEYS:
            need(k, lambda v: isinstance(v, bool), "true or false")
        need("reasons", lambda v: isinstance(v, list), "a list")
    # Word limits per message type (5.x): checked here too, so the single repair call can fix them.
    if prompt_name in ("follow_up", "conversation", "slot_offer", "slot_nudge", "win_back") and _is_str(obj.get("body")):
        lim = KINDS[prompt_name]["max_words"]
        n = word_count(obj["body"])
        if n >= lim:
            errs.append(f"the body is {n} words outside the placeholders; must be under {lim}")
    return "; ".join(errs) or None


def check_schema(draft: dict, ctx: dict) -> dict:
    kind = draft.get("kind") or ctx.get("kind")
    spec = KINDS.get(kind)
    if not spec:
        return _res("schema", False, f"unknown message kind {kind!r}")
    probs = [f"missing field '{k}'" for k in DRAFT_KEYS if k not in draft]
    if not isinstance(draft.get("claims_used", []), list):
        probs.append("claims_used must be a list")
    if not isinstance(draft.get("risk_flags", []), list):
        probs.append("risk_flags must be a list")
    if not isinstance(draft.get("needs_human", False), bool):
        probs.append("needs_human must be true or false")
    if draft.get("cta") not in CTA:
        probs.append(f"cta {draft.get('cta')!r} not in call|question|none")
    if draft.get("next_action") is not None and draft.get("next_action") not in NEXT_ACTIONS:
        probs.append(f"next_action {draft.get('next_action')!r} not allowed")
    if kind == "booked_change" and draft.get("outcome") not in OUTCOMES:
        probs.append(f"outcome {draft.get('outcome')!r} not in {'|'.join(sorted(OUTCOMES))}")
    body = draft.get("body") or ""
    if spec.get("email", True):
        if not body.strip():
            probs.append("empty body")
        lim = spec["max_words"]
        n = word_count(body)
        if lim and n >= lim:
            probs.append(f"{n} words outside placeholders (limit: under {lim} for {kind})")
        for ph in PLACEHOLDER_RE.findall(body):
            if ph not in PLACEHOLDERS:
                probs.append(f"unknown placeholder {{{{{ph}}}}}")
        need_slots = spec["slots"] if spec["slots"] is not None else draft.get("outcome") in SLOT_OUTCOMES
        c = body.count(SLOTS_TOKEN)
        if need_slots and c != 1:
            probs.append(f"body must contain {SLOTS_TOKEN} exactly once (found {c})")
        if not need_slots and c:
            probs.append(f"{SLOTS_TOKEN} is not allowed in a {kind} email")
    if not draft.get("fallback") and draft.get("model_json"):
        err = model_schema_error(draft.get("prompt_name") or "", draft["model_json"], ctx)
        if err:
            probs.append("model JSON: " + err)
    return _res("schema", not probs, "; ".join(probs))


# --- 2. grounding ---------------------------------------------------------------------------------
FRAMEWORK_RE = re.compile(
    r"\b(SOC\s?[123](?:\s+Type\s+(?:I{1,2}|[12]))?|ISO(?:/IEC)?\s?\d{4,5}|HIPAA|HITRUST|GDPR|CCPA|CPRA|PCI(?:[\s-]?DSS)?|"
    r"NIST(?:\s?(?:CSF|800-\d+))?|FedRAMP|CMMC|SOX|DORA|NIS\s?2|CSA\s?STAR|TISAX|Cyber\s?Essentials|"
    r"FERPA|GLBA|PIPEDA|DPDP|LGPD|ISAE\s?3402|SSAE\s?18)\b", re.I)
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()\"']+|\b(?:[a-z0-9-]+\.)+(?:com|io|ai|org|net|co|in|dev|app|us|uk|de|so)"
                    r"\b(?:/[^\s<>()\"']*)?", re.I)
EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
CURRENCY_RE = re.compile(r"(?:[$€£₹¥]\s?\d|\b\d[\d,.]*\s?(?:usd|eur|gbp|inr|dollars|euros|rupees|lakh|crore)\b|"
                         r"\b(?:usd|eur|gbp|inr|rs\.?)\s?\d)", re.I)
# Capitalised words that are not names of customers, products or companies.
COMMON_CAPS = set("""i i'm i'll i've i'd sprinto re hi hello thanks thank ok okay mr ms mrs dr monday tuesday wednesday
thursday friday saturday sunday january february march april may june july august september october november
december english""".split())


def _norm(s: str) -> str:
    return re.sub(r"[\s/_-]+", "", (s or "").lower())


def _clean_url(u: str) -> str:
    return u.rstrip(".,;:!?)'\"").lower()


def _proper_nouns(text: str) -> list[str]:
    """Capitalised words that are not the first word of a sentence (likely names: customers, products, tools)."""
    out = []
    for sent in re.split(r"(?<=[.?!:;])\s+|\n+|\s[-–—•]\s", text):
        toks = re.findall(r"[A-Za-z][A-Za-z0-9&'’.+-]*", sent)
        for t in toks[1:]:
            w = t.strip(".'’-")
            if len(w) > 1 and (w[0].isupper() or (w.isupper() and len(w) >= 2)):
                out.append(w)
    return out


def check_grounding(draft: dict, ctx: dict) -> list[dict]:
    text = model_text(draft)
    full = (draft.get("subject") or "") + "\n" + text if not ctx.get("thread_subject") else text
    hay = haystack(ctx)
    hay_l, hay_n = hay.lower(), _norm(hay)
    hay_words = set(re.findall(r"[a-z0-9&'’+-]+", hay_l))
    probs = []
    allowed_nums = grounding._numbers(hay)
    for n in sorted(grounding._numbers(full) - allowed_nums):
        probs.append(f"number '{n}' is not in the inputs or allowed claims")
    for m in FRAMEWORK_RE.finditer(full):
        if _norm(m.group(0)) not in hay_n:
            probs.append(f"framework/certification '{m.group(0)}' is not in the inputs or allowed claims")
    for u in URL_RE.findall(full):
        if _clean_url(u) not in hay_l:
            probs.append(f"URL '{_clean_url(u)}' is not in the inputs")
    for e in EMAIL_RE.findall(full):
        if e.lower() not in hay_l:
            probs.append(f"email address '{e}' is not in the inputs")
    seen = set()
    for w in _proper_nouns(full):
        wl = re.sub(r"'s$", "", w.lower().replace("’", "'"))
        if wl in COMMON_CAPS or wl in seen or FRAMEWORK_RE.fullmatch(w):
            continue
        seen.add(wl)
        if wl not in hay_words and _norm(w) not in hay_n:
            probs.append(f"name '{w}' (customer, product or company?) is not in the inputs")
    results = [_res("grounding", not probs, "; ".join(probs))]

    # claims_used: every id exists and belongs to this company; statements about the company need an id.
    idx = evidence_index(ctx)
    cid = _company(ctx).get("id")
    cprobs = []
    for i in draft.get("claims_used") or []:
        ev = idx.get(i)
        if not ev:
            cprobs.append(f"evidence id '{i}' does not exist for this company")
        elif cid is not None and ev.get("company_id") not in (None, cid):
            cprobs.append(f"evidence id '{i}' belongs to another company")
    name = (_company(ctx).get("name") or "").strip()
    prospect_ids = [i for i in draft.get("claims_used") or [] if (idx.get(i) or {}).get("kind", "prospect") != "sprinto"]
    stated = [x for x in re.split(r"(?<=[.!?])\s+", text) if re.search(r"\b" + re.escape(name) + r"\b", x, re.I)
              and not x.rstrip().endswith("?")] if name else []
    if stated and not prospect_ids:   # D113: naming them in a question ("Is any deal at X waiting?") is no claim
        cprobs.append(f"mentions {name} without an evidence id in claims_used")
    results.append(_res("claims", not cprobs, "; ".join(cprobs)))
    return results


AMOUNT_RE = re.compile(r"[$€£₹¥]\s?(\d[\d,.]*\s?(?:mn|mln|million|bn|billion|m|b|k)?)\b", re.I)


def _amounts_from_prospect(text: str, ctx: dict) -> bool:
    """D113: "$25M Series B" or "companies up to $5B in revenue" are facts about the lead, not Sprinto pricing.
    True only when every money amount in the text is a $-style amount that also appears in the lead's own
    evidence (never Sprinto evidence); anything else still counts as pricing."""
    from ..outreach.grounding import normalize_amounts
    amounts = AMOUNT_RE.findall(text)
    if not amounts or len(amounts) != len(CURRENCY_RE.findall(text)):
        return False
    src = " ".join(json.dumps(e, ensure_ascii=False, default=str) for e in evidence_index(ctx).values()
                   if isinstance(e, dict) and e.get("kind", "prospect") != "sprinto")
    src = normalize_amounts(src.replace(",", ""))
    units = r"(?:thousand|million|billion)"

    def found(a: str) -> bool:     # "$20" must not match "$20M": the number AND its unit (or no unit) must agree
        n = normalize_amounts(a.replace(",", "")).strip()
        num, _, unit = n.partition(" ")
        pat = (r"(?<![\d.])" + re.escape(num) + (r"\s*" + re.escape(unit) + r"\b" if unit
                                                   else r"(?![\d.]*\s*" + units + r"\b)(?![\d])"))
        return re.search(pat, src) is not None
    return all(found(a) for a in amounts)


# --- 3. forbidden content and links -----------------------------------------------------------------
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]")


def check_forbidden(draft: dict, ctx: dict) -> list[dict]:
    text = (draft.get("subject") or "") + "\n" + model_text(draft)
    probs = []
    for label, pat in forbidden_patterns():
        if pat.search(text):
            probs.append(f"forbidden phrase: {label}")
    if EMOJI_RE.search(text):
        probs.append("contains an emoji")
    if "!" in text:
        probs.append("contains an exclamation mark")
    if CURRENCY_RE.search(text) and not ctx.get("pricing_allowed") and not _amounts_from_prospect(text, ctx):
        probs.append("mentions a price or currency amount (pricing is not shareable)")
    if draft.get("attachments"):
        probs.append("has attachments")
    allow = link_allowlist()
    lprobs = []
    for u in URL_RE.findall(text):
        u = _clean_url(u)
        host = re.sub(r"^(?:https?://)?(?:www\.)?", "", u).split("/")[0].split(":")[0]
        if not any(host == d or host.endswith("." + d) for d in allow):
            lprobs.append(f"link to {host} is not on the allowlist")
    return [_res("forbidden", not probs, "; ".join(probs)), _res("links", not lprobs, "; ".join(lprobs))]


# --- 4. structure -------------------------------------------------------------------------------------
REQUEST_RE = re.compile(r"\b(let me know|reply with|reply to this|just reply|please (?:reply|send|share|book|pick|confirm|"
                        r"let)|feel free to|suggest another|name any|pick (?:a|any) time|book a time|grab (?:a )?time|"
                        r"send me|share (?:your|a))\b", re.I)
CALL_RE = re.compile(r"\b(call|chat|talk|speak|conversation|meet|meeting|walk you through|compare notes|demo)\b", re.I)
GREETING_RE = re.compile(r"^\s*(hi|hello|hey|dear|good (?:morning|afternoon|evening)|greetings)\b(?!\s*\{\{FIRST_NAME\}\})",
                         re.I)
SIGNOFF_RE = re.compile(r"(?im)^\s*(best|best regards|kind regards|regards|thanks|many thanks|cheers|sincerely|"
                        r"warm regards|warmly|talk soon)\s*,?\s*$")


def asks(text: str) -> list[str]:
    """Sentences that ask the reader for something: questions and explicit requests."""
    out = []
    for s in re.split(r"(?<=[.?!])\s+|\n+", strip_placeholders(text)):
        s = s.strip()
        if s and (s.endswith("?") or REQUEST_RE.search(s)):
            out.append(s)
    return out


def check_structure(draft: dict, ctx: dict) -> dict:
    kind = draft.get("kind")
    body = draft.get("body") or ""
    text = model_text(draft)
    probs = []
    q = text.count("?")
    if q > 2:
        probs.append(f"{q} question marks (at most 2)")
    a = asks(text)
    cta = draft.get("cta")
    if kind in ("slot_offer", "slot_nudge") or (kind == "booked_change" and draft.get("outcome") in SLOT_OUTCOMES):
        limit = 2 if (kind == "slot_offer" and ctx.get("lead_timezone_known") is False) else 1
        if not 1 <= len(a) <= limit:
            probs.append(f"{len(a)} asks; a slot email asks once for a number (plus the time zone if unknown)")
    elif kind in ("follow_up", "conversation", "win_back"):
        if cta == "call":
            if len(a) != 1:
                probs.append(f"{len(a)} asks (exactly one, matching cta=call)")
            elif not CALL_RE.search(a[0]):
                probs.append("the ask does not match cta=call")
        elif cta == "question":
            if len(a) != 1 or not a[0].endswith("?"):
                probs.append(f"{len(a)} asks (exactly one question, matching cta=question)")
        elif len(a) > 1:
            probs.append(f"{len(a)} asks (cta=none allows at most one soft ask)")
        elif a and CALL_RE.search(a[0]):
            probs.append(f"cta=none but the email asks for a call: {a[0][:60]!r}")
    elif kind != "handoff_summary" and len(a) > 1:
        probs.append(f"{len(a)} asks (at most one)")
    if kind != "handoff_summary":
        if GREETING_RE.search(body):
            probs.append("the model wrote a greeting (code adds it)")
        if SIGNOFF_RE.search(body) or (settings.SENDER_NAME and settings.SENDER_NAME.lower() in body.lower()):
            probs.append("the model wrote a sign-off or signature (code adds it)")
        if re.search(r"\bunsubscribe\b", body, re.I) or (settings.OPT_OUT_LINE and settings.OPT_OUT_LINE[:30].lower()
                                                         in body.lower()):
            probs.append("the model wrote an opt-out line (code adds it)")
        if settings.POSTAL_ADDRESS and settings.POSTAL_ADDRESS.lower() in body.lower():
            probs.append("the model wrote the postal address (code adds it)")
    return _res("structure", not probs, "; ".join(probs))


# --- 5. recipient and thread lock -----------------------------------------------------------------------
def _expected_recipient(flow_state: dict) -> str:
    fs = flow_state or {}
    who = fs.get("who") or {}
    for v in (fs.get("contact_email"), who.get("addr"), who.get("email_addr"), who.get("email")):
        if isinstance(v, str) and "@" in v:
            return v.strip().lower()
    ks = who.get("known_senders") or []
    return (ks[0] if ks else "").strip().lower()


def check_recipient(to, flow_state: dict) -> dict:
    """The To address must be exactly the thread's contact: one address, no cc/bcc, no lists."""
    if isinstance(to, (list, tuple)):
        if len(to) != 1:
            return _res("recipient", False, f"{len(to)} recipients; exactly one allowed")
        to = to[0]
    to = (to or "").strip().lower()
    expected = _expected_recipient(flow_state)
    if not to:
        return _res("recipient", False, "no recipient")
    if re.search(r"[,;\s]", to) or to.count("@") != 1:
        return _res("recipient", False, f"'{to}' is not a single address")
    if not expected:
        return _res("recipient", False, "the flow has no contact address to compare with")
    if to != expected:
        return _res("recipient", False, f"'{to}' is not the thread's contact ({expected})")
    return _res("recipient", True, f"to {to}")


def reply_subject(thread_subject: str) -> str:
    s = (thread_subject or "").strip()
    return s if re.match(r"(?i)^re:\s", s) else f"Re: {s}"


def check_thread_lock(draft: dict, ctx: dict) -> list[dict]:
    out = []
    fs = ctx.get("flow_state") or {}
    to = draft.get("to")
    if to is not None or fs:
        r = check_recipient(to, fs if _expected_recipient(fs) else {"contact_email": _contact(ctx).get("email")})
        if draft.get("cc") or draft.get("bcc"):
            r = _res("recipient", False, "cc/bcc are not allowed")
        out.append(r)
    else:
        out.append(_res("recipient", True, "no recipient on the draft yet; check_recipient runs at send time"))
    ts = ctx.get("thread_subject")
    if ts:
        want = reply_subject(ts)
        ok = (draft.get("subject") or "") == want
        out.append(_res("thread_lock", ok, f"subject {'is' if ok else 'must be'} {want!r}"))
    return out


# --- 6. language and tone ---------------------------------------------------------------------------
EN_WORDS = set("""the a an and or to of in on for with is are be it that this you your we i our me my at by from as
not no do does have has will would can could if so but about what when how which who there their they them
thanks thank call time week happy help just one more any all here let know sure get see works work""".split())
ACRONYMS = set("""SOC ISO HIPAA GDPR PCI DSS CCPA NIST CEO CTO CISO CFO COO VP GRC API SAAS AWS GCP HR IT DPA NDA SSO
MFA FAQ IST EST PST UTC GMT CET BST SGT EDT PDT URL USA UK EU AI ML""".split())


def detect_language(text: str) -> str | None:
    """'en', 'other' or None (too short to tell). A deliberately simple heuristic."""
    words = re.findall(r"[^\W\d_]+", (text or "").lower())
    if len(words) < 6:
        return None
    letters = "".join(words)
    if sum(1 for ch in letters if ord(ch) > 127) / max(1, len(letters)) > 0.3:
        return "other"
    return "en" if sum(1 for w in words if w in EN_WORDS) / len(words) >= 0.12 else "other"


def check_language_tone(draft: dict, ctx: dict) -> list[dict]:
    text = model_text(draft)
    want = ctx.get("lead_language") or detect_language(text_of(ctx.get("latest_reply"))) or "en"
    want = "en" if str(want).lower().startswith("en") else "other"
    got = detect_language(text)
    lang_ok = got is None or got == want
    out = [_res("language", lang_ok, f"draft looks {got or 'too short to tell'}, lead writes "
                                     f"{'English' if want == 'en' else 'another language'}")]
    hay = haystack(ctx)
    caps = sorted({w for w in re.findall(r"\b[A-Z]{3,}\b", text) if w not in ACRONYMS and w not in hay})
    out.append(_res("tone", not caps, ("ALL CAPS words: " + ", ".join(caps)) if caps else "ok"))
    return out


# --- 7. times -----------------------------------------------------------------------------------------
_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
TIME_RES = [
    re.compile(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)", re.I),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b", re.I),
    re.compile(r"\b" + _MON + r"\s+\d{1,2}(?:st|nd|rd|th)?\b", re.I),
    re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON + r"(?=\W|$)", re.I),
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:T[\d:]+Z?)?\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"),
    re.compile(r"\b(?:tomorrow|tonight|noon|midnight)\b", re.I),
    re.compile(r"\b(?:IST|EST|EDT|PST|PDT|CST|CDT|CET|CEST|GMT|UTC|BST|SGT|AEST|JST)\b"),
]


def times_in(text: str) -> list[str]:
    found = []
    for rx in TIME_RES:
        found += [m.group(0) for m in rx.finditer(text or "")]
    return found


def _slot_dicts(ctx: dict) -> list[dict]:
    off = ctx.get("offered_slots")
    return [s for s in off if isinstance(s, dict)] if isinstance(off, list) else []


def check_times(draft: dict, ctx: dict) -> dict:
    """Times may only come from the offered slots (code inserts them through {{SLOTS}}). The model's own text
    is checked with a basic pattern scan; when slot dicts are given and the body has {{SLOTS}}, the body is
    rendered and Agent D's slots.check_times_in_text compares it with the exact offered set."""
    text = (draft.get("subject") or "") + "\n" + model_text(draft)
    offered = offered_text(ctx)
    dicts = _slot_dicts(ctx)
    slot_mod = None
    try:
        from . import slots as slot_mod
    except Exception:
        slot_mod = None
    lead_tz, my_tz = ctx.get("lead_tz"), ctx.get("my_tz") or config.MY_TZ
    rendered = ""
    if dicts and slot_mod is not None:
        try:
            rendered = str(slot_mod.render(dicts, lead_tz, my_tz))
        except Exception:
            rendered = ""
    allowed = (offered + "\n" + rendered).lower()
    probs = [f"time/date '{t}' is not in the offered slots" for t in dict.fromkeys(times_in(text))
             if t.lower() not in allowed]
    body = draft.get("body") or ""
    if dicts and slot_mod is not None and SLOTS_TOKEN in body and rendered:
        full = strip_placeholders(body.replace(SLOTS_TOKEN, "\n" + rendered + "\n"))
        try:
            probs += [str(p) for p in slot_mod.check_times_in_text(full, dicts, lead_tz, my_tz) or []]
        except Exception as e:     # a broken check must hold, not pass
            probs.append(f"slot time check failed: {type(e).__name__}")
    probs = list(dict.fromkeys(probs))
    return _res("times", not probs, "; ".join(probs))


# --- 9. isolation and 10. calendar privacy ----------------------------------------------------------------
def _contains(text: str, needle: str) -> bool:
    needle = (needle or "").strip()
    if len(needle) < 3:
        return False
    return re.search(r"(?<![\w@.])" + re.escape(needle) + r"(?![\w@])", text, re.I) is not None


def _own_names(ctx: dict) -> set[str]:
    co, ct = _company(ctx), _contact(ctx)
    return {s.strip().lower() for s in (co.get("name"), ct.get("name"), ct.get("email"), ctx.get("first_name")) if s}


def _scan_text(draft: dict) -> str:
    return "\n".join([draft.get("subject") or "", model_text(draft), text_of((draft.get("blocks") or {}))])


def check_isolation(draft: dict, ctx: dict) -> dict:
    text, own = _scan_text(draft), _own_names(ctx)
    hits = [n for n in ctx.get("other_flow_names") or [] if isinstance(n, str) and n.strip().lower() not in own
            and _contains(text, n)]
    return _res("isolation", not hits, ("mentions another lead: " + ", ".join(hits)) if hits else "ok")


GENERIC_TITLES = {"call", "busy", "meeting", "hold", "sync", "event", "block", "focus", "tentative"}


def check_calendar_privacy(draft: dict, ctx: dict) -> dict:
    text, own = _scan_text(draft), _own_names(ctx)
    hits = []
    for t in ctx.get("calendar_titles") or []:
        t = text_of(t).strip()
        if t and t.lower() not in GENERIC_TITLES and t.lower() not in own and _contains(text, t):
            hits.append(f"event title '{t}'")
    for a in ctx.get("calendar_attendees") or []:
        vals = [a.get("email"), a.get("name")] if isinstance(a, dict) else [a]
        for v in vals:
            if isinstance(v, str) and v.strip().lower() not in own and _contains(text, v):
                hits.append(f"attendee '{v}'")
    return _res("calendar_privacy", not hits, "; ".join(hits) or "ok")


# --- public API ---------------------------------------------------------------------------------------------
def validate(draft: dict, ctx: dict) -> list[dict]:
    """Every 10.2 check except the verifier. Results are stored in validation_results when draft has an id."""
    ctx = ctx or {}
    kind = draft.get("kind") or ctx.get("kind")
    draft = {**draft, "kind": kind}
    results = [check_schema(draft, ctx)]
    if KINDS.get(kind, {}).get("email", True):
        results += check_grounding(draft, ctx)
        results += check_forbidden(draft, ctx)
        results.append(check_structure(draft, ctx))
        results += check_thread_lock(draft, ctx)
        results += check_language_tone(draft, ctx)
        results.append(check_times(draft, ctx))
    results.append(check_isolation(draft, ctx))
    results.append(check_calendar_privacy(draft, ctx))
    if draft.get("id"):
        store_results(draft["id"], results)
    return results


def passed(results: list[dict]) -> bool:
    return all(r.get("passed") for r in results)


def hold_reason(results: list[dict]) -> str | None:
    bad = [f"{r['check']}: {r['detail']}" for r in results if not r.get("passed")]
    return "; ".join(bad) or None


def _now_iso() -> str:
    try:
        from . import clock
        return clock.now_iso()
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def store_results(draft_id: int, results: list[dict]) -> int:
    at = _now_iso()
    with db.connect() as c:
        c.executemany("INSERT INTO validation_results (draft_id, check_name, passed, detail, created_at) "
                      "VALUES (?, ?, ?, ?, ?)",
                      [(draft_id, r["check"], 1 if r.get("passed") else 0, str(r.get("detail") or "")[:1000], at)
                       for r in results])
    return len(results)


def _llm(name, version, prompt, **kw):
    try:
        from . import resilience
    except ImportError:
        return None
    try:
        return resilience.llm_json(name, version, prompt, **kw)
    except Exception:          # any failure = no model answer; the caller holds the draft
        return None


def verify(draft: dict, ctx: dict, code_results: list[dict] | None = None) -> list[dict]:
    """Second model call (5.10), temperature 0, VERIFIER_MODEL if set. Can only block: no answer = held.
    If code checks already failed, the call is skipped (no tokens spent on a draft that is held anyway)."""
    from . import prompts
    ctx = ctx or {}
    if code_results is not None and not passed(code_results):
        res = [_res("verifier", False, "skipped: code checks already failed")]
    else:
        version, text = prompts.load("verifier")
        _, rules = prompts.load("shared")
        # D104: show the verifier the email as the lead will read it. Code-built blocks (the booked time and link)
        # are filled in; other placeholders are labelled. It used to see a bare {{CHANGE_BLOCK}} and hold correct
        # confirmations for "never states the time".
        view = str(draft.get("body") or "")
        for k, v in (draft.get("blocks") or {}).items():
            if v:
                view = view.replace("{{" + k + "}}", f"[inserted by code from the calendar booking: {v}]")
        view = (view.replace("{{SLOTS}}", "[numbered list of the offered times, inserted by code from the calendar]")
                    .replace("{{LINK}}", "[the meeting link, inserted by code]")
                    .replace("{{CHANGE_BLOCK}}", "[the booked time and link, inserted by code]")
                    .replace("{{FIRST_NAME}}", "[first name]").replace("{{SIGNATURE}}", "[signature]")
                    .replace("{{OPTOUT}}", "[opt-out line]"))
        blocks = {
            "draft": json.dumps({"subject": draft.get("subject"), "body": view,
                                 "cta": draft.get("cta"), "next_action": draft.get("next_action")}, ensure_ascii=False),
            "thread": text_of(ctx.get("thread")) + ("\n" + text_of(ctx.get("latest_reply")) if ctx.get("latest_reply") else ""),
            "evidence": "\n".join(f"[{i}] {text_of((e or {}).get('text') if isinstance(e, dict) else e)}"
                                  for i, e in evidence_index(ctx).items()),
            "product_facts": text_of(ctx.get("product_facts")),
            "state_goal": text_of(ctx.get("state_goal")) or draft.get("kind") or "",
            "rules": rules,
        }
        prompt = text + "\n\n" + "\n\n".join(f"<{k}>\n{v}\n</{k}>" for k, v in blocks.items())
        out = _llm("verifier", version, prompt, flow_id=ctx.get("flow_id"),
                   schema_check=lambda o: model_schema_error("verifier", o), temperature=0.0,
                   model=config.VERIFIER_MODEL or None)
        if not isinstance(out, dict) or model_schema_error("verifier", out):
            res = [_res("verifier", False, "verifier unavailable: held for a person")]
        else:
            reasons = "; ".join(text_of(r) for r in out.get("reasons") or [])
            res = [_res(f"verifier:{k}", out[k] is True, "ok" if out[k] is True else (reasons or "verifier said false"))
                   for k in VERIFIER_KEYS]
    if draft.get("id"):
        store_results(draft["id"], res)
    return res

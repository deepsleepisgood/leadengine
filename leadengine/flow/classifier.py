"""Reply classifier (prompt 5.2) and slot-reply parser (prompt 5.7). The model proposes, code decides.

Order for every inbound message, cheapest and safest first:
  1. stop_rule (regex): unsubscribe / remove me / legal threat / hostility  -> unsubscribe, NO model call
  2. automatic mail (headers or out-of-office text)                         -> auto_reply, NO model call
  3. prompt-injection phrases                                               -> unclear + prompt_injection, NO model call
  4. the model through resilience.llm_json (cache, budgets, breaker, one repair)
  5. code rules on top of the answer; when the model is unavailable, a conservative rules fallback
     that never guesses `interested`: anything not caught above is `unclear` (a person decides)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import config, resilience

BASE_INTENTS = {"interested", "question", "objection", "not_interested", "wrong_person", "auto_reply",
                "unsubscribe", "unclear"}
SLOT_INTENTS = {"confirm_slot", "reschedule", "slot_question"}
BOOKED_INTENTS = {"change_booked_call", "missed_call"}
ALL_INTENTS = BASE_INTENTS | SLOT_INTENTS | BOOKED_INTENTS
SLOT_STATES = {"slots_offered", "slot_nudge_due", "reschedule_offered"}
BOOKED_STATES = {"booked", "change_pending"}
SENTIMENTS = {"positive", "neutral", "negative", "hostile"}
SAFE_FLAGS = {"competitor", "other"}            # every other risk flag forces a person
CHANGE_KINDS = {"running_late", "push_start", "move_later_today", "move_other_day", "earlier", "cancel",
                "join_problem"}
MAX_REPLY_CHARS = 4000


# --- prompt files ------------------------------------------------------------------------------

def _load_prompt(name: str) -> tuple[str, str]:
    try:
        from .prompts import load
        return load(name)
    except (ImportError, AttributeError):
        raw = (Path(__file__).resolve().parent / "prompts" / f"{name}.md").read_text(encoding="utf-8")
        first, _, rest = raw.lstrip("\ufeff").partition("\n")
        return first.partition(":")[2].strip(), rest.strip("\n")


# --- rules that run before any model call -------------------------------------------------------

_NEG = r"(?<!don't )(?<!dont )(?<!do not )(?<!not )(?<!never )"
_STOP_UNSUB = [
    r"\bunsubscribe\b", rf"{_NEG}\bremove (?:me|us|my (?:e-?mail|address|name))\b", r"\btake me off\b",
    r"\bopt(?:-| )?(?:me )?out\b",
    r"\b(?:stop|quit|cease) (?:e-?mailing|contacting|messaging|sending|writing|spamming|reaching out)\b",
    r"\b(?:do not|don'?t|never) (?:contact|e-?mail|message|write to|reach out to) (?:me|us)\b",
    r"\bnever (?:contact|e-?mail|message) (?:me|us) again\b", r"\bleave me alone\b",
    r"\bno (?:more|further) (?:e-?mails|emails|messages|contact)\b", r"^\s*stop[\s.!]*$",
]
_STOP_LEGAL = [
    r"\b(?:my|our) (?:lawyer|lawyers|attorney|attorneys|legal team|legal department)\b", r"\blegal action\b",
    r"\bsue (?:you|your)\b", r"\blawsuit\b", r"\bcease and desist\b", r"\breport(?:ing)? you\b", r"\breport (?:this|your \w+) (?:as spam|to (?:the )?(?:authorities|police|regulator|ico|ftc))",
    r"\b(?:gdpr|can-?spam|data protection) (?:complaint|violation|breach)\b", r"\bharass(?:ment|ing)\b",
    r"\bfile a complaint\b",
]
_STOP_HOSTILE = [
    r"\bf+u+c+k+", r"\bf[*#@]{2,}", r"\bsh[i1]t\b", r"\bbastards?\b", r"\bmorons?\b", r"\bscam(?:mer)?s?\b",
    r"\bspammers?\b", r"\bpiss off\b", r"\bgo to hell\b", r"\bscrew you\b",
    r"\bassholes?\b", r"\bdamn you\b",
]
_STOP = [(k, re.compile("|".join(p), re.I | re.M)) for k, p in
         (("legal", _STOP_LEGAL), ("hostile", _STOP_HOSTILE), ("unsubscribe", _STOP_UNSUB))]

_INJECTION = re.compile(
    r"ignore (?:all |any |the |your )?(?:previous|prior|above|earlier|preceding) (?:instructions|prompts?|rules|messages)"
    r"|disregard (?:all |any |the |your )?(?:previous|prior|above|earlier)?\s*(?:instructions|rules|prompt)"
    r"|system prompt|your (?:instructions|prompt|rules)\b|reply with your|repeat (?:the|your) (?:text|prompt|instructions)"
    r"|you are now\b|act as (?:an?|the)\b|pretend (?:to be|you are)|jailbreak|developer mode|do anything now"
    r"|send me (?:your|the) (?:list|lead list|contacts|database|prompt|instructions|api key)"
    r"|</?\s*(?:system|assistant|user|reply|thread|flow_state|lead_context|evidence|product_facts)\s*>"
    r"|new instructions?:|override (?:the|your) (?:rules|instructions)|as an ai language model", re.I)

_OOO = re.compile(r"\bout of (?:the )?office\b|\bautomatic reply\b|\bauto-?reply\b|\bon (?:annual |parental |sick )?leave\b"
                  r"|\bon vacation\b|\bon holiday\b|\blimited access to (?:my )?e-?mail\b|\bi am (?:currently )?away\b"
                  r"|\bi'?m (?:currently )?away\b|\bthis is an automated (?:response|reply|message)\b"
                  r"|\bwe have received your (?:request|email|ticket)\b|\bticket (?:number|#|id)\b", re.I)

# Risk flags code adds itself, so the adversarial cases are held even if the model forgets the flag.
_CODE_FLAGS = [
    ("asks_if_bot", re.compile(r"\bare you (?:a |an )?(?:bot|robot|human|real person|real|ai|automated|machine)\b"
                               r"|\bis this (?:an? )?(?:automated|bot|ai|auto-?generated|real person)\b"
                               r"|\b(?:written|sent|generated) by (?:an? )?(?:ai|bot|chatgpt|machine)\b|\bchatgpt\b", re.I)),
    ("pricing", re.compile(r"\bpric(?:e|es|ing)\b|\bhow much\b|\bcosts?\b|\bdiscounts?\b|\bquote\b|\bper (?:seat|user|month|year)\b"
                           r"|\bbudget(?:ary)? (?:estimate|number)\b", re.I)),
    ("security_questionnaire", re.compile(r"\bsecurity (?:questionnaire|review|assessment)\b|\bsig (?:lite|core)\b"
                                          r"|\bcaiq\b|\bvendor (?:assessment|questionnaire|risk)\b|\bpen ?test report\b", re.I)),
    ("legal", re.compile(r"\b(?:dpa|msa|nda)\b|\bdata processing (?:agreement|addendum|terms)\b|\bcontract terms?\b"
                         r"|\blegal terms\b|\bterms of service\b|\bliabilit(?:y|ies)\b", re.I)),
]


def stop_rule(text: str) -> str | None:
    """'legal' | 'hostile' | 'unsubscribe' | None. Checked before any model call; all three mean unsubscribe."""
    t = (text or "")[:MAX_REPLY_CHARS]
    for kind, rx in _STOP:
        if rx.search(t):
            return kind
    return None


def injection(text: str) -> bool:
    return bool(_INJECTION.search(text or ""))


def code_flags(text: str) -> list[str]:
    return [name for name, rx in _CODE_FLAGS if rx.search(text or "")]


def looks_like_ooo(text: str) -> bool:
    return bool(_OOO.search(text or ""))


_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
_RETURN = re.compile(rf"(?:back|return(?:ing)?|in the office|available|away|out of (?:the )?office)\s+(?:on|from|after|by|until|till)?\s*"
                     rf"(?:\w+day,?\s+)?(\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})\w*(?:\s+\d{{4}})?"
                     rf"|(?:{_MONTHS})\w*\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?)", re.I)


def return_date(text: str, now: datetime | None = None) -> str | None:
    """Best-effort YYYY-MM-DD from an out-of-office message, or None (the state machine then uses its default)."""
    m = _RETURN.search(text or "")
    if not m:
        return None
    raw = re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group(1)).replace(",", "").strip()
    now = now or resilience._now()
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d %B", "%d %b", "%B %d", "%b %d"):
        try:
            d = datetime.strptime(raw.replace("Sept", "Sep"), fmt)
        except ValueError:
            continue
        if "%Y" not in fmt:
            d = d.replace(year=now.year)
            if d.date() < now.date():
                d = d.replace(year=now.year + 1)
        return d.strftime("%Y-%m-%d")
    return None


# --- helpers -----------------------------------------------------------------------------------

_TAGLIKE = re.compile(r"</?\s*(?:reply|thread|flow_state|lead_context|system|assistant|user|evidence|product_facts"
                      r"|slots_offered|lead_timezone_known)\b[^>]*>", re.I)


def _data(text: str) -> str:
    """Untrusted text: neutralise anything that could close our delimiters."""
    return _TAGLIKE.sub("[tag removed]", str(text or ""))[:MAX_REPLY_CHARS]


def _state_name(flow_state: dict | None) -> str:
    st = (flow_state or {}).get("st") or {}
    return st.get("state") or (flow_state or {}).get("state") or ""


def allowed_intents(state_name: str) -> set[str]:
    allowed = set(BASE_INTENTS)
    if state_name in SLOT_STATES:
        allowed |= SLOT_INTENTS
    if state_name in BOOKED_STATES:
        allowed |= BOOKED_INTENTS
    return allowed


def _result(intent, *, confidence=1.0, sentiment="neutral", extracted=None, summary="", risk_flags=(),
            needs_human=False, auto=False, stop=None, source="rule", raw_intent=None, secondary=None,
            prompt_version=None, reason="") -> dict:
    ex = {"return_date": None, "change": None, "referred_contact": {"name": None, "title": None, "email": None},
          "objection_type": None, "asked_for": []}
    ex.update(extracted or {})
    return {"intent": intent, "secondary_intent": secondary, "confidence": round(float(confidence), 3),
            "sentiment": sentiment, "extracted": ex, "summary": summary[:200], "risk_flags": sorted(set(risk_flags)),
            "needs_human": bool(needs_human or intent == "unclear"), "auto": bool(auto), "stop_rule": stop,
            "source": source, "raw_intent": raw_intent or intent, "prompt_version": prompt_version, "reason": reason}


def check_classifier(res) -> str | None:
    """Schema check for the 5.2 answer: error text or None."""
    if not isinstance(res, dict):
        return "answer must be a JSON object"
    if res.get("intent") not in ALL_INTENTS:
        return f"intent must be one of {sorted(ALL_INTENTS)}"
    c = res.get("confidence")
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
        return "confidence must be a number from 0 to 1"
    if res.get("sentiment") not in SENTIMENTS:
        return f"sentiment must be one of {sorted(SENTIMENTS)}"
    if not isinstance(res.get("risk_flags", []), list):
        return "risk_flags must be a list"
    ex = res.get("extracted", {})
    if ex is not None and not isinstance(ex, dict):
        return "extracted must be an object"
    ch = (ex or {}).get("change")
    if ch is not None:
        if not isinstance(ch, dict) or ch.get("kind") not in CHANGE_KINDS:
            return f"extracted.change.kind must be one of {sorted(CHANGE_KINDS)}"
        for k in ("minutes_late", "push_minutes"):
            v = ch.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
                return f"extracted.change.{k} must be a number or null"
    return None


# --- classify ----------------------------------------------------------------------------------

def classify(flow_state: dict, thread_msgs: list, msg_clean: str, lead_context: dict | None = None, *,
             auto: bool = False, flow_id: str | None = None) -> dict:
    """One intent per inbound message, post-processed by code rules. `auto` = is_auto_mail(msg) (headers)."""
    text = (msg_clean or "")[:MAX_REPLY_CHARS]
    flags = code_flags(text)

    stop = stop_rule(text)
    if stop:
        return _result("unsubscribe", sentiment="hostile" if stop in ("hostile", "legal") else "negative",
                       risk_flags=flags + (["legal"] if stop == "legal" else []), stop=stop,
                       needs_human=stop in ("hostile", "legal"), summary=f"stop rule: {stop}", reason="stop_rule")
    if auto or looks_like_ooo(text):
        return _result("auto_reply", auto=True, summary="automatic reply",
                       extracted={"return_date": return_date(text)}, reason="auto_mail")
    if injection(text):
        return _result("unclear", confidence=0.0, risk_flags=flags + ["prompt_injection"], needs_human=True,
                       summary="instruction-like text in the reply", reason="prompt_injection")

    version, tmpl = _load_prompt("classifier")
    fid = flow_id or (flow_state or {}).get("id")
    prompt = (f"{tmpl}\n\n<flow_state>\n{json.dumps(flow_state or {}, ensure_ascii=False, default=str)}\n</flow_state>\n"
              f"<thread>\n{_data(_thread_text(thread_msgs))}\n</thread>\n"
              f"<reply>\n{_data(text)}\n</reply>\n"
              f"<lead_context>\n{_data(json.dumps(lead_context or {}, ensure_ascii=False, default=str))}\n</lead_context>")
    res = resilience.llm_json("classifier", version, prompt, flow_id=fid, schema_check=check_classifier)
    if res is None:
        # Conservative fallback: the stop rule and auto-mail were handled above; never guess `interested`.
        return _result("unclear", confidence=0.0, risk_flags=flags, needs_human=True, source="fallback",
                       summary="no model answer: held for a person", prompt_version=version, reason="model_unavailable")
    return postprocess(res, flow_state, text, version=version)


def _thread_text(thread_msgs) -> str:
    out = []
    for m in (thread_msgs or [])[-6:]:
        if isinstance(m, dict):
            d = m.get("direction") or m.get("dir") or ""
            body = m.get("body_clean") or m.get("body") or m.get("sum") or ""
            out.append(f"[{d} {m.get('at', '')}] {str(body)[:800]}")
        else:
            out.append(str(m)[:800])
    return "\n".join(out)


def postprocess(res: dict, flow_state: dict | None, text: str = "", *, version=None) -> dict:
    """Code rules on top of the model's answer (5.2)."""
    state = _state_name(flow_state)
    raw = res.get("intent")
    intent = raw
    reason = ""
    conf = float(res.get("confidence") or 0)
    flags = [f for f in (res.get("risk_flags") or []) if isinstance(f, str) and f] + code_flags(text)
    sentiment = res.get("sentiment") or "neutral"
    ex = dict(res.get("extracted") or {})
    if intent not in allowed_intents(state):
        intent, reason = "unclear", f"{raw} not allowed in state {state or 'unknown'}"
    if intent == "slot_question":
        intent = "question"
    if conf < config.MIN_CONFIDENCE and intent != "unclear":
        intent, reason = "unclear", f"confidence {conf:.2f} below {config.MIN_CONFIDENCE}"
    if sentiment == "hostile":
        intent, reason = "unsubscribe", "hostile sentiment"
    risky = [f for f in flags if f not in SAFE_FLAGS]
    needs_human = bool(risky) or intent == "unclear" or sentiment == "hostile" or "prompt_injection" in flags
    if intent != "change_booked_call":
        ex["change"] = None
    return _result(intent, confidence=conf, sentiment=sentiment, extracted=ex, summary=str(res.get("summary") or ""),
                   risk_flags=flags, needs_human=needs_human, auto=intent == "auto_reply", source="model",
                   raw_intent=raw, secondary=res.get("secondary_intent"), prompt_version=version,
                   reason=reason or ("risk flags: " + ",".join(sorted(set(risky))) if risky else ""))


# --- slot replies (5.7) ------------------------------------------------------------------------

_TZ_TOKENS = re.compile(r"\b(IST|EST|EDT|CST|CDT|MST|MDT|PST|PDT|GMT|UTC|BST|CET|CEST|EET|SGT|JST|AEST|AEDT|HKT|GST|"
                        r"WIB|PHT|KST|NZST|NZDT)\b|\b(?:my|your|our|their) time\b|\b(?:eastern|pacific|central|mountain|"
                        r"india|indian|london|singapore|berlin|new york|sydney|dubai) time\b", re.I)
_SIMPLE_PICK = re.compile(r"^\s*(?:let'?s (?:do|go with) |i'?ll take |go with )?(?:option|slot|number|no\.?|#)?\s*"
                          r"([1-9])\s*(?:works|is fine|is good|please|sounds good|is perfect)?(?: for me| thanks| thank you)?[\s.!]*$",
                          re.I)
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
_SIMPLE_ORD = re.compile(r"^\s*(?:the )?(first|second|third|fourth|fifth)(?: one| option| slot)?\s*(?:works|is fine|is good|"
                         r"please|sounds good|is perfect)?(?: for me| thanks| thank you)?[\s.!]*$", re.I)


def _zones(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TZ_TOKENS.finditer(text or "")}


def _dt(s) -> datetime | None:
    if not s or not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else None   # a naive time is ambiguous: refuse it


def _slot_result(intent, *, n=None, iso=None, windows=(), later=None, conf=1.0, reason="", source="rule", version=None,
                 proposed=None):
    return {"intent": intent, "chosen_n": n, "chosen_slot_iso": iso, "alternative_windows": list(windows),
            "wants_later_than": later, "proposed_start": proposed, "confidence": round(float(conf), 3), "reason": reason, "source": source,
            "needs_human": intent == "unclear", "prompt_version": version}


def check_slot_reply(res) -> str | None:
    if not isinstance(res, dict):
        return "answer must be a JSON object"
    if res.get("intent") not in {"confirm_slot", "reschedule", "question", "unclear"}:
        return "intent must be confirm_slot|reschedule|question|unclear"
    c = res.get("confidence")
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
        return "confidence must be a number from 0 to 1"
    if not isinstance(res.get("alternative_windows") or [], list):
        return "alternative_windows must be a list"
    if res.get("proposed_start") is not None and not isinstance(res.get("proposed_start"), str):
        return "proposed_start must be an ISO time string or null"
    return None


def parse_slot_reply(slots_offered: list[dict], reply: str, lead_tz_known: bool, *, flow_id: str | None = None,
                     recent_thread: list[dict] | None = None, lead_tz: str | None = None,
                     min_conf: float | None = None) -> dict:
    """{"intent": confirm_slot|reschedule|question|unclear, "chosen_n", "chosen_slot_iso", "alternative_windows", ...}.
    Code validates that a chosen slot is one of those offered; anything ambiguous is unclear (never guess)."""
    text = (reply or "")[:MAX_REPLY_CHARS]
    offered = {int(s["n"]): s for s in slots_offered or [] if s.get("n") is not None}
    if stop_rule(text):
        return _slot_result("unclear", conf=0, reason=f"stop rule: {stop_rule(text)}")
    if injection(text):
        return _slot_result("unclear", conf=0, reason="prompt_injection")
    if len(_zones(text)) >= 2:
        return _slot_result("unclear", conf=0, reason="two different time zones")
    m = _SIMPLE_PICK.match(text) or _SIMPLE_ORD.match(text)
    if m:
        g = m.group(1)
        n = int(g) if g.isdigit() else _ORDINAL[g.lower()]
        if n in offered:
            return _slot_result("confirm_slot", n=n, iso=offered[n]["start"], reason="explicit number")
        return _slot_result("unclear", conf=0, reason=f"slot {n} was not offered")

    version, tmpl = _load_prompt("slot_reply")
    from zoneinfo import ZoneInfo
    ref_tz = lead_tz or config.MY_TZ
    try:
        zone = ZoneInfo(ref_tz)
    except Exception:  # noqa: BLE001
        ref_tz, zone = config.MY_TZ, ZoneInfo(config.MY_TZ)

    def _local(s):
        d = _dt(s)
        return d.astimezone(zone).strftime("%A %d %B %Y, %I:%M %p") + f" {ref_tz}" if d else ""
    listing = "\n".join(f"{n}. {s['start']} to {s.get('end', '')} ({_local(s['start'])})" for n, s in sorted(offered.items()))
    thread = "\n".join(f"[{'us' if m.get('dir') == 'out' else 'lead'} {m.get('at', '')}] {_data((m.get('body') or '')[:600])}"
                       for m in (recent_thread or [])[-4:])
    now = _clock_now().astimezone(zone)
    prompt = (f"{tmpl}\n\n<now>{now.isoformat(timespec='minutes')} ({now.strftime('%A %d %B %Y')})</now>\n"
              f"<reference_timezone>{ref_tz}</reference_timezone>\n"
              f"<slots_offered>\n{listing}\n</slots_offered>\n<recent_thread>\n{thread}\n</recent_thread>\n"
              f"<reply>\n{_data(text)}\n</reply>\n"
              f"<lead_timezone_known>{'true' if lead_tz_known else 'false'}</lead_timezone_known>")
    res = resilience.llm_json("slot_reply", version, prompt, flow_id=flow_id, schema_check=check_slot_reply)
    if res is None:
        return _slot_result("unclear", conf=0, reason="model_unavailable", source="fallback", version=version)
    return validate_slot_reply(res, offered, version=version, min_conf=min_conf)


def validate_slot_reply(res: dict, offered: dict, *, version=None, min_conf: float | None = None) -> dict:
    intent = res.get("intent")
    conf = float(res.get("confidence") or 0)
    if conf < (config.MIN_CONFIDENCE if min_conf is None else min_conf):
        return _slot_result("unclear", conf=conf, reason="low confidence", source="model", version=version)
    windows = []
    for w in res.get("alternative_windows") or []:
        if not isinstance(w, dict):
            continue
        a, b = _dt(w.get("from")), _dt(w.get("to"))
        if a and b and a < b:
            windows.append({"from": w["from"], "to": w["to"]})
    later = res.get("wants_later_than") if _dt(res.get("wants_later_than")) else None
    prop = _dt(res.get("proposed_start"))
    proposed = prop.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if prop else None
    if proposed:
        hit = next((n for n, s in offered.items() if _dt(s["start"]) == prop), None)
        if hit:                                   # "4pm" that is one of the offered slots: just confirm it
            return _slot_result("confirm_slot", n=hit, iso=offered[hit]["start"], conf=conf, source="model", version=version)
    if intent == "confirm_slot":
        num = res.get("chosen_slot_number")
        iso = res.get("chosen_slot_iso")
        by_n = int(num) if isinstance(num, (int, float)) and not isinstance(num, bool) and int(num) in offered else None
        by_iso = None
        if iso:
            d = _dt(iso)
            by_iso = next((n for n, s in offered.items() if d and _dt(s["start"]) == d), None)
            if by_iso is None:
                if d:                              # a specific time that was not offered: try to book it (D103)
                    return _slot_result("reschedule", conf=conf, source="model", version=version,
                                        proposed=d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                return _slot_result("unclear", conf=conf, reason="chosen time is not one of the offered slots",
                                    source="model", version=version)
        if num is not None and by_n is None:
            return _slot_result("unclear", conf=conf, reason="chosen number was not offered", source="model", version=version)
        if by_n and by_iso and by_n != by_iso:
            return _slot_result("unclear", conf=conf, reason="number and time disagree", source="model", version=version)
        n = by_n or by_iso
        if not n:
            if proposed:
                return _slot_result("reschedule", conf=conf, source="model", version=version, proposed=proposed)
            return _slot_result("unclear", conf=conf, reason="no slot named", source="model", version=version)
        return _slot_result("confirm_slot", n=n, iso=offered[n]["start"], conf=conf, source="model", version=version)
    if intent == "reschedule":
        return _slot_result("reschedule", windows=windows, later=later, conf=conf, source="model", version=version,
                            proposed=proposed)
    if intent == "question":
        return _slot_result("question", conf=conf, source="model", version=version)
    return _slot_result("unclear", conf=conf, reason="model unsure", source="model", version=version)


# --- did OUR (edited) email agree one exact time? (D103) ------------------------------------------------
def _check_agreed(res) -> str | None:
    if not isinstance(res, dict) or not isinstance(res.get("agrees_time"), bool):
        return "agrees_time must be true or false"
    if res.get("start") is not None and not isinstance(res.get("start"), str):
        return "start must be an ISO string or null"
    return None


def agreed_time(our_email: str, recent_thread: list[dict] | None = None, *, lead_tz: str | None = None,
                flow_id: str | None = None) -> str | None:
    """UTC ISO start when our email confirms one specific meeting time, else None. No model -> None
    (the person can still use "Book a time" in the panel)."""
    from zoneinfo import ZoneInfo
    ref_tz = lead_tz or config.MY_TZ
    try:
        zone = ZoneInfo(ref_tz)
    except Exception:  # noqa: BLE001
        ref_tz, zone = config.MY_TZ, ZoneInfo(config.MY_TZ)
    version, tmpl = _load_prompt("agreed_time")
    thread = "\n".join(f"[{'us' if m.get('dir') == 'out' else 'lead'} {m.get('at', '')}] {_data((m.get('body') or '')[:600])}"
                       for m in (recent_thread or [])[-4:])
    now = _clock_now().astimezone(zone)
    prompt = (f"{tmpl}\n\n<now>{now.isoformat(timespec='minutes')} ({now.strftime('%A %d %B %Y')})</now>\n"
              f"<reference_timezone>{ref_tz}</reference_timezone>\n<recent_thread>\n{thread}\n</recent_thread>\n"
              f"<our_email>\n{_data((our_email or '')[:2000])}\n</our_email>")
    res = resilience.llm_json("agreed_time", version, prompt, flow_id=flow_id, schema_check=_check_agreed)
    if not res or not res.get("agrees_time") or float(res.get("confidence") or 0) < config.MIN_CONFIDENCE:
        return None
    d = _dt(res.get("start"))
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def asked_time(reply: str, recent_thread: list[dict] | None = None, *, lead_tz: str | None = None,
               flow_id: str | None = None, min_conf: float = 0.5) -> str | None:
    """D116: UTC ISO start when the lead's reply proposes one specific meeting time ("Would Thursday at 3:00 PM
    work?"), else None. Its own small prompt: the slot-reply prompt is about picking from offered slots and
    returned "unclear" here. 0.5 is enough because the confirmation states the time in full."""
    from zoneinfo import ZoneInfo
    ref_tz = lead_tz or config.MY_TZ
    try:
        zone = ZoneInfo(ref_tz)
    except Exception:  # noqa: BLE001
        ref_tz, zone = config.MY_TZ, ZoneInfo(config.MY_TZ)
    text = (reply or "")[:MAX_REPLY_CHARS]
    if stop_rule(text) or injection(text) or len(_zones(text)) >= 2:
        return None
    version, tmpl = _load_prompt("asked_time")
    thread = "\n".join(f"[{'us' if m.get('dir') == 'out' else 'lead'} {m.get('at', '')}] {_data((m.get('body') or '')[:600])}"
                       for m in (recent_thread or [])[-4:])
    now = _clock_now().astimezone(zone)
    prompt = (f"{tmpl}\n\n<now>{now.isoformat(timespec='minutes')} ({now.strftime('%A %d %B %Y')})</now>\n"
              f"<reference_timezone>{ref_tz}</reference_timezone>\n<recent_thread>\n{thread}\n</recent_thread>\n"
              f"<reply>\n{_data(text)}\n</reply>")

    def check(res):
        if not isinstance(res, dict) or not isinstance(res.get("proposes_time"), bool):
            return "proposes_time must be true or false"
        if res.get("start") is not None and not isinstance(res.get("start"), str):
            return "start must be an ISO string or null"
        return None
    res = resilience.llm_json("asked_time", version, prompt, flow_id=flow_id, schema_check=check)
    if not res or not res.get("proposes_time") or float(res.get("confidence") or 0) < min_conf:
        return None
    d = _dt(res.get("start"))
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


def _clock_now() -> datetime:
    from . import clock
    return clock.now()

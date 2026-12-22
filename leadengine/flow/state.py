"""The flow state object (section 2A) and the lead state machine (section 2, 6, 7A, 10.1).

`apply(state, event) -> (new_state, effects)` is the ONLY way a flow changes. It is pure: no I/O, no
clock reads (it uses event["at"]), no randomness except a jitter seeded by the flow id, so replaying the
event log always gives the same snapshot. Effects are instructions the engine executes through the
outbox; `apply` never sends, books or writes anything itself.

Every move must be listed in TRANSITIONS. An event that is not listed (or a handler result that is not
one of the listed targets) leaves the state unchanged and asks a person (queue effect)."""
from __future__ import annotations

import copy
import json
from datetime import timedelta

from . import clock, config

V = 1

# --- states -------------------------------------------------------------------------------------------
STATES = ("drafted", "sent", "awaiting_reply", "follow_up_due", "conversing", "interested", "slots_offered",
          "slot_nudge_due", "booked", "change_pending", "reschedule_offered", "call_held", "no_show",
          "handed_to_human", "paused", "closed_not_interested", "closed_no_response", "closed_wrong_person",
          "closed_cancelled", "suppressed")
TERMINAL = frozenset({"call_held", "closed_not_interested", "closed_no_response", "closed_wrong_person",
                      "closed_cancelled", "suppressed"})
GOAL = frozenset({"booked"})                       # still accepts change events, but needs no timer
HUMAN_STATES = ("handed_to_human", "paused")       # owner = human: no automation until a human event
EARLY = ("sent", "awaiting_reply", "follow_up_due", "conversing")
SLOT_STATES = ("interested", "slots_offered", "slot_nudge_due", "reschedule_offered")
BOOKED_STATES = ("booked", "change_pending")
NON_TERMINAL = tuple(s for s in STATES if s not in TERMINAL)
AGENT_OPEN = tuple(s for s in NON_TERMINAL if s not in HUMAN_STATES)

# --- CRM stages (section 8) ---------------------------------------------------------------------------
NEW, EMAILED, REPLIED, CONVERSING_S, INTERESTED_S, BOOKED_S = (
    "New lead", "Emailed", "Replied", "Conversing", "Interested", "Call booked")
QUALIFIED = "Qualified, needs a person"
CLOSED_NI, CLOSED_NR, SUPPRESSED_S = "Closed, not interested", "Closed, no response", "Suppressed"
STAGE_OF = {"drafted": NEW, "sent": EMAILED, "awaiting_reply": EMAILED, "follow_up_due": EMAILED,
            "conversing": CONVERSING_S, "interested": INTERESTED_S, "slots_offered": INTERESTED_S,
            "slot_nudge_due": INTERESTED_S, "booked": BOOKED_S, "change_pending": BOOKED_S,
            "reschedule_offered": BOOKED_S, "call_held": BOOKED_S, "no_show": INTERESTED_S,
            "closed_not_interested": CLOSED_NI, "closed_no_response": CLOSED_NR, "closed_wrong_person": REPLIED,
            "closed_cancelled": CLOSED_NI, "suppressed": SUPPRESSED_S}

# --- vocabularies -------------------------------------------------------------------------------------
INTENTS = ("interested", "question", "slot_question", "objection", "not_interested", "wrong_person",
           "auto_reply", "unsubscribe", "unclear", "confirm_slot", "reschedule", "change_booked_call",
           "missed_call")
SENT_KINDS = ("first_touch", "follow_up", "reply", "slot_offer", "slot_nudge", "closing", "booked_change",
              "confirmation", "clarify", "courtesy", "win_back")
EXEMPT_GAP = frozenset({"confirmation", "booked_change"})   # may go out inside the 24 h gap
TIMER_KINDS = ("follow_up", "slot_nudge", "resume", "hold_expired", "no_show_check")
HUMAN_ACTIONS = ("pause", "resume", "take_over", "close", "park", "convince", "mark_held", "mark_no_show",
                 "add_sender")
BOOKING_DECISIONS = ("accepted", "countered", "escalated", "ack_only", "cancel", "missed", "join_help")
AGENT_NEXT = ("wait_for_reply", "offer_slots", "park_with_date", "ask_referral", "hand_to_human")
BENIGN_RISK = frozenset({"competitor", "other"})
URGENT_RISK = frozenset({"hostile", "legal", "legal_threat", "complaint"})
PURPOSES = ("classifier", "follow_up", "conversation", "slots", "booked_change", "handoff")
COURTEOUS = frozenset({"positive", "polite", "courteous", "friendly"})

SUM_MAX = 120


# =====================================================================================================
# TRANSITIONS (10.1): (state, event_kind) -> {"to": [...], "actions": [...]}
# event_kind: first_drafted | sent | inbound:<intent> | inbound:risk | timer:<kind> | agent_reply |
#             slots_offered | slot_reply | booked | booking_change | human:<action> | handoff | watchdog |
#             step_failed | bounce | complaint
# =====================================================================================================
TRANSITIONS: dict[tuple[str, str], dict] = {}


def _t(states, kind, to, actions):
    for s in ([states] if isinstance(states, str) else states):
        targets = [s if x == "=" else x for x in to]
        TRANSITIONS[(s, kind)] = {"to": sorted(set(targets)), "actions": list(actions)}


def _build_table() -> None:
    H = "handed_to_human"
    _t("drafted", "first_drafted", ["="], ["none"])
    _t(("drafted", "sent"), "sent", ["awaiting_reply"], ["schedule_follow_up"])
    _t(("awaiting_reply", "follow_up_due", "conversing"), "sent", ["=", "awaiting_reply"], ["record_send"])
    _t(SLOT_STATES + ("no_show",), "sent", ["=", "slots_offered"], ["record_send"])
    _t(BOOKED_STATES + HUMAN_STATES + tuple(TERMINAL - {"suppressed"}), "sent", ["="], ["record_send"])

    # inbound, early part of the thread
    _t(EARLY, "inbound:interested", ["interested"], ["offer_slots"])
    _t(EARLY, "inbound:question", ["conversing", H], ["draft_reply"])
    _t(EARLY, "inbound:objection", ["conversing", H], ["draft_reply", "hand_to_human"])
    _t(EARLY + SLOT_STATES, "inbound:not_interested", ["closed_not_interested", "conversing", H],
       ["close", "win_back", "hand_to_human"])
    _t(EARLY + SLOT_STATES, "inbound:wrong_person", ["closed_wrong_person"], ["add_contact"])
    _t(EARLY + SLOT_STATES, "inbound:auto_reply", ["paused"], ["pause"])
    # booking stage
    _t(SLOT_STATES, "inbound:interested", ["=", "slots_offered"], ["parse_slot_reply"])
    _t(SLOT_STATES, "inbound:confirm_slot", ["=", "slots_offered"], ["parse_slot_reply"])
    _t(SLOT_STATES, "inbound:reschedule", ["=", "slots_offered"], ["parse_slot_reply"])
    _t(SLOT_STATES, "inbound:question", ["=", "slots_offered", H], ["draft_reply"])
    _t(SLOT_STATES, "inbound:objection", ["=", "slots_offered", H], ["draft_reply", "hand_to_human"])
    # after booking (7A)
    _t(BOOKED_STATES + ("no_show",), "inbound:change_booked_call", ["change_pending"], ["booked_change"])
    _t(BOOKED_STATES + ("no_show",), "inbound:missed_call", ["change_pending"], ["booked_change"])
    _t(BOOKED_STATES, "inbound:auto_reply", ["="], ["none"])
    _t(BOOKED_STATES, "inbound:not_interested", [H], ["hand_to_human"])
    # D104: ordinary replies once the call is booked ("Thanks, see you then", "what should I prepare?",
    # "please add my colleague") keep the booking; a question is put in front of a person, nothing is re-offered
    _t(BOOKED_STATES, "inbound:interested", ["="], ["record"])
    _t(BOOKED_STATES, "inbound:question", ["="], ["ask_human"])
    _t(BOOKED_STATES, "inbound:objection", ["="], ["ask_human"])
    _t(BOOKED_STATES, "inbound:wrong_person", [H], ["hand_to_human"])
    # everywhere the agent owns the thread
    _t(("drafted",) + AGENT_OPEN, "inbound:unsubscribe", ["suppressed"], ["suppress"])
    _t(AGENT_OPEN, "inbound:unclear", [H], ["hand_to_human"])
    _t(AGENT_OPEN, "inbound:risk", [H], ["hand_to_human"])
    # one owner per thread: a person owns it, so a reply is only recorded and shown to them
    for intent in INTENTS + ("risk",):
        if intent != "unsubscribe":
            _t(HUMAN_STATES, f"inbound:{intent}", ["="], ["record"])
    _t(HUMAN_STATES + tuple(TERMINAL - {"suppressed"}), "inbound:unsubscribe", ["suppressed"], ["suppress"])
    _t("suppressed", "inbound:unsubscribe", ["="], ["none"])

    # timers
    _t(EARLY, "timer:follow_up", ["=", "follow_up_due", "closed_no_response", "closed_not_interested"],
       ["draft_follow_up", "close"])
    _t(("slots_offered", "slot_nudge_due", "reschedule_offered"), "timer:slot_nudge",
       ["=", "slot_nudge_due", H], ["nudge", "hand_to_human"])
    _t("paused", "timer:resume", list(AGENT_OPEN) + [H], ["resume"])
    _t(("conversing", "follow_up_due", "interested", "slots_offered", "slot_nudge_due", "reschedule_offered",
        "change_pending", "no_show"), "timer:hold_expired",
       ["=", "awaiting_reply", "slots_offered", H], ["redo_step", "hand_to_human"])
    _t(("booked",), "timer:no_show_check", ["="], ["ask_human"])

    # agent decisions after the conversation agent drafted (10.1: next_action must be allowed)
    _t("conversing", "agent_reply", ["=", "interested", "paused", H],
       ["draft_reply", "wait_for_reply", "offer_slots", "park_with_date", "ask_referral", "hand_to_human"])
    _t(SLOT_STATES, "agent_reply", ["=", H], ["offer_slots", "wait_for_reply", "hand_to_human"])

    # booking
    _t(SLOT_STATES + ("change_pending", "no_show"), "slots_offered",
       ["=", "slots_offered", "slot_nudge_due", "reschedule_offered", H], ["send_slots"])
    _t(("slots_offered", "slot_nudge_due", "reschedule_offered"), "slot_reply",
       ["=", "slots_offered", H], ["book", "reoffer", "draft_reply", "hand_to_human"])
    _t(SLOT_STATES + ("change_pending", "no_show"), "booked", ["booked"], ["confirm"])
    _t(EARLY + HUMAN_STATES, "booked", ["booked"], ["confirm"])     # D103: a person booked a time by hand
    _t("change_pending", "booking_change", ["booked", "reschedule_offered", H],
       ["move_event", "counter", "escalate", "acknowledge", "cancel", "reoffer", "resend_link"])

    # people
    _t(tuple(s for s in NON_TERMINAL if s != "paused"), "human:pause", ["paused"], ["pause"])
    _t(HUMAN_STATES, "human:resume", list(AGENT_OPEN) + [H], ["resume"])
    _t(tuple(s for s in NON_TERMINAL if s != "handed_to_human"), "human:take_over", [H], ["take_over"])
    _t("handed_to_human", "human:take_over", ["="], ["take_over"])
    _t(NON_TERMINAL, "human:close", ["closed_not_interested", "closed_cancelled"], ["close"])
    _t(NON_TERMINAL, "human:park", ["paused"], ["park"])
    _t("handed_to_human", "human:convince", ["conversing"], ["draft_reply"])
    _t(BOOKED_STATES + ("no_show", "handed_to_human"), "human:mark_held", ["call_held"], ["close"])
    _t(BOOKED_STATES + ("handed_to_human",), "human:mark_no_show", ["no_show"], ["reoffer"])
    _t(STATES, "human:add_sender", ["="], ["none"])

    # system
    for kind in ("handoff", "watchdog"):
        _t(NON_TERMINAL, kind, [H], ["hand_to_human"])
    _t(NON_TERMINAL, "step_failed", [H], ["hand_to_human"])
    _t(tuple(TERMINAL), "step_failed", ["="], ["ask_human"])
    for kind in ("bounce", "complaint"):
        _t(tuple(s for s in STATES if s != "suppressed"), kind, ["suppressed"], ["suppress"])
        _t("suppressed", kind, ["="], ["none"])


_build_table()


def allowed_actions(state_name: str) -> set[str]:
    out: set[str] = set()
    for (s, _k), rule in TRANSITIONS.items():
        if s == state_name:
            out.update(rule["actions"])
    return out


# =====================================================================================================
# the state object
# =====================================================================================================
def new_state(flow_id: str, company: dict, contact: dict, *, tz=None, tz_src=None, at: str) -> dict:
    company = company or {}
    contact = contact or {}
    email = contact.get("email")
    return {
        "id": flow_id, "rev": 0, "v": V,
        "who": {"co": company.get("id"), "ct": contact.get("id"), "org": company.get("name"),
                "name": contact.get("name"), "role": contact.get("role") or contact.get("title"),
                "tier": (company.get("tier") or "").lower() or None, "score": company.get("score"),
                "email": contact.get("email_status"), "tz": tz, "tz_src": tz_src, "lang": "en",
                "known_senders": [email.lower()] if email else []},
        "st": {"state": "drafted", "stage": NEW, "owner": "agent", "goal": "call_booked", "since": at,
               "next_at": None, "next_act": "none", "urgent": False,
               "last_out": None, "last_in": None, "owes": False, "prev": None, "redo": 0, "offers": 0},
        "n": {"fu": [0, config.MAX_FOLLOWUPS], "rep": [0, config.MAX_AGENT_REPLIES],
              "nudge": [0, config.MAX_SLOT_NUDGES], "resch": [0, config.MAX_RESCHEDULE_ROUNDS],
              "chg": [0, config.MAX_BOOKED_CHANGES]},
        "slots": {"cols": ["n", "start", "end", "status", "hold"], "rows": []},
        "book": {},
        "msgs": {"cols": ["i", "dir", "at", "intent", "conf", "sum"], "rows": []},
        "facts": {"claims": [], "pains": [], "asked": [], "promised": [], "first": None, "hist": []},
        "obj": [],
        "risk": {"flags": [], "inj": False},
        "crm": {"rec": None, "stage": NEW, "synced_rev": 0},
    }


def is_terminal(state: dict) -> bool:
    return state["st"]["state"] in TERMINAL


def is_hot(state: dict) -> bool:
    who = state.get("who") or {}
    if str(who.get("tier") or "").lower() == "hot":
        return True
    try:
        return int(who.get("score") or 0) >= config.HOT_SCORE
    except (TypeError, ValueError):
        return False


def size_bytes(state: dict) -> int:
    return len(json.dumps(state, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode("utf-8"))


def state_hash(state: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(state, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def compact(state: dict) -> dict:
    """Keep the object under FLOW_STATE_MAX_BYTES: oldest message rows fold into facts.hist first."""
    s = state
    rows = s["msgs"]["rows"]
    keep = max(2, config.FLOW_MSGS_KEPT)
    while len(rows) > keep:
        _fold(s, rows.pop(0))
    limit = config.FLOW_STATE_MAX_BYTES
    while size_bytes(s) > limit and len(rows) > 2:
        _fold(s, rows.pop(0))
    if size_bytes(s) > limit:
        f = s["facts"]
        f["hist"] = f.get("hist", [])[-3:]
        for k in ("claims", "pains", "asked", "promised"):
            f[k] = f.get(k, [])[-5:]
        s["slots"]["rows"] = s["slots"]["rows"][-6:]
        if s.get("book"):
            s["book"]["moves"] = s["book"].get("moves", [])[-3:]
        s["obj"] = s["obj"][-4:]
    if size_bytes(s) > limit:
        for r in rows:
            r[5] = (r[5] or "")[:40]
        s["facts"]["hist"] = [h[:40] for h in s["facts"].get("hist", [])][-2:]
    if size_bytes(s) > limit:
        s["facts"]["hist"] = []
        s["slots"]["rows"] = s["slots"]["rows"][-3:]
    return s


def _fold(s: dict, row: list) -> None:
    summary = (row[5] or row[3] or "").strip()
    if summary:
        hist = s["facts"].setdefault("hist", [])
        hist.append(f"{row[1]}:{summary}"[:60])
        del hist[:-5]


def _minimise(s: dict) -> None:
    """A suppressed lead keeps only the flow id, the ids and the suppression fact (2A rule 6)."""
    s["who"] = {"co": s["who"].get("co"), "ct": s["who"].get("ct")}
    s["slots"]["rows"] = []
    s["book"] = {}
    s["msgs"]["rows"] = []
    s["facts"] = {"claims": [], "pains": [], "asked": [], "promised": [], "first": None, "hist": ["suppressed"]}
    s["obj"] = []


# --- projections (2A rule 5) ----------------------------------------------------------------------------
def _last_msgs(s, n):
    return {"cols": list(s["msgs"]["cols"]), "rows": copy.deepcopy(s["msgs"]["rows"][-n:])}


def context_for(state: dict, purpose: str) -> dict:
    s = state
    if purpose == "classifier":
        out = {"who": s["who"], "st": s["st"], "slots": s["slots"], "book": s["book"], "msgs": _last_msgs(s, 4)}
    elif purpose == "follow_up":
        out = {"who": s["who"], "facts": s["facts"], "obj": s["obj"], "n": s["n"],
               "first": s["facts"].get("first")}
    elif purpose == "conversation":
        out = {"who": s["who"], "facts": s["facts"], "obj": s["obj"], "n": s["n"], "msgs": _last_msgs(s, 6)}
    elif purpose == "slots":
        out = {"who": {"tz": s["who"].get("tz"), "tz_src": s["who"].get("tz_src")}, "n": s["n"], "slots": s["slots"]}
    elif purpose == "booked_change":
        out = {"who": s["who"], "st": s["st"], "book": s["book"], "slots": s["slots"], "n": {"chg": s["n"]["chg"]},
               "msgs": _last_msgs(s, 3)}
    elif purpose == "handoff":
        out = {"who": s["who"], "st": s["st"], "n": s["n"], "facts": s["facts"], "obj": s["obj"],
               "book": s["book"], "risk": s["risk"], "msgs": _last_msgs(s, 8)}
    else:
        raise ValueError(f"unknown purpose {purpose!r}")
    out = copy.deepcopy(out)
    out["id"] = s["id"]
    out["purpose"] = purpose
    return out


# --- model state_patch (2A rule 1) -------------------------------------------------------------------------
def _short_list(v, n=10, m=SUM_MAX):
    if not isinstance(v, list):
        return None
    out = [x.strip()[:m] for x in v if isinstance(x, str) and x.strip()]
    return out[:n]


def validate_patch(patch: dict) -> dict:
    """Keep only what the model may touch: facts lists, obj entries, msgs[].sum. Everything else is dropped."""
    if not isinstance(patch, dict):
        return {}
    out: dict = {}
    facts = patch.get("facts")
    if isinstance(facts, dict):
        f = {}
        for k in ("claims", "pains", "asked", "promised"):
            lst = _short_list(facts.get(k))
            if lst is not None:
                f[k] = lst
        if f:
            out["facts"] = f
    obj = patch.get("obj")
    if isinstance(obj, list):
        o = []
        for x in obj[:6]:
            if isinstance(x, dict) and isinstance(x.get("t"), str) and x["t"].strip():
                n = x.get("n", 1)
                o.append({"t": x["t"].strip()[:40], "n": n if isinstance(n, int) and 0 <= n <= 10 else 1,
                          "done": bool(x.get("done", False))})
        if o:
            out["obj"] = o
    msgs = patch.get("msgs")
    if isinstance(msgs, list):
        m = []
        for x in msgs[:8]:
            if isinstance(x, dict) and isinstance(x.get("sum"), str) and x.get("i") is not None \
                    and not isinstance(x.get("i"), (dict, list)):
                m.append({"i": x["i"], "sum": x["sum"].strip()[:SUM_MAX]})
        if m:
            out["msgs"] = m
    return out


def _merge_patch(s: dict, patch: dict) -> None:
    for k, lst in patch.get("facts", {}).items():
        cur = s["facts"].setdefault(k, [])
        for x in lst:
            if x not in cur:
                cur.append(x)
        del cur[:-10]
    for o in patch.get("obj", []):
        ex = next((x for x in s["obj"] if x["t"] == o["t"]), None)
        if ex:
            ex["done"] = ex["done"] or o["done"]        # the model cannot reset a counted objection
        else:
            s["obj"].append(o)
    for m in patch.get("msgs", []):
        for r in s["msgs"]["rows"]:
            if r[0] == m["i"]:
                r[5] = m["sum"]


# =====================================================================================================
# the reducer
# =====================================================================================================
def event_kind(state: dict, event: dict) -> str:
    t = event.get("type")
    d = event.get("data") or {}
    if t == "inbound":
        intent = d.get("intent") or "unclear"
        flags = [f for f in (d.get("risk_flags") or []) if f not in BENIGN_RISK]
        if d.get("stop_rule") or intent == "unsubscribe":
            return "inbound:unsubscribe"
        if d.get("auto"):                       # never answer automatic mail (10.3)
            return "inbound:auto_reply"
        if flags:
            return "inbound:risk"
        try:
            conf = float(d.get("confidence") if d.get("confidence") is not None else 0)
        except (TypeError, ValueError):
            conf = 0.0
        if intent not in INTENTS or intent == "unclear" or conf < config.MIN_CONFIDENCE:
            return "inbound:unclear"
        if intent == "slot_question":
            return "inbound:question"
        return f"inbound:{intent}"
    if t == "timer":
        return f"timer:{d.get('kind')}"
    if t == "human":
        return f"human:{d.get('action')}"
    return str(t)


def apply(state: dict, event: dict) -> tuple[dict, list[dict]]:
    base = copy.deepcopy(state)
    base["rev"] = int(state.get("rev") or 0) + 1
    cur = base["st"]["state"]
    kind = event_kind(base, event)

    if _is_duplicate(base, event):
        return base, []

    rule = TRANSITIONS.get((cur, kind))
    if rule is None:
        return base, [{"do": "queue", "kind": "handoff", "reason": f"transition not allowed: {cur} + {kind}",
                       "urgent": False}]

    s = copy.deepcopy(base)
    effects: list[dict] = []
    at = event.get("at") or s["st"]["since"]
    ctx = _Ctx(s, event, at, effects, cur, kind)
    _HANDLERS[event.get("type")](ctx)

    new = s["st"]["state"]
    if new not in rule["to"]:
        return base, [{"do": "queue", "kind": "handoff",
                       "reason": f"transition not allowed: {cur} -> {new} on {kind}", "urgent": False}]

    st = s["st"]
    if new != cur:
        st["since"] = at
        st["redo"] = 0
    if new in HUMAN_STATES:
        st["owner"] = "human"
    elif new not in TERMINAL:
        st["owner"] = "agent"
    if new in TERMINAL:
        st["next_at"], st["next_act"], st["owes"] = None, "none", False
        if new == "suppressed":
            _minimise(s)
    if ctx.stage:
        st["stage"] = ctx.stage
    elif new != cur:
        if new in HUMAN_STATES:
            pass                                   # keep the stage (handlers set one when it matters)
        else:
            st["stage"] = STAGE_OF.get(new, st["stage"])
    s["crm"]["stage"] = st["stage"]
    effects.append({"do": "crm", "stage": st["stage"]})
    compact(s)
    problems = invariant_errors(s)
    if problems:
        effects.append({"do": "queue", "kind": "watchdog", "reason": "invariant: " + "; ".join(problems),
                        "urgent": False})
    return s, effects


def _is_duplicate(s: dict, event: dict) -> bool:
    t = event.get("type")
    d = event.get("data") or {}
    mid = d.get("msg_id")
    if mid is None or t not in ("inbound", "sent") or d.get("replay"):
        return False
    direction = "in" if t == "inbound" else "out"
    return any(r[0] == mid and r[1] == direction for r in s["msgs"]["rows"])


class _Ctx:
    def __init__(self, s, event, at, effects, cur, kind):
        self.s, self.event, self.at, self.effects, self.cur, self.kind = s, event, at, effects, cur, kind
        self.d = event.get("data") or {}
        self.stage = None
        self.atdt = clock.parse(at)

    # -- helpers
    @property
    def st(self):
        return self.s["st"]

    def go(self, state, stage=None):
        self.st["state"] = state
        if stage:
            self.stage = stage

    def n(self, k):
        return self.s["n"][k]

    def key(self, kind, n):
        return f"{self.s['id']}:{kind}:{n}"

    def write(self, kind, n, purpose):
        eff = {"do": "write", "msg": kind, "step_key": self.key(kind, n), "purpose": purpose}
        self.cancel_outbox()                     # a new message supersedes any queued, unsent draft
        if kind not in EXEMPT_GAP:
            nb = self.gap_until()
            if nb:
                eff["not_before"] = nb
        self.effects.append(eff)

    def gap_until(self):
        last = clock.parse(self.st.get("last_out"))
        if last is None or answering(self.st):
            return None
        until = last + timedelta(hours=config.gap_hours())
        return clock.iso(until) if self.atdt < until else None

    def timer(self, kind, when):
        self.st["next_at"] = clock.iso(when) if when else None
        self.st["next_act"] = kind if when else "none"

    def hold_timer(self, hours=None):
        self.timer("hold_expired", self.atdt + timedelta(hours=hours or config.DRAFT_MAX_AGE_HOURS))

    def tz(self):
        return self.s["who"].get("tz")

    def bdays(self, n, base=None):
        base = base or self.atdt
        due = clock.add_business_days(base, n, self.tz(), self.s["who"].get("holidays", ()))
        return clock.next_send_time(due, self.tz(), config.SEND_WINDOW)

    def cancel_outbox(self):
        if not any(e["do"] == "cancel_outbox" for e in self.effects):
            self.effects.insert(0, {"do": "cancel_outbox"})

    def queue(self, kind, reason, urgent=False):
        self.effects.append({"do": "queue", "kind": kind, "reason": reason, "urgent": bool(urgent)})
        if urgent:
            self.effects.append({"do": "notify", "urgent": True, "reason": reason})

    def held_slots(self):
        return any(r[3] in ("offered", "held") for r in self.s["slots"]["rows"])

    def release_holds(self):
        if self.held_slots():
            for r in self.s["slots"]["rows"]:
                if r[3] in ("offered", "held"):
                    r[3] = "released"
            self.effects.append({"do": "calendar", "op": "release_holds"})

    def handoff(self, reason, *, urgent=False, kind=None, stage=None):
        prev = self.cur
        if prev not in HUMAN_STATES:
            self.st["prev"] = prev
        self.cancel_outbox()
        self.go("handed_to_human")
        self.st["urgent"] = bool(urgent or self.st.get("urgent"))
        self.timer(None, None)
        self.st["owes"] = False
        self.queue(kind or ("urgent" if urgent else "handoff"), reason, urgent)
        if stage:
            self.stage = stage
        elif prev in SLOT_STATES + BOOKED_STATES + ("no_show",):
            self.stage = QUALIFIED
        elif self.st["stage"] in (NEW, EMAILED) and any(r[1] == "in" for r in self.s["msgs"]["rows"]):
            self.stage = REPLIED

    def suppress(self, reason, urgent=False):
        self.cancel_outbox()
        self.release_holds()
        self.effects.append({"do": "suppress", "reason": reason})
        if self.s.get("book", {}).get("ev") and not self.s["book"].get("cancelled") and self.cur in BOOKED_STATES:
            self.queue("urgent", "suppressed lead still has a booked call", True)
        elif urgent:
            self.effects.append({"do": "notify", "urgent": True, "reason": reason})
        self.go("suppressed")

    def add_msg(self, i, direction, intent=None, conf=None, summary=None):
        rows = self.s["msgs"]["rows"]
        rows.append([i, direction, self.at, intent, conf, (summary or "")[:SUM_MAX] or None])

    def offer_slots(self, purpose="offer", **extra):
        self.st["offers"] = int(self.st.get("offers") or 0)
        eff = {"do": "slots", "purpose": purpose}
        eff.update({k: v for k, v in extra.items() if v is not None})
        self.effects.append(eff)
        self.hold_timer()


# --- handlers per event type ------------------------------------------------------------------------------
def _h_first_drafted(c: _Ctx):
    pass


def _h_sent(c: _Ctx):
    d, st = c.d, c.st
    kind = d.get("kind") or "reply"
    c.add_msg(d.get("msg_id"), "out", kind, None, d.get("summary") or kind.replace("_", " "))
    if kind not in EXEMPT_GAP:
        st["last_out"] = c.at
    if kind == "first_touch" and not c.s["facts"].get("first"):
        c.s["facts"]["first"] = d.get("msg_id")
    if kind in ("reply", "slot_offer", "slot_nudge", "booked_change", "confirmation", "clarify", "win_back"):
        st["owes"] = False
    cur = c.cur
    fu, rep, nudge = c.n("fu"), c.n("rep"), c.n("nudge")
    waits = config.FOLLOWUP_WAIT_DAYS or [3]
    ndays = config.SLOT_NUDGE_DAYS or [2]

    if kind == "first_touch" and cur in ("drafted", "sent"):
        c.go("awaiting_reply", EMAILED)
        c.timer("follow_up", c.bdays(waits[0]))
    elif kind == "follow_up":
        fu[0] = min(fu[0] + 1, fu[1])
        if cur in ("follow_up_due", "awaiting_reply", "conversing"):
            if cur == "follow_up_due":
                c.go("awaiting_reply")
            c.timer("follow_up", c.bdays(waits[min(fu[0], len(waits) - 1)]))
    elif kind == "reply":
        rep[0] = min(rep[0] + 1, rep[1])
        for o in c.s["obj"]:
            o["done"] = True
        if cur == "conversing":
            c.timer("follow_up", c.bdays(waits[min(fu[0], len(waits) - 1)]))
        elif cur in ("slots_offered", "slot_nudge_due", "reschedule_offered"):
            c.timer("slot_nudge", c.bdays(ndays[min(nudge[0], len(ndays) - 1)]))
    elif kind == "slot_offer":
        if cur in SLOT_STATES + ("no_show",):
            if cur in ("interested", "slot_nudge_due", "no_show"):
                c.go("slots_offered")
            c.timer("slot_nudge", c.bdays(ndays[min(nudge[0], len(ndays) - 1)]))
    elif kind == "slot_nudge":
        nudge[0] = min(nudge[0] + 1, nudge[1])
        if cur in ("slot_nudge_due", "slots_offered", "reschedule_offered"):
            if cur == "slot_nudge_due":
                c.go("slots_offered")
            c.timer("slot_nudge", c.bdays(ndays[min(nudge[0], len(ndays) - 1)]))
    elif kind == "booked_change" and cur == "reschedule_offered":
        c.timer("slot_nudge", c.bdays(ndays[min(nudge[0], len(ndays) - 1)]))
    elif kind == "win_back" and cur in EARLY:
        c.timer("follow_up", c.bdays(config.WIN_BACK_WAIT_DAYS))   # silence after it: close (see _h_timer)


def _h_inbound(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    intent = d.get("intent")
    if not d.get("replay"):                     # a replay (after Resume) re-handles a reply already recorded
        c.add_msg(d.get("msg_id"), "in", intent, d.get("confidence"), d.get("summary"))
        st["last_in"] = c.at
    flags = [f for f in (d.get("risk_flags") or []) if isinstance(f, str)]
    if flags:
        merged = s["risk"]["flags"]
        for f in flags:
            if f not in merged:
                merged.append(f)
        del merged[:-6]
        if "prompt_injection" in flags:
            s["risk"]["inj"] = True
    if d.get("urgent"):
        st["urgent"] = True
    urgent_risk = bool(URGENT_RISK & set(flags)) or bool(d.get("hostile"))
    k = c.kind
    cur = c.cur

    if k == "inbound:unsubscribe":
        if cur != "suppressed":
            c.suppress("unsubscribe", urgent=urgent_risk)
        return
    if cur in HUMAN_STATES:
        c.queue("handoff", f"new reply while a person owns the thread ({intent})", bool(st.get("urgent")))
        return
    if k == "inbound:risk":
        bad = ", ".join(f for f in flags if f not in BENIGN_RISK)
        c.handoff(f"risk flag: {bad}", urgent=urgent_risk)
        return
    if k == "inbound:unclear":
        c.handoff("unclear reply or low confidence")
        return

    summary = (d.get("summary") or "").strip()
    if cur in BOOKED_STATES and k in ("inbound:interested", "inbound:question", "inbound:objection",
                                      "inbound:wrong_person"):
        if k == "inbound:wrong_person":
            c.handoff("booked lead says they are the wrong person", stage=BOOKED_S)
        elif k != "inbound:interested":
            c.queue("question", f"the lead wrote after booking: {summary or intent}"[:200], bool(st.get("urgent")))
        return                                   # "thanks, see you then": nothing to do, the booking stands
    if k in ("inbound:question", "inbound:objection") and summary:
        asked = s["facts"].setdefault("asked", [])
        if summary[:80] not in asked:
            asked.append(summary[:80])
        del asked[:-6]

    if k == "inbound:interested":
        if cur in EARLY:
            c.cancel_outbox()
            c.go("interested", INTERESTED_S)
            st["owes"] = True
            c.offer_slots("offer")
        else:
            _await_slot_reply(c)
    elif k in ("inbound:confirm_slot", "inbound:reschedule"):
        _await_slot_reply(c)
    elif k == "inbound:question":
        _answer(c)
    elif k == "inbound:objection":
        ex = d.get("extracted") or {}
        t = str(ex.get("objection_type") or ex.get("objection") or ex.get("type") or "other")[:40]
        prior = next((o for o in s["obj"] if o["t"] == t), None)
        if prior:
            prior["n"] += 1
            c.handoff(f"repeated objection: {t}")
            return
        s["obj"].append({"t": t, "n": 1, "done": False})
        _answer(c)
    elif k == "inbound:not_interested":
        if cur in BOOKED_STATES:
            c.handoff("declined after booking", stage=QUALIFIED)
        elif config.WIN_BACK and not st.get("wb") and not d.get("hostile") and not d.get("stop_rule"):
            # D124: the first "no" (any lead, Hot or not) gets one win-back email asking what made it a no
            st["wb"] = True
            c.cancel_outbox()
            c.release_holds()
            st["owes"] = True
            c.go("conversing", CONVERSING_S)
            c.write("win_back", 1, "conversation")
            c.hold_timer()
        elif is_hot(s):
            c.handoff("hot lead declined", stage=REPLIED if cur in EARLY else QUALIFIED)
        else:
            _close_declined(c, courtesy=str(d.get("sentiment") or "").lower() in COURTEOUS)
    elif k == "inbound:wrong_person":
        ex = d.get("extracted") or {}
        ref = ex.get("referral") if isinstance(ex.get("referral"), dict) else ex
        c.cancel_outbox()
        c.release_holds()
        c.effects.append({"do": "contact", "name": ref.get("name"), "title": ref.get("title"),
                          "email": ref.get("email")})
        c.write("courtesy", 1, "conversation")
        c.go("closed_wrong_person", REPLIED)
    elif k == "inbound:auto_reply":
        if cur in BOOKED_STATES:
            return
        ex = d.get("extracted") or {}
        until = None
        try:
            until = clock.parse(ex.get("return_date") or ex.get("until"))
        except (TypeError, ValueError):
            until = None
        if until is None or until <= c.atdt or until > c.atdt + timedelta(days=60):
            until = clock.add_business_days(c.atdt, config.AUTO_REPLY_DEFAULT_PAUSE_DAYS, c.tz())
        c.cancel_outbox()
        st["prev"] = cur
        st["owes"] = False
        c.go("paused")
        c.timer("resume", until)
    elif k in ("inbound:change_booked_call", "inbound:missed_call"):
        st["owes"] = True
        c.go("change_pending")
        c.hold_timer(hours=config.AGENT_OWES_REPLY_ALERT_HOURS)
        if d.get("urgent"):
            c.queue("urgent", f"booked call: {intent}", True)


def _await_slot_reply(c: _Ctx):
    """The lead answered the slots; the engine parses the reply (5.7) and posts a slot_reply event."""
    c.st["owes"] = True
    if c.cur == "slot_nudge_due":
        c.cancel_outbox()
        c.go("slots_offered")
    c.hold_timer()


def _close_declined(c: _Ctx, courtesy: bool = False):
    c.cancel_outbox()
    c.release_holds()
    until = c.atdt + timedelta(days=config.NOT_INTERESTED_COOLDOWN_DAYS)
    c.effects.append({"do": "suppress", "reason": "not_interested", "until": clock.iso(until)})
    if courtesy:
        c.write("courtesy", 1, "conversation")
    c.timer(None, None)
    c.go("closed_not_interested", CLOSED_NI)


def _answer(c: _Ctx):
    rep = c.n("rep")
    if rep[0] >= rep[1]:
        c.handoff("agent reply limit reached")
        return
    c.cancel_outbox()
    c.st["owes"] = True
    if c.cur in EARLY:
        c.go("conversing", CONVERSING_S)
    elif c.cur == "slot_nudge_due":
        c.go("slots_offered")
    c.write("reply", rep[0] + 1, "conversation")
    c.hold_timer()


def _h_timer(c: _Ctx):
    k = c.d.get("kind")
    st, cur = c.st, c.cur
    if k == "follow_up":
        fu = c.n("fu")
        if st.get("owes"):
            c.timer("follow_up", c.bdays(1))            # never chase while we owe the lead a reply
            return
        if st.get("wb"):
            # D124: they said no, got the one win-back email, and went quiet: close, no more emails
            _close_declined(c)
            return
        gap = c.gap_until()
        if gap:
            c.timer("follow_up", clock.parse(gap))
            return
        if fu[0] < fu[1]:
            c.go("follow_up_due")
            c.write("follow_up", fu[0] + 1, "follow_up")
            c.hold_timer()
        else:
            c.cancel_outbox()
            c.write("closing", 1, "follow_up")
            c.go("closed_no_response", CLOSED_NR)
    elif k == "slot_nudge":
        nudge = c.n("nudge")
        if st.get("owes"):
            c.timer("slot_nudge", c.bdays(1))
            return
        if nudge[0] < nudge[1]:
            c.go("slot_nudge_due")
            c.offer_slots("nudge")
        else:
            c.handoff("silent after slots", stage=QUALIFIED)
    elif k == "resume":
        _resume(c)
    elif k == "hold_expired":
        _hold_expired(c)
    elif k == "no_show_check":
        c.queue("no_show_check", "was the call held or missed?")
        c.timer(None, None)


def _resume(c: _Ctx):
    st = c.st
    prev = st.get("prev") or "awaiting_reply"
    st["prev"] = None
    st["owes"] = False
    if prev in EARLY + ("drafted",):
        target = "conversing" if prev == "conversing" else "awaiting_reply"
        c.go(target, STAGE_OF[target])
        waits = config.FOLLOWUP_WAIT_DAYS or [3]      # the normal wait from now, never an instant follow-up
        c.timer("follow_up", c.bdays(waits[min(c.n("fu")[0], len(waits) - 1)]))
    elif prev in SLOT_STATES + ("no_show",):
        c.release_holds()
        c.go("interested", INTERESTED_S)
        c.offer_slots("reoffer")
    elif prev in BOOKED_STATES:
        c.go("booked", BOOKED_S)
        c.timer(None, None)
    else:
        c.handoff(f"resume: no automatic path from {prev}")


def _hold_expired(c: _Ctx):
    """A step that should have finished (draft sent, slots offered, reply parsed) did not. Redo it once,
    then hand to a person: no endless regeneration (token cost)."""
    st, cur = c.st, c.cur
    if cur == "conversing" and not st.get("owes"):
        waits = config.FOLLOWUP_WAIT_DAYS or [3]
        c.timer("follow_up", c.bdays(waits[min(c.n("fu")[0], len(waits) - 1)]))
        return
    if int(st.get("redo") or 0) >= 1 or cur in ("change_pending",) or \
            (cur in ("slots_offered", "reschedule_offered") and st.get("owes")):
        c.handoff(f"step not completed in time ({cur})", urgent=cur == "change_pending")
        return
    st["redo"] = int(st.get("redo") or 0) + 1
    if cur == "follow_up_due":
        c.write("follow_up", c.n("fu")[0] + 1, "follow_up")
        c.hold_timer()
    elif cur == "conversing":
        rep = c.n("rep")
        if rep[0] >= rep[1]:
            c.handoff("agent reply limit reached")
            return
        c.write("reply", rep[0] + 1, "conversation")
        c.hold_timer()
    elif cur == "interested":
        c.offer_slots("offer")
    elif cur == "slot_nudge_due":
        c.offer_slots("nudge")
    elif cur == "no_show":
        c.offer_slots("reoffer")
    else:                                            # slots_offered / reschedule_offered, nothing owed
        ndays = config.SLOT_NUDGE_DAYS or [2]
        c.timer("slot_nudge", c.bdays(ndays[min(c.n("nudge")[0], len(ndays) - 1)]))


def _h_agent_reply(c: _Ctx):
    d, st = c.d, c.st
    na = d.get("next_action")
    _merge_patch(c.s, validate_patch(d.get("state_patch") or {}))
    if na not in AGENT_NEXT or na not in allowed_actions(c.cur):
        c.handoff(f"next_action not allowed here: {na}")
        return
    if d.get("needs_human") or na == "hand_to_human":
        c.handoff("agent asked for a person")
        return
    if na == "offer_slots":
        if c.cur == "conversing":
            c.cancel_outbox()
            c.go("interested", INTERESTED_S)
            st["owes"] = True
            c.offer_slots("offer")
    elif na == "park_with_date":
        until = clock.parse(d.get("park_until")) if d.get("park_until") else None
        if until is None or until <= c.atdt:
            # D123: "maybe next quarter" has no date. The reply (which asks when to check back) still goes out and
            # we wait for their answer, like wait_for_reply; before, the thread stopped for a person.
            return
        st["prev"] = c.cur
        c.go("paused")
        c.timer("resume", until)


def _h_slots_offered(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    slots = [x for x in (d.get("slots") or []) if isinstance(x, dict) and x.get("start")]
    if not slots:
        c.handoff("no valid slots to offer", stage=QUALIFIED)
        return
    purpose = d.get("purpose") or "offer"
    for r in s["slots"]["rows"]:
        if r[3] in ("offered", "held"):
            r[3] = "released"
    for x in slots[:config.SLOTS_OFFERED or 3]:
        s["slots"]["rows"].append([x.get("n"), x.get("start"), x.get("end"),
                                   "held" if x.get("hold") else "offered", x.get("hold")])
    cur = c.cur
    if purpose == "nudge":
        c.write("slot_nudge", c.n("nudge")[0] + 1, "slots")
        if cur not in ("slot_nudge_due",):
            c.go("slot_nudge_due")
    elif purpose == "counter" or cur in ("change_pending", "reschedule_offered"):
        c.write("booked_change", f"r{s['rev']}", "booked_change")
        c.go("reschedule_offered", BOOKED_S)
    else:
        st["offers"] = int(st.get("offers") or 0) + 1
        c.write("slot_offer", st["offers"], "slots")
        c.go("slots_offered", INTERESTED_S)
    c.hold_timer()


def _h_slot_reply(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    if d.get("msg_id") is not None and not any(r[0] == d["msg_id"] and r[1] == "in" for r in s["msgs"]["rows"]):
        c.add_msg(d["msg_id"], "in", d.get("intent"), d.get("confidence"), d.get("summary"))
    intent = d.get("intent")
    if c.cur == "slot_nudge_due" and intent in ("confirm_slot", "reschedule", "question"):
        c.cancel_outbox()
        c.go("slots_offered")
    if intent == "confirm_slot":
        add = d.get("added_slot")
        if isinstance(add, dict) and add.get("start") and not any(
                r[0] == add.get("n") and r[3] in ("offered", "held") for r in s["slots"]["rows"]):
            s["slots"]["rows"].append([add.get("n"), add["start"], add.get("end"), "offered", None])  # D103
        row = next((r for r in s["slots"]["rows"] if r[0] == d.get("chosen_n") and r[3] in ("offered", "held")), None)
        if row is None:
            c.handoff("slot reply did not match an offered slot", stage=QUALIFIED)
            return
        row[3] = "chosen"
        op = "patch_event" if s.get("book", {}).get("ev") and not s["book"].get("cancelled") else "create_event"
        c.effects.append({"do": "calendar", "op": op, "n": row[0], "start": row[1], "end": row[2], "hold": row[4]})
        st["owes"] = True
        c.hold_timer(hours=config.AGENT_OWES_REPLY_ALERT_HOURS)
    elif intent == "reschedule":
        resch = c.n("resch")
        if resch[0] >= resch[1]:
            c.handoff("reschedule limit reached", stage=QUALIFIED)
            return
        resch[0] += 1
        c.release_holds()
        st["owes"] = True
        c.offer_slots("reoffer", windows=d.get("alternative_windows") or None, near=d.get("near"), later=d.get("later"))
    elif intent == "question":
        _answer(c)
    else:
        c.handoff("unclear slot reply", stage=QUALIFIED)


def _set_booking(c: _Ctx, start, end, **kw):
    s = c.s
    book = s.get("book") or {}
    if book.get("ev") and not book.get("cancelled") and book.get("start") != start:
        moves = book.setdefault("moves", [])
        moves.append([book.get("start"), start])
        del moves[:-3]
        book.update({"start": start, "end": end})
    elif not book.get("ev") or book.get("cancelled"):
        book = {"ev": kw.get("ev"), "start": start, "end": end, "orig": start, "link": kw.get("link"),
                "att": kw.get("att"), "moves": []}
    for k in ("ev", "link", "att"):
        if kw.get(k):
            book[k] = kw[k]
    s["book"] = book


def _no_show_timer(c: _Ctx):
    end = clock.parse(c.s["book"].get("end") or c.s["book"].get("start"))
    if end:
        c.timer("no_show_check", end + timedelta(minutes=config.NO_SHOW_MARK_AFTER_MIN))
    else:
        c.timer(None, None)


def _h_booked(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    _set_booking(c, d.get("start"), d.get("end"), ev=d.get("ev"), link=d.get("link"), att=d.get("att"))
    for r in s["slots"]["rows"]:
        if r[1] == d.get("start") and r[3] in ("offered", "held", "chosen"):
            r[3] = "chosen"
    c.release_holds()
    st["owes"] = False
    st["urgent"] = False
    c.write("confirmation", len(s["book"].get("moves", [])) + 1, "booked_change")
    c.go("booked", BOOKED_S)
    _no_show_timer(c)


def _h_booking_change(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    dec = d.get("decision")
    chg, resch = c.n("chg"), c.n("resch")
    rev = s["rev"]
    st["owes"] = False
    if dec == "accepted":
        if chg[0] >= chg[1]:
            c.handoff("booked-call change limit reached", urgent=True, stage=BOOKED_S)
            return
        if not d.get("new_start"):
            c.handoff("accepted change without a new time", urgent=True, stage=BOOKED_S)
            return
        chg[0] += 1
        _set_booking(c, d.get("new_start"), d.get("new_end"))
        c.effects.append({"do": "calendar", "op": "patch_event", "start": d.get("new_start"), "end": d.get("new_end")})
        c.write("booked_change", chg[0], "booked_change")
        c.go("booked", BOOKED_S)
        _no_show_timer(c)
    elif dec in ("countered", "missed"):
        if resch[0] >= resch[1]:
            c.handoff("reschedule limit reached", urgent=True, stage=QUALIFIED)
            return
        resch[0] += 1
        c.go("reschedule_offered", BOOKED_S)
        c.offer_slots("counter" if dec == "countered" else "reoffer")
    elif dec == "ack_only":
        c.write("booked_change", f"ack{rev}", "booked_change")
        c.go("booked", BOOKED_S)
        _no_show_timer(c)
    elif dec == "join_help":
        c.write("booked_change", f"join{rev}", "booked_change")
        c.queue("urgent", "lead cannot join the call", True)
        c.go("booked", BOOKED_S)
        _no_show_timer(c)
    elif dec == "cancel":
        c.handoff("cancelled_by_lead", stage=QUALIFIED)
        if s.get("book"):
            s["book"]["cancelled"] = True
        c.effects.append({"do": "calendar", "op": "delete_event"})
        c.release_holds()
        c.write("booked_change", "cancel", "booked_change")
    else:                                            # escalated or anything unknown
        c.handoff(f"booked-call change needs a person ({dec})", urgent=True, stage=BOOKED_S)


def _h_human(c: _Ctx):
    d, st, s = c.d, c.st, c.s
    a = d.get("action")
    cur = c.cur
    until = None
    if d.get("until"):
        try:
            until = clock.parse(d["until"])
        except (TypeError, ValueError):
            until = None
    if a in ("pause", "park"):
        c.cancel_outbox()
        if cur not in HUMAN_STATES:
            st["prev"] = cur
        elif cur == "handed_to_human" and not st.get("prev"):
            st["prev"] = "awaiting_reply"
        c.go("paused")
        if until and until > c.atdt:
            c.timer("resume", until)
        else:
            c.timer(None, None)
    elif a == "resume":
        _resume(c)
    elif a == "take_over":
        if cur not in HUMAN_STATES:
            st["prev"] = cur
        c.cancel_outbox()
        c.go("handed_to_human")
        c.timer(None, None)
        c.queue("handoff", d.get("note") or "taken over by a person")
    elif a == "close":
        c.cancel_outbox()
        c.release_holds()
        booked = bool(s.get("book", {}).get("ev")) and not s["book"].get("cancelled")
        c.go("closed_cancelled" if booked else "closed_not_interested", CLOSED_NI)
    elif a == "convince":
        rep = c.n("rep")
        if rep[0] >= rep[1]:
            rep[1] = rep[0] + 1                   # a person granted one more reply
        st["prev"] = None
        st["owes"] = True
        c.go("conversing", CONVERSING_S)
        c.write("reply", rep[0] + 1, "conversation")
        c.hold_timer()
    elif a == "mark_held":
        c.go("call_held", BOOKED_S)
    elif a == "mark_no_show":
        c.go("no_show", INTERESTED_S)
        c.offer_slots("reoffer")
    elif a == "add_sender":
        addr = d.get("email") or d.get("note") or ""
        if isinstance(addr, str) and "@" in addr:
            ks = s["who"].setdefault("known_senders", [])
            if addr.lower() not in ks:
                ks.append(addr.strip().lower())
            del ks[:-5]


def _h_system(c: _Ctx):
    t = c.event.get("type")
    d = c.d
    reason = d.get("reason") or d.get("error") or t
    if c.cur in TERMINAL:
        c.queue("step_failed", f"{d.get('step_key')}: {reason}")
        return
    if t == "step_failed":
        reason = f"step failed {d.get('step_key')}: {d.get('error')}"
    if c.cur == "handed_to_human":
        c.queue(t if t in ("watchdog", "step_failed") else "handoff", reason)
        return
    c.handoff(reason, kind=t if t in ("watchdog", "step_failed") else "handoff")


def _h_bounce(c: _Ctx):
    t = c.event.get("type")
    if c.cur == "suppressed":
        return
    c.suppress(t, urgent=(t == "complaint"))


_HANDLERS = {"first_drafted": _h_first_drafted, "sent": _h_sent, "inbound": _h_inbound, "timer": _h_timer,
             "agent_reply": _h_agent_reply, "slots_offered": _h_slots_offered, "slot_reply": _h_slot_reply,
             "booked": _h_booked, "booking_change": _h_booking_change, "human": _h_human,
             "handoff": _h_system, "watchdog": _h_system, "step_failed": _h_system,
             "bounce": _h_bounce, "complaint": _h_bounce}


# --- pure invariants (10.5 items 1, 3, 5); watchdog adds the time-based ones -------------------------------
def answering(st: dict) -> bool:
    """The lead wrote after our last email, so the next email answers them. The 24 h thread gap is for
    unprompted emails (follow-ups, nudges); an answer is never held back by it (D95)."""
    last_in, last_out = clock.parse(st.get("last_in")), clock.parse(st.get("last_out"))
    return bool(last_in and (last_out is None or last_in > last_out))


def invariant_errors(state: dict) -> list[str]:
    out = []
    st = state["st"]
    name = st["state"]
    if name not in TERMINAL and name not in GOAL and name != "drafted":
        if not st.get("next_at") and st.get("owner") != "human":
            out.append(f"no next action in {name}")
    for k, (used, cap) in state["n"].items():
        if used > cap:
            out.append(f"counter {k} over cap ({used}/{cap})")
    rows = sorted((r for r in state["msgs"]["rows"] if r[2]), key=lambda r: r[2])
    gap = timedelta(hours=config.gap_hours())
    prev_out = None
    for r in rows:
        if r[1] == "in":
            prev_out = None                      # the lead wrote: answering them is not a second chase
        elif r[3] not in EXEMPT_GAP:
            t = clock.parse(r[2])
            if prev_out is not None and t - prev_out < gap:
                out.append("two outbound messages inside the minimum gap")
                break
            prev_out = t
    return out

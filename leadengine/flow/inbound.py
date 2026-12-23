"""Reply ingestion (section 4): poll a source, dedupe, store, match to a flow (section 2A resolve order).

Unmatched replies, and replies from an address that isn't the flow's contact or a known sender, go to a
person (queue_items) and are never answered automatically (10.3, 7A step 1)."""
from __future__ import annotations

import base64
import html as htmllib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr

from .. import db
from ..outreach import settings as osettings
from . import resilience

TERMINAL = {"call_held", "closed_not_interested", "closed_no_response", "closed_wrong_person", "closed_cancelled",
            "suppressed"}
LIVE_SENDER_STATES = {"booked", "change_pending"}      # a stranger writing about a booked call is urgent (7A)
GMAIL_MAX_THREADS = 50                                  # per poll: a backlog can't turn into a call storm
MAX_BODY_CHARS = 20000


@dataclass
class InboundMessage:
    provider_message_id: str
    rfc_message_id: str | None = None
    in_reply_to: str | None = None
    references: list = field(default_factory=list)
    provider_thread_id: str | None = None
    from_addr: str = ""
    to_addr: str = ""
    subject: str = ""
    body_text: str = ""
    body_html: str = ""
    at: str = ""
    headers: dict = field(default_factory=dict)
    invite_uid: str | None = None
    calendar_event_id: str | None = None


class InboundSource:
    def poll(self, since_iso: str | None) -> list[InboundMessage]:
        raise NotImplementedError


class FakeInbox(InboundSource):
    """Scripted inbox for the demo and tests: push(msg), then poll returns messages newer than `since`."""

    def __init__(self, messages=()):
        self.messages: list[InboundMessage] = list(messages)

    def push(self, msg: InboundMessage) -> InboundMessage:
        self.messages.append(msg)
        return msg

    def poll(self, since_iso: str | None) -> list[InboundMessage]:
        return [m for m in self.messages if not since_iso or (m.at or "") > since_iso]


# --- Gmail ---------------------------------------------------------------------------------------

def _hdr(headers: list, name: str) -> str:
    for h in headers or []:
        if (h.get("name") or "").lower() == name.lower():
            return h.get("value") or ""
    return ""


def _b64(data: str) -> str:
    if not data:
        return ""
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def _walk(part: dict, out: dict) -> None:
    mime = (part.get("mimeType") or "").lower()
    data = (part.get("body") or {}).get("data")
    if part.get("filename") and not mime.startswith("text/calendar"):
        return                                           # attachments are never opened (10.3)
    if mime == "text/plain" and data and not out.get("text"):
        out["text"] = _b64(data)
    elif mime == "text/html" and data and not out.get("html"):
        out["html"] = _b64(data)
    elif mime.startswith("text/calendar") and data and not out.get("ics"):
        out["ics"] = _b64(data)
    for p in part.get("parts") or []:
        _walk(p, out)


def _ids(value: str) -> list[str]:
    return re.findall(r"<[^<>\s]+>", value or "")


def parse_gmail_message(m: dict) -> InboundMessage:
    payload = m.get("payload") or {}
    hs = payload.get("headers") or []
    parts: dict = {}
    _walk(payload, parts)
    uid = None
    if parts.get("ics"):
        mu = re.search(r"^UID:(.+)$", parts["ics"], re.M)
        uid = mu.group(1).strip() if mu else None
    keep = ("Message-ID", "In-Reply-To", "References", "Auto-Submitted", "Precedence", "X-Autoreply",
            "X-Autorespond", "X-Auto-Response-Suppress", "List-Id", "Return-Path", "From", "To", "Subject", "Date")
    headers = {k: _hdr(hs, k) for k in keep if _hdr(hs, k)}
    try:
        at = datetime.fromtimestamp(int(m.get("internalDate")) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        at = ""
    irt = _ids(_hdr(hs, "In-Reply-To"))
    return InboundMessage(
        provider_message_id=m.get("id") or "", rfc_message_id=(_ids(_hdr(hs, "Message-ID")) or [None])[0],
        in_reply_to=irt[0] if irt else None, references=_ids(_hdr(hs, "References")),
        provider_thread_id=m.get("threadId"), from_addr=parseaddr(_hdr(hs, "From"))[1].lower(),
        to_addr=", ".join(a for _, a in getaddresses([_hdr(hs, "To")]) if a).lower(), subject=_hdr(hs, "Subject"),
        body_text=(parts.get("text") or "")[:MAX_BODY_CHARS], body_html=(parts.get("html") or "")[:MAX_BODY_CHARS],
        at=at, headers=headers, invite_uid=uid)


class GmailInbound(InboundSource):
    """Reads replies from the user's own mailbox (users/me) with the same OAuth token as sending.
    Every network round goes through resilience.call("gmail_read", ...): offline or expired auth means
    ServiceUnavailable at once, with no retries."""

    def __init__(self, sender=None, max_threads: int = GMAIL_MAX_THREADS):
        if sender is None:
            from ..outreach.senders.gmail import GmailSender
            sender = GmailSender()
        self.sender = sender
        self.max_threads = max_threads

    def poll(self, since_iso: str | None) -> list[InboundMessage]:
        return resilience.call("gmail_read", self._poll, since_iso)

    def _poll(self, since_iso: str | None) -> list[InboundMessage]:
        from ..outreach.senders import gmail
        since = resilience._parse(since_iso) if since_iso else None
        q = "-from:me -in:chats" + (f" after:{int(since.timestamp())}" if since else " newer_than:2d")
        out: list[InboundMessage] = []
        own = (self.sender._own_email() or "").lower()
        with gmail._client() as c:
            try:
                token = self.sender._access_token(c)
            except gmail.SendError as e:
                raise _auth_or_provider(str(e)) from None
            auth = {"Authorization": f"Bearer {token}"}
            r = resilience.raise_for_status(c.get(f"{gmail.API}/threads", headers=auth,
                                                  params={"q": q, "maxResults": self.max_threads}))
            for t in (r.json().get("threads") or [])[: self.max_threads]:
                tr = resilience.raise_for_status(c.get(f"{gmail.API}/threads/{t['id']}", headers=auth,
                                                       params={"format": "full"}))
                for m in tr.json().get("messages") or []:
                    labels = set(m.get("labelIds") or [])
                    if labels & {"SENT", "DRAFT", "SPAM", "TRASH"}:
                        continue
                    msg = parse_gmail_message(m)
                    if not msg.provider_message_id or (own and msg.from_addr == own):
                        continue
                    if since_iso and msg.at and msg.at <= since_iso:
                        continue
                    out.append(msg)
        return out


def _auth_or_provider(text: str) -> Exception:
    kind = resilience.classify_error(text)
    if kind == "auth" or "not authorized" in text.lower() or "missing" in text.lower():
        return PermissionError(f"unauthorized: {resilience.redact(text)}")
    m = re.search(r"HTTP (\d{3})", text)
    return resilience.ProviderHTTPError(int(m.group(1)), text) if m else RuntimeError(resilience.redact(text))


# --- cleaning ------------------------------------------------------------------------------------

_HIDDEN = re.compile(r"<(?P<t>[a-z0-9]+)[^>]*?(?:display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt)?\s*[;\"']"
                     r"|max-height\s*:\s*0|opacity\s*:\s*0(?:\.0+)?\s*[;\"']|\bhidden\b(?=[\s>]))[^>]*>.*?</(?P=t)\s*>", re.I | re.S)
_DROP_BLOCKS = re.compile(r"<(script|style|head|title|template|noscript)[^>]*>.*?</\1\s*>", re.I | re.S)
_QUOTE_BLOCKS = re.compile(r"<blockquote[^>]*>.*?</blockquote\s*>|<div[^>]*class=\"?[^\">]*(?:gmail_quote|"
                           r"moz-cite-prefix|yahoo_quoted|OutlookMessageHeader)[^>]*>.*", re.I | re.S)
_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_ZW = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff\u00ad]")
_QUOTE_START = [
    re.compile(r"^\s*On\b.{0,200}\bwrote:\s*$", re.I | re.S),
    re.compile(r"^\s*-{2,}\s*(?:Original Message|Forwarded message)\s*-{2,}", re.I),
    re.compile(r"^\s*Begin forwarded message:", re.I),
    re.compile(r"^\s*_{8,}\s*$"),
    re.compile(r"^\s*Le\b.{0,200}\ba écrit\s*:\s*$", re.I),
    re.compile(r"^\s*Am\b.{0,200}\bschrieb.{0,80}:\s*$", re.I),
    re.compile(r"^\s*El\b.{0,200}\bescribió:\s*$", re.I),
]
_ON_WROTE_WRAPPED = re.compile(r"^\s*On\b.{0,200}?\bwrote:", re.I)
_OUTLOOK_FROM = re.compile(r"^\s*\**(?:From|De|Von)\s*:\**\s+\S", re.I)
_OUTLOOK_NEXT = re.compile(r"^\s*\**(?:Sent|Date|To|Subject|Envoyé|Gesendet)\s*:", re.I)
_SIG_START = re.compile(r"^\s*(?:--\s*|Sent from my \w+.*|Get Outlook for \w+.*|Sent from (?:Mail|Outlook|Yahoo).*)$", re.I)
_SIGNOFF = re.compile(r"^\s*(?:best|best regards|regards|kind regards|warm regards|many thanks|thanks|thank you|cheers|"
                      r"sincerely|thx|br|rgds)[,.!]?\s*$", re.I)


def _url_repl(m: re.Match) -> str:
    host = re.sub(r"^https?://", "", m.group(0), flags=re.I).split("/")[0].split("?")[0]
    return f"[link: {host}]"


def html_to_text(html: str) -> str:
    h = html or ""
    h = re.sub(r"<!--.*?-->", "", h, flags=re.S)
    h = _DROP_BLOCKS.sub("", h)
    for _ in range(3):                                   # nested hidden elements
        h = _HIDDEN.sub("", h)
    h = _QUOTE_BLOCKS.sub("", h)
    h = re.sub(r"<img[^>]*>", "", h, flags=re.I)        # tracking pixels
    h = re.sub(r"<a\s[^>]*href=\"([^\"]*)\"[^>]*>(.*?)</a>", lambda m: m.group(2), h, flags=re.I | re.S)
    h = re.sub(r"<(?:br|/p|/div|/li|/tr|/h\d)[^>]*>", "\n", h, flags=re.I)
    h = re.sub(r"<[^>]+>", "", h)
    return htmllib.unescape(h)


def clean_body(text: str | None, html: str | None = None) -> str:
    """Only the new words of the reply: quotes, signatures, HTML, hidden text and tracking links removed."""
    body = text if (text or "").strip() else html_to_text(html or "")
    body = _ZW.sub("", body.replace("\r\n", "\n").replace("\r", "\n"))
    lines = body.split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        if any(rx.match(line) for rx in _QUOTE_START):
            break
        if line.strip().lower().startswith("on ") and _ON_WROTE_WRAPPED.match(" ".join(lines[i:i + 3])):
            break                                        # "On <date> <name>\n<addr> wrote:" wrapped over lines
        if _OUTLOOK_FROM.match(line) and any(_OUTLOOK_NEXT.match(x) for x in lines[i + 1:i + 5]):
            break
        if _SIG_START.match(line):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    # A sign-off ("Thanks," / "Best,") followed only by short lines is the signature.
    for i in range(len(kept) - 1, -1, -1):
        if _SIGNOFF.match(kept[i]) and any(x.strip() for x in kept[:i]):
            tail = [x for x in kept[i + 1:] if x.strip()]
            if len(tail) <= 6 and all(len(x) < 80 for x in tail):
                kept = kept[:i]
            break
    out = _URL.sub(_url_repl, "\n".join(kept))
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out[:4000]


# --- automatic mail ------------------------------------------------------------------------------

_NOREPLY = re.compile(r"^(?:no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounce[s]?|notifications?|"
                      r"auto-?reply|autoresponder)[@+.\-]", re.I)
_AUTO_SUBJECT = re.compile(r"^\s*(?:automatic reply|auto(?:matic)?[- ]?reply|auto:|out of (?:the )?office|"
                           r"autosvar|réponse automatique|abwesenheitsnotiz|undeliverable|delivery status notification)", re.I)


def is_auto_mail(msg: InboundMessage) -> bool:
    h = {k.lower(): str(v).strip().lower() for k, v in (msg.headers or {}).items()}
    if h.get("auto-submitted") and h["auto-submitted"] != "no":
        return True
    if h.get("precedence") in ("bulk", "list", "junk", "auto_reply"):
        return True
    if "x-autoreply" in h or "x-autorespond" in h or "list-id" in h:
        return True
    if h.get("x-auto-response-suppress", "") in ("all", "oof", "dr", "rn", "nrn", "autoreply"):
        return True
    if "return-path" in h and h["return-path"] in ("<>", ""):
        return True
    if _NOREPLY.match((msg.from_addr or "").lower()):
        return True
    return bool(_AUTO_SUBJECT.match(msg.subject or ""))


# --- matching (section 2A) -----------------------------------------------------------------------

def _resolve_key(key_type: str, value: str) -> str | None:
    if not value:
        return None
    try:
        from . import flowstore
        fid = flowstore.resolve_key(key_type, value)
        if fid:
            return fid
    except Exception:  # noqa: BLE001 - flowstore missing or mid-change: the SQL below reads the same table
        pass
    with db.connect() as c:
        r = c.execute("SELECT flow_id FROM flow_keys WHERE key_type=? AND key_value=?", (key_type, value)).fetchone()
    return r[0] if r else None


def _add_key(key_type: str, value: str, flow_id: str) -> None:
    if not value or not flow_id:
        return
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO flow_keys(key_type, key_value, flow_id, created_at) VALUES (?,?,?,?)",
                  (key_type, value, flow_id, _now_iso()))


def _flow_rows(active_only: bool = True) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT flow_id, contact_id, state_json FROM flow_state"
                         + (" WHERE active=1" if active_only else "")).fetchall()
    out = []
    for r in rows:
        try:
            st = json.loads(r["state_json"] or "{}")
        except ValueError:
            st = {}
        out.append({"flow_id": r["flow_id"], "contact_id": r["contact_id"], "state": st})
    return out


def _flow(flow_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT flow_id, contact_id, state_json FROM flow_state WHERE flow_id=?", (flow_id,)).fetchone()
    if not r:
        return None
    try:
        st = json.loads(r["state_json"] or "{}")
    except ValueError:
        st = {}
    return {"flow_id": r["flow_id"], "contact_id": r["contact_id"], "state": st}


def _state_name(st: dict) -> str:
    return ((st or {}).get("st") or {}).get("state") or ""


def accepted_senders(flow: dict) -> set[str]:
    """who.email (if it is an address), who.known_senders, and the contact's email as a fallback."""
    who = (flow.get("state") or {}).get("who") or {}
    addrs = {str(a).strip().lower() for a in (who.get("known_senders") or []) if a and "@" in str(a)}
    for k in ("email", "addr", "email_addr"):
        v = who.get(k)
        if isinstance(v, str) and "@" in v:
            addrs.add(v.strip().lower())
    if not addrs and flow.get("contact_id"):
        try:
            with db.connect() as c:
                r = c.execute("SELECT email FROM contacts WHERE id=?", (flow["contact_id"],)).fetchone()
            if r and r[0]:
                addrs.add(r[0].strip().lower())
        except Exception:  # noqa: BLE001 - contacts table missing in a bare test DB
            pass
    return addrs


def resolve(msg: InboundMessage) -> str | None:
    """Message-ID chain, then provider thread, then calendar event / invite UID, then (last resort) the
    sender, only when that sender has exactly one open flow. Never guesses."""
    chain = [msg.in_reply_to] + list(reversed(msg.references or []))
    for mid in [m for m in chain if m]:
        for v in (mid, mid.strip("<>"), f"<{mid.strip('<>')}>"):
            fid = _resolve_key("message_id", v)
            if fid:
                return fid
    for kt, v in (("provider_thread", msg.provider_thread_id), ("calendar_event", msg.calendar_event_id),
                  ("invite_uid", msg.invite_uid)):
        fid = _resolve_key(kt, v) if v else None
        if fid:
            return fid
    sender = (msg.from_addr or "").strip().lower()
    if not sender:
        return None
    threaded = bool(msg.in_reply_to or [r for r in (msg.references or []) if r])
    fid = _match_by_content(msg, sender, use_body=not threaded)
    if fid:
        return fid
    if threaded:
        # D122: it answers an email thread we have no record of (another lead's, or one that was cleared). With
        # the demo redirect every reply comes from the same inbox, so the sender says nothing about which lead
        # it is: a person decides (unmatched queue) instead of it landing on whichever flow is still open.
        return None
    hits =[f["flow_id"] for f in _flow_rows() if _state_name(f["state"]) not in TERMINAL and sender in accepted_senders(f)]
    return hits[0] if len(hits) == 1 else None


_RE_PREFIX = re.compile(r"^\s*((re|fwd?|aw|sv)\s*:\s*)+", re.I)


def _norm_subject(subj: str | None) -> str:
    s = _RE_PREFIX.sub("", subj or "")
    prefix = (osettings.DEMO_SUBJECT_PREFIX or "").strip()
    if prefix and s.startswith(prefix):
        s = s[len(prefix):]
    return re.sub(r"\s+", " ", s).strip().lower()


def _first_subject(fid: str) -> str:
    with db.connect() as c:
        r = c.execute("SELECT subject FROM messages WHERE flow_id=? AND direction='out' AND subject IS NOT NULL "
                      "ORDER BY id LIMIT 1", (fid,)).fetchone()
    return (r[0] if r else "") or ""


def _names_in(text: str, flows: list[dict]) -> list[dict]:
    low = (text or "").lower()
    out = []
    for f in flows:
        org = str(((f.get("state") or {}).get("who") or {}).get("org") or "").strip().lower()
        if len(org) >= 3 and re.search(r"(?<![a-z0-9])" + re.escape(org) + r"(?![a-z0-9])", low):
            out.append(f)
    return out


def _match_by_content(msg: InboundMessage, sender: str, *, use_body: bool) -> str | None:
    """D125: with the demo redirect, several open leads share one reply inbox. A reply whose thread we cannot
    find (their agent wrote a fresh email, or the mail client dropped the headers) is matched by its subject
    (our subject, or the company name in it), then, when it has no thread headers at all, by the company name
    in the body. Only when exactly ONE open lead fits; otherwise None (a person decides)."""
    cands = [f for f in _flow_rows() if _state_name(f["state"]) not in TERMINAL and sender in accepted_senders(f)]
    if not cands:
        return None
    subj = _norm_subject(msg.subject)
    if subj:
        hits = [f for f in cands if _norm_subject(_first_subject(f["flow_id"])) == subj]
        if len(hits) == 1:
            return hits[0]["flow_id"]
        hits = _names_in(msg.subject or "", cands)
        if len(hits) == 1:
            return hits[0]["flow_id"]
    if use_body:
        hits = _names_in(clean_body(msg.body_text, msg.body_html)[:2000], cands)
        if len(hits) == 1:
            return hits[0]["flow_id"]
    return None


# --- ingest --------------------------------------------------------------------------------------

def _now_iso() -> str:
    return resilience._iso(resilience._now())


def _queue(c, kind: str, reason: str, flow_id: str | None, payload: dict, urgent: bool = False) -> int:
    cur = c.execute("INSERT INTO queue_items(flow_id, kind, reason, payload_json, urgent, created_at) VALUES (?,?,?,?,?,?)",
                    (flow_id, kind, reason, json.dumps(payload, ensure_ascii=False), int(urgent), _now_iso()))
    return cur.lastrowid


def ingest(source: InboundSource, since: str | None) -> list[tuple[int, str | None]]:
    """Poll, dedupe by provider_message_id, store in `messages`, match. Returns [(message row id, flow_id | None)]
    for NEW messages only. None = held for a person (unmatched, or sent from an address we don't accept).
    Raises resilience.ServiceUnavailable when the source is down (the caller defers; nothing is retried here)."""
    out: list[tuple[int, str | None]] = []
    for msg in source.poll(since):
        if not msg.provider_message_id:
            continue
        with db.connect() as c:
            if c.execute("SELECT 1 FROM messages WHERE provider_message_id=?", (msg.provider_message_id,)).fetchone():
                continue
        fid = resolve(msg)
        held_reason, urgent, candidate = None, False, fid
        if fid:
            flow = _flow(fid)
            senders = accepted_senders(flow) if flow else set()
            if senders and (msg.from_addr or "").lower() not in senders:
                held_reason = "reply from an address that is not the contact or a known sender"
                urgent = bool(flow) and _state_name(flow["state"]) in LIVE_SENDER_STATES
                fid = None
        auto = is_auto_mail(msg)
        clean = clean_body(msg.body_text, msg.body_html)
        with db.connect() as c:
            try:
                cur = c.execute(
                    "INSERT INTO messages(flow_id, direction, kind, provider_message_id, rfc_message_id, in_reply_to,"
                    " references_hdr, provider_thread_id, from_addr, to_addr, subject, body, body_clean, at,"
                    " raw_headers_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fid or candidate or "", "in", "inbound", msg.provider_message_id, msg.rfc_message_id,
                     msg.in_reply_to, " ".join(msg.references or []), msg.provider_thread_id, msg.from_addr,
                     msg.to_addr, msg.subject, (msg.body_text or msg.body_html or "")[:MAX_BODY_CHARS], clean,
                     msg.at or _now_iso(), json.dumps({**(msg.headers or {}), "_auto": auto}, ensure_ascii=False),
                     _now_iso()))
            except Exception as e:  # noqa: BLE001 - lost a race on the unique index: someone else stored it
                if "UNIQUE" in str(e):
                    continue
                raise
            mid = cur.lastrowid
            payload = {"message_id": mid, "from": msg.from_addr, "subject": msg.subject, "auto": auto,
                       "candidate_flow_id": candidate, "preview": clean[:300]}
            if held_reason:
                _queue(c, "urgent" if urgent else "unmatched", held_reason, candidate if urgent else None,
                       payload, urgent=urgent)
            elif not fid:
                _queue(c, "unmatched", "no flow matched this reply", None, payload)
        if fid:
            _add_key("message_id", msg.rfc_message_id, fid)
            _add_key("provider_thread", msg.provider_thread_id, fid)
        out.append((mid, fid))
    return out

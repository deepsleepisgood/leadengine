"""Settings for phase 2 (draft, review, send) and phase 3 (learn, autopilot).

Kept apart from config.py on purpose. Values come from environment variables / .env.
Every default here is a placeholder or a safe default; CHANGES.md lists which ones the
user still has to decide (sender details, approved Sprinto claims, readiness bar...).
Never put keys or tokens in this file: they come from .env or from files outside the repo.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from .. import config  # noqa: F401  (loads .env)

# Non-secret outreach settings live in outreach.env (committed). .env and shell variables win over it.
load_dotenv(config.ROOT / "outreach.env", override=False)


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


# --- Drafting model -----------------------------------------------------------------
# Empty = use LLM_MODEL. Lets drafting use a stronger model than the bulk filtering steps.
DRAFT_MODEL = _str("DRAFT_MODEL")

# --- Sender identity (PLACEHOLDERS: see CHANGES.md C1-C3) ---------------------------------
SENDER_NAME = _str("SENDER_NAME") or "Your Name"   # empty = placeholder: real sends stay blocked
SENDER_TITLE = _str("SENDER_TITLE") or "Account Executive, Sprinto"
SENDER_EMAIL = _str("SENDER_EMAIL")          # the mailbox you send from (Gmail) or the Resend 'from'
REPLY_TO = _str("REPLY_TO")                  # empty = replies go to SENDER_EMAIL
OUTREACH_FOOTER = _str("OUTREACH_FOOTER", "Sprinto · [postal address not set: OUTREACH_FOOTER]")
POSTAL_ADDRESS = _str("POSTAL_ADDRESS")      # required before emailing real prospects (anti-spam law)
OPT_OUT_LINE = _str("OPT_OUT_LINE", "Not the right person, or not interested? Reply \"unsubscribe\" and I won't email again.")
CALL_TO_ACTION = _str("CALL_TO_ACTION", "Worth a 15-minute call next week?")

# Facts the email may state about Sprinto. Only these, verbatim ideas, never invented ones.
# Separate several with " | ". PLACEHOLDER defaults: see CHANGES.md C4.
_FACTS_DEFAULT = ("Sprinto automates SOC 2, ISO 27001, GDPR and HIPAA compliance"
                  " | Sprinto connects to your cloud, HR and code tools and collects audit evidence automatically")
SPRINTO_FACTS = [f.strip() for f in _str("SPRINTO_FACTS", _FACTS_DEFAULT).split("|") if f.strip()]

# --- Demo redirect ----------------------------------------------------------------------
# While set, EVERY email (manual or autopilot) is delivered to this inbox instead of the prospect,
# with a note saying who it was written for. Guardrails still run against the real prospect.
DEMO_REDIRECT_TO = _str("DEMO_REDIRECT_TO")
DEMO_SUBJECT_PREFIX = _str("DEMO_SUBJECT_PREFIX", "[Demo] ")
# D120: "no" hides the "[DEMO REDIRECT] Written for ..." line at the top of redirected emails (the redirect itself
# stays on). For a live demo where an agent replies from the redirect inbox as the prospect. Default yes.
DEMO_REDIRECT_NOTE = _str("DEMO_REDIRECT_NOTE", "yes").lower() not in ("no", "false", "0", "off")
# With a real provider and no redirect, sending is blocked unless this is "yes" (real prospects get email).
ALLOW_REAL_RECIPIENTS = _str("ALLOW_REAL_RECIPIENTS", "no").lower() in ("yes", "true", "1", "on")

# --- Sending --------------------------------------------------------------------------
EMAIL_PROVIDER = _str("EMAIL_PROVIDER", "dryrun").lower()     # dryrun | gmail | resend
DAILY_SEND_CAP = _int("DAILY_SEND_CAP", 10)                   # all sends, manual + auto, per UTC day
COMPANY_COOLDOWN_DAYS = _int("COMPANY_COOLDOWN_DAYS", 30)     # one email per company per N days
# D119 (demo day): "yes" = an approved email goes out immediately: no send window, no 24 h thread gap, no daily
# cap, no company cooldown. Safety rules stay (DEMO_REDIRECT_TO, suppression list, provider checks). Default no.
SEND_NOW = _str("SEND_NOW", "no").lower() in ("yes", "true", "1", "on")

# Gmail (OAuth). Secrets live OUTSIDE the repo, by default in ~/.leadengine/.
SECRETS_DIR = Path(_str("LEADENGINE_SECRETS_DIR", str(Path.home() / ".leadengine")))
GMAIL_CLIENT_SECRET_FILE = Path(_str("GMAIL_CLIENT_SECRET_FILE", str(SECRETS_DIR / "gmail_client_secret.json")))
GMAIL_TOKEN_FILE = Path(_str("GMAIL_TOKEN_FILE", str(SECRETS_DIR / "gmail_token.json")))


def _secret_file_from_env(var: str, path: Path) -> None:
    """D115 (hosting): on a server with no ~/.leadengine, the two Google files can come from variables
    GMAIL_CLIENT_SECRET_JSON and GMAIL_TOKEN_JSON (the file's JSON, raw or base64). Written once, only when the
    file is missing, with owner-only permissions; the value is never logged."""
    raw = os.getenv(var, "").strip()
    if not raw or path.exists():
        return
    import base64, binascii, json as _json
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return
    try:
        _json.loads(raw)
    except ValueError:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


_secret_file_from_env("GMAIL_CLIENT_SECRET_JSON", GMAIL_CLIENT_SECRET_FILE)
_secret_file_from_env("GMAIL_TOKEN_JSON", GMAIL_TOKEN_FILE)

# Resend
RESEND_API_KEY = _str("RESEND_API_KEY")
RESEND_FROM = _str("RESEND_FROM")                      # e.g. "Name <name@yourdomain.com>" on a verified domain
RESEND_WEBHOOK_SECRET = _str("RESEND_WEBHOOK_SECRET")  # whsec_... from the Resend webhook page

# --- Autopilot and guardrails -----------------------------------------------------------
AUTO_REVIEW_EVERY = _int("AUTO_REVIEW_EVERY", 5)   # 1 in N auto emails is held for review (the 1st, 6th, 11th...)
BOUNCE_PAUSE_COUNT = _int("BOUNCE_PAUSE_COUNT", 2)        # this many bounces in the window pauses autopilot
COMPLAINT_PAUSE_COUNT = _int("COMPLAINT_PAUSE_COUNT", 1)  # any complaint pauses autopilot
OUTCOME_WINDOW = _int("OUTCOME_WINDOW", 20)               # last N sends checked for the spike

# Readiness bar (PROPOSED defaults: see CHANGES.md C6)
READY_MIN_SENT = _int("READY_MIN_SENT", 20)
READY_MAX_MEDIAN_EDIT = _float("READY_MAX_MEDIAN_EDIT", 0.15)   # median edit ratio over the last 10
READY_MIN_GATE_PASS = _float("READY_MIN_GATE_PASS", 0.80)        # share of shadow drafts that pass the gate
READY_WINDOW = _int("READY_WINDOW", 10)

# --- Style learner ----------------------------------------------------------------------
FEW_SHOT_K = _int("FEW_SHOT_K", 3)   # past sent emails shown to the drafter as examples

# --- Disagreement score and hybrid retrieval (PROPOSED defaults: see CHANGES.md C17-C20) ---------
# Disagreement 0-100 = how much the human changed the AI draft. Structural part from word/line diffs,
# judged part from the LLM (skipped without a key). Weights are renormalised when a part is missing.
DISAGREE_W_WORDS = _float("DISAGREE_W_WORDS", 0.45)
DISAGREE_W_LINES = _float("DISAGREE_W_LINES", 0.20)
DISAGREE_W_SUBJECT = _float("DISAGREE_W_SUBJECT", 0.05)
DISAGREE_W_LLM = _float("DISAGREE_W_LLM", 0.30)
DISAGREE_LLM = _str("DISAGREE_LLM", "on").lower() not in ("off", "0", "false", "no")
READY_MAX_DISAGREEMENT = _float("READY_MAX_DISAGREEMENT", 15)   # median disagreement over the last 10 (0-100)
# Hybrid retrieval: metadata match (stage, size, industry, signals, POC role) + BM25 keywords
# (+ embeddings when EMBED_MODEL is set), fused with reciprocal-rank fusion.
RETRIEVAL_MODE = _str("RETRIEVAL_MODE", "hybrid").lower()   # hybrid | simple (old: POC tier + signal only)
EMBED_MODEL = _str("EMBED_MODEL")                            # empty = no embedding retriever
RETRIEVAL_CORRECTIONS = _int("RETRIEVAL_CORRECTIONS", 3)    # past corrections shown to the drafter

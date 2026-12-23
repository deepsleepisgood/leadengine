# Decisions log — Sprinto Lead Engine

This file records what we decided while building phase 1 of the lead engine, and why. Newest entries are at the bottom. Keys and secrets are never written here; they live only in `.env`.

---

## 2026-12-16 — Phase 1 build

**D1. Start from scratch.** The old `companyscope/` code and `reports/` folder were deleted, as you asked. We rebuilt everything around the Components Map diagram.

**D2. Stack: Python, SQLite, FastAPI and a single-page dashboard.**
- It's a single Python package, `leadengine`, with no build step and no outside database.
- Everything runs on one machine with `python -m leadengine ...`.

**D3. Trigger: every weekday at 8:00 AM, as in the diagram.**
- The schedule runs inside the dashboard server (`python -m leadengine serve`) or on its own (`python -m leadengine schedule`).

**D4. Stage 1 sources: TechCrunch RSS and Google News RSS.**
- The engine keeps only funding news from the last 10 days.
- Dealroom has no free API, so it's a placeholder that switches on when `DEALROOM_API_KEY` is set.

**D5. Stage 1 rubric: Series A–C and B2B software.**
- The engine drops duplicates, both within a day and against earlier runs.
- It also drops companies we already know are competitors.

**D6. The scraping loop follows the diagram, with a 5-page limit.**
- The loop is: homepage → extract evidence → qualify → if more evidence is needed, fetch another page (trust/security, careers, pricing) → repeat.
- Each check ends in one of three outcomes: **qualified**, **dropped** (not a fit) or **flagged** (needs a human).
- The limit is 5 pages per company: the homepage plus up to 4 more.

**D7. Network safety limits.**
- Every request has a hard 25-second deadline and a 3 MB size cap.
- Each company has a 180-second time budget.
- These were added after the first test run hung for 90 minutes on one slow website.

**D8. Missing pages count as evidence.**
- No trust page means "compliance not mentioned". No careers page means "no visible hiring".
- Without this, companies were wrongly flagged just because a page didn't exist.

**D9. Stale runs.** When the server starts, only runs older than 2 hours are marked failed. This stops the server from killing a run that is still going in another window.

## 2026-12-18 — Rework after your feedback

### AI / LLM

**D10. The LLM is Isoquant, an OpenAI-compatible gateway.**
- It is used in place of Gemini from the diagram, as you asked.
- Model: `deepseek-v4.1-flash`, at `https://api.isoquant.ai/v1`.
- The key is `ISOQUANT_API_KEY` in `.env`.

**D11. The model's hidden "thinking" is turned off by default.**
- The model was spending thousands of hidden tokens per call. Calls were slow and sometimes came back empty.
- With thinking off, the news step went from about 6 minutes to under 1.
- `LLM_THINKING=1` turns it back on.

**D12. Headlines go to the LLM 30 at a time, down from 60, so each reply stays short and reliable.**

**D13. Rules run even without the LLM.**
- Every LLM step has a rule-based fallback, so the engine still works if no key is set or the gateway is down.

### Signals and search

**D14. Job boards and G2 are read through search results, not by scraping the sites directly.**
- This was your choice.
- Indeed, LinkedIn Jobs, Wellfound and G2 block scrapers, so the engine reads their Google results through Serper.dev instead.

**D15. Serper.dev is the search provider.**
- The free tier gives 2,500 searches.
- A run uses about 3–6 searches per company, roughly 60–120 a day.
- The key was added to `.env` as `SERPER_API_KEY` and tested.

**D16. Job lists are also read straight from the hiring platforms.**
- When a company uses Greenhouse, Lever, Ashby or Workable, the engine reads its job list from that platform's public API.
- This gives full job titles and descriptions.

### Scoring

**D17. New 100-point rubric, written for Sprinto.**

| Group | Signal | Points |
|---|---|---|
| Compliance trigger | Hiring compliance / GRC roles | 20 |
| | Job posts mention SOC 2 / ISO 27001 / audit | 8 |
| | Compliance gap | 12 |
| Security maturity | Hiring security / IT roles | 8 |
| Enterprise pull | Sells to enterprise | 12 |
| | Hiring enterprise sales | 8 |
| Regulated data | Health, finance, HR, public sector, personal data | 10 |
| Company basics | Series A–C | 10 |
| | B2B software | 6 |
| | 20–500 employees | 6 |

- Compliance hiring is the heaviest single signal, because you named it as your strongest indicator.
- On the compliance gap, an audit "in progress" scores highest (12). Already certified with several frameworks scores lowest (2).
- The rubric lives in `leadengine/rubric.py`, and the dashboard's Rubric tab shows it.

**D18. Tiers and ICP-fit.**
- Hot is 70 or more, Warm is 50 or more, everything else is Cold.
- A company is **ICP-fit** when it scores 50 or more and has no disqualifier.

**D19. Disqualifiers.**
- Consumer products, rather than B2B software.
- Competitors that sell compliance automation (Vanta, Drata, Secureframe and others).
- Companies that are already Sprinto customers (for example, a trust center powered by Sprinto).
- Funding stages outside A–C.

**D20. Shortlist 20 companies a day, keep the top 10.**
- The diagram says 10, but some companies always drop out during research, and 10 wouldn't fill a top 10.
- Setting `SHORTLIST_SIZE=10` restores the diagram's number.

### Finding the POC

**D21. POC order, as in your rubric:**
1. Chief Compliance Officer / Head of Compliance
2. Security Officer / Head of Security / CISO
3. CTO (or VP / Head of Engineering)
4. CEO / founder

When two people share a tier, an exact title match wins.

**D22. Contact sources: Hunter.io, LinkedIn search and the company website.**
- This was your choice; Apollo is not used.
- Hunter's domain search finds names and emails. LinkedIn profiles are found through Serper. Team pages come from the scraping loop.

**D23. How the email is found.**
- First, an email Hunter already has. Next, Hunter's email finder.
- Last, the company's email format, labelled **"pattern guess"** so it's clearly marked as unverified.
- The main contact's email is checked with Hunter's verifier (`HUNTER_VERIFY=1`).

**D24. Protecting Hunter credits.**
- Your key is on the free plan: 50 credits a month, resetting 2027-01-16.
- Hunter is only used for the final top 10, at about 1–2.5 credits each.
- Results are cached for 30 days, so nobody is looked up twice.
- If Hunter refuses a request or credits run out, the run carries on without it.
- The dashboard footer shows the credits left.

**D25. Only people who work at the company can be the POC.**
- In the live test, a customer quoted on a company's website was picked as its POC.
- The AI prompt now asks only for the company's own staff. A title check also rejects titles like "Head of Compliance, OtherCompany".

### Storage and output

**D26. Everything is stored in SQLite.**
- The main file is `data/leads.db`. Its tables are runs, candidates, companies, contacts, pages and api_cache.
- For each company it stores the score, tier, reasons, evidence with quotes and source links, status, POC, email, email status, contact notes and rank.

**D27. Minimal dashboard.**
- **Main view:** today's top 10, each with score, reasons, POC name, title and email, a copy button and a verified dot.
- **Tabs:** All companies, Runs, Rubric.
- **Detail panel:** the evidence behind each score, the suggested opener and the sources read.

### Testing

**D28. An offline demo mode for end-to-end testing.**
- This was your choice, over automated tests or a live-check command.
- `python -m leadengine demo` answers every request with fake but realistic responses: news, websites, job boards, search, Hunter and the AI.
- It uses 15 fictional companies, each built to test one path through the diagram. It uses no keys and its own database, `data/demo.db`.

**D29. A live run with Hunter off, for testing without spending credits.** In PowerShell:
```powershell
$env:HUNTER_API_KEY = " "      # a space, not "" — empty deletes the variable
python -m leadengine run
python -m leadengine serve --no-schedule
```
Add `$env:LEADENGINE_DB = "data\test.db"` to keep test results apart from real data.

### Working setup

**D30. A second Claude session shares this folder.**
- The session that set up Isoquant owns `.env` and `leadengine/ai.py`. Changes there are coordinated, so neither side overwrites the other.

## 2026-12-18 — Phases 2 and 3: draft, review, send, learn

Built against Components Map v2. Defaults that still need your decision are in `CHANGES.md` (C1–C16).

### Groundwork

**D31. The phase 1 audit found the code matched D1–D30, with four small differences.**
- The Hunter verifier is never cached; everything else from Hunter is cached for 30 days.
- Email statuses use Hunter's own words.
- Flagged companies have no follow-up action in the dashboard.
- Each company is researched only once: a name already in the database is cut at Stage 1. Flagged and failed companies are never retried as a result.

**D32. Phases 2 and 3 live in a new package, `leadengine/outreach/`.**
- New settings go in `leadengine/outreach/settings.py`, not `config.py`, and are documented in `.env.example`.

**D33. `ai.py` was changed, with your go-ahead.**
- `ask_json` now accepts a `model` option (used for `DRAFT_MODEL`) and a system prompt.
- The shared client has a lock, so two threads can't create two clients at once.
- Thinking stays off, as in D11.

**D34. Database connections now close after each use.**
- Before, they were only committed. That left files open in the long-running server and locked them on Windows.

### Storage

**D35. Seven new tables, added without touching existing rows.**
- `email_drafts`, `email_sends`, `suppression`, `settings`, `style_rules`, `shadow_runs`, `audit_log`.
- They are created with "create if missing". Tested on a copy of your live `leads.db`: the old row counts were unchanged.

**D36. Evidence quotes get stable IDs worked out from the stored evidence, so no migration is needed.**
- Examples: `compliance_hiring#roles`, `compliance#status`, `funding#0`, `sprinto#0`.
- Only signals that came out positive can be cited. A quote proving a negative ("4 roles checked, none matching") is never citable.

### Drafting and the claim check

**D37. Every draft keeps a claims list, and code checks it.**
- Each claim is a sentence plus the ID of the evidence it comes from.
- A claim passes only if its words come from its quote, or restate its own signal (for example "hiring for compliance roles") about this company.
- Every number in the email must appear in the saved evidence.
- A draft that fails is **held**. This is enforced in code, not left to the prompt.
- Tuned on real drafts from this morning's run. Real paraphrases ("AI radiology platform") pass; invented facts ("expanded into 12 countries", "fined by regulators") fail.

**D38. If the LLM is unavailable, a template writes the draft.**
- It picks the strongest signal, in rubric order, and keeps only sentences that pass the claim check.

**D39. The email is a plain-text body with a sign-off. The footer is added at send time.**
- The footer is signature, opt-out line and postal address.
- Every send also carries a `List-Unsubscribe` header when a reply address is known.

**D40. Every Save is a new version, marked "by human".**
- The edit ratio is measured against the AI draft that version came from.

### Sending

**D41. Three email providers, chosen with `EMAIL_PROVIDER`.**
- `dryrun` (the default) records and sends nothing. `gmail` and `resend` are the real ones.
- The demo and the tests always use a fake sender, whatever the setting, so they can never send real email.

**D42. Gmail connects through a browser sign-in.**
- Run `python -m leadengine gmail-auth`. It is built on Google's REST API directly, so no new packages are needed.
- Access requested: send, plus read-only for spotting replies and bounces.
- The refresh token is stored in `~/.leadengine/`, outside the repo, never in the database or logs.
- Google expires refresh tokens after 7 days while the OAuth app is in *Testing*. Set it to *In production*, or to *Internal* for a Workspace account.

**D43. Resend needs a verified domain with SPF and DKIM.**
- Delivered, bounced and complained arrive through a signed webhook at `/webhooks/resend`.
- Unsigned webhooks are refused.

**D44. No real email goes out while sender details are placeholders.**
- A real send is blocked until `SENDER_NAME` and `OUTREACH_FOOTER` (your postal address) are set.
- Dry runs only warn.

### Guardrails

**D45. The same guardrails apply to manual and automatic sends, enforced in code.**

| Check | Manual send | Autopilot |
|---|---|---|
| On the suppression list | Blocked | Blocked |
| Address failed verification | Blocked | Blocked |
| Pattern-guessed address | Needs an explicit tick | Never sent |
| Unverified address | Warning | Not sent |
| Name or company mismatch (D25, the Hercules case) | Warning | Not sent |
| Held for unbacked claims | Needs an explicit tick | Never sent |
| More than 10 sends today | Blocked | Blocked |
| Company emailed in the last 30 days | Blocked | Blocked |

**D46. Outcomes only move forward.**
- A late "delivered" never undoes a reply.
- A bounce or complaint adds the address to the do-not-email list.
- 2 bounces or 1 complaint in the last 20 sends pause autopilot and raise a red banner.

### Learning

**D47. No fine-tuning.**
- Ten emails a day is far too little. The drafter instead gets your 3 most similar past emails as examples, ranked by same POC role, then same lead signal, then whether they got a reply. Bounced emails are never used.

**D48. Each send gets a one-line summary of what you changed.**
- It's written by the LLM, with a rule-based fallback.

**D49. Style rules are proposed only when at least two edits agree.**
- They start as "proposed". The drafter uses them only after you approve them on the Learning tab.
- Learning runs on every send, whether autopilot is on or off.

### Shadow mode and readiness

**D50. Shadow mode runs after every manual send.**
- The learner redrafts the same lead without seeing what you sent, compares the two, and checks its draft against the confidence gate.
- Nothing from shadow mode is ever sent.

**D51. The readiness card shows emails sent, median edit, trend, reply rate and the share of shadow drafts that pass the gate.**
- These are measured against the bar in C6.
- The 0–100 score shows how close each measure is to its bar. It reports "not ready yet" with the reasons.

### Autopilot

**D52. The autopilot switch is off by default.**
- Turning it on shows the readiness score, and needs an explicit override while below the bar.
- When on, untouched AI drafts are rewritten with the latest examples and rules, then gated. The first gate-passing draft, and every 5th after it, is held for your review.
- **Kill switch:** turning it off sends queued drafts back to review immediately, and the send loop re-reads the switch before every single send.
- Every automatic decision goes in the audit log: what was sent, why it passed, and which examples and rules it used.

**D53. The daily run gained step 6, "draft emails for the top leads".**
- It never sends unless autopilot is on. It also checks for replies and bounces.
- A drafting failure can't fail the discovery run.

### Dashboard

**D54. New dashboard pieces, without a rewrite:**
- an autopilot switch in the header;
- a review and send panel in each lead's detail panel;
- a **Progress** tab: status per company, outcomes you can mark by hand, CSV export;
- a **Learning** tab: readiness, style rules, shadow comparisons, edits, do-not-email list, audit log;
- a **Sources** column on All companies, showing where each company's evidence came from;
- CSV export of companies.

**D55. Some work was split across helper agents, each owning separate files so they couldn't collide.**
- One built the Gmail and Resend senders and their tests.

### Testing

**D56. Tests use Python's built-in `unittest`, so there's nothing extra to install.**
- 26 tests (37 after D58–D64): pattern guess blocked, suppression honoured, daily cap, 30-day rule, claim without evidence held, kill switch, the override needed below the bar, the review sample, the bounce-spike pause, the readiness calculation, and the Gmail and Resend senders.

**D57. The offline demo now runs the whole outreach loop after discovery.**
- Edit, send, outcome, learning, shadow comparison, then autopilot on and off. The 15 fictional companies end where they did before.
- With `EMAIL_PROVIDER=dryrun`, drafting on real leads (a copy of this morning's data, Isoquant only) wrote 6 drafts and sent nothing.

## 2026-12-18 — Disagreement score and hybrid retrieval

**D58. Every sent email gets a disagreement score, 0–100.** It measures how much the human changed the AI draft. The goal of the learning loop is to bring it down.
- The structural part comes from word-level and line-level diffs (words and lines added and removed) and whether the subject changed.
- The judged part comes from an LLM that rates the disagreement in substance and returns categories (opener, length, subject, Sprinto pitch, claims, personalization, tone, structure, CTA, sign-off) and one general reason per change.
- They're combined with weights in settings (CHANGES.md C17). Without an LLM, a rule-based judge supplies categories and reasons, and the structural score stands. Each LLM step keeps a fallback.
- The judge's one-line summary replaces the separate edit-summary call, so a send costs one LLM call, not two.

**D59. The email memory (`email_memory`) is the retrieval store.** One row per send holds:
- the company profile at send time;
- keywords;
- the AI and final text;
- the full disagreement breakdown;
- the ids of the past emails the draft was built from, which closes the loop.

The table is additive, and existing data is untouched. Shadow runs gained a `disagreement` column.

**D60. Retrieval is hybrid.** It replaces "same POC tier + same signal".
- A metadata retriever matches stage, employee band (log distance), regulated-data industry, frameworks, lead signal, other signals and POC tier.
- A BM25 retriever matches description keywords.
- An optional embedding retriever runs when `EMBED_MODEL` is set.
- Reciprocal-rank fusion merges them. Replied emails get a 15% boost; bounced or complained ones are never used.
- Weak neighbours (profile match below 35% and no keyword overlap) are dropped, so a poor match can't teach the wrong style.
- `RETRIEVAL_MODE=simple` keeps the old method for comparison.

**D61. The drafter gets two things from retrieval:**
- **Examples:** what was actually sent to similar companies, with why each is similar.
- **Corrections:** the reasons and scores from AI drafts for similar companies that the human changed.

The claim check is unchanged, so retrieved text can shape style but can't introduce facts about the new lead.

**D62. Readiness uses median disagreement** (15 or less over the last 10 manual sends) once scores exist. It falls back to the edit ratio for older data. Shadow drafts are scored the same way, with the rule judge only, so there's no extra LLM call.

**D63. A learning simulation tests the loop on dummy data** (`python -m leadengine learn-sim`).
- 60 fictional companies across 12 segments: Series A/B/C × healthcare, fintech, HR and developer tools.
- A simulated salesperson with a hidden preferred email per segment, and a stand-in LLM that copies style from the examples it's given.
- Each run uses its own databases, `data/sim-*.db`.
- It checks the mechanics, not real-world gains.

**D64. Dashboard additions:**
- The Learning tab has a disagreement chart (a dot for each email, plus the average of the last 5 and the bar) and a table of every edit.
- The draft panel shows your live disagreement as you edit (diff-based) and which past companies the draft learned from.

**Results (simulation, seed 7, 60 emails):** mean disagreement per block of 10 emails.

| Setting | Emails 1–10 | Emails 51–60 | Examples from the lead's own segment |
|---|---|---|---|
| No learning | 63 | 58 | n/a |
| Old retrieval | 36 | 13 | 10% |
| Hybrid | 33 | 1 | 60% |

Seeds 1–3 give the same picture: hybrid ends at 0.5–2, and old retrieval at 22–34.

**D65. Real and dummy data are separate datasets.**
- Real data is `data/leads.db`. Live runs, real sends and the demo run happen only there.
- Dummy data is `data/dummy.db`, built by `learn-sim` and opened with `serve --dummy`. It's marked `dataset=dummy` in its settings.
- On a dummy database, live runs are refused (Run now, the CLI and the scheduler), and every send goes through the dry-run sender whatever `EMAIL_PROVIDER` says.
- The real database can't be marked dummy, and `learn-sim` never writes to it.
- Why: on 2026-12-18 Run now was clicked while the dashboard was on the simulation database. A live run (66 Serper searches, Hunter off, nothing sent) landed among the dummy companies, and its drafts learned from simulated emails.
- Those 20 companies are kept as dummy data, as the user asked: they're saved in `data/dummy_scraped.json` and re-imported whenever `learn-sim` rebuilds the dummy dataset.

**D66. Demo redirect: no real prospect ever receives an email.**
- Every send goes to `DEMO_REDIRECT_TO` (the user's own inbox), with a "[Demo]" subject prefix and a `[DEMO REDIRECT]` note naming the prospect.
- `to_email` keeps the prospect's address and `delivered_to` records the inbox. A bounce on a redirected send doesn't suppress the prospect.
- A real provider without a redirect is blocked unless `ALLOW_REAL_RECIPIENTS=yes`, which also needs `POSTAL_ADDRESS`.

**D67. Sprinto content comes from the Sprinto SMB page.** The footer and four `SPRINTO_FACTS` are set in `outreach.env`. The call to action is booking a 15-minute video call.

**D68. Non-secret settings live in `outreach.env`**, loaded after `.env` without overriding it. Secrets stay in `.env` or outside the repo.

**D69. Standard email template:** trigger → problem → value (a Sprinto fact) → proof (a Sprinto fact) → call to action → "Best,". It's used when nothing has been learned yet; learned examples override it.

**D70. A dummy database can send real email only while `DEMO_REDIRECT_TO` is set.** Without it, sends fall back to the dry-run sender.

**D71. Gmail sending via OAuth** (loopback flow with PKCE; scopes gmail.send and readonly). The client secret and token are stored in `~/.leadengine/`, never in the repo, the database or logs.

**D72. Real-send metrics ignore simulated rows.** The daily cap (`sends_today`) and the readiness reply rate exclude `provider='sim'`. Before the fix, the 60 simulated history emails filled the cap and made the reply rate 1.6%. Checked live on 2026-12-20: a reply to a redirected Gmail send was detected and marked replied.

**D73. Dummy companies are scored with the real ICP rubric.**
- Before, every dummy company was hard-coded to 80/Hot.
- Now each one gets optional signals: sells to enterprise, job posts mention an audit, hiring security roles, hiring enterprise sales. Later stages get them more often.
- `rubric.score` then scores them like real leads, with breakdown and reasons, and the fresh leads are ranked by score.
- The signals come from a generator seeded by the company name, so the learning simulation's random sequence and results are unchanged (seed 7: hybrid 20.9 → 1.7).
- Result: the 60 history companies score 50–100 with 19 distinct values, and today's 10 leads score 54–80 (5 Hot, 5 Warm).


## Phases 4–5: replies, follow-ups, booking, CRM (2026-12-21)

Spec: `docs/phase-4-5-spec.md`. Interfaces: `leadengine/flow/CONTRACTS.md`. Built by five agents in parallel, each owning separate files against one shared schema (`flow/schema.py`) and one config file (`flow/config.py`), then joined up by two integration agents.

**D74. One flow state object per lead, written only by code.**
- Each lead has a single record, under 4 KB, with an id starting `fl_` (`flow/state.py`, `flow/flowstore.py`).
- Changes go through one pure function: `apply(state, event)` returns the new state plus a list of effects.
- Every write checks the revision number and commits in one transaction, together with the event log entry and any outbox rows.
- The event log is the truth: the state can be rebuilt from it.
- The model can only propose small changes to the facts, objections and message summaries, and code validates them.

**D75. Allowed moves only.** A transition table lists every allowed pair of state and event. Anything else leaves the state unchanged and goes to a person.

**D76. Exactly-once sending through an outbox.**
- Each step has a unique key, and its row is written before sending.
- If a send times out with an unknown result, it's marked `send_unknown` and never resent automatically.
- A new outbound draft cancels any queued, unsent one for the same lead. The property test found two slot offers going out in the same minute without this.
- A stalled step is redone once, then goes to a person.

**D77. Failure fallback with no retry storms and no token waste** (asked for on 2026-12-21; `flow/resilience.py`).
- **Circuit breakers:** each service (AI, Gmail send, Gmail read, calendar, Hunter, CRM) has a breaker, stored in the database so it survives restarts.
- **Internet down:** a network error pauses every network service at once. After a cooldown exactly one test call is made. The cooldown starts at 60 s and doubles after each failed test, up to 30 min.
- **Sign-in broken:** an OAuth error (invalid_grant, 401) makes no further calls at all until you reconnect, or until the token file changes.
- **Rate limits:** 429 responses honour Retry-After.
- **Our own errors:** other 4xx errors never pause a service.
- **Deferred, not failed:** a step blocked by a paused service is put off to the retry time. It doesn't count as a failed attempt, and that service isn't called again for the rest of the pass.

**D78. AI cost guard.** Every AI call goes through `llm_json`:
- the 7-day cache is checked first;
- then the budgets: 60 calls an hour, 300 a day, 12 per lead a day;
- then the breaker;
- then exactly one call with `ai.ask_json(retries=0)`, avoiding ai.py's own sleeping retries, plus at most one repair call if the JSON is invalid.
- Blocked calls are logged and cost nothing.
- Some decisions need no AI call at all: stop words, automatic mail, prompt-injection phrases, the closing and courtesy notes, and the verifier when a code check has already failed.
- The cache key includes the prompt version and the shared-rules version, so editing a prompt invalidates it.

**D79. A conservative fallback when no model answer comes back.**
- The classifier returns `unclear`, so a person decides. It never guesses `interested`.
- The writers use rule-based templates built only from evidence and facts, marked `fallback`.
- The conversation fallback always goes to a person.
- The verifier can only block: if it's unavailable, the draft is held.

**D80. Inbound safety.**
- Stop and unsubscribe rules run before any model call.
- Quoted text, signatures, HTML, hidden text and tracking links are removed before classifying.
- Automatic mail is never answered.
- Replies that can't be matched to a lead, or that come from an unknown sender, go to a person (urgent if a call is booked).
- If a Google sign-in error affects the whole token, all three Google services are marked as needing a reconnect.

**D81. Writers and validators.**
- The prompts are copied verbatim from the spec into versioned files.
- Code fills in names, times, links, the signature and the opt-out line.
- Every §10.2 check runs before rendering.
- Known gap: a customer name at the start of a sentence isn't caught by the code check; the verifier is the backstop.

**D82. Slots and booking (`flow/slots.py`, `booking.py`, `booked_change.py`).**
- A slot needs a full hour clear before and after, counting tentative and all-day events, out-of-office, and other leads' holds. Holds are also tracked in our own table.
- A short push that would end outside the call windows is escalated to a person (Definition of done item 10), not counter-offered.
- Times the lead states themselves skip the :00/:30 rule and the lead's reasonable hours.
- When re-checking at confirmation, the 24-hour notice doesn't apply, but the call must be at least 60 minutes away and the one-hour buffer always applies.
- Retried event creation uses a fixed event key, so it can't create a second event.

**D83. Calendar access.** The calendar scopes (`calendar.events`, `calendar.freebusy`) are added to the Google sign-in. An old token without them fails closed ("Calendar not connected: run gmail-auth again") and Gmail keeps working. Demo runs, tests and the dummy database always use the fake calendar.

**D84. CRM.**
- The `local` CRM is the default.
- HubSpot and Pipedrive adapters are written but not connected (C23).
- Syncs are skipped when nothing changed (same payload hash), and the stored record ids make retries update rather than duplicate.
- Failures back off from 60 s, doubling up to 6 h, for at most 8 attempts.
- A CRM sync never blocks email.

**D85. Dashboard actions.**
- Approving a draft whose checks failed needs an explicit override, which is recorded.
- A queued draft can't be discarded (it would still send): pause the lead instead.
- Settings keys are `global_pause` and `autopilot_scopes`, with every switch OFF.
- Conversation replies stay locked until 20 agent replies have been reviewed with a low edit rate.

**D86. Timing rules.**
- The closing note goes 7 business days after the third follow-up.
- The 24-hour gap between emails doesn't apply to confirmations or booked-call changes ("running late" can't wait a day).
- A finished lead's flow is marked inactive, so the same contact can get a new flow later, for example after the 6-month not-interested cooldown.


- **Offline demo:** all 15 fictional companies end up where they should. 6 are ICP-fit with POC emails, scoring 73–92. The others are a weak fit, a competitor, a Sprinto customer, a consumer brand, a broken site and a company with no website.
- **Phases 2–3 demo:** 6 drafts. 3 edited and sent by the sandbox "human" (edits 25–31%). Shadow similarity rose 75% → 78% → 94% as examples and approved rules built up. Autopilot sent 1, held 1 as the review sample, held 1 for an invented fact, and the kill switch turned it off.
- **Live test** (2026-12-18, 8 companies, before Serper was added, Hunter off): it worked end to end in about 3 minutes, and 1 of the 8 was ICP-fit. Scores were low because the job-board signals weren't available yet.

**D87. The engine (`flow/engine.py`) moves every open lead one step per pass.**
- Each pass, in order: check the global pause and the breakers, read new replies, classify them, apply the rules, carry out the effects, fire due timers, send through the outbox (with the send-time checks), expire holds, retry CRM syncs, run the watchdog.
- When a service is unavailable, the step is stored in `flow_pending` with a retry time. No attempt is counted, and that service isn't called again in the same pass.
- Tested: with the network down, one pass over 20 due leads makes at most one AI attempt and one Gmail attempt, and the next pass makes none.

**D88. A first email sent in phase 2 starts a flow** (`flow/bridge.py`).
- Bounces and complaints recorded in phase 2 reach the flow as well.
- The hooks never break sending.
- In demo-redirect mode, the redirect inbox is added to the lead's accepted senders, so your replies are matched.

**D89. Every flow send goes through the phase 2 guardrails.** That covers the demo redirect, the real-recipients block and dry-run on dummy data. Replies go in the same Gmail thread, with In-Reply-To and References set.

**D90. Approving a draft captures your edit.** The AI's text is compared with the final text, whether you edited before approving or while approving, and the disagreement is stored using the rule judge, with no AI cost. A draft can be regenerated at most 3 times; after that the dashboard asks you to edit it instead.

**D91. The lifecycle demo** (`python -m leadengine flow demo`) runs 16 scenarios in temporary databases. It uses a fake clock, inbox, calendar and sender, and a scripted model, so it uses no network and no tokens. Drafts are approved through `approve_draft`, with every autopilot switch on except conversation replies. Result: 16 of 16 pass.

**D92. Settings Arnav confirmed on 2026-12-21** (in `outreach.env`).
- **Google Calendar** (`CALENDAR_PROVIDER=google`).
- **Call windows** are Mon–Fri 10:00–13:00 and 15:00–22:00 IST. The evening hours were added so US East and Central leads get slots (9:00 am their time).
- **Same-day push gap** is 30 minutes.
- **Urgent alerts** go to the dashboard and by email (`flow/alerts.py`):
  - every engine pass sends one email listing the urgent items not yet alerted, to `ALERT_EMAIL`;
  - at most 6 an hour, and an item is never alerted twice;
  - while Gmail is paused (offline, needs reconnect) no attempt is made and the items wait;
  - other errors count against the item, and after 3 the item stays on the dashboard only.
- **Facts file:** `knowledge/sprinto.md` is approved as it stands.
- **CRM:** stays `local` until Arnav's connector is ready.

**D93. Zoho CRM is the CRM** (`flow/crm/zoho.py`, `CRM_PROVIDER=zoho`, Zoho India data centre).
- **What syncs:** Accounts, Contacts and Deals, using Zoho's upsert the first time and the stored id afterwards, so retries never duplicate. Stage changes and the last message are added as notes.
- **Secrets:** the access token is refreshed and kept in memory only. Secrets are scrubbed from every error and never stored in the database.
- **Failures:** an expired or revoked Zoho authorization goes through resilience as an auth failure, with no retry storm.
- **Where it applies:** Zoho is used only from `data/leads.db` and `data/dummy.db`. The offline demo, tests and temporary databases always use the local CRM, so fake companies never reach Zoho.
- **Dummy data:** records synced from the dummy dataset are labelled "[Demo]" in Zoho.
- **Local record:** the local CRM table keeps recording either way.
- **Connected 2026-12-21** to the Masters Union org. Engine stages map to Zoho's standard Deal stages: New lead and Emailed → Qualification; Replied and Conversing → Needs Analysis; Interested → Value Proposition; Call booked and "needs a person" → Identify Decision Makers; closed and suppressed → Closed Lost. Each deal's notes keep the exact engine stage. A test sync created "[Demo] Lumengrid · Sprinto".

**D94. Demo pacing applies to dummy data only** (`flow/config.DEMO_PACE`, set by the engine at the start of each pass).
- **The problem:** during the live demo, an approved answer to a reply was held until the next day by "one message per thread per 24 hours" (§2). After 16:30 IST the send window would also have held it overnight.
- **The rule now:** on the dummy dataset, the 24-hour thread gap and the send window are skipped. Dummy leads are fictional and every email goes to `DEMO_REDIRECT_TO`.
- **Unchanged:** real data (`leads.db`), the offline demo and the tests keep both rules exactly as the spec says.
- **Answered by Arnav (2026-12-21): yes.** See D95.

**D95. An answer to the lead is never held by the 24-hour gap, on real data too** (`state.answering`).
- **The rule now:** the gap applies only to unprompted emails (follow-ups and nudges). If the lead wrote after our last email, the next email goes out as soon as it is approved. This deliberately changes §2 "never two messages in a thread within 24 hours".
- **Still applies to real data:** the send window (9:30–16:30 in the lead's local time), the daily cap, and the 24-hour gap before a follow-up.

**D96. Resume answers the reply that came in while a person owned the thread.**
- **Before:** a reply that arrived during a handoff was only logged. After Resume, the flow went back to its earlier state and waited, so an "interested" reply never got slots.
- **Now:** Resume runs the unanswered reply back through the reducer. It reuses the stored classification, so there is no new LLM call and the message is not recorded twice. Resume also closes the flow's open handoff items, so the lead leaves "Needs me".

**D97. The engine and the reply check run whenever the dashboard is up.**
- **Where:** every `serve`, `--dummy` included, runs the engine pass and the old "Check for replies" outcome check every `POLL_MINUTES` (set to 1 in `outreach.env`).
- **Failures:** the outcome check goes through the `gmail_read` breaker, so an outage or expired login makes one call, then waits out the cooldown.
- **Never in:** the offline demo or the tests.
- **Dashboard:** the Progress tab refreshes every minute, and the button is now "Check now", for an immediate check. The second terminal with the tick loop is no longer needed.

**D98. Resume waits the normal follow-up interval, and code strips greetings and sign-offs the model writes.**
- **Resume:** a resumed thread with nothing to answer schedules its follow-up after the usual `FOLLOWUP_WAIT_DAYS`, never immediately. Before, an instant follow-up fired the moment Resume was clicked.
- **Greetings and sign-offs:** the live model often writes "Hi Quinn," and "Best, Arnav" although the prompt forbids it. The renderer adds both too, so drafts failed the structure check and were held. `writers.strip_frame` now removes a first-line greeting and a trailing sign-off block before validation. The validator stays as a backstop.

**D99. Demo calls can go on the real Google Calendar** (`DEMO_REAL_CALENDAR=yes` in `outreach.env`, `flow/calendar/demo.py`). Approved by Arnav on 2026-12-21, which relaxes the spec's "no real calendar events from demo runs" for his own calendar.
- **When it applies:** only when the open database is `data/dummy.db` and `DEMO_REDIRECT_TO` is set. The offline demo, temporary databases and tests always use the fake calendar.
- **What it does:** slots are chosen from Arnav's real free/busy. Holds and events are titled "[Demo] …". The invite goes only to `DEMO_REDIRECT_TO`, never to the fictional prospect, whose address is noted in the description instead.
- **Setup needed:** the Google Calendar API must be enabled in the OAuth client's Cloud project, otherwise Google returns 403 and the breaker pauses calendar calls.

**D100. The dashboard is organised around the company side panel** (`dashboard.html`, `static/flow.js`, `static/flow.css`).
- **Top bar:** Leads, Pipeline, Calendar, Companies and More (Review queue, Handoffs, Email log, Learning, Runs, Rubric). Service health, global pause and every autopilot switch moved into one System pop-over. Only urgent items stay on the page, as a banner.
- **Side panel (click any company):**
  - a progress bar: Drafted → Sent → Replied → Talking → Slots offered → Call booked → Call held;
  - the booked call, with a Join link and countdown;
  - the state, the next action and the controls (pause, take over, resume, close);
  - any handoff, with its actions;
  - the whole conversation in order, ending with the next AI draft to approve, edit, regenerate or discard.
  The first-email editor stays until it is sent, then folds away. Research and the technical flow card fold away below. The panel refreshes every 20 s, unless you are typing.
- **Pipeline:** replaces the old Inbox and Progress tabs. Each company has one row, showing its stage, last activity, next step and meeting.
- **Calendar:** a week grid of booked calls in `MY_TZ`, with Upcoming and Recent lists. The Leads list gets a right-hand column showing the call time, or the stage.
- **API:** `GET /api/flow/company/{id}` returns a company's conversation for the panel.

**D101. While email is redirected, calendar invites are redirected too, on real data as well.**
- **The rule:** with `DEMO_REDIRECT_TO` set and `data/leads.db` open, bookings use the redirecting Google Calendar. The invite goes only to the redirect address, and titles start with "[Demo]".
- **Why:** before, email was redirected but a booking still invited the real prospect's address. A test run could have sent a genuine invite to a real person.
- **After the redirect is removed:** with `ALLOW_REAL_RECIPIENTS` and real sending on, the normal Google Calendar invites the real prospect.

## Known gaps / next steps
- Phase 4–5 gaps:
  - **"Not interested" is suppressed permanently.** Only the reason text carries the 6-month date; nothing lifts it automatically.
  - **Unclear change requests:** if a booked call's change is unclear, it goes to you instead of a clarifying question to the lead. The one-time "holding" reply isn't sent yet.
  - **Customer-name check:** a customer name at the start of a sentence isn't caught by the code check; the verifier is the backstop.
  - **Reply detection skips mail from yourself.** If the demo redirect pointed at the sending account itself, replies wouldn't be detected. Today it points at a different address, so this doesn't apply.
  - **Calendar access:** booking with your real calendar needs `gmail-auth` run again to add calendar access (C24).

- Dealroom is a placeholder until there's a paid API key.
- Websites that only render with JavaScript can't be read; they end as errors.
- Companies with common names can resolve to the wrong website (one example from the live test: "Hercules").
- "Pattern guess" emails are unverified. Sending to one needs an explicit tick, and autopilot never sends to them. This morning's live run had Hunter off, so all 6 of its POC emails are pattern guesses.
- Sender details, the postal address and the approved Sprinto claims are placeholders (CHANGES.md C1–C5). Real sends stay blocked until they're set.
- Gmail is connected (D71). The OAuth consent-screen status decides how long the sign-in lasts: 7 days in *Testing* (C8).
- Resend is built and tested the same way, and needs a verified domain plus a public URL for its webhook.
- "Unsubscribe" replies are marked by hand on the Progress tab; reply bodies aren't read automatically (C15).
- Gmail can't report "delivered": only replies and bounces.
- Flagged and failed companies are never retried, because names already in the database are cut at Stage 1.
- The disagreement judge and hybrid retrieval are tested on dummy data and the offline demo only. The LLM judge prompt hasn't yet run against Isoquant, and no embedding model is configured (C20).
- The simulation's salesperson and LLM are simulated: the drop it shows proves the mechanics, not the size of the real-world gain.
- Not yet done: a full live run with Serper and Hunter both on. It will use Hunter credits, so it waits for your go-ahead.

## D102 · Hunter.io answers are kept and shown in the dashboard
Hunter is slow and spends credits. Every Hunter answer (domain search, email finder and now the
email verifier too) is saved in `api_cache` on the first call and reused for 90 days, so a repeat
run for the same domain is instant and costs no credits. The company drawer has a fold, "What
Hunter.io returned", served by `GET /api/companies/{id}/hunter`. It shows the saved answers
(people, roles, emails, confidence, pattern, verification and the raw JSON) for use in demos.

## D103 · Booking an exact time the lead (or we) named; no silent stalls
Found in the 22 Dec real run (Defendify): the lead accepted 23 Dec "but at 4pm IST instead of 3pm".
- **Slot replies** (`prompts/slot_reply.md` v2) now get the current time, the reference time zone, each
  slot's local time and the last few emails. New field `proposed_start`: a specific time the lead names,
  or the one time our last email proposed when they just say "Okay". The engine books it straight away when
  the calendar is free and the slot rules pass (`booking.add_exact` adds it to the open offer, then the
  normal confirm path runs). If it can't be booked, the re-offer picks the free slots nearest that time
  (`booking.offer(near=)`); before, the lead's request was ignored.
- A short reply the classifier calls "unclear" while slots are out ("Okay.", "4pm works") goes to the slot
  reader first, and is only handed to a person if that also can't place it.
- **Our own emails**: when an email we send (a person's edit, or the agent's reply) confirms one exact
  time ("Yes 4PM works, I'll send the invite"), `prompts/agreed_time.md` reads it and the time is booked
  right after the email is sent, so the promised invite really exists. If it can't be booked, a person is told.
- **Book a time** in the company panel: a person books an exact time by hand (calendar must be free; the
  window rules are relaxed because a person chose it). Endpoint `POST /api/flow/{id}/book`. The agent then
  writes the confirmation email with the link. `booked` is now allowed from early and person-owned states.
- **Resume / buttons**: a human action not allowed in the current state is a no-op. Before, a double-click
  on Resume queued "transition not allowed" items and replayed the reply again, bumping the revision so the
  draft being edited was thrown away as stale. Dashboard buttons now ignore repeat clicks for 5 s.
- **Approved drafts**: a draft a person approved is no longer discarded just because the revision moved;
  only a new reply from the lead makes it stale.
- **Model budget**: one busy thread hit `LLM_MAX_CALLS_PER_FLOW_PER_DAY` (12) and every next step was
  deferred as "model unavailable" with nothing shown. Default raised to 40 in `outreach.env`, and when it is
  reached the panel shows an "AI limit" alert with the real reason.
- **Progress bar** only moves forward: it shows the furthest step reached (reply, slots sent, booked), so a
  handoff, Resume or re-offer no longer makes it jump back.
- After booking, changes such as "running late, can we start at 4:15?" use the existing 7A flow: the same
  event is moved and a "new time works" email is drafted (checked on a copy of the live data).
- Google free/busy repeats our own holds as anonymous busy blocks (no event id), so a flow's own 3:30pm
  hold blocked booking 4pm on the buffer rule. `booking.recheck` now drops id-less blocks that exactly match
  one of the flow's live holds (`_drop_own_freebusy`).

## D104 · Edge-case sweep of replies before and after booking
A harness (real model; fake calendar, sender and clock; one temp DB per case) ran 28 realistic replies.
Fixes from it:
- **Interested + a time** ("can we do it at 7pm tomorrow?"): book that time if it is free and inside the
  rules; otherwise offer the free times nearest to it. Before, the time was ignored.
- **"Either 1 or 2"** books the earliest allowed; **"what will we cover? anyway 3 works"** books 3 (a reply
  the classifier calls a question is also read by the slot reader while slots are out).
- **Ranges**: "next week", "after the 15th", "Tuesday afternoon" become `wants_later_than` / windows and the
  re-offer now honours them (`booking.offer(windows=, later=)`); before, it re-offered this week's times.
  If the slot reader is unsure but the classifier is sure it is a reschedule, it is treated as one.
- **Booked-call changes** (`booked_change.parse_stated_time`): "same time" keeps the booked clock time;
  "an hour earlier" / "30 mins later" shift the booked start; an explicit date ("Thursday 14 January") wins
  over the weekday; a time with no day means the call's own day; an unzoned time means MY_TZ (every time in
  our emails is shown in it). "Running late, let's do 4:15 instead of 4" moves the same event to 4:15.
- **After booking**: "thanks, see you then" / "thanks for the call" is a pleasantry (no handoff, booking
  kept); a question ("what should I prepare?", "add my colleague") keeps the booking and puts the question
  in front of a person; "wrong person" hands it to a person. Before, each raised "transition not allowed".
- **Verifier** now reads the email as the lead will see it (code blocks such as the booked time filled in);
  it used to hold correct confirmations for "never states the time" because it saw `{{CHANGE_BLOCK}}`.
  It also knows the booked call length (CALL_MINUTES) and that a time-zone question is part of the slot ask;
  it used to hold every slot email.
- Slot emails never write a day or time themselves, not even to repeat the lead's request (prompt 1.1).
- Resume replays a slot answer through the slot reader (a replayed "4pm instead" used to do nothing).
- Slot/agreed-time prompts read the engine clock (so the fake clock and real clock agree).
Expected behaviour confirmed: a time inside MY_WINDOWS (3pm-10pm IST) is booked as asked; a time in the
1-3pm break or after 10pm gets the nearest free times instead; a bare "Okay" to three options goes to a
person (it never guesses which one).

## D105 — Leads view combines all runs

The top card listed only the latest run's ranked companies, so after run #2 only Defendify showed although run #1 (18 Dec) had six ICP-fit leads in the same `data/leads.db`. The card now lists every ranked ICP-fit company from every run in the database, newest copy per name, sorted by score; leads from an older run carry "run #N, date" next to the funding stage, and the funnel sums all runs. Numbering is the position in this combined list; the company panel shows the original "#rank in run #N". Front-end only (`dashboard.html`, cache `?v=55`); no data was copied or changed.

## D106 — Postgres (Neon) backend for the REAL dataset; SQLite stays for everything else

Why: the dashboard has to show the real database from a hosted site, and a SQLite file does not persist there.
What was done (not deployed; a deploy only happens when asked):
- `leadengine/pg.py` wraps psycopg behind the same `db.connect()` surface the engine already uses, translating
  the SQLite-flavoured SQL on the way through (`?` placeholders, `INSERT OR IGNORE/REPLACE`, `lastrowid`,
  `PRAGMA table_info`, `IS ?`, `BEGIN IMMEDIATE`, INTEGER/REAL/AUTOINCREMENT in the schema). No query in the
  engine was rewritten. `BEGIN IMMEDIATE` becomes `BEGIN` plus a transaction-level advisory lock, so every
  "claim" / revision check still serializes like SQLite's single writer did.
- Postgres is used only when `LEADENGINE_DATABASE_URL` is set AND `DB_PATH` is still the default real path
  (`db.using_postgres()`). The dummy dataset, `demo`, `learn-sim`, `flow demo` and all tests point `DB_PATH` at a
  SQLite file, so they never reach Postgres and the real/dummy separation (D-earlier) is unchanged.
  `dataset.is_real_db()` treats Postgres as the real database for the CRM and calendar guards; `mark_dummy`
  refuses it.
- `python -m leadengine pg-migrate [--replace]` copies `data/leads.db` (opened read-only) into Postgres with ids
  kept, moves the id sequences, and fails if any table's row count differs. It refuses a dummy source.
  Run on 2026-12-22: 537 rows, 35 tables, all counts match. `data/leads.db` was not changed.
- Checked: all 85 GET endpoints return the same JSON from SQLite (a copy of leads.db) and from Postgres, apart
  from the live `now` clocks; the `/api/companies` list gained an `id` tiebreaker so equal scores keep a
  stable order. `python -m tests.pg_runner` runs the unittest suite on Postgres (one schema per temp database).
- The connection string is in `.env.neon` (git-ignored), never in `.env`, the repo or the database. The Neon
  project is `leadengine` (separate from the existing `my-first-project`).
Not done yet: the 8 AM scheduler and the flow tick still run as threads inside `serve`; they need cron
endpoints before a serverless deploy. The Gmail client-secret and token files still live in `~/.leadengine/`.

## D107 — Company size relaxed to 1–1,000 employees; Costs tab

**Size.** `company_size` (6 points) now gives full points to any company with 1–1,000 employees, and 0 above 1,000. Before, 20–500 got 6, 501–1,000 got 3 and under 20 got 2. "Unknown but 5+ open roles" still gets 4. Size was never a filter, only points.
- Stored scores are not recomputed. On today's data only Converge (11–50 employees) would move, from 79 to 83.
- New runs use the new rule.
- Updated in `rubric.py`, the dashboard labels, `README.md` and `BLUEPRINT.md`.

**Costs tab.** The new module `leadengine/costs.py` keeps an `api_usage` ledger with one row per paid network call.
- **LLM calls:** token counts come from the response's `usage` block. They're metered by a hook on `ai.py`'s HTTP client, installed from outside, so `ai.py` itself is unchanged.
- **Serper:** every query actually sent.
- **Hunter.io:** credits per call (domain search 1, finder 1, verifier 0.5). Cache hits are recorded as money saved.
- **Attribution:** each call is tagged with what it was for: discovery (inside a run), reply agent (per flow), first-email drafting, or learning from edits.

`GET /api/costs` and the **Costs** tab show:
- this month's total (API spend plus fixed hosting and database);
- spend by service and by stage;
- cost per researched company, ICP-fit lead, email sent and booked call;
- savings: the free Stage 1 filter, the Hunter cache, the model-answer cache and the per-lead daily AI limit;
- free-tier usage, including live Hunter credits through the free `/account` call;
- the free services used.

Prices are list-price estimates in the new `costs.env` file (no secrets, documented there).

Runs before metering (#1 and #2) only have their Serper query counts (from run stats). Their LLM tokens were never recorded. The demo sandbox records nothing.

## D108 — Lower ICP-fit cutoff to 40; 25 days of news; more news searches

- **`MIN_ICP_SCORE` is now 40 (was 50).** Companies scoring 40–49 with no disqualifier are ICP-fit. They carry the Cold tier, since the tier thresholds are unchanged (Hot 70, Warm 50). This is a pure threshold change: no extra research is done.
- **`NEWS_LOOKBACK_DAYS` is now 25 (was 10),** in `config.py` and `.env.example`. At the user's request, the value in `.env` was changed from 10 to 25 as well.
- **Nine Google News searches added** (15 in total): Series C B2B software, Series B enterprise AI, Series A/B fintech, Series A/B healthtech, Series A cybersecurity, and plain "software startup raises Series A/B". The RSS feeds are free.
- **Paid research is still capped** at `SHORTLIST_SIZE` (20) companies per run. More news means more companies in the funnel, not more spend per run. The Stage 1 filter and the "seen before" rule are unchanged.
- **Stored companies are not re-flagged.** NuPlay AI (49) and Enmacc (43) from run #2 meet the new cutoff but have no point of contact yet. Finding one costs Hunter credits, so it waits for the user's approval.
- Follow-up (user's choice): NuPlay AI (49) and Enmacc (43) were marked ICP-fit with **example contacts** instead of a Hunter lookup.
  - Contacts: Jordan Lee, CTO, `jordan.lee@example.com`; Sam Patel, Head of Security, `sam.patel@example.com`.
  - `example.com` is a reserved domain and can never reach a real person. Every send is also still redirected to the demo inbox.
  - The contacts are marked `email_status='example'` ("example contact" in the UI) and `email_source='example (no lookup)'`.
  - Run #2 was re-ranked by score: Defendify, NuPlay AI, Enmacc.
  - Applied to both `data/leads.db` and Neon, so the two stay in sync.

## D109 — Demo day dashboard tab

A **Demo day dashboard** tab in the top bar opens one live board, laid out like the demo-day brief. It refreshes every 4 seconds with no page reload. The panels:

1. **ICP-fit companies.** Every run, ranked by score. Each row has the reasons and up to two source links from the stored evidence, the contact, their title and email. A "Demo only" badge shows while every send is redirected.
2. **Review and send.** Reply drafts waiting for review come first. Then the first email for each ICP-fit company that has no conversation yet, with "Draft first email" when none exists.
   - Edit and "Approve and send" use the existing endpoints (`/api/flow/review/*`, `/api/drafts/*`), so the demo redirect, the checks and the exactly-once outbox all still apply.
   - A held draft shows its reasons and asks before sending anyway.
3. **Counters.**
   - Emails sent and replies received count only conversation mail, not the unrelated inbox mail stored with an empty `flow_id`.
   - Meetings booked.
   - Average agent reply time: from the moment the agent picked a reply up to its draft being ready.
4. **Conversations and the full email chain.** Inbound mail is shown without the quoted history; outbound without the demo-redirect banner.
5. **Agent's reading of the last reply.**
   - Label, mapped to Interested / Needs more info / Hesitant / Not interested, or Unclear.
   - The other labels, and the classifier's one-line reason.
   - The exact words that decided it: a word-for-word quote, checked against the reply.
6. **Action log**, built from `thread_events`.
7. **Meetings**, in IST, with whether the invite went out.
8. **Disagreement score.**
   - A second reader (`flow/prompts/second_reader.md` v1) labels each reply without seeing the agent's label.
   - Score = distance between the two labels on one scale: interested 1, needs more info 0.67, unclear 0.5, hesitant 0.33, not interested 0. So 0 = same reading and 1 = opposite.
   - The chart marks replies above the 0.5 review line.
   - Readings are stored once per message in the new `reply_readings` table, in a background thread. With no model configured, a keyword reader stands in and is labelled "keyword rules".

Files: `leadengine/demoday.py` (`/api/demo/board`, `/api/demo/thread/{id}`), `static/demoday.js`, `static/demoday.css` (all scoped under `.dd`).

Checked on a copy of the real data:
- the second reader scored the three Defendify replies 0, 0 and 0.17;
- draft, edit, and send through the dry-run provider moved Converge into Conversations and the action log, and raised Emails sent to 6.

## D110 — Claim check treats money formats as the same
The claim "$25M Series B" for Converge was marked ✗ against the headline "raises $25 mn in Series B". The check compares words, and `25m` did not match `25` + `mn`.

`grounding.words()` now spells out the unit of an amount before comparing: M, mn, mln and million become "million"; B, bn and billion become "billion"; k and thousand become "thousand". The unit is changed only right after a number that is not glued to a letter, so "Series B", "B2B" and "SOC 2" are untouched. The 60% word-overlap rule and the separate number check are unchanged.

Saved drafts were re-checked with the same function. In `leads.db`, Converge drafts 4–6 now pass all 6 claims and are no longer held. Neon has no failing drafts.

## D111 — First email signs off with name and title; no stray link slash or evidence tags
You were fixing the same three things by hand on every AI draft (Defendify and Converge, versions 2–3). Two came from settings and one from how the drafter works:
1. **Sign-off.** The drafting prompt asked the model to end with the name only; the title was added at send time under a `--` line, so the draft stopped at "Arnav Agrawal" and the sent email showed the name twice. Now the template, the prompt and the rules fallback all end with "Best," / name / title. `drafter.finish_body()` enforces this in code whatever the model writes (keeping its closing word, e.g. "Best regards,"). The send-time footer (`sending.footer()`) is now only the opt-out line and the Sprinto line.
2. **Title.** `outreach.env` `SENDER_TITLE` changed from "Account Executive, Sprinto" to **"Lead, Sprinto"**, as you write it.
3. **The slash.** The call-to-action link in `outreach.env` ended with `get-a-demo/`, right above "Best,". It is now `https://sprinto.com/get-a-demo`.
4. **Evidence tags.** The model sometimes left ids like `[sprinto#0]` in the text. They are now stripped from the subject, body and claims in code.

The reply emails (phases 4–5) already signed with name and title (`writers.default_signature()`), so nothing changes there. Drafts that already exist are not rewritten.

## D112 — Evals: every step on the real model, graded by a second model
`python -m leadengine eval` (or `--only KEY,KEY`) tests each step of the components map on the real writer model (`deepseek-v4.1-flash`), and a different model, `glm-5.3-flash`, judges the open-ended output. The unit tests still use scripted model answers; the evals measure what the model actually does. Results are in the dashboard under **More › Evals** and in `data/evals/` (one JSON file per run, plus `latest.json`).

- **Budget and safety.** Each run is capped at `EVAL_MAX_CALLS` (50), writer and judge calls together; past the cap, calls are refused without a network request. The run uses a temporary copy of `leads.db` with the model cache cleared, and sends, books and looks up nothing. Labelled cases are made-up companies (`leadengine/evals/cases.py`). The judge prompt is versioned (`leadengine/evals/prompts/judge.md`). Settings live in `evals.env`.
- **The judge's own call.** The judge model rejects the `thinking` field that `ai.ask_json` sends, so `evals/judge.py` posts directly on ai.py's metered client. `ai.py` is unchanged.
- **Partial re-runs.** A re-run of some sections keeps the other sections' latest results, each labelled with the time it ran.

**Results on 22 Dec:** 11 of 12 components passed, 34/35 metrics, 109/110 cases. That took 4 runs, 96 calls in total, about $0.07.
- **Funding filter:** 19/19 right. No seed or pre-seed round got through; pre-Series A, Series D, IPO, consumer, competitor and stage-not-stated rounds were all rejected.
- **Page evidence:** 12/12 quotes found on the page, 14/14 signals correct, and testimonial customers never listed as staff.
- **First emails:** 5/5 grounded, 0 hallucinations, the judge rated 5/5 good to send, and the sign-off was correct on all.
- **Reply reading:** 8/8 on the model; 3/3 opt-out, out-of-office and prompt-injection replies caught by code.
- **Picking a time:** 8/8, with no wrong bookings.
- **Learning:** both edit summaries were judged accurate, and in the simulation disagreement fell from 18.7 to 7.5 with learning versus about 42 without.
- **Lead briefs:** 2/2 judged faithful.
- **End to end:** 16/16 scripted conversations, plus one booked conversation on the real model.

**Fixes the evals led to:**
- **Claim check.** It wrongly failed true claims ("after a Series B", "serves healthcare customers", "Series A extension"). Connective words are now neutral, and words that share their first 5 letters count as a match. Planted lies are still blocked: 6/6 in the eval, plus extra spot checks.
- **Follow-up prompt, now version 1.2.** The model had put `{{SLOTS}}` in a follow-up, guessed that "the first audit is already on the calendar", and written "the evidence also lists…". The prompt now forbids all three.
- **`learn-sim`.** The D111 prompt change broke the simulation's prompt parsing; that is fixed.

**Still open:**
- The second-model verifier blocks the real Converge follow-up. It finds that Converge's saved research mixes in other companies (an unrelated NYSE: ARW listing and Converge Hospitality), and it treats one inference as a claim. The verifier is stricter than the judge here, so such drafts wait for review. The fix is to re-research Converge, which needs Serper and Hunter, and that needs your OK.
- One eval label came from the scripted test, which assumed UTC. The agent shows offered times in IST, so "Thursday afternoon" is slot 2, not slot 3. The eval case uses the IST answer.

## D113: Converge re-researched; same-name companies filtered out; three reply guardrail fixes

**Why.** Converge (run 1, rank 1, 79 Hot) had been researched against the wrong companies. Its site was `converge.com`, an Arrow Electronics business. Its jobs came from Converge ICT, its size from Converge Hospitality, its G2 listing from a marketing platform, and its contact (John Bair) from Converge Technologies. The real lead is **Converge Insurance (`convergeins.com`)**, a cyber-insurance MGA. No email had been sent and no conversation had started. You approved a live re-research with Serper and Hunter.

**Code changes so this cannot recur:**
- **Website check (`discovery.py`).** The model's website guess must now match words from the news story (`need_context=True`). At least 2 words must match, and filler words like "growth", "global" and "leading" do not count.
- **Same-name filter (`search.namesake`).** A result is skipped when the company name is followed by another capitalised word that is not a legal suffix and is not explained by the domain. For example, "Converge Resources" and "Converge Technologies" are skipped, but "Converge Insurance" is kept for `convergeins.com`. Job listings, company size, G2 (title and link) and LinkedIn contacts all use it. The contact note says how many were skipped.

**Converge after re-research:**
- Site `convergeins.com`; no job listings, size or G2 found; careers page read; no compliance badge.
- Score **49 (Cold)**, still ICP-fit (the cut-off is 40), now rank 6 of 6 in run 1.
- Primary contact **Thomas Kang, CEO** (Hunter, `{f}{last}` pattern, accept_all). Sam Griffen, who lists himself as Co-Founder & CTO at Converge (LinkedIn), is saved as the second contact. His link to Converge Insurance is not confirmed.
- Old drafts 4–7 discarded; new draft 8 written to Thomas. Nothing was sent.
- Backup before the change: `data/backups/leads-before-converge-reresearch-2026-12-22.db`. Neon still holds the old data and needs a re-copy.

**Reply guardrail fixes found by re-running the reply-email eval on the clean data:**
- **Handoff reason.** The model had labelled a cold, twice-declined lead `hot_lead_declined`. Code already knows why it hands off, so the writer now overwrites that field with code's reason. The handoff prompt (now version 1.1) also forbids guessed dates and renewal windows.
- **Money amounts.** "Companies up to $5B in revenue" was blocked as pricing. A $-style amount is now allowed only if it also appears in the lead's own evidence. Sprinto evidence never counts, and any other amount in the same draft still blocks it.
- **Company name in a question.** "Is any deal at Converge waiting on SOC 2?" was blocked for having no evidence id. A sentence that ends in "?" is no longer counted as a claim; statements still need an id.

**Eval after the fixes:** 12/12 components, 35/35 metrics, 110/110 cases. The second-model verifier is now 3/3. These re-runs used 24 model calls (about $0.025).

## D114: Neon re-copied; `pg-migrate --replace` no longer hangs; the cost log is copied too

- **Hang.** `--replace` cleared the tables (TRUNCATE holds an exclusive lock until commit) and then looked up each table's columns on a second connection. That lookup waited on the first connection forever, so the run sat idle for 15 minutes. The first copy never hit this because Neon was empty, so nothing was cleared. The column lookup now happens before the clear. The stuck run was rolled back, so Neon kept its old data in full the whole time.
- **Cost log.** `api_usage`, the table behind the Costs tab, is created only on the first metered call, so it was missing in Neon and the copy skipped it. The copy now creates it first (`costs.ensure()`).
- **Result (2026-12-22):** 580 rows in 36 tables, with counts matching `data/leads.db`. Converge in Neon is `convergeins.com`, 49 Cold, rank 6, Thomas Kang primary, drafts 4–7 discarded and draft 8 open.

## D115: Deployed for the demo on Railway with Neon; no login (your call: online for the demo only)

- **Where:** Railway project `sprinto-leadengine`, service `leadengine`, at https://leadengine-production-72affc12.up.railway.app. The data is in Neon (`LEADENGINE_DATABASE_URL`).
- **Start:** `railway.json`/`Procfile`, Python 3.14 (`.python-version`), started with `--no-schedule`. The server never starts a live Serper or Hunter run by itself (D24). The conversation loop runs.
- **Google:** the client file and token come from `GMAIL_CLIENT_SECRET_JSON` and `GMAIL_TOKEN_JSON` (base64), written to `~/.leadengine` on startup only if missing. Gmail read succeeded from the server on first boot. The OAuth app is in Testing mode, so the refresh token lasts 7 days from authorization, which covers the demo.
- **Safety unchanged:** autopilot off, real recipients off, every send redirected to your inbox.
- **Evals on the server:** results are also stored in the `settings` table (`runner.publish()`, run after every eval). `/api/evals` reads files first, then the database.
- **Guardrail fix found by the test subset:** the D113 money rule let "$20 a month" through when the evidence said "$20M". The number and its unit must now both match.
- **Test subset run:** redirect, senders, validators, writers, outreach, dataset and flow_api. All 113 tests pass. The other 20 test files were not run.
- **Not committed;** the deploy was uploaded from the working folder with `railway up`.

## D116: Dry-run fixes: fast dashboard, replies that read the lead, safe Regenerate and Book

**What went wrong in the New Lantern dry run (from the server's logs and Neon):**
- **Slow.** Railway ran the server in US West and Neon is in Singapore, so every query crossed the Pacific. Pages took 4–19 s, a send 22 s, and a booking 134 s.
- **The time the lead asked for was ignored.** For "Would Thursday at 3:00 PM work?" the slot-reply prompt (built for picking offered slots) returned confidence 0.6, under the 0.7 cut-off, so a generic three-slot offer went out.
- **The question was dropped.** The reply writer answered "what will the demo cover?", but the reply was replaced by the slot email, and that answer was lost. The verifier then rightly held the slot email.
- **Regenerate** replayed the cached text, so the same draft was held again.
- **The 4:00 PM booking did not come from Regenerate.** Railway's request log shows "Book this time" was posted at 18:34:01, 48 s before Regenerate. The panel's box was pre-filled with "tomorrow 4 PM" and booked with no confirmation.

**Fixes:**
- **Region.** The service now runs in Railway's Singapore region (`sin`, set on the service; `railway.json` is not linked to it). Pages take 0.3–0.7 s.
- **Asked time.** A new small prompt, `asked_time.md`, plus `classifier.asked_time`, reads "proposes one specific time?" from the reply (0.5 confidence is enough; the confirmation spells the time out in IST). Free: booked, then a confirmation. Taken: a code-written note ("Thursday 7 January, 3:00 pm IST is taken on my side, so here are the closest times I have") above the 3 nearest free times. The slot-reply prompt (now version 5) also treats a proposed time as a proposal when nothing was offered yet.
- **Answer carried over.** The conversation prompt (now 1.1) returns `answer` when it moves to booking. It is saved before booking starts and tied to the lead's latest reply. Code inserts it into the slot offer or confirmation as `{{ANSWER}}`, after it passes its own checks (forbidden content, grounding, no times). The second-model verifier sees it. The slot-offer prompt (now 1.2) skips its own call description when code adds the answer.
- **Regenerate** sends the hold reason as `<reviewer_feedback>` (shared prompt 1.1), so the prompt changes and no cached answer is replayed.
- **Book this time** has no pre-filled time and asks you to confirm the exact time first.
- **What the call covers** (`knowledge/sprinto.md`) was empty ("Arnav to fill in"), so the writer had to hand off. It is filled in from the already-approved facts and marked as added 2026-12-23. `CALL_MINUTES=15` in outreach.env matches the 15-minute call every first email offers.

**Checked:** Shiva's exact reply replayed on the real model in the sandbox. With 3 PM free, it booked Thursday 3:00 PM IST and the confirmation answers the overview question. With 3 PM taken, it offered 12:30 PM and 5 PM that day or 9:30 PM the evening before, with the note and the answer. Both passed every guardrail and the verifier. Tests: 231 in 11 files pass (three outdated test expectations updated), and 16/16 scripted conversations pass.

**Left as it is:** New Lantern's real calendar event (Thursday 24 December, 4:00 PM IST) and its held confirmation draft are from before these fixes.

## D117 — 10-second reply polling for the live demo (2026-12-23)
- **What:** new optional setting `POLL_SECONDS` (flow config; floor 5 s). When > 0 the server's engine pass and Gmail reply check run every `POLL_SECONDS` instead of `POLL_MINUTES`/`POLL_MINUTES_LIVE`. Set to 10 in `outreach.env` for the demo.
- **UI:** the flow panel refreshes every 5 s (was 20 s, skipped while the tab is hidden) and the Progress tab every 10 s (was 60 s).
- **Checked:** on Railway, gmail_read `last_ok_at` advanced 19:07:16 → :27 → :39 (≈11 s per pass, including the pass itself).
- **Cost:** one Gmail list call per pass (far inside quota); the model is called only when a new reply arrives. Remove `POLL_SECONDS` after the demo to go back to minute polling.
- **Also:** New Lantern was reset for a rerun (calendar event, Zoho account/contact/deal and its flow rows deleted).

## D118 — Lead-proposed times, instant sends, and the interest label (2026-12-23)
NuPlay AI dry run: "what does the demo cover? ... a meeting at 1:00 PM on Friday?" (calendar free).
- **Proposed time refused by a rule, not the calendar.** `MY_CALL_WINDOWS=Mon-Fri 10:00-13:00,15:00-22:00` has a 13:00-15:00 gap, so 1 PM failed `my_window`, and the email said it was "taken". Now a time the **lead** proposes (`asked_time` and slot-reply `proposed_start`) is checked by `slots.proposed_problems`: calendar free (`PROPOSED_BUFFER_MIN`, default 0), at least `PROPOSED_MIN_NOTICE_MIN` (60) ahead, one of my working days and not `MY_HOLIDAYS`, inside `PROPOSED_HOURS` (default 09:00-22:00 my time). The slot is stored with `"proposed": true` so `confirm()` re-checks it the same way. The windows, the 1-hour buffer, the lead's hours and :00/:30 starts still shape the times *we* offer. The note now says "I already have something on at …" (calendar clash) or "I can't do …" (rule), never "taken" for a rule.
- **Approved reply waited for the morning.** The send window (09:30-16:30, lead's time) blocked it at 00:45 IST (`not_before` 04:25Z). An answer to a lead who wrote after our last email (`state.answering`) now skips the send window; follow-ups and first emails keep it.
- **"Goes out within a minute".** Approve now wakes the engine loop (`web.wake()`), so the email goes out in seconds.
- **"Needs more info" for a reply that proposes a meeting.** Routing is right (question first, answered, then booking), but the Demo Day panel showed only the primary intent. The panel shows Interested when `secondary_intent == interested`, noting the question. Prompts: classifier 1.2 defines interest (proposes/accepts a call or time) and returns a `quote`; second_reader 2 says a meeting proposal is interested even with questions, and never quotes a greeting.
- **Quote "Hi Arnav,".** The reader's quote was dropped because Gmail hard-wraps lines; quotes now match with whitespace collapsed, and the fallback is the deciding sentence, not the first line.
- **Checked:** real-model sandbox replay of NuPlay's reply: free → booked Fri 1:00 PM IST, confirmation answers the question; 12-2 PM busy → "I already have something on at Friday …, 1:00 pm IST" + nearest times + the answer. 231 unit tests OK, `flow demo` 16/16. Live panel: Interested, second reader agrees (0.0).

## D119 — SEND_NOW for demo day; NuPlay reset (2026-12-23)
- **Ask:** "whatever email we send goes right away" for the demo; the send rules can wait.
- **What:** `SEND_NOW` (outreach settings, default no; set to yes in `outreach.env`). When on: no send window, no 24 h thread gap (engine `DEMO_PACE`), no daily send cap (flow and first-email guardrails), no 30-day company cooldown. Still enforced: DEMO_REDIRECT_TO (every email goes to the redirect inbox), suppression list, provider readiness, stale/new-reply checks. Turn it off (delete the line) after the demo.
- **Tests:** `tests/test_outreach.py` pins `SEND_NOW=False` so the cap and cooldown tests still check the normal rules. Subset OK, `flow demo` 16/16.
- **NuPlay AI reset:** the queued email (outbox 6, the old "1:00 pm is taken" offer) and all flow rows deleted in Neon; its 3 calendar holds deleted; Zoho account, contact and deal deleted (search afterwards: 0). Company and contact (Jordan Lee) kept.

## D120 — Hide the redirect note; NuPlay reset again (2026-12-23)
- **Why:** NuPlay rerun worked (reply read as Interested, Friday 1:00 PM IST booked from a free calendar, confirmation sent 3 s after approval), but the reply written in the redirect inbox spoke as the seller ("Hi Jordan … we will cover how Sprinto …"). Most likely the replier read our "[DEMO REDIRECT] Written for Jordan Lee …" line and took itself for the sender.
- **What:** `DEMO_REDIRECT_NOTE` (outreach settings, default yes; `no` in `outreach.env`) hides that line. The redirect itself, the "[Demo]" subject prefix and every guardrail are unchanged. Tests that check the note pin it on.
- **NuPlay reset:** the Friday 25 Dec 1:00 PM IST calendar event, Zoho account/contact/deal and all flow rows deleted. Company and contact kept.
- **Follow-up:** the "[Demo]" subject prefix is also off for the demo (`DEMO_SUBJECT_PREFIX=` empty in `outreach.env`); the redirect test pins it on.

## D121 — No "[Demo]" on calendar events for the live demo (2026-12-23)
- The redirecting calendar's title tag now follows `DEMO_SUBJECT_PREFIX` (empty in `outreach.env` = no tag), and the "[DEMO] Booked for … invite goes to … instead" description note follows `DEMO_REDIRECT_NOTE`. The invite still goes only to DEMO_REDIRECT_TO. Tests pin the old labels on, plus one new test for the unlabelled case.
- Noted, not fixed: `test_calendar_demo.test_switch_off_means_no_real_calendar` already failed before this change.

## D122 — A reply to an unknown thread is never matched by sender (2026-12-23)
- **What happened:** Defendify (call booked Wed 23 Dec 4 PM IST) suddenly showed the NuPlay test reply ("Hi Jordan … Friday at 1:00 PM instead?", Gmail time 1:07 AM IST) and a counter-offer draft (flow_drafts 11, booked_change, in Review, never sent). Cause: resetting NuPlay deleted its `messages` row, so the poller saw that Gmail message as new; its thread keys were deleted too, so `inbound.resolve` fell back to the sender. With the demo redirect every reply comes from the same inbox, and Defendify was the only open flow listing it, so the reply landed there and was read as "move my booked call".
- **Fix:** `resolve()` no longer uses the sender fallback when the message has In-Reply-To/References: it answers a thread we have no record of, so it goes to the unmatched queue for a person. Sender-only matching remains for fresh emails (no thread headers) with exactly one open flow. Test: `test_reply_to_unknown_thread_is_not_matched_by_sender`. 231 subset + `flow demo` 16/16 OK.
- **Resets from now on** keep the old `messages` rows' provider ids (or mark them handled) so the poller does not re-read them.
- **Open:** Defendify's flow is still in `reschedule_offered` with message 40 and draft 11; roll back (keep msg 40 detached for dedupe, delete events 31-33 and draft 11, `flowstore.rebuild(save=True)`) once approved.

## D123 — Demo-day rehearsal and the fixes it found (2026-12-23)
- **Why the bugs kept slipping through:** tests and evals checked each piece alone with default settings, a business-hours clock, scripted replies and one lead at a time. Tonight's failures came from the real setup: `outreach.env` values (the 13:00-15:00 call-window gap), a midnight clock, one shared redirect inbox for every lead, and manual data resets.
- **New:** `scripts/demo_rehearsal.py`: 5 leads at once, every reply from one shared inbox, real model, the real `outreach.env`, clock at demo time, 13 replies (time proposals with/without questions, "what times?", "option 2", framework questions, running late, move a booked call, thanks, objection, pricing, unsubscribe, a stray email with no thread). Checks: right lead, next email drafted and sent on approval, no other lead's name, no demo labels, expected bookings. Fake inbox/calendar/sender: nothing real is sent.
- **Found and fixed:**
  1. "Could we schedule our meeting for Friday at 1:00 PM instead?" as a first reply → `unclear` → person. Classifier 1.3: a reply naming a time is interest. Backstop: an `unclear` reply with a time (not booked, no risky flag) goes through `asked_time`; if it proposes a time it is treated as interested.
  2. "Do you support ISO 27001 and HIPAA?" flagged `security_questionnaire` → person. Classifier 1.3 defines every risk flag narrowly; ordinary product questions get none.
  3. "Push the start by 15 minutes" (2:30 → 2:45 PM) refused: inside the 13:00-15:00 gap. Lead-requested booked-call changes now use the lead-proposed rules (`slots.proposed_hours_ok` / `proposed_problems`): calendar free + working day + PROPOSED_HOURS.
  4. "Maybe next quarter" → `park_with_date` with no date → person. Now the reply goes out and we wait for their answer; conversation prompt 1.3 says so (and says 15-minute call, not 20).
  5. Slot email held for "how you collect evidence today" (`relative:today`). A relative day word now counts only in a sentence with a time or near a meeting word ("talk tomorrow", "free tomorrow" are still caught).
  6. "How long does SOC 2 take?" (not in product facts) made the whole reply a handoff. Conversation prompt: answer the part the facts cover, say the rest depends on their setup and is for the call; a person only when nothing can be answered.
- **Result:** rehearsal ALL CHECKS PASSED (13 replies, 5 leads); 236 unit tests OK; `flow demo` 16/16; eval 10/12 components (107/110 cases). The two eval misses are a lead-brief opening line naming SOC 2/ISO 27001 for Converge and two edit summaries, display text only, not part of the reply loop; left as is the night before the demo.
- **By design, still a person:** pricing questions, legal/contract terms, questionnaire requests, "is this automated?", and stray emails with no thread.

## D124: One win-back email after a "no"; one automatic rewrite before holding a draft (23 Dec 2026)
- **Why:** Enmacc said "I won't be moving forward with scheduling a demo at this time" and the agent closed the lead silently. A soft no is usually timing, owner or an existing setup, which the agent can answer, but it never asked.
- **Win-back:** the first `not_interested` reply (any lead, Hot or not, before a call is booked) writes ONE `win_back` email (prompt `win_back.md` 1.0, writer kind `win_back`, cta=question, under 90 words). It accepts the no, asks one easy question about what made it a no, adds at most one relevant point, and promises no more emails unless they reply. It goes to Review like every draft. Holds are released; no suppression yet; state `conversing`; `st.wb=True` so it happens once.
  - A reason in reply → handled as an objection/question (normal reply path).
  - A second no → closes exactly as before (Hot → a person; otherwise closed + suppressed, a courtesy note if polite).
  - Silence for `WIN_BACK_WAIT_DAYS` (3 business days) → closed + suppressed, no email.
  - Never for unsubscribe, hostile, legal or stop-rule replies (they suppress at once), and not after a booking (still a person).
  - Settings (flow/config.py): `WIN_BACK` (default yes), `WIN_BACK_WAIT_DAYS` (default 3).
- **Automatic rewrite:** when a model draft fails a code check (greeting, two asks, too long ...), the engine now rewrites it once with that reason (same as Regenerate) and keeps the rewrite if it passes; otherwise it is held as before. Found in rehearsal: Driftly's reply (2 asks) and Bluepeak's call-change email (model wrote "Hi Marco,") were held.
- Booked-change openings lose a leading greeting in code (`writers._strip_greeting`).
- **No-reply thresholds (unchanged):** follow-ups at 3, 5, 7 business days after the previous email (max 3), then a closing note and close; unanswered slot offers nudged after 2 and 2 business days, then a person.
- **Result:** rehearsal ALL CHECKS PASSED (17 replies, 7 leads, new Fernhill/Gladstone "no" cases); `flow demo` 17/17 (new: silent after the win-back).

## D125: Demo-day shape: three leads, one reply inbox (23 Dec 2026)
- `DEMO_REDIRECT_TO=info@dayoneconsulting.in` (outreach.env) for the demo; `ALERT_EMAIL` stays on the owner's Gmail so internal alerts never reach that inbox. Revert after the demo.
- **Matching a fresh email:** with several open leads on one reply inbox, a reply whose thread we cannot find is matched by its subject (our subject, or the company name in it), and, only when it has no thread headers, by the company name in the body. Only when exactly one open lead fits; otherwise a person decides (unmatched queue). `inbound._match_by_content`.
- **Park replies need no ask:** a reply whose next_action is `park_with_date` ("mostly timing, busy until Q2" → "I'll check back in Q2") is verified against "acknowledge and say when you will check back; no ask is needed" instead of the default "then one small ask", which held it.
- `scripts/demo_trio_rehearsal.py`: the demo exactly (three leads, one inbox, real model; one reply written as a fresh email). ALL CHECKS PASSED. Unit tests OK.

## D126: Fast "Run now" for the 90-second demo (23 Dec 2026)
- A full run takes ~10 minutes (run #3: 470 news items, 20 companies researched, 12 ICP-fit, 10 POC emails, 10 drafts). Too long for a 90-second slot.
- `FAST_RUN=yes` (outreach.env): "Run now" replays the latest full run's log, compressed into `FAST_RUN_SECONDS` (60), copies its candidate list, moves its companies to the new run and finishes with the same stats. No web fetches, model calls, search queries or Hunter credits. The first log line says it is a replay of saved results. `pipeline._replay`.
- Revert to `FAST_RUN=no` after the demo.

## D127: System menu switches did nothing (23 Dec 2026)
- **Symptom (demo):** Global pause and the "Autopilot after the first email" switches in the System menu did not respond. The first-email autopilot switch worked (it has its own click handler).
- **Cause:** `#sysPop` stopped click propagation (to keep the menu open), and flow.js handles those switches with a document-level listener, so the clicks never reached it. Present since the initial commit.
- **Fix:** removed the stopPropagation; the document click handler now keeps the menu open when the click is inside it. Verified in a browser: the switch call goes through and the menu stays open.

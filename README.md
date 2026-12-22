# Sprinto Lead Engine

Every weekday at 8 AM this finds Series A–C B2B software companies in the funding news. It reads their websites, job boards and review listings for compliance-buying signals, then scores each one against Sprinto's ICP rubric. The output is a daily **top 10**: ICP-fit companies, each with a point of contact, their email, the evidence and a status.

## Try it first: the offline demo

```bash
pip install -r requirements.txt
python -m leadengine demo        # then open http://127.0.0.1:8000
```

The demo needs no keys and no internet. Every request the engine makes is answered by a sandbox in `leadengine/demo.py`: the news feeds, company websites, job-board APIs, search results, Hunter.io and the LLM. Its 15 fictional news stories cover every path through the components map:

| Company | What it tests | Expected result |
|---|---|---|
| Ledgerlane, Peoplegrid, Quillstack, Carebridge Health, Meridian Claims | Compliance hiring on Greenhouse / Ashby / Lever / Workable, SOC 2 in progress, regulated data, a Vanta trust center | Hot, with a verified POC email |
| Orbitdesk | Compliance hiring seen only on Indeed (via search); POC found on LinkedIn | Hot, CTO as the POC |
| Stackpilot | Devtools with no compliance signals | Researched, but below the ICP threshold |
| Auditly | Sells compliance automation | Dropped (competitor) |
| Tallyroute | Trust center "powered by Sprinto" | Dropped (existing customer) |
| Snackbox | Consumer snack boxes | Dropped (not B2B) |
| Vectorhaus | JavaScript-only website | Error, for a human to check |
| Kitebrook | No website anywhere | Flagged for a human |
| Fernway / Brightpixel / a duplicate / non-funding news | Series D, Seed, duplicate article, noise | Filtered at Stage 1 |

After the discovery run, the demo plays the outreach loop on the top 6 with a fake sender. A scripted "human" edits and sends 3 emails, and outcomes come back (a reply, deliveries). The learner proposes style rules, and the sandbox approves them. Autopilot is switched on with the override; it holds Carebridge as the 1-in-5 review sample, holds Meridian Claims for an invented fact ("12 new countries"), and sends Orbitdesk on its own. Then the kill switch turns it off. Nothing can leave the machine in demo mode.

"Run demo again" on the dashboard resets the sandbox and reruns all of it.

## Run it for real

```bash
cp .env.example .env              # add the keys you have
python -m leadengine serve        # dashboard + the 8 AM weekday scheduler
python -m leadengine run          # or: one run now
```

| Key | What it switches on | Without it |
|---|---|---|
| `ISOQUANT_API_KEY` (+ `LLM_BASE_URL`, `LLM_MODEL`) | Reads headlines, extracts evidence from each page, writes the brief and an opening line | Keyword rules: rougher company names and B2B detection |
| `SERPER_API_KEY` | Indeed / LinkedIn Jobs / Wellfound hiring signals, G2 listing, company size, LinkedIn POC search, website lookup | Only careers pages and ATS feeds; POCs only from Hunter and team pages |
| `HUNTER_API_KEY` | POC names and verified emails | Email is a pattern guess, marked as such |

The LLM setting works with any OpenAI-compatible endpoint (Isoquant, OpenAI, Gemini's OpenAI endpoint and so on).

**Hunter credits.** The free plan has 50 credits a month. The engine calls Hunter only for the final top N, caches every result in the database, and stops cleanly when the credits run out (it falls back to LinkedIn names plus the email pattern). The dashboard footer shows the credits left. One company costs about 1–2.5 credits.

## Outreach: draft, review, send, learn (phases 2 and 3)

After each run, step 6 writes an email draft for every top-10 lead with a POC email. It **never sends**. On the dashboard, open a lead to see the draft:
- the subject and body are editable;
- each claim is listed next to the evidence quote and link it came from;
- the POC's email status is shown;
- **Save** keeps a new version, **Regenerate** writes a fresh draft, and **Send…** shows a confirm step with the recipient, subject, provider and every guardrail check.

| Command | What it does |
|---|---|
| `python -m leadengine gmail-auth` | Connects your Gmail account (one-time browser sign-in). The token is saved outside the repo, in `~/.leadengine/`. |
| `python -m leadengine check-replies` | Asks Gmail for replies and bounces now. The daily run also checks. |

`EMAIL_PROVIDER` chooses how mail is sent:
- **`dryrun`** (the default): records the email and sends nothing.
- **`gmail`**: sends from your own mailbox, so replies land in your inbox.
- **`resend`**: needs a domain verified in Resend, and reports delivered, bounced and complained through its webhook at `/webhooks/resend`.

Non-secret outreach settings live in `outreach.env`: sender name, footer, call to action, Sprinto facts and the demo redirect. Keys stay in `.env`, which overrides `outreach.env`.

**The demo, end to end (dummy data, real Gmail, your own inbox):**
1. `python -m leadengine learn-sim` builds the dummy dataset. It has 60 past emails (the learning history) and 10 fresh dummy leads whose drafts are waiting for review.
2. `python -m leadengine serve --dummy`, then open http://127.0.0.1:8000.
3. In Top 10, open a lead, edit the draft if you like, and click **Send…**. The email arrives in your redirect inbox.
4. Open the **Learning** tab to see that send scored and added to the disagreement chart.
5. Reply to it from the redirect inbox, then click **Check for replies** on the Progress tab.

**Demo sending, set-up (real Gmail, but only to your own inbox):**
1. In `outreach.env`, set `SENDER_NAME`, `SENDER_EMAIL` (the Gmail you'll connect) and `DEMO_REDIRECT_TO` (another inbox of yours).
2. Run `python -m leadengine gmail-auth` (see Gmail setup below), then set `EMAIL_PROVIDER=gmail` in `outreach.env`.
3. Start the real dashboard (`python -m leadengine serve`), run, open a lead and click Send.

Every email then goes to your redirect inbox, with "[Demo]" in the subject and a note naming the prospect it was written for. No prospect receives anything. With a real provider and no redirect, sending is blocked.

**Gmail setup:**
1. In Google Cloud, create a project.
2. Enable the Gmail API.
3. Create an OAuth client of type *Desktop app*.
4. Download its JSON to `~/.leadengine/gmail_client_secret.json`.
5. Set the OAuth consent screen to **In production** (or **Internal** for a Workspace account). In *Testing* status, Google expires the refresh token after 7 days.
6. Run `python -m leadengine gmail-auth`.

**Guardrails** apply to manual and automatic sends alike, and are enforced in code:
- Suppression list (bounces, complaints and unsubscribes are added automatically).
- Pattern-guessed address: blocked unless you tick the override, and never sent by autopilot.
- Name and company match check.
- Every claim traced to evidence, and every number present in the evidence.
- A daily cap of 10.
- One email per company per 30 days.

**Learning** (the Learning tab):
- **Disagreement score, 0–100**, for every sent email: how much you changed the AI draft. It combines the share of words changed, the share of lines changed, and whether the subject changed, plus an LLM judge that rates the disagreement in substance (tone, claims, structure…) and names each change. Without an LLM key, the diff part and a rule-based judge are used. The goal of the loop is to bring this number down.
- Each send is stored in the email memory with the company's profile: funding stage, employee band, regulated-data industry, compliance frameworks, signals, POC role and description keywords.
- **Hybrid retrieval** for each new draft finds past emails to similar companies. It combines a profile match ("Series B, 51–200 employees, fintech") and BM25 keyword search, plus embeddings if `EMBED_MODEL` is set, fused by rank. The drafter is shown what you sent those companies as examples, and what you corrected in their AI drafts as mistakes not to repeat. The draft panel lists which companies a draft learned from, and why.
- It proposes style rules, which it only uses once you approve them.
- After each manual send, *shadow mode* redrafts the lead with what it has learned and scores its own disagreement against what you sent.
- The Learning tab charts disagreement per email with a rolling average, and lists every edit with its score, word and line changes, and the reasons. The readiness card uses median disagreement (bar: 15 or less).

**Learning simulation on dummy data:** `python -m leadengine learn-sim`
- Runs 60 fictional companies through draft, edit, score, store and retrieve, three times: no learning, the old retrieval, and hybrid.
- A simulated salesperson has a different preferred email per segment. The report is written to `data/sim_report.md`.
- It builds the **dummy dataset**, which you browse with `python -m leadengine serve --dummy`.

**Autopilot** (the header switch, off by default):
- Turning it on shows the readiness score, and needs an explicit override while below the bar.
- When on, drafts that pass the confidence gate send themselves; 1 in 5 is still held for review.
- A bounce or complaint spike pauses it and shows an alert.
- Turning it off takes effect at once.
- Every automatic decision is in the audit log.

**Progress tab:** every emailed company with its status (draft, held, sent, delivered, replied, bounced). You can mark outcomes by hand, and export CSV.
**All companies** has a *Sources* column showing where each company's evidence came from (website, Greenhouse, Indeed, G2, LinkedIn, TechCrunch…).

Tests: `python -m unittest discover -s tests -t .`

## Phases 4–5: replies, follow-ups, booking, CRM

**What happens after the first email.** Each lead gets a *flow*: a small state record (`fl_…` id) that knows where the conversation stands, what was said and what to do next. Every few minutes the engine:
1. reads new replies from Gmail and matches each one to its flow;
2. classifies the reply;
3. drafts the next email (follow-up, answer, call times, nudge);
4. checks the draft;
5. sends it, or holds it in **Review** for you.

The model only proposes. Code decides, and anything unclear goes to a person. Every autopilot switch starts **off**, so by default you approve every email.

**The eight reply types** (`flow/classifier.py`):

| Type | What the engine does |
|---|---|
| interested | Offers 3 call times from your calendar |
| question | Drafts an answer from approved facts only |
| objection | Drafts one reply, then hands to you if it persists |
| not_interested | Polite close; no more email for 6 months |
| wrong_person | Asks for a referral, and can look up the right contact |
| auto_reply | Out of office: pauses until they are back. No model call. |
| unsubscribe | Suppressed at once. No model call, no reply. |
| unclear | Under 70% confidence or risky: goes to you |

Unsubscribe, hostile and legal phrases are caught by rules before any model call.

**Limits** (all in `.env`):
- 3 follow-ups, 3, 5 and 7 business days apart;
- 6 agent replies per thread;
- 2 slot nudges and 2 reschedule rounds;
- at least 24 hours between two unprompted emails in one thread (an answer to the lead or a booking confirmation goes out straight away);
- emails only go out 09:30–16:30 in the lead's time zone, on business days.

When a limit is reached, the thread is handed to you.

**Booking.** Slots come from your free/busy calendar: inside `MY_CALL_WINDOWS`, with buffers, at least 24 h ahead and at most 10 business days ahead. Offered slots are held on your calendar for 48 h. When the lead picks one, the engine creates the event and invite and releases the other holds. Google Calendar needs calendar access on the same Google sign-in, so **run `python -m leadengine gmail-auth` again** once to add it. Until you do, the calendar shows "needs reconnect" and booking waits for you. The demo and the dummy dataset use a fake calendar.

**Booked-call changes** ("running 10 min late", "can we push 30 min", "move to Thursday", "cancel", "I missed it"):
- A short push that fits your calendar is accepted, and the same event is moved.
- Otherwise the engine offers alternatives, never saying why.
- Anything within 2 hours of the call is flagged **urgent**, with a countdown banner on every tab.
- No-shows are checked 20 minutes after the start.
- After 3 changes, it hands the thread to you.

**CRM.** Today the CRM is local: each lead's stage (New lead → Emailed → Replied → … → Call booked / Closed) is kept in the database and can be exported with **Export CRM CSV** on the Inbox tab. HubSpot and Pipedrive connectors are written (`flow/crm/hubspot.py`, `pipedrive.py`) but not connected. Set `CRM_PROVIDER` plus the token when you're ready. A CRM failure never blocks an email; it retries later with backoff.

**New dashboard tabs:**
- **Inbox**: every conversation, filtered by *Needs me*, *Waiting*, *Booked* and *Closed*, with today's counts. Click a row for the thread view: the messages, classifier verdict, evidence used, next action, "Why did it send this?", and the **flow card** (the full state, event timeline and decisions). Buttons: Pause, Take over, Resume, Mark closed, Send now.
- **Review**: every waiting draft, with its checks. Edit, Send, Regenerate or Discard.
- **Handoffs**: threads given to you, with the agent's summary. Convince, Park until a date, or Close.
- **Top strip** (all tabs): urgent banners, service health with **Reconnect** buttons, **Global pause** (stops all outbound email and booking), and the five autopilot switches. "Conversation replies" stays locked until 20 reviewed replies have an edit rate of 30% or less.

**CLI:**

| Command | What it does |
|---|---|
| `python -m leadengine flow demo` | Offline end-to-end replay of replies, follow-ups, booking and changes (fake inbox, fake calendar, fake clock; nothing is sent) |
| `python -m leadengine flow tick` | Runs one engine cycle now (read replies, run due steps, send approved drafts) |
| `python -m leadengine flow show <id>` | Prints a flow's state, messages and events |
| `python -m leadengine flow rebuild <id>` | Rebuilds a flow's state by replaying its event log |
| `python -m leadengine flow health` | Shows each service's status, budgets and open breakers |

`serve` runs the engine every `POLL_MINUTES` (every minute near a booked call) next to the 8 AM run. `serve --dummy` and `serve --no-schedule` do not run it; use `flow tick` by hand.

**When something fails** (Wi-Fi down, Gmail sign-in expired, model provider down):
- **Breakers.** Each service (llm, gmail_send, gmail_read, calendar, hunter, crm) pauses after 2 failures in a row. It tries once again after 1 minute, then waits twice as long after each failed try, up to 30 minutes. Only one call ever makes that test.
- **Offline mode.** A network error pauses every online service at once, and one probe checks when the connection is back. No email or calendar call is attempted meanwhile.
- **Needs reconnect.** An expired or revoked sign-in is never retried. The service shows *needs reconnect* until you run `gmail-auth` again (or click Reconnect after fixing it).
- **No retry storms.** A step blocked by an outage is *deferred*: nothing changes, and it does not count as a failed attempt. A step that really fails 3 times goes to you. An email whose send result is unknown (a timeout) is never resent automatically; it is checked against Gmail's sent mail instead.
- **LLM cache and budgets.** Identical prompts are answered from a 7-day cache at no token cost. Model calls are capped at 60 an hour, 300 a day and 12 per lead per day, and model calls never retry. Over budget or with the model down, the engine uses a rule-based template or holds the step for you; it never sends anything unchecked.

## Evals: every step on the real model, graded by a judge

```
python -m leadengine eval                      # everything, at most 50 model calls (about $0.30)
python -m leadengine eval --only funding,slots # some sections only
```

The unit tests (`tests/`) replace the model with scripted answers, so they show the code around the model is right. The evals call the real model, and a second model, the judge, grades what the writer wrote. Results: dashboard **More › Evals**, and `data/evals/latest.json` (one file per run in `data/evals/`).

| Section | Step on the components map | How |
|---|---|---|
| Funding news filter | Input → Stage 1 rubric | 19 labelled headlines: Series A–C B2B kept; seed, pre-seed, pre-Series A, Series D, IPO, consumer, competitor, VC fund and stage-not-stated rejected |
| First email | Draft → claim check | 5 real ICP leads; code checks claims, sign-off, evidence tags, CTA, length; the judge checks hallucination, structure, tone |
| Reading replies | Reply → classify | 8 labelled replies on the model, plus opt-out, out-of-office and prompt injection caught by code |
| Reply emails, guardrails, verifier | Draft reply → validate → verify | follow-up, answer, slot offer, handoff for a real lead; planted mistakes must be blocked; the verifier must block a planted guarantee |
| Learning | Send → learn → retrieve | your real edits summarised and scored (judged); score grows with the edit; offline learning simulation |
| Reading pages | Scraping loop → extract | 3 labelled pages; every quote must be on the page; testimonial customers must not become contacts |
| Picking a time | Slot reply → book | replies to offered times; a time not offered is never booked |
| Second reader, lead brief | Demo day; Score → summary | labelled replies; briefs judged against the saved evidence |
| Rubric, contact choice, claim check | Score + POC; claim check | code only: known evidence gives known points; planted lies blocked |
| End to end | Send → reply → book → CRM | 16 whole conversations on the scripted model, then one on the real model |

Safety: the run uses a temporary copy of `data/leads.db` (deleted afterwards), clears the model cache in that copy so every answer is fresh, sends nothing, books nothing and makes no Serper or Hunter call. Labelled cases are made-up companies (`leadengine/evals/cases.py`).

Settings (`evals.env`): `EVAL_JUDGE_MODEL` (default `glm-5.3-flash`, a different model from the writer so it does not grade itself) and `EVAL_MAX_CALLS` (default 50, writer and judge together; once reached, further calls are refused without touching the network). The judge prompt is `leadengine/evals/prompts/judge.md` (versioned).

## Where the data is

Everything is stored in SQLite, in three datasets that never mix:

| Dataset | File | Open with | What it is |
|---|---|---|---|
| **Real** | `data/leads.db` | `python -m leadengine serve` (or `run`) | Live runs and real sends. Use it for the demo. |
| **Dummy** | `data/dummy.db` | `python -m leadengine serve --dummy` | For testing: the 60 simulated companies plus the 20 real companies scraped by mistake on 2026-12-18 (saved in `data/dummy_scraped.json` and re-imported whenever `learn-sim` rebuilds it). Live runs are refused, and every send is a dry run. |
| **Sandbox** | `data/demo.db` | `python -m leadengine demo` | The offline end-to-end demo with 15 fictional companies. |

The dashboard header shows which dataset is open ("Live · real data", "Dummy data" or "Demo sandbox"). `data/sim-none.db` and `data/sim-simple.db` are the simulation's comparison runs.

To see it:
- the dashboard, including CSV export on All companies and Progress;
- the JSON API (`/api/companies`, `/api/progress`, `/api/learning`, `/api/audit` and so on);
- any SQLite viewer.

Keys stay in `.env`, and the Gmail token stays in `~/.leadengine/`. Neither is ever written to the database or the logs.

## The flow (components map)

| Step | What happens | Code |
|---|---|---|
| **Trigger** | Weekdays 08:00, or *Run now* | `scheduler.py` |
| **Input** | TechCrunch RSS + Google News RSS for Series A/B/C SaaS rounds (Dealroom stub) | `sources.py` |
| **Stage 1 rubric** | LLM pulls company, stage, amount, B2B from the headlines. Keeps Series A–C B2B software; drops known competitors and anything seen on an earlier day | `discovery.py` |
| **Shortlist** | 20 per day by default (`SHORTLIST_SIZE`). The diagram says 10, but some get dropped in the loop, so researching 20 fills a top 10 | `pipeline.py` |
| **Website** | LLM hint → link in the TechCrunch article → web search with what the company does → domain guesses. Guesses must match the news topic, so namesakes are skipped | `discovery.py` |
| **Scraping loop** | Homepage → extract → qualify → fetch the page that fills the biggest gap (trust/security, careers, job-board API, pricing, about). Max **5 pages**. Not a fit → drop · enough evidence → qualified · limit hit → flag for human | `scraper.py`, `evidence.py` |
| **Stage 2 inputs** | Company site; Greenhouse / Lever / Ashby / Workable APIs including job descriptions; Indeed / LinkedIn Jobs / Wellfound / G2 via search | `scraper.py`, `signals.py` |
| **Score** | 100-point ICP rubric with a quote and source URL for every signal | `rubric.py` |
| **POC** | For the top N: Hunter domain search + LinkedIn search + team pages → role hierarchy → Hunter email finder / pattern → Hunter verifier | `contacts.py` |
| **Database** | SQLite `data/leads.db`: runs, every candidate and why it was kept or skipped, companies, evidence, contacts, pages read, Hunter cache | `db.py` |
| **Dashboard** | Top 10 with POC emails, all companies, run history with logs, and the rubric | `web.py`, `static/dashboard.html` |

## The ICP rubric

Defined once in `leadengine/rubric.py`. The dashboard's Rubric tab renders it from the same file.

| Group | Signal | Points |
|---|---|---|
| Compliance trigger | **Hiring for compliance / GRC** (Compliance Manager, GRC Analyst, Risk & Compliance, Security Assurance, Privacy Officer, IT Audit) | 20 |
| | Job posts mention SOC 2 / ISO 27001 / HIPAA / audits / security questionnaires | 8 |
| | Compliance gap: in progress 12 · none shown + sells to enterprise 11 · none 7 · one framework 5 · several 2 · uses a competitor 2 | 12 |
| Security maturity | Hiring security / IT roles | 8 |
| Enterprise pull | Sells to enterprise (enterprise plan, SSO/SAML, SLAs, contact sales) | 12 |
| | Hiring enterprise sales | 8 |
| Regulated data | Health, financial, HR/payroll, public sector, personal data at scale | 10 |
| Firmographics | Series A–C | 10 |
| | B2B software (site copy, G2 listing) | 6 |
| | 1–1,000 employees (Wellfound / LinkedIn) | 6 |

**ICP-fit** = score ≥ 40 (`MIN_ICP_SCORE`) and no disqualifier. Tiers: Hot 70+, Warm 50+, Cold below.
**Disqualifiers:** not B2B software · sells compliance automation (competitor) · trust center powered by Sprinto (existing customer) · stage outside A–C.

**POC rubric:** Chief Compliance Officer / Head of Compliance → Security Officer / Head of Security / CISO → CTO → CEO. Within a level, exact titles beat near ones (CTO before VP Engineering), then people with a known email. If nobody named is found, a published `security@` / `compliance@` inbox is used.

## Known limits

- **Indeed, G2, Wellfound and LinkedIn** are read through search results, not scraped (they block scrapers). A role that isn't indexed yet won't be seen.
- **JavaScript-only websites** return no text and end up as `error`. Adding Playwright rendering would fix most of them.
- **Dealroom** needs a paid API key. The hook is `dealroom_items()` in `sources.py`.
- **Pattern-guessed emails** are marked "pattern guess". The send button blocks them unless you tick the override.
- **Sender details and approved Sprinto claims** are placeholders until you fill them in (see `CHANGES.md`).

### Zoho CRM
The engine syncs each lead to Zoho CRM (Accounts, Contacts and Deals, with a note at every stage change). One-time setup:
1. In https://api-console.zoho.in, open your Self Client, then **Generate Code**. Scopes: `ZohoCRM.modules.accounts.ALL,ZohoCRM.modules.contacts.ALL,ZohoCRM.modules.deals.ALL,ZohoCRM.modules.notes.ALL,ZohoCRM.settings.READ,ZohoCRM.users.READ,ZohoCRM.org.READ`, duration 10 minutes.
2. Within those 10 minutes, run `python -m leadengine.flow.crm.zoho auth` and paste the code. The refresh token is saved to `.env` and never printed.
3. Run `python -m leadengine.flow.crm.zoho check`. It shows your org and Deal stages, and lists any of our stages missing in Zoho: create them, or set `ZOHO_STAGE_MAP`.

Records from the dummy dataset appear in Zoho as "[Demo] …". The offline demo and the tests never touch Zoho.

## Hosting on Railway (with Neon)

- **Start:** `railway.json` / `Procfile` run `python -m leadengine serve --host 0.0.0.0 --port $PORT --no-schedule`. `--no-schedule` turns off the 8 AM live run on the server, so Serper and Hunter are spent only when you click Run. Reply checks, follow-ups and booking still run.
- **Data:** set `LEADENGINE_DATABASE_URL` to the Neon address. Copy the laptop data with `python -m leadengine pg-migrate --replace`.
- **Variables:** every key from `.env`, plus two new ones for the Google files (Gmail and Calendar share the token):
  - `GMAIL_CLIENT_SECRET_JSON`: the contents of `~/.leadengine/gmail_client_secret.json`, raw JSON or base64.
  - `GMAIL_TOKEN_JSON`: the contents of `~/.leadengine/gmail_token.json`, raw JSON or base64.
  - On startup, each one is written to its file only if that file is missing. The value is never logged.
- **Evals tab:** `data/` is not uploaded, so `python -m leadengine eval` also saves the results in the database (`settings`: `eval_latest`, `eval_history`). The server reads them from there.
- **Windows:** call `railway.exe` directly, not the `railway` wrapper, when a value contains `&`. The wrapper runs through cmd.exe, which cuts the value at `&`.

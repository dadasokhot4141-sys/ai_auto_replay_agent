# CLAUDE.md: Kabir AI customer agent (end-to-end guide)

> **Living document.** Any session (human or Claude) that changes the design, code, config
> or status **must update this file in the same change** (see section 12).
> This file replaces the earlier reply-only guide and the AI Business Team guide for this app.

- **Owner:** Awanna
- **Last updated:** 2026-12-08
- **Current phase:** End-to-end customer agent prototype following the message-flow diagram
  (`customer-agent-e2e-prototype.zip`: queue + worker, AI intent check, sales score, approval
  modes, WhatsApp template fallback, website onboarding, workflow trace, Ollama auto-detect;
  71 tests). Next: Awanna runs it with local Ollama, real business data, then connect Meta.

## 1. What this is

A self-hosted AI **customer reply agent** (default name Kabir, renameable) for small
businesses. Feature target: the customer/sales teammate in all-in-one SMB apps such as
Interakt SOLO (instant brand-voice replies on WhatsApp and Instagram, follow-ups with
interested leads, help closing sales, owner approval). Own names, UI and branding; no
marketing features (content calendar, posting, ads were removed from this build; they
live in `ai-business-team-prototype.zip`).

Channels: WhatsApp Cloud API, Instagram DMs and comments, Messenger.

## 2. Non-negotiable rules

1. Grounded only: replies use facts from FAQs, the product list and the order link; any
   number or link not in the sources rejects the AI output (template fallback).
2. Sensitive topic not covered by a matched FAQ, or no match → handoff note, holding reply,
   `needs_human`, owner alert.
3. Every reply starts Pending. Auto-send OFF by default; only `auto_eligible` drafts.
4. WhatsApp 24h window; after it, approved template only (`SendBlocked` otherwise).
5. Webhooks verified with `X-Hub-Signature-256` on raw bytes. Tokens encrypted at rest.
6. LLM failure never blocks the owner (`llm.generate` returns None → templates).
7. Official Meta APIs only. No sales nudge on public comments or sensitive replies.
8. Manual send stays possible ("I sent it myself").

## 3. Flow

Follows `outputs/customer-agent-diagrams/1-message-flow.mmd`; node letters A–Q, Z are stored
per draft in `draft.trace_json` (labels in `brain.NODES`) and shown as "Workflow path".

A/B webhook (`web.webhook_receive`: signature, `inbound.normalize`, `jobqueue.enqueue_event`
dedupe key `in:<platform>:<mid>`, returns at once) → C `jobqueue` worker thread (started in
`main.lifespan` when `QUEUE_WORKER`, conditional-UPDATE claim, 3 attempts, backoff 2s/4s,
then `dead` + owner alert, retry on `/queue`; standalone `python -m app.jobqueue`) → D
`inbound.process_inbound` (dedupe by `platform_message_id`, lead upsert, reset
`follow_up_count`, outside-hours message once/day) → E–J `pipeline.make_draft` → K
`policy.decide` → auto-send or L review → M/N/O `sender.send_draft` (24h window; after it the
profile's `whatsapp_template` is sent, else `SendBlocked`; 3 retries on 429/5xx) → P stage
New→Contacted, `brain.rescore`, audit → Q follow-ups. The simulator and demo seeder use the
same queue and drain it inline. `/review/send-safe` approves all Pending auto-eligible drafts.

Intent check (`brain.classify_intent`): keyword rules first (`rule_intent`); complaint/refund
from rules always win; otherwise Ollama JSON (`format: json`, temp 0) when `llm.available()`,
accepted at confidence ≥ 0.5 (a rules "buy" needs ≥ 0.9 to change). Labels: question, price,
buy, complaint, refund, chitchat, unknown. Routing: unknown with no FAQ/product match → H;
complaint/refund added as sensitive topics → H unless an FAQ tagged with it answers (then
reply, not auto); chitchat → greeting; price/buy → G; question → F.

Approval policy (`policy.py`, `business_profile.approval_mode`): `review_all` (default),
`auto_safe` (question + chitchat + holding replies), `full_auto` (adds price + buy). Handoffs
never sent; non-`auto_eligible` (sensitive) drafts always reviewed. `auto_send_enabled` is
kept in sync (= mode ≠ review_all). Follow-ups auto-send only with `auto_follow_up_enabled`.

Sales score (`brain.score_lead`): buy +50 / price +25 / question +5, interest +15, stage
Interested +10, 2+ messages +5/+10, active ≤24h +10 (≤3d +5, >7d −10), ad +5, open complaint
−20; Won 100, Lost 0. hot ≥ 60, warm ≥ 30. Owner alerted once when a lead turns hot (buy
intent alerts via `buying_signal`).

Selling (`app/sales.py`): `detect_intent` → `buy` | `interest` | `none`.
`match_products` finds the closest products by name words. Interest with a product, or
any buy intent → stage **Interested** and `lead.interest`. Buy intent → `buying_signal`
(hot lead) + one owner alert. Reply ends with `closing_line` (owner's `order_link`, or
"Shall I note down your order?" when none). Owner marks Won with `order_value`.

Follow-ups (`app/followups.py`, daily 10:00 + "run follow-ups"; text rewritten by the LLM when
on, fact-checked with `usable`, rule text otherwise): open lead, not
needs_human, last message is ours, no pending draft, `follow_up_count` < 3, and
`FOLLOW_UP_DAYS = [1, 3, 7]` days passed since our last message. Text varies per count
(`sales.follow_up_text`) and names `lead.interest`. Manual follow-up dates still work.

## 4. Stack

Python 3.11+, FastAPI, SQLAlchemy 2 on SQLite (Postgres via `DATABASE_URL`), Jinja2
server-rendered pages, APScheduler, httpx. Queue: database table `job` + worker thread (no
Redis needed). LLM: Ollama `llama3.1:8b` (+ optional `nomic-embed-text`), or Claude / OpenAI
by `LLM_PROVIDER`; `auto` (default) probes `OLLAMA_URL/api/tags` every 60 s and uses Ollama
only when the model is pulled (`llm.ollama_status`). Docker Compose (app + ollama). pytest + respx.
Password hashing: stdlib PBKDF2.

## 5. Data model

`user`, `business_profile` (name, description, website, instagram_handle, tone, audience,
brand_notes, hours, timezone, products_json, sensitive_topics_json, outside_hours_message,
customer_agent_name, order_link, auto_send_enabled, auto_follow_up_enabled,
llm_enabled, **approval_mode, whatsapp_template, whatsapp_template_lang, onboarding_json**),
`faq`, `setting` (tokens as `token:<NAME>`, Fernet-encrypted), `lead`
(stage New|Contacted|Interested|Won|Lost, follow_up_date, follow_up_count, needs_human,
source, interest, buying_signal, order_value, **score, temperature, score_reasons_json,
last_intent**), `message` (+ **intent**), `draft` (+ **intent, trace_json**), `chat_message`
(owner|customer|system), `audit_log`, **`job`** (kind, dedupe_key unique, payload_json, status
queued|running|done|dead, attempts, max_attempts, run_after, last_error, result_json). Tables
via `create_all` + `db.add_missing_columns` (adds new columns to an older SQLite/Postgres DB).

## 6. Draft pipeline

validate → intent check (E) → sensitive keywords → FAQ match (0.5 keyword + 0.5 embedding, threshold 0.55,
top 3; keyword only without embeddings) → intent + product match → if products matched:
drop price FAQs about other products, add product facts as sources (`Product: <name>`) →
coverage → LLM (temp 0.3) with usability check, then append closing line → template
fallback. Channel limits: WhatsApp 600, Messenger 600, IG DM 500, IG comment 200.

## 7. Configuration

All in `.env.example` with tokens blank; tokens can also be pasted on `/settings` (DB value
wins). Token list: `config.TOKEN_FIELDS`. Other vars: `APP_ENV`, `SECRET_KEY`,
`FERNET_KEY`, `DATABASE_URL`, `TIMEZONE`, `PUBLIC_BASE_URL`, `MOCK_SEND` (default true),
`GRAPH_API_VERSION`, `LLM_PROVIDER` (auto|ollama|claude|openai|none), `OLLAMA_URL` (default
`http://localhost:11434`; docker compose overrides to `http://ollama:11434`), `OLLAMA_MODEL`,
`OLLAMA_EMBED_MODEL`, `QUEUE_WORKER`, `QUEUE_POLL_SECONDS`, `ANTHROPIC_MODEL`, `OPENAI_MODEL`,
`FAQ_MATCH_THRESHOLD`, `OWNER_ALERT_EMAIL`, `SMTP_URL`.

## 8. Layout

```
app/main.py        app factory, sessions, JSON logs, scheduler start
app/web.py         all routes (dashboard, review, send-safe, API, webhook, simulator)
app/config.py      settings + TOKEN_FIELDS
app/security.py    password hash, Fernet, get_token/set_token
app/models.py db.py audit.py profile.py rules.py
app/inbound.py     signature, normalize, process_inbound (CRM step + auto-send by policy)
app/jobqueue.py    message queue: enqueue, claim, run_one, drain, retry, stats, Worker
app/brain.py       intent check, sales score, workflow trace nodes
app/policy.py      approval modes and decide()
app/onboarding.py  crawl website, extract products/FAQs (JSON-LD, headings, price lines, LLM
                   grounded to site numbers), apply() what the owner ticked
app/faq_match.py llm.py pipeline.py sender.py notify.py
app/sales.py       intent, product match, closing line, follow-up cadence and texts
app/brand.py       older single-page brand reader (kept for tests; UI uses onboarding.py)
app/followups.py team_chat.py reports.py scheduler.py
app/demo.py        demo seeder via the queue (demo@example.com / demo12345, 8 conversations,
                   template `follow_up_reminder`); `--check-ai`, `--ai`, `--reset`
run-demo.sh / run-demo.bat  one-command launcher: MOCK_SEND, LLM_PROVIDER=auto
                   (arg `ai` forces Ollama, `noai` templates), OLLAMA_URL localhost
app/templates/ app/static/style.css app/sample_profile.json
tests/             71 tests (test_workflow.py covers the diagram end to end)
templates: onboarding.html, queue.html added; _draft.html shows intent + workflow path
```

## 9. Commands

`./run-demo.sh [ai|noai]` (or `run-demo.bat [ai|noai]`) · `python -m app.demo [--reset] [--ai]` ·
`python -m app.demo --check-ai` · `python -m app.jobqueue` (standalone worker) ·
`uvicorn app.main:app --reload` · `pytest -q` · `docker compose up -d` ·
`docker compose run --rm ollama-pull` · simulator at `/simulator` or `POST /api/simulate`.

## 10. Status

| Phase | Status |
|---|---|
| Models, settings, owner, profile/FAQ/products, tokens page | ✅ 2026-12-08 |
| Webhook + simulator | ✅ |
| Draft pipeline (FAQ + product grounding, handoff) | ✅ |
| Sales: intent, Interested/hot leads, order link nudge, Won + order value | ✅ 2026-12-08 |
| Follow-up cadence 1/3/7 days, reset on reply | ✅ 2026-12-08 |
| Review queue, approve all safe, mock + mocked HTTP sends | ✅ |
| Alerts (dashboard + SMTP), scheduler jobs | ✅ (email untested) |
| Reports (pipeline, won, order value, conversion) | ✅ |
| Tests | ✅ 53 passed; live-server run (demo seed → login → all pages 200 → send-safe sent 7, 1 blocked by WhatsApp 24h rule as expected) 2026-12-08 |
| Queue + worker (DB-backed, retries, dead-letter alert, /queue page) | ✅ 2026-12-08 |
| AI intent check (Ollama JSON + rules, 7 labels), routing per diagram | ✅ 2026-12-08 |
| Sales score hot/warm/cold with reasons; hot alert | ✅ 2026-12-08 |
| Approval modes (review_all / auto_safe / full_auto) | ✅ 2026-12-08 |
| WhatsApp 24h → approved template automatically | ✅ 2026-12-08 |
| Website onboarding (multi-page crawl, review, go live) | ✅ 2026-12-08 |
| Workflow trace per draft, analytics (intents, scores, queue, AI share) | ✅ 2026-12-08 |
| Ollama auto-detect in run-demo; follow-ups via LLM | ✅ 2026-12-08 (live run against a stand-in Ollama API; not yet against Awanna's real Ollama) |
| Tests | ✅ 71 passed 2026-12-08; live-server run: demo seed → login → 11 pages 200 → simulator with AI → signed webhook processed by worker thread → bad signature 403 → send-safe sent 11 → go-live auto_safe auto-sent an FAQ reply |
| Live Meta, App Review, hosting | ⬜ |
| Mobile app with push, Redis, pgvector | ⬜ |

## 11. Decisions and gaps

- 2026-12-08: Standalone reply agent split out of the AI Business Team build; marketing
  (calendar, Instagram publishing, ads, image generation) removed.
- 2026-12-08: Stage "Qualified" renamed "Interested"; hot lead = `buying_signal`.
- 2026-12-08: Buy-intent replies stay auto-eligible (speed to close); owner always gets a
  hot-lead alert.
- 2026-12-08: Product facts ground price answers; a price FAQ wins only when it names the
  same product.
- 2026-12-08: Tokens blank everywhere; dashboard token boxes override `.env`.
- 2026-12-08: Demo seeder refuses to run with MOCK_SEND=false.
- 2026-12-08: E2E build follows the message-flow diagram; queue is a DB table (works on SQLite
  and Postgres, no Redis to install). Redis/pgvector deferred until volume needs it.
- 2026-12-08: Rules win over the LLM for complaint/refund; LLM output never downgrades them.
- 2026-12-08: Price questions naming a product score hot (diagram: Price/Buy → HOT) but do not
  set `buying_signal`; only buy intent does.
- 2026-12-08: Holding replies count as safe in auto modes; refund/complaint replies never auto.
- 2026-12-08: Demo seeds with templates for speed; live messages use Ollama when running.
- Gaps: phone calls and voice notes, in-chat payments, IG private replies to comments,
  WhatsApp catalog/template picker, webhook rate limiting, Alembic migrations,
  `HUMAN_AGENT` tag, multi-business.

## 12. Keeping this file updated

Update in the same change when a phase status, decision, table, pipeline rule, env var,
file layout or command changes. Bump **Last updated** and **Current phase**.

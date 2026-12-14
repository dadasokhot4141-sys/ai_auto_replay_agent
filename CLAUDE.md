# CLAUDE.md: Dada AI customer agent (end-to-end guide)

> **Living document.** Any session (human or Claude) that changes the design, code, config
> or status **must update this file in the same change** (see section 12).
> This file replaces the earlier reply-only guide and the AI Business Team guide for this app.

- **Owner:** Awanna
- **Last updated:** 2026-12-10
- **Current phase:** Production-ready single-business build (`dada-production.zip`):
  PostgreSQL + Alembic migrations, separate worker container, production config checks,
  owner setup via one-time code or CLI, team logins, login lockout + rate limits, security
  headers, HTTPS via Caddy, /ready health, JSON logs with request ids, backups, SQLite import,
  Claude via the official SDK; 107 tests (SQLite and Postgres) + Docker stack run end to end.
  Next: Awanna rents the server (DEPLOY.md), imports the BrihatLabs/MockNowAI setup, connects
  Meta, then App Review. Configured business: BrihatLabs / MockNowAI.

## 1. What this is

A self-hosted AI **customer reply agent** (default name Dada, renameable; local UI naming:
sidebar Workflow=/review, Brand=/profile, Planner=/inbox, Analytics=/reports, plus
Account & team=/account) for small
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

Python 3.11+, FastAPI, SQLAlchemy 2 on PostgreSQL in production (psycopg 3; `postgres://` URLs
are normalized) and SQLite locally, Alembic migrations (`migrations/`), Jinja2
server-rendered pages, APScheduler, httpx. Queue: database table `job` + worker thread (no
Redis needed). LLM: Ollama `llama3.1:8b` (+ optional `nomic-embed-text`), or Claude / OpenAI
by `LLM_PROVIDER`; `auto` (default, local only) probes `OLLAMA_URL/api/tags` every 60 s and
uses Ollama only when the model is pulled (`llm.ollama_status`). Claude goes through the
official `anthropic` SDK (no temperature: current models reject it; effort "low",
`max_tokens` ≥ 4000 because thinking counts; `fallbacks: "default"` refusal fallback on
sonnet-5-5/opus-5-5/fable-5; refusal or any error → None → templates). Production: Docker
Compose = caddy (HTTPS) + web + worker + postgres:16 (+ `ollama` profile, GPU only).
pytest + respx. Password hashing: stdlib PBKDF2 (310k).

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
queued|running|done|dead, attempts, max_attempts, run_after, last_error, result_json).
Schema owned by Alembic: `0001_initial` (baseline = the 2026-12-08 schema), `0002_indexes`
(job status+run_after, message.lead_id, draft.lead_id, draft.status). `db.init_db()` →
`db.migrate()` everywhere except APP_ENV=test (create_all). A DB from an older version (app
tables, no `alembic_version`) gets create_all + `add_missing_columns`, is stamped 0001, then
upgraded. Postgres migrations hold advisory lock 727274. New schema change = edit models, then
`DATABASE_URL=... alembic revision --autogenerate -m "..."`, review, commit. Setting keys also
hold `worker_heartbeat`.

## 6. Draft pipeline

validate → intent check (E) → sensitive keywords → FAQ match (0.5 keyword + 0.5 embedding, threshold 0.55,
top 3; keyword only without embeddings) → intent + product match → if products matched:
drop price FAQs about other products, add product facts as sources (`Product: <name>`) →
coverage → LLM (temp 0.3) with usability check, then append closing line → template
fallback. Channel limits: WhatsApp 600, Messenger 600, IG DM 500, IG comment 200.

## 7. Configuration

Production: `.env.production.example` → `scripts/setup-env.sh DOMAIN` fills SECRET_KEY,
FERNET_KEY, POSTGRES_PASSWORD, SETUP_TOKEN, META_VERIFY_TOKEN. `config.production_problems()`
blocks start (web and worker) when APP_ENV=production and: SECRET_KEY default/short (<32),
FERNET_KEY missing/invalid, DATABASE_URL sqlite, PUBLIC_BASE_URL not https, LLM_PROVIDER=auto.
Compose sets APP_ENV=production and DATABASE_URL; web gets QUEUE_WORKER=false,
RUN_SCHEDULER=false (worker container runs both).

All in `.env.example` with tokens blank; tokens can also be pasted on `/settings` (DB value
wins). Token list: `config.TOKEN_FIELDS`. Other vars: `APP_ENV`, `SECRET_KEY`,
`FERNET_KEY`, `DATABASE_URL`, `TIMEZONE`, `PUBLIC_BASE_URL`, `MOCK_SEND` (default true),
`GRAPH_API_VERSION`, `LLM_PROVIDER` (auto|ollama|claude|openai|none), `OLLAMA_URL` (default
`http://localhost:11434`; docker compose overrides to `http://ollama:11434`), `OLLAMA_MODEL`,
`OLLAMA_EMBED_MODEL`, `QUEUE_WORKER`, `QUEUE_POLL_SECONDS`, `ANTHROPIC_MODEL`, `OPENAI_MODEL`,
`FAQ_MATCH_THRESHOLD`, `OWNER_ALERT_EMAIL`, `SMTP_URL`, **`RUN_SCHEDULER`,
`QUEUE_STALE_MINUTES` (10), `LOG_LEVEL`, `SETUP_TOKEN`, `ALLOWED_HOSTS`,
`RATE_LIMIT_ENABLED`, `RATE_LIMIT_LOGIN_PER_MINUTE` (10), `RATE_LIMIT_WEBHOOK_PER_MINUTE`
(600), `RATE_LIMIT_API_PER_MINUTE` (120), `MAX_BODY_BYTES` (2 MB), `WORKER_HEARTBEAT_MAX_AGE`
(120 s)**; compose/server only: `DOMAIN`, `POSTGRES_PASSWORD`, `WEB_CONCURRENCY`, `TZ`.

## 8. Layout

```
app/main.py        app factory: config check, sessions, guard middleware (request id, body
                   limit, rate limits, security headers/HSTS, request log, 500 catch-all),
                   HTML/JSON error handlers, lifespan (migrate, optional worker/scheduler)
app/logs.py        JSON log formatter with request id
app/ratelimit.py   in-memory sliding-window limiter + LoginGuard (5 fails/15 min per email)
app/worker.py      production worker process: queue + scheduler, SIGTERM, --check heartbeat
app/manage.py      CLI: create-owner, reset-password, list-users, migrate, check,
                   import-sqlite PATH [--all] (profile/faq/setting; --all adds history;
                   never users or token:* settings; replaces an empty profile only)
app/web.py         all routes (dashboard, review, send-safe, API, webhook, simulator,
                   /ready, /account password + team logins); setup_mode open|token|closed;
                   sessions bound to password hash tail (password change logs others out)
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
tests/             107 tests (test_workflow.py covers the diagram end to end;
                   test_production.py the hardening); TEST_DATABASE_URL runs them on Postgres
migrations/ alembic.ini   Alembic env + versions
Dockerfile docker/entrypoint.sh (web: migrate + uvicorn --proxy-headers; worker) docker/Caddyfile
docker-compose.yml production stack; requirements.lock pinned versions used by the image
scripts/           setup-env.sh, backup.sh (pg_dump, keep 14), restore.sh
DEPLOY.md          plain-English deployment guide (DigitalOcean Bangalore 2 GB default)
templates: account.html, error.html added; setup.html has token/closed modes
templates: onboarding.html, queue.html added; _draft.html shows intent + workflow path
```

## 9. Commands

`./run-demo.sh [ai|noai]` (or `run-demo.bat [ai|noai]`) · `python -m app.demo [--reset] [--ai]` ·
`python -m app.demo --check-ai` · `python -m app.worker [--check]` (standalone worker) ·
`python -m app.manage …` · `uvicorn app.main:app --reload` · `pytest -q` ·
`TEST_DATABASE_URL=postgresql://… pytest -q` · server: `bash scripts/setup-env.sh DOMAIN`,
`docker compose up -d --build`, `docker compose exec web python -m app.manage create-owner`,
`bash scripts/backup.sh` · simulator at `/simulator` or `POST /api/simulate`.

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
| Production hardening: Postgres + Alembic, worker container, config checks, owner setup, team logins, lockout/rate limits, headers, HTTPS (Caddy), /ready, JSON logs, backups, SQLite import | ✅ 2026-12-10 (107 tests on SQLite and Postgres; Docker stack run: setup code → owner → pages 200 → signed webhook drafted by worker → bad signature 403 → lockout → 429 → backup/restore → CLI owner + import of an old-version demo DB → worker restart) |
| Claude via official SDK (no temperature, refusal fallback) | ✅ 2026-12-10 (mocked; not yet called with a real key) |
| Hosting rented, live Meta, App Review | ⬜ |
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
- 2026-12-10: Production target = one VPS with docker compose (DigitalOcean Bangalore 2 GB by
  default; Hetzner alternative) rather than Render/Railway (separate paid worker + DB).
- 2026-12-10: Hosted LLM on the server (Claude `claude-sonnet-5-5` default; Haiku 5.5 is the
  owner's cheaper option); Ollama only with a GPU (`--profile ollama`). Local run-demo keeps Ollama.
- 2026-12-10: Schema via Alembic; old local DBs auto-stamped. Web runs migrations; worker waits.
- 2026-12-10: Owner account in production only with SETUP_TOKEN or `manage create-owner`;
  no demo login on servers (seeder refuses APP_ENV=production). Passwords ≥ 10 chars.
- 2026-12-10: Rate limits are in-memory per process (fine for one server); move to Redis/proxy
  if several web servers are ever used.
- 2026-12-10: import-sqlite never copies logins or encrypted tokens (local key differs).
- 2026-12-10: Public `/media` mount removed (nothing wrote to it; avoided unauthenticated files).
- Gaps: phone calls and voice notes, in-chat payments, IG private replies to comments,
  WhatsApp catalog/template picker, `HUMAN_AGENT` tag, multi-business, roles (all logins
  are equal), off-server backup upload, error tracking service (Sentry), 2FA.

## 12. Keeping this file updated

Update in the same change when a phase status, decision, table, pipeline rule, env var,
file layout or command changes. Bump **Last updated** and **Current phase**.

# Dada: AI customer agent

> **Going live?** Read **[DEPLOY.md](DEPLOY.md)**: one small server, `docker compose up -d`,
> HTTPS, PostgreSQL, a separate worker, daily backups. The one-command demo below stays the way
> to try things on your own computer.

A self-hosted AI reply agent for small businesses. Dada (rename it on the Brand page)
answers every WhatsApp message, Instagram DM and comment, and Messenger message in your
brand voice, follows up with interested customers, and nudges them toward an order.
**You stay in control:** every reply waits for your approval unless you switch on
auto-send for safe FAQ answers.

| What Dada does | How |
|---|---|
| Replies instantly, 24/7 | Every message gets a draft in seconds, grounded only in your FAQs and product list. Outside hours it can also send your "we're closed" note once a day. |
| Sounds like your brand | Learns your name, description, tone, products and prices from your website link; you check and save. |
| Spots buyers | "How much is…" makes the lead **Interested** and records the product. "I want to order…" makes it a **hot lead** and alerts you. |
| Helps close the sale | Price and order replies end with a nudge and your own order/payment link. Mark the lead **Won** with the order value to track sales. |
| Follows up | Customers who go quiet after your reply get up to 3 follow-ups (day 1, 3 and 7), mentioning the product they asked about. Stops as soon as they reply or buy. |
| Knows its limits | Refunds, complaints, allergies (your list) go to you with a handoff note, a holding reply, a "needs human" badge and an alert. |
| Lets you approve | Review queue with edit, approve & send, approve all safe replies at once, decline, or "I sent it myself". |

### How a message flows (matches the message-flow diagram)

```
Customer (WhatsApp / Instagram / Messenger)
 → A/B  Webhook gateway: verify X-Hub-Signature-256, normalize, dedupe, enqueue, answer Meta
 → C    Message queue + worker: background thread, 3 tries with backoff, failed jobs alert you
 → D    CRM: find or create the lead, save the message, reset follow-ups
 → E    AI intent check (Ollama, rules as backup): question / price / buy / complaint / refund / chit-chat / unknown
 → F    Question: search FAQs + products          G  Price/Buy: fetch product + price, mark lead, alert you
 → H    Complaint / refund / unknown, or no answer in your data: holding reply + handoff note + alert
 → I/J  Answer found → the LLM writes the reply in your brand voice (fact-checked, template fallback)
 → K    Approval policy: Review every reply | Auto-send safe replies | Full auto
 → L    Owner review queue: approve / edit / decline (Z)
 → M    WhatsApp 24-hour window → N send via Meta API, or O send your approved template
 → P    Update lead stage, sales score (hot / warm / cold) and analytics
 → Q    Follow-ups on day 1, 3 and 7, written by the AI, stopped by any reply
```

Every draft shows its **workflow path** (the letters above) with the reason for each step.

Plus **Onboarding** (connect channels → paste your website → review what Dada learned →
go live), a **Message queue** page, **Ask Dada** chat ("today's sales", "hot leads", "who needs me?", "run follow-ups"),
reports (pipeline, sales won, order value, conversion, first-reply time, unanswered
questions), a message simulator, and a **Channels & tokens** page where every token has
an empty box under it.

## Local vs. server

| | Your computer (`run-demo.bat`) | Server (`docker compose`, see DEPLOY.md) |
|---|---|---|
| Database | SQLite file `data/app.db` | PostgreSQL, migrations applied on start |
| Worker | thread inside the app | separate `worker` container + heartbeat |
| Login | demo@example.com / demo12345 (demo data) | your own owner account; no demo login |
| AI | Ollama `llama3.1:8b` if running | Claude (or OpenAI); Ollama only on a GPU server |
| HTTPS | no | automatic (Caddy + Let's Encrypt) |
| Secrets | defaults are fine | required; the app refuses to start without them |

Admin commands (both): `python -m app.manage create-owner | reset-password EMAIL | list-users |
check | migrate | import-sqlite PATH [--all]`.

## Fastest: clickable prototype (one command)

```bash
./run-demo.sh          # Windows: run-demo.bat
```

Open http://localhost:8000 and log in with **demo@example.com / demo12345**.

**AI (Ollama):** if Ollama is running on your computer with `llama3.1:8b` pulled, the demo
turns AI on by itself (the sidebar shows "🧠 AI on"). Without it, replies use your FAQ text.

```bash
ollama pull llama3.1:8b        # once
./run-demo.sh                  # auto: AI on if Ollama answers at localhost:11434
./run-demo.sh ai               # always try Ollama     ./run-demo.sh noai   templates only
```

The seeded conversations are written with templates so the demo starts instantly; every
new message (Try a message, or a real webhook) goes through Ollama. Optional:
`ollama pull nomic-embed-text` adds meaning-based FAQ matching. Eight sample
conversations are waiting: FAQ questions, a price question (Interested), a ready-to-buy
customer (hot lead), a refund and an allergy question (handed to you), an Instagram
comment, and a customer who went quiet two days ago (follow-up drafted). Try
**Approve replies → Approve & send all safe replies**, open a hot lead and mark it Won,
then **Try a message**. Nothing leaves your computer (test mode). Reset with
`python -m app.demo --reset`.

## Manual start

```bash
cp .env.example .env          # tokens are blank on purpose; MOCK_SEND=true means test mode
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

Create the owner account → **Business, products & FAQs → Load sample data** (or "Read
website") → **Try a message** → **Approve replies**.

No AI running? Everything still works: replies are built from your FAQ and product text.
`LLM_PROVIDER=auto` (default) uses Ollama when it runs; or set `ollama`, `claude`, `openai`, `none`.

### With Docker

`docker-compose.yml` is the production stack (HTTPS proxy, web, worker, PostgreSQL). Follow
[DEPLOY.md](DEPLOY.md); it needs a domain name. For local testing keep using `run-demo.bat`.

## Where the tokens go

Every token is **left empty** in `.env.example`. Fill them in `.env`, or on the dashboard
under **Channels & tokens** (encrypted, overrides `.env`).

| Token | Needed for |
|---|---|
| `META_APP_SECRET`, `META_VERIFY_TOKEN` | Receiving messages (webhook) |
| `META_PAGE_ID`, `META_PAGE_ACCESS_TOKEN` | Messenger, Instagram DMs |
| `INSTAGRAM_BUSINESS_ACCOUNT_ID`, `INSTAGRAM_ACCESS_TOKEN` | Instagram comment replies |
| `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_ACCESS_TOKEN` | WhatsApp replies |
| `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` | Optional cloud AI |

When your tokens are in, set `MOCK_SEND=false`.

## Connecting Meta (summary)

1. Facebook Page + Instagram Professional account linked to it + Meta Business portfolio.
2. developers.facebook.com → create a **Business** app → add Messenger, Instagram,
   WhatsApp, Webhooks.
3. Webhook: callback `https://YOUR_DOMAIN/webhook` (shown on Channels & tokens), verify
   token = `META_VERIFY_TOKEN`. Subscribe Page `messages, messaging_postbacks`; Instagram
   `messages, comments`; WhatsApp `messages`.
4. Permissions (App Review for public use): `pages_messaging`, `pages_manage_metadata`,
   `pages_show_list`, `instagram_basic`, `instagram_manage_messages`,
   `instagram_manage_comments`, `whatsapp_business_messaging`,
   `whatsapp_business_management`.
5. Business settings → System users → generate long-lived tokens → paste them.

Check Meta's docs before going live and set `GRAPH_API_VERSION`. Local testing with real
Meta: `cloudflared tunnel --url http://localhost:8000`.

## Safety rules built in

- Replies state only facts from your FAQs, product list and order link. AI output with a
  number or link that is not in those sources is discarded for the template text.
- Sensitive topics without a matching FAQ go to you; no sales nudge on sensitive replies
  or public comments.
- Every reply is **Pending** until you approve it (approval mode "Review every reply" is the
  default). Complaints, refunds, sensitive topics and unknown questions always wait for you.
- The AI intent check can never downgrade a complaint or refund: keyword rules win.
- WhatsApp 24-hour rule: after 24h only your approved template is sent (set its name on the
  Business page); with no template the send is blocked.
- Website onboarding drops any price or number the AI reports that is not on your site,
  and saves nothing until you tick it.
- Official Meta APIs only. Webhooks are verified with `X-Hub-Signature-256`.

## Tests

```bash
pytest -q        # 107 tests: gateway, queue, intent check, scoring, policy, 24h rule, onboarding,
                 # follow-ups, end-to-end, production hardening, migrations, admin commands
TEST_DATABASE_URL=postgresql://user:pass@localhost/dada_test pytest -q   # same suite on PostgreSQL
```

## Not included (yet)

- Answering phone calls and voice notes
- Payments inside the chat (the order link goes to your own shop or payment page)
- Instagram private replies to comments, WhatsApp catalog messages
- Mobile app with push alerts (the dashboard works in a phone browser), multi-business accounts
- Redis or pgvector (the queue and FAQ search run on the database, which is fine for one business)

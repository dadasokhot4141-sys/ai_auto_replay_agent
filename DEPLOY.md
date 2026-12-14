# Putting Dada online (deployment guide)

This guide takes Dada from your computer to a real server with its own web address,
HTTPS, a proper database and daily backups. No programming needed: you copy and paste
commands. Budget about one hour the first time.

**What you end up with**

| Piece | What it does |
|---|---|
| Your address, e.g. `https://dada.brihatlabs.com` | The dashboard, and the webhook Meta sends messages to. HTTPS certificate is free and renews itself. |
| Web app | The dashboard and the Meta webhook. It answers Meta at once and puts each message in a queue. |
| Worker | Takes messages from the queue, writes the replies, runs the daily follow-ups and alerts. Restarts itself if it ever stops. |
| PostgreSQL database | Keeps everything. Backed up every night by a script. |

Your local copy (`run-demo.bat` with Ollama) keeps working exactly as before for testing.

---

## 1. Choose where it runs (recommended: one small server)

**Recommendation: a DigitalOcean "Droplet" in the Bangalore region, Ubuntu 24.04, 2 GB RAM
(Basic, Regular CPU). About $12 a month; check https://www.digitalocean.com/pricing/droplets
for today's price.**

Why this one:
- **One bill, one machine.** Web app, worker, database and HTTPS all run on it with a single
  command (`docker compose up -d`). Platforms like Render or Railway charge separately for the
  web service, the background worker and the database, which adds up to more and has more
  settings to get right.
- **Bangalore is close to your customers**, so the dashboard feels fast in India.
- 2 GB RAM is plenty for one business (1 GB is too tight for PostgreSQL plus the app).

Cheaper alternative: Hetzner Cloud (from a few euros a month; Singapore or Europe regions).
The steps below are the same on any Ubuntu server.

### About the AI on a server

Your local setup uses **Ollama with llama3.1:8b**. On a normal server that is not practical:
without a graphics card (GPU) it takes tens of seconds per reply and needs 8+ GB RAM, and GPU
servers cost many times more than the whole setup above. So on the server, use a hosted AI:

- **Recommended: Claude** (`LLM_PROVIDER=claude`). Get a key at https://console.anthropic.com
  (Settings → API keys) and add some credit. The default model is `claude-sonnet-5-5`
  ($2 per million input tokens, $10 per million output). A typical customer reply costs roughly
  half a US cent to one and a half cents (a rough estimate; it depends on how many FAQs and
  products go into each prompt). If you want it cheaper, set
  `ANTHROPIC_MODEL=claude-haiku-5-5` ($0.10 / $0.50 per million tokens), at some cost in
  reply quality. Your choice.
- `LLM_PROVIDER=openai` with an OpenAI key also works.
- `LLM_PROVIDER=none` uses only your FAQ texts (no AI cost at all).
- If you ever rent a GPU server, `LLM_PROVIDER=ollama` and `docker compose --profile ollama up -d`
  run Ollama next to the app.

If the AI is down or the key is wrong, replies fall back to your FAQ templates, so customers
still get an answer.

---

## 2. Get a web address

Meta only sends messages to an `https://` address, so you need a domain name.
A sub-address of a domain you already own is perfect, e.g. `dada.brihatlabs.com`.

You will point it at the server in step 3 (an **A record**).

---

## 3. Create the server

1. Sign up at DigitalOcean → **Create → Droplets**.
2. Region **Bangalore**, image **Ubuntu 24.04 LTS**, size **Basic → Regular → 2 GB / 1 CPU**.
3. Authentication: choose **Password** (simplest) and write it down, or an SSH key if you know how.
4. Create it and copy its **IP address** (four numbers, like `139.59.10.20`).
5. At the company where you bought your domain, open DNS settings and add:
   - Type **A**, Name **dada** (or whatever you chose), Value **the server IP**, TTL default.
   It can take a few minutes to an hour to start working.

## 4. Log in to the server and install Docker

On Windows open **PowerShell** and type (use your IP):

```powershell
ssh root@139.59.10.20
```

Type `yes` the first time, then the password. You are now typing on the server. Run:

```bash
curl -fsSL https://get.docker.com | sh
apt-get install -y unzip
ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
```

(The last line is the firewall: only SSH, HTTP and HTTPS are open.)

## 5. Upload Dada

In a **second** PowerShell window on your computer (not the server), go to where the zip is
and copy it up:

```powershell
cd $HOME\Downloads
scp dada-production.zip root@139.59.10.20:/opt/
```

Back in the server window:

```bash
cd /opt && unzip dada-production.zip && mv customer-agent dada && cd /opt/dada
```

## 6. Make the settings file

```bash
bash scripts/setup-env.sh dada.brihatlabs.com
```

This creates `.env` with strong random secrets (session key, encryption key, database
password, webhook verify token) and prints a **one-time setup code**. Keep that code for step 8.

Now add your AI key:

```bash
nano .env
```

Find `ANTHROPIC_API_KEY=` and paste your key after the `=` (right-click pastes in PowerShell).
Save with **Ctrl+O**, Enter, and exit with **Ctrl+X**.

> Keep `.env` private and keep a copy somewhere safe (a password manager). It holds the key that
> decrypts your saved Meta tokens.

## 7. Start it

```bash
docker compose up -d --build
```

The first time takes 2–4 minutes. Then check:

```bash
docker compose ps
```

You want `db`, `web` and `worker` to say **(healthy)** and `caddy` to say **Up**.
Open `https://dada.brihatlabs.com/ready` in your browser: it should show `"ok":true`.

If the app refuses to start, `docker compose logs web` tells you exactly which setting to fix
(for example a missing key). That is on purpose: it will not run with unsafe settings.

## 8. Create your owner login

Open `https://dada.brihatlabs.com`. You get **Create the owner account**: enter the setup code
from step 6, your email and a password (10+ characters).

Then switch the setup page off for good:

```bash
sed -i 's/^SETUP_TOKEN=.*/SETUP_TOKEN=/' .env && docker compose up -d
```

(Alternative without the browser: `docker compose exec web python -m app.manage create-owner`.)

More people can get their own login on the **👤 Account & team** page.

## 9. Bring over your BrihatLabs / MockNowAI setup (optional)

You already filled in the Brand page, products and FAQs on your computer. To copy them instead
of typing them again, do this **before** you edit the Brand page on the server.

On your computer (second PowerShell window):

```powershell
scp C:\Users\DEll\Downloads\customer-agent-e2e-prototype\customer-agent\data\app.db root@139.59.10.20:/opt/dada/import/app.db
```

On the server:

```bash
docker compose exec web python -m app.manage import-sqlite /app/import/app.db
```

This copies the business profile, products and FAQs. Add `--all` to also copy the test
conversations (usually you do not want those). Logins and saved tokens are **not** copied:
you log in with the owner account from step 8, and you paste tokens on the server in step 10.

> Your local data still has some old bakery demo FAQs: check the FAQ list on the Brand page
> after importing and delete the ones that do not belong to MockNowAI.

## 10. Connect Meta and go live

1. In the dashboard open **🔑 Channels & tokens**. It shows your **Callback URL**
   (`https://dada.brihatlabs.com/webhook`). Paste your Meta app secret, Page/Instagram/WhatsApp
   IDs and tokens there.
2. The **verify token** is already made for you: run `grep META_VERIFY_TOKEN .env` on the
   server and paste the same value in the Meta app's webhook setup.
3. In the Meta app dashboard, set the webhook to the Callback URL and subscribe:
   Page `messages, messaging_postbacks` · Instagram `messages, comments` · WhatsApp `messages`.
4. Test with **🧪 Try a message** and a real message from a friend's phone. While
   `MOCK_SEND=true` nothing is sent back to customers: you see the drafts in **⚙️ Workflow**.
5. When happy, turn on real sending:

   ```bash
   sed -i 's/^MOCK_SEND=.*/MOCK_SEND=false/' .env && docker compose up -d
   ```

Every webhook call is checked against your Meta app secret (`X-Hub-Signature-256`). Without the
app secret saved, all webhook calls are refused, so nobody can fake customer messages.

## 11. Turn on daily backups

```bash
mkdir -p /opt/dada/backups
(crontab -l 2>/dev/null; echo "0 3 * * * cd /opt/dada && bash scripts/backup.sh >> backups/backup.log 2>&1") | crontab -
bash scripts/backup.sh
```

That saves the database every night at 03:00 server time and keeps the last 14 copies in
`/opt/dada/backups`. Once a week, download one to your computer as well:

```powershell
scp root@139.59.10.20:/opt/dada/backups/dada-*.sql.gz .
```

DigitalOcean's own automatic "Backups" option (a small extra monthly charge) is a good second
safety net.

To restore a backup: `bash scripts/restore.sh backups/dada-YYYYMMDD-HHMMSS.sql.gz`.

---

## Everyday tasks

| I want to… | Run this on the server, in `/opt/dada` |
|---|---|
| See if everything is fine | `docker compose ps` and open `https://your-address/ready` |
| Read the logs | `docker compose logs -f --tail 100 web worker` (Ctrl+C to stop) |
| Restart | `docker compose restart web worker` |
| Install a new version | Upload the new zip to `/opt`, then `cd /opt && unzip -o dada-production.zip && cp -r customer-agent/. dada/ && rm -rf customer-agent && cd dada && docker compose up -d --build`. Your `.env` and data stay; database changes are applied automatically. |
| Reset a forgotten password | `docker compose exec web python -m app.manage reset-password you@example.com` |
| See who can log in | `docker compose exec web python -m app.manage list-users` |
| Check the settings | `docker compose exec web python -m app.manage check` |
| Change a setting | `nano .env`, then `docker compose up -d` |

## If something goes wrong

| What you see | What to do |
|---|---|
| Browser says the site can't be reached | DNS not ready yet (wait up to an hour), or the firewall: re-run the `ufw` line from step 4. |
| Certificate / "not secure" warning | Caddy could not get the certificate because DNS does not point at the server yet. Fix DNS, then `docker compose restart caddy`. |
| `web` keeps restarting | `docker compose logs web`. A line starting with `config:` says which setting to fix in `.env`. |
| `worker` is unhealthy | `docker compose logs worker`. Usually the database is still starting; it recovers by itself. |
| Replies are only FAQ text, no AI | Sidebar says "AI off": check `ANTHROPIC_API_KEY` (in `.env` or on Channels & tokens) and your Anthropic credit. `docker compose logs worker | grep -i claude` shows the reason. |
| Meta says the webhook could not be verified | The verify token in Meta must equal `META_VERIFY_TOKEN` in `.env` (or the one saved on Channels & tokens). |
| Messages arrive in Meta but nothing in Dada | Meta app secret missing or wrong: `docker compose logs web | grep webhook` shows "webhook rejected". |
| "Too many wrong passwords" | Wait 15 minutes, or reset the password with the command above. |

## What was hardened for production (for the curious)

- Refuses to start in production with default or missing secrets, SQLite, a non-https address,
  or an unset AI choice. No demo login exists on the server; the demo seeder is blocked there.
- Owner account only via one-time setup code or a server command. Passwords 10+ characters,
  hashed (PBKDF2, 310,000 rounds). 5 wrong passwords lock that email for 15 minutes; login,
  webhook and API calls are rate-limited per IP. Changing a password logs out other devices.
- Signed, HTTPS-only session cookies, CSRF checks on every form, strict security headers
  (HSTS, CSP, no framing). The app is only reachable through the HTTPS proxy.
- Meta webhooks verified with HMAC-SHA256 on the raw body; oversized bodies refused.
- Tokens encrypted in the database with your own `FERNET_KEY`.
- PostgreSQL with versioned migrations (Alembic), applied automatically on start.
- Separate worker process with retries, dead-letter alerts, stuck-job recovery and a heartbeat.
- Health (`/health`) and readiness (`/ready`: database + worker) checks used by Docker.
- One-line JSON logs with a request id on every line, rotated so they never fill the disk.
  Error pages show a reference code that matches the log line.

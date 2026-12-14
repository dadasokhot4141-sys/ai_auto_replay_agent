#!/usr/bin/env bash
# Makes .env for the server with fresh random secrets. Run once, from the app folder:
#   bash scripts/setup-env.sh dada.yourbusiness.com
set -euo pipefail
cd "$(dirname "$0")/.."
DOMAIN="${1:-}"
if [ -z "$DOMAIN" ]; then
  read -rp "Your dashboard address (for example dada.yourbusiness.com): " DOMAIN
fi
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN%%/*}"
if [ -f .env ]; then
  echo ".env already exists. Delete it first if you really want new secrets"
  echo "(new secrets mean your saved tokens must be pasted again)."
  exit 1
fi
rand() { openssl rand -base64 48 | tr -dc 'A-Za-z0-9' | head -c "$1"; }
FERNET=$(openssl rand -base64 32 | tr '+/' '-_')
cp .env.production.example .env
set_var() { sed -i "s|^$1=.*|$1=$2|" .env; }
set_var DOMAIN "$DOMAIN"
set_var PUBLIC_BASE_URL "https://$DOMAIN"
set_var ALLOWED_HOSTS "$DOMAIN"
set_var SECRET_KEY "$(rand 64)"
set_var FERNET_KEY "$FERNET"
set_var POSTGRES_PASSWORD "$(rand 32)"
set_var SETUP_TOKEN "$(rand 20)"
set_var META_VERIFY_TOKEN "$(rand 24)"
chmod 600 .env
echo
echo "Done: .env created for https://$DOMAIN"
echo "Your one-time setup code (for the Create owner page): $(grep ^SETUP_TOKEN= .env | cut -d= -f2)"
echo "Next: open .env (nano .env) and paste your ANTHROPIC_API_KEY, then: docker compose up -d --build"

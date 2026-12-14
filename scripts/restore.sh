#!/usr/bin/env bash
# Puts a backup back. Everything typed since that backup is replaced.
#   bash scripts/restore.sh backups/dada-20261210-030000.sql.gz
set -euo pipefail
cd "$(dirname "$0")/.."
FILE="${1:?give the backup file, for example backups/dada-20261210-030000.sql.gz}"
read -rp "Replace the live database with $FILE? Type yes: " OK
[ "$OK" = "yes" ] || { echo "Cancelled."; exit 1; }
docker compose stop web worker
gunzip -c "$FILE" | docker compose exec -T db psql -q -U dada -d dada
docker compose start web worker
echo "Restored $FILE"

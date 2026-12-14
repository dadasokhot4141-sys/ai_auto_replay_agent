#!/usr/bin/env bash
# Saves a compressed copy of the database to ./backups and keeps the newest 14.
#   bash scripts/backup.sh
# Daily at 03:00 (crontab -e):  0 3 * * * cd /opt/dada && bash scripts/backup.sh >> backups/backup.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p backups
FILE="backups/dada-$(date +%Y%m%d-%H%M%S).sql.gz"
docker compose exec -T db pg_dump -U dada -d dada --clean --if-exists | gzip > "$FILE"
ls -1t backups/dada-*.sql.gz | tail -n +15 | xargs -r rm --
echo "Saved $FILE ($(du -h "$FILE" | cut -f1))"

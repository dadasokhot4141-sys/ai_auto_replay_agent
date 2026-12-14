#!/bin/sh
# web    : run database migrations, then serve the dashboard + webhook on port 8000
# worker : process the message queue and the scheduled follow-ups/alerts
# anything else is run as a command, e.g. "python -m app.manage create-owner"
set -e
case "$1" in
  web)
    python -m app.manage migrate
    exec uvicorn app.main:app --host 0.0.0.0 --port 8000 \
      --proxy-headers --forwarded-allow-ips="*" \
      --workers "${WEB_CONCURRENCY:-1}" --timeout-graceful-shutdown 20 --no-server-header
    ;;
  worker)
    exec python -m app.worker
    ;;
  *)
    exec "$@"
    ;;
esac

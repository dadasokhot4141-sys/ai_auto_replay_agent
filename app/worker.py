"""Production background process: message-queue worker + scheduled jobs (follow-ups, alerts).

    python -m app.worker           run until stopped (docker compose service "worker")
    python -m app.worker --check   exit 0 if a worker reported in the last WORKER_HEARTBEAT_MAX_AGE
                                   seconds (used by the container health check)

The web process runs with QUEUE_WORKER=false and RUN_SCHEDULER=false in production, so a
slow AI reply never holds up the dashboard or Meta's webhook calls, and the daily follow-ups
run exactly once even if you add more web processes.
"""
import logging
import signal
import sys
import threading
import time

from sqlalchemy import inspect

from .config import settings
from .logs import setup_logging

log = logging.getLogger("worker")


def wait_for_schema(timeout: float = 300) -> None:
    """Wait until the database answers and the web container has run the migrations."""
    from . import db as dbmod
    deadline = time.monotonic() + timeout
    while True:
        try:
            if inspect(dbmod.engine).has_table("job"):
                return
            reason = "tables not created yet (web container runs the migrations)"
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
        if time.monotonic() > deadline:
            raise SystemExit(f"Database not ready after {timeout:.0f}s: {reason}")
        log.info("waiting for database: %s", reason)
        time.sleep(3)


def check() -> int:
    from .db import SessionLocal
    from .jobqueue import heartbeat_age
    db = SessionLocal()
    try:
        age = heartbeat_age(db)
    finally:
        db.close()
    ok = age is not None and age <= settings.WORKER_HEARTBEAT_MAX_AGE
    print(f"worker heartbeat age: {age if age is not None else 'never'}s -> {'ok' if ok else 'STALE'}")
    return 0 if ok else 1


def main() -> None:
    setup_logging(settings.LOG_LEVEL)
    if "--check" in sys.argv:
        raise SystemExit(check())
    from .config import is_production, production_problems
    if is_production() and (problems := production_problems()):
        for p in problems:
            log.error("config: %s", p)
        raise SystemExit("Fix the settings above in .env, then restart.")
    wait_for_schema()
    from . import llm
    from .jobqueue import Worker
    from .scheduler import start as start_scheduler
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    worker = Worker(settings.QUEUE_POLL_SECONDS).start()
    sched = start_scheduler(settings.TIMEZONE)
    log.info("worker started; AI: %s", llm.status()["detail"])
    while not stop.wait(5):
        if not worker.alive():
            log.error("queue thread stopped unexpectedly; exiting so Docker restarts the worker")
            break
    log.info("worker stopping")
    sched.shutdown(wait=False)
    worker.stop()


if __name__ == "__main__":
    main()

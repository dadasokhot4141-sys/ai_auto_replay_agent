"""Message queue + worker (workflow part 2).

The webhook gateway verifies, normalizes and enqueues, then answers Meta at once. A worker
thread claims jobs one by one and runs them; a failure is retried with backoff (2s, 4s, ...)
up to max_attempts, then the job is marked dead and the owner is alerted. Jobs live in the
database, so nothing is lost on restart, and the claim is a conditional UPDATE, so several
workers (or a separate `python -m app.jobqueue` process) can share one Postgres queue safely.
"""
import logging
import threading
from dataclasses import asdict
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import Job, utcnow

log = logging.getLogger("queue")
BACKOFF_SECONDS = 2


def enqueue(db: Session, kind: str, payload: dict, dedupe_key: str | None = None,
            max_attempts: int = 3) -> Job | None:
    """Add a job. Returns None when a job with the same dedupe_key exists (Meta resends)."""
    if dedupe_key and db.scalar(select(Job.id).where(Job.dedupe_key == dedupe_key)):
        return None
    job = Job(kind=kind, payload_json=payload, dedupe_key=dedupe_key, max_attempts=max_attempts)
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return job


def enqueue_event(db: Session, ev) -> Job | None:
    payload = asdict(ev)
    payload["raw"] = {k: v for k, v in (ev.raw or {}).items()}
    return enqueue(db, "inbound", payload, dedupe_key=f"in:{ev.platform}:{ev.platform_message_id}")


def _handle(db: Session, job: Job) -> dict:
    if job.kind == "inbound":
        from .inbound import InboundEvent, process_inbound
        ev = InboundEvent(**job.payload_json)
        trace = [{"node": "C", "step": "Message queue + worker",
                  "detail": f"job #{job.id}, attempt {job.attempts}"}]
        msg = process_inbound(db, ev, trace=trace)
        return {"message_id": msg.id if msg else None, "lead_id": msg.lead_id if msg else None,
                "duplicate": msg is None}
    raise ValueError(f"Unknown job kind {job.kind}")


def claim(db: Session) -> Job | None:
    """Atomically take the oldest due job."""
    now = utcnow()
    for job_id in db.scalars(select(Job.id).where(Job.status == "queued", Job.run_after <= now)
                             .order_by(Job.id).limit(5)).all():
        res = db.execute(update(Job).where(Job.id == job_id, Job.status == "queued")
                         .values(status="running", started_at=now, attempts=Job.attempts + 1))
        db.commit()
        if res.rowcount == 1:
            return db.get(Job, job_id)
    return None


def run_one(db: Session) -> Job | None:
    job = claim(db)
    if job is None:
        return None
    try:
        job.result_json = _handle(db, job)
        job.status, job.finished_at, job.last_error = "done", utcnow(), None
        db.commit()
    except Exception as e:  # noqa: BLE001 - one bad message must not stop the queue
        db.rollback()
        job = db.get(Job, job.id)
        job.last_error = f"{type(e).__name__}: {e}"[:1000]
        if job.attempts >= job.max_attempts:
            job.status, job.finished_at = "dead", utcnow()
            from .notify import alert_owner
            alert_owner(db, "A customer message could not be processed",
                        f"Queue job #{job.id} failed {job.attempts} times: {job.last_error}. "
                        "Open Queue to retry it.")
            log.error("job %s dead: %s", job.id, job.last_error)
        else:
            job.status = "queued"
            job.run_after = utcnow() + timedelta(seconds=BACKOFF_SECONDS ** job.attempts)
            log.warning("job %s failed, retrying: %s", job.id, job.last_error)
        db.commit()
    return job


def drain(db: Session, limit: int = 100, include_delayed: bool = False) -> list[Job]:
    """Process due jobs now (used by the simulator, the demo seeder and tests)."""
    done = []
    for _ in range(limit):
        if include_delayed:
            db.execute(update(Job).where(Job.status == "queued").values(run_after=utcnow()))
            db.commit()
        job = run_one(db)
        if job is None:
            break
        done.append(job)
    return done


def retry(db: Session, job_id: int) -> bool:
    job = db.get(Job, job_id)
    if not job or job.status not in ("dead", "done"):
        return False
    job.status, job.attempts, job.run_after, job.last_error = "queued", 0, utcnow(), None
    db.commit()
    return True


def stats(db: Session) -> dict:
    from sqlalchemy import func
    counts = dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all())
    done = db.scalars(select(Job).where(Job.status == "done", Job.finished_at.is_not(None))
                      .order_by(Job.id.desc()).limit(200)).all()
    secs = [(j.finished_at - j.created_at).total_seconds() for j in done if j.created_at]
    return {"queued": counts.get("queued", 0), "running": counts.get("running", 0),
            "done": counts.get("done", 0), "dead": counts.get("dead", 0),
            "retried": db.scalar(select(func.count()).select_from(Job).where(Job.attempts > 1)) or 0,
            "avg_seconds": round(sum(secs) / len(secs), 2) if secs else None}


def recover_stale(db: Session, minutes: int | None = None) -> int:
    """Jobs left "running" by a crashed or restarted worker go back to the queue. Only jobs
    older than QUEUE_STALE_MINUTES, so a second worker's live jobs are never touched."""
    from .config import settings
    cutoff = utcnow() - timedelta(minutes=settings.QUEUE_STALE_MINUTES if minutes is None else minutes)
    res = db.execute(update(Job).where(Job.status == "running", Job.started_at <= cutoff)
                     .values(status="queued", run_after=utcnow()))
    db.commit()
    if res.rowcount:
        log.warning("put %s stale running job(s) back in the queue", res.rowcount)
    return res.rowcount or 0


HEARTBEAT_KEY = "worker_heartbeat"


def beat(db: Session) -> None:
    from .models import Setting
    row = db.get(Setting, HEARTBEAT_KEY) or Setting(key=HEARTBEAT_KEY)
    row.value = utcnow().isoformat()
    db.merge(row)
    db.commit()


def heartbeat_age(db: Session) -> float | None:
    """Seconds since a worker last reported, or None when no worker ever ran."""
    from datetime import datetime
    from .models import Setting
    row = db.get(Setting, HEARTBEAT_KEY)
    if not row or not row.value:
        return None
    try:
        return (utcnow() - datetime.fromisoformat(row.value)).total_seconds()
    except ValueError:
        return None


class Worker:
    """Background thread that keeps draining the queue and reports a heartbeat."""

    HEARTBEAT_SECONDS = 30

    def __init__(self, poll: float = 0.5):
        self.poll = poll
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="queue-worker", daemon=True)
        self._last_beat = 0.0

    def start(self):
        from .db import SessionLocal
        db = SessionLocal()
        try:
            recover_stale(db)
            beat(db)
        finally:
            db.close()
        self._thread.start()
        return self

    def alive(self) -> bool:
        return self._thread.is_alive()

    def _housekeeping(self, db: Session) -> None:
        import time
        now = time.monotonic()
        if now - self._last_beat >= self.HEARTBEAT_SECONDS:
            self._last_beat = now
            beat(db)
            recover_stale(db)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self):
        from .db import SessionLocal
        while not self._stop.is_set():
            db = SessionLocal()
            try:
                self._housekeeping(db)
                worked = run_one(db) is not None
            except Exception:  # noqa: BLE001
                log.exception("worker loop error")
                worked = False
            finally:
                db.close()
            if not worked:
                self._stop.wait(self.poll)


if __name__ == "__main__":  # kept for older docs; the production worker is `python -m app.worker`
    from .worker import main
    main()

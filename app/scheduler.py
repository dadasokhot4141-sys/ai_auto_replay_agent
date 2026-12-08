import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func, select

from .db import SessionLocal
from .followups import run_follow_ups
from .models import Draft, Setting, utcnow
from .notify import alert_owner

log = logging.getLogger("scheduler")


def _job(fn):
    def run():
        db = SessionLocal()
        try:
            fn(db)
        except Exception:  # noqa: BLE001
            log.exception("job %s failed", fn.__name__)
            db.rollback()
        finally:
            db.close()
    return run


def alert_stale_drafts(db):
    """Alert once for drafts Pending more than 15 minutes."""
    from datetime import timedelta
    mark = db.get(Setting, "pending_alerted_upto") or Setting(key="pending_alerted_upto", value="0")
    stale = db.scalars(select(Draft).where(Draft.status == "Pending", Draft.id > int(mark.value or 0),
                                           Draft.created_at <= utcnow() - timedelta(minutes=15))).all()
    if stale:
        alert_owner(db, f"{len(stale)} replies waiting for approval", "Open the Review queue to approve them.")
        mark.value = str(db.scalar(select(func.max(Draft.id))) or 0)
        db.merge(mark)
        db.commit()


def start(tz: str) -> BackgroundScheduler:
    s = BackgroundScheduler(timezone=tz)
    s.add_job(_job(alert_stale_drafts), "interval", minutes=5, id="stale_drafts")
    s.add_job(_job(run_follow_ups), "cron", hour=10, minute=0, id="follow_ups")
    s.start()
    return s

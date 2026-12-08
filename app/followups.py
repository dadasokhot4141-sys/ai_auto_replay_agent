"""Automatic follow-ups: nudge open leads who went quiet after our reply, on a 1, 3, 7 day
cadence (sales.FOLLOW_UP_DAYS), until they reply, buy, or three nudges have gone out."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Lead, utcnow
from .pipeline import ValidationFailed, make_draft
from .profile import get_profile
from .rules import CLOSED_STAGES, channel_key, is_follow_up_due
from .sales import FOLLOW_UP_DAYS
from .sender import SendBlocked, send_draft

MAX_FOLLOW_UPS = len(FOLLOW_UP_DAYS)


def local_today(tz: str) -> date:
    return datetime.now(ZoneInfo(tz or "UTC")).date()


def leads_to_follow_up(db: Session, today: date | None = None) -> list[Lead]:
    profile = get_profile(db)
    today = today or local_today(profile.timezone)
    out = []
    for lead in db.scalars(select(Lead).where(Lead.stage.not_in(CLOSED_STAGES), Lead.needs_human.is_(False))):
        if any(d.status == "Pending" and d.type in ("follow_up", "customer_reply") for d in lead.drafts):
            continue
        if is_follow_up_due(lead.stage, lead.follow_up_date, today):
            out.append(lead)
            continue
        if lead.follow_up_count >= MAX_FOLLOW_UPS or lead.follow_up_date is not None or not lead.messages:
            continue
        last = lead.messages[-1]
        wait = timedelta(days=FOLLOW_UP_DAYS[lead.follow_up_count])
        if last.direction == "out" and utcnow() - last.created_at >= wait:
            out.append(lead)
    return out


def run_follow_ups(db: Session, today: date | None = None) -> int:
    profile = get_profile(db)
    n = 0
    for lead in leads_to_follow_up(db, today):
        last_kind = next((m.kind for m in reversed(lead.messages) if m.direction == "in"), "dm")
        channel = "manual" if lead.platform == "manual" else channel_key(lead.platform, "dm" if last_kind == "comment" else last_kind)
        try:
            drafts = make_draft(db, lead, "follow_up", "", channel)
        except ValidationFailed:
            break
        n += 1
        if profile.auto_follow_up_enabled:
            for d in drafts:
                if d.type == "follow_up":
                    try:
                        send_draft(db, d, actor="auto-follow-up")
                    except SendBlocked as e:
                        d.error = str(e)
        if lead.follow_up_date and lead.follow_up_date <= (today or local_today(profile.timezone)):
            lead.follow_up_date = None
    db.commit()
    return n

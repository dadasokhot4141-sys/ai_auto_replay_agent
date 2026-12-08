from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Draft, Lead, Message, utcnow

STAGES = ("New", "Contacted", "Interested", "Won", "Lost")


def summary(db: Session, days: int = 30) -> dict:
    since = utcnow() - timedelta(days=days)
    day = utcnow() - timedelta(days=1)
    stages = dict(db.execute(select(Lead.stage, func.count()).group_by(Lead.stage)).all())
    sent = db.scalars(select(Draft).where(Draft.status == "Sent", Draft.updated_at >= since)).all()
    auto = sum(1 for d in sent if d.reviewer in ("auto-send", "auto-follow-up"))
    # first reply time
    deltas = []
    for lead in db.scalars(select(Lead).where(Lead.created_at >= since)):
        first_in = next((m for m in lead.messages if m.direction == "in"), None)
        first_out = next((m for m in lead.messages if m.direction == "out"), None)
        if first_in and first_out and first_out.created_at >= first_in.created_at:
            deltas.append((first_out.created_at - first_in.created_at).total_seconds() / 60)
    faq_hits: dict[str, int] = {}
    for d in db.scalars(select(Draft).where(Draft.type == "customer_reply", Draft.created_at >= since)):
        for s in d.sources_json or []:
            faq_hits[s["question"]] = faq_hits.get(s["question"], 0) + 1
    unanswered = db.scalars(select(Draft).where(Draft.type == "handoff", Draft.created_at >= since)
                            .order_by(Draft.id.desc()).limit(20)).all()
    won_leads = db.scalars(select(Lead).where(Lead.stage == "Won", Lead.updated_at >= since)).all()
    won = len(won_leads)
    revenue = sum(l.order_value or 0 for l in won_leads)
    intents = dict(db.execute(select(Message.intent, func.count()).where(
        Message.direction == "in", Message.created_at >= since, Message.intent != "").group_by(Message.intent)).all())
    temps = dict(db.execute(select(Lead.temperature, func.count()).where(Lead.stage.not_in(["Won", "Lost"]))
                            .group_by(Lead.temperature)).all())
    by_channel = dict(db.execute(select(Lead.platform, func.count()).where(Lead.created_at >= since)
                                 .group_by(Lead.platform)).all())
    followups_sent = sum(1 for d in sent if d.type == "follow_up")
    ai_written = db.scalar(select(func.count()).select_from(Draft).where(
        Draft.generated_by == "llm", Draft.created_at >= since)) or 0
    all_drafts = db.scalar(select(func.count()).select_from(Draft).where(
        Draft.type != "handoff", Draft.created_at >= since)) or 0
    from .jobqueue import stats as queue_stats
    total_leads = db.scalar(select(func.count()).select_from(Lead).where(Lead.created_at >= since)) or 0
    return {
        "days": days,
        "messages_in": db.scalar(select(func.count()).select_from(Message)
                                 .where(Message.direction == "in", Message.created_at >= since)) or 0,
        "messages_today": db.scalar(select(func.count()).select_from(Message)
                                    .where(Message.direction == "in", Message.created_at >= day)) or 0,
        "new_leads_today": db.scalar(select(func.count()).select_from(Lead).where(Lead.created_at >= day)) or 0,
        "ad_leads": db.scalar(select(func.count()).select_from(Lead).where(Lead.source == "ad")) or 0,
        "sent": len(sent), "auto_sent": auto, "manual_sent": len(sent) - auto,
        "avg_first_reply_min": round(sum(deltas) / len(deltas), 1) if deltas else None,
        "stages": {s: stages.get(s, 0) for s in STAGES},
        "pending_drafts": db.scalar(select(func.count()).select_from(Draft).where(Draft.status == "Pending")) or 0,
        "needs_human": db.scalar(select(func.count()).select_from(Lead).where(Lead.needs_human.is_(True))) or 0,
        "hot_leads": db.scalar(select(func.count()).select_from(Lead).where(
            Lead.buying_signal.is_(True), Lead.stage.not_in(["Won", "Lost"]))) or 0,
        "won": won, "revenue": revenue,
        "conversion": round(100 * won / total_leads, 1) if total_leads else None,
        "intents": intents, "temperatures": {t: temps.get(t, 0) for t in ("hot", "warm", "cold")},
        "by_channel": by_channel, "followups_sent": followups_sent,
        "handoffs": len(unanswered), "ai_written": ai_written, "all_drafts": all_drafts,
        "queue": queue_stats(db),
        "top_faqs": sorted(faq_hits.items(), key=lambda x: -x[1])[:5],
        "unanswered": unanswered,
    }
